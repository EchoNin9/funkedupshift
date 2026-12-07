# ------------------------------------------------------------------------------
# Content Studio generate pipeline (JIN-12): ingest, machine API, generate +
# render. Builds on infra/content.tf (table, bucket, API Lambda). See
# docs/content/README.md and src/lambda/content/ (generate.py, render.py,
# machine.py, tokens.py, drive_poller.py, ...).
#
# New pieces, each with its OWN least-privilege role:
#   - fus-content-generate      container-image Lambda (ffmpeg), consumes the
#                               fus-content-generate SQS queue (+ DLQ)
#   - fus-content-drive-poller  zip Lambda, EventBridge every 15 min
#   - ECR repo fus-content-render (lifecycle: keep 3 images)
# plus an additive policy on the existing API role (send to the queue,
# Cognito lookups for the machine-token gate), the API routes, bucket CORS
# for direct browser uploads, and the deploy-role permissions to manage
# ECR / SQS / event source mappings.
#
# The API Lambda's explicit kms:Decrypt Deny (content.tf) is untouched: the
# API never decrypts. Only the generate role (Pexels key) and the poller
# role (Drive service account) may decrypt, each its ONE parameter.
# ------------------------------------------------------------------------------

variable "contentPollyVoice" {
  description = "Amazon Polly voice for Content Studio Reel voiceovers. Must support the NEURAL engine."
  type        = string
  default     = "Matthew"
}

locals {
  contentParamArnPrefix = "arn:aws:ssm:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:parameter/funkedupshift/content"
  contentPexelsParamArn = "${local.contentParamArnPrefix}/pexels/api-key"
  contentDriveParamArn  = "${local.contentParamArnPrefix}/google-drive/service-account-json"

  # Image tag = hash of the Dockerfile + every Python file baked into the
  # image. Any change -> new tag -> null_resource rebuilds/pushes -> the
  # function's image_uri changes -> Terraform updates the function.
  contentRenderSrcFiles = sort(concat(
    tolist(fileset("${path.module}/../src/lambda", "content/**/*.py")),
    tolist(fileset("${path.module}/../src/lambda", "common/**/*.py")),
  ))
  contentRenderHash = substr(sha256(join("", concat(
    [filesha256("${path.module}/content-render/Dockerfile")],
    [for f in local.contentRenderSrcFiles : "${f}:${filesha256("${path.module}/../src/lambda/${f}")}"],
  ))), 0, 16)
  contentRenderImage = "${aws_ecr_repository.contentRender.repository_url}:${local.contentRenderHash}"

  contentGenerateFunctionName = "fus-content-generate"
}

# ------------------------------------------------------------------------------
# ECR + image build. There was no container Lambda in this repo before: the
# image is built and pushed by Terraform itself (null_resource local-exec,
# runs on the GitHub Actions runner during `terraform apply`, which has
# docker + the AWS CLI), keyed on the source hash above.
# ------------------------------------------------------------------------------
resource "aws_ecr_repository" "contentRender" {
  name                 = "fus-content-render"
  image_tag_mutability = "MUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "contentRender" {
  repository = aws_ecr_repository.contentRender.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep only the 3 newest images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 3
      }
      action = { type = "expire" }
    }]
  })
}

# Lambda pulls the image with this repository policy (same account). Set
# explicitly so Lambda doesn't edit the policy behind Terraform's back.
resource "aws_ecr_repository_policy" "contentRender" {
  repository = aws_ecr_repository.contentRender.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "LambdaECRImageRetrievalPolicy"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
      Condition = {
        StringLike = {
          "aws:sourceArn" = "arn:aws:lambda:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:function:${local.contentGenerateFunctionName}*"
        }
      }
    }]
  })
}

resource "null_resource" "contentRenderImage" {
  triggers = {
    image = local.contentRenderImage
  }
  provisioner "local-exec" {
    interpreter = ["bash", "-c"]
    working_dir = path.module
    # --provenance=false: Lambda rejects the OCI image index that buildx
    # attestations produce; it needs a plain single-platform manifest.
    command = <<-EOT
      set -euo pipefail
      aws ecr get-login-password --region ${var.awsRegion} | docker login --username AWS --password-stdin ${split("/", aws_ecr_repository.contentRender.repository_url)[0]}
      docker build --platform linux/amd64 --provenance=false -f content-render/Dockerfile -t ${local.contentRenderImage} ../src/lambda
      docker push ${local.contentRenderImage}
    EOT
  }
}

# ------------------------------------------------------------------------------
# SQS generate queue + DLQ.
# ------------------------------------------------------------------------------
resource "aws_sqs_queue" "contentGenerateDlq" {
  name                      = "fus-content-generate-dlq"
  message_retention_seconds = 1209600 # 14 days
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "contentGenerate" {
  name = "fus-content-generate"
  # >= 6x the function timeout (AWS guidance for SQS event sources).
  visibility_timeout_seconds = 5400
  message_retention_seconds  = 345600 # 4 days
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.contentGenerateDlq.arn
    maxReceiveCount     = 3
  })
}

# ------------------------------------------------------------------------------
# IAM — generate (render) Lambda.
# ------------------------------------------------------------------------------
resource "aws_iam_role" "lambdaContentGenerate" {
  name = "fus-content-generate-lambda-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "lambdaContentGenerate" {
  name = "fus-content-generate-lambda"
  role = aws_iam_role.lambdaContentGenerate.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:*"
      },
      {
        # Ideas / drafts only (no Query/Scan/Delete).
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource = aws_dynamodb_table.content.arn
      },
      {
        # Read idea media + music beds; write rendered drafts.
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${aws_s3_bucket.contentMedia.arn}/content/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:AbortMultipartUpload"]
        Resource = "${aws_s3_bucket.contentMedia.arn}/content/*/drafts/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.contentMedia.arn
        Condition = {
          StringLike = { "s3:prefix" = ["content/*/music/*"] }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:ChangeMessageVisibility"]
        Resource = aws_sqs_queue.contentGenerate.arn
      },
      {
        # Polly has no resource-level permission for SynthesizeSpeech
        # without lexicons.
        Effect   = "Allow"
        Action   = ["polly:SynthesizeSpeech"]
        Resource = "*"
      },
      {
        # JIN-13 auto-publish: async "draftReady" (ids only) to the content
        # API Lambda, which runs the approve path with ITS role. Nothing else
        # (no social Lambda, no token parameters, no extra table actions).
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = aws_lambda_function.contentApi.arn
      },
      {
        # Pexels key ONLY (owner-created SecureString; may not exist).
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = local.contentPexelsParamArn
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = data.aws_kms_alias.ssm.target_key_arn
        Condition = {
          StringEquals = { "kms:ViaService" = "ssm.${var.awsRegion}.amazonaws.com" }
        }
      },
    ]
  })
}

resource "aws_lambda_function" "contentGenerate" {
  function_name = local.contentGenerateFunctionName
  role          = aws_iam_role.lambdaContentGenerate.arn
  package_type  = "Image"
  image_uri     = local.contentRenderImage
  architectures = ["x86_64"]
  timeout       = 900
  memory_size   = 3008

  ephemeral_storage {
    size = 4096
  }

  environment {
    variables = {
      CONTENT_TABLE        = aws_dynamodb_table.content.name
      CONTENT_MEDIA_BUCKET = aws_s3_bucket.contentMedia.bucket
      CONTENT_POLLY_VOICE  = var.contentPollyVoice
      # fal lip-sync stays OFF in this release (no provider shipped, and
      # this role has no access to the lipsync fal key).
      CONTENT_LIPSYNC_ENABLED = "false"
      CONTENT_WORK_DIR        = "/tmp"
      # JIN-13: draftReady target for autoPublish accounts (generate.py).
      CONTENT_API_FUNCTION = aws_lambda_function.contentApi.function_name
    }
  }

  depends_on = [null_resource.contentRenderImage, aws_ecr_repository_policy.contentRender]
}

# Concurrency cap: at most 2 renders at once. Done with the event source
# mapping's maximum_concurrency (SQS is the function's only trigger) rather
# than reserved concurrency, which fails to apply on accounts whose
# concurrency quota is still the 10-execution default.
resource "aws_lambda_event_source_mapping" "contentGenerate" {
  event_source_arn        = aws_sqs_queue.contentGenerate.arn
  function_name           = aws_lambda_function.contentGenerate.arn
  batch_size              = 1
  function_response_types = ["ReportBatchItemFailures"]

  scaling_config {
    maximum_concurrency = 2
  }

  # Lambda validates the function role's SQS permissions when the mapping
  # is created; make sure the policy exists first.
  depends_on = [aws_iam_role_policy.lambdaContentGenerate]
}

# ------------------------------------------------------------------------------
# Google Drive poller (zip from data.archive_file.content; `cryptography` for
# the service-account JWT comes from the existing tools layer).
# ------------------------------------------------------------------------------
resource "aws_iam_role" "lambdaContentDrive" {
  name = "fus-content-drive-lambda-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "lambdaContentDrive" {
  name = "fus-content-drive-lambda"
  role = aws_iam_role.lambdaContentDrive.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:*"
      },
      {
        # Accounts with a driveFolderId (byEntity GSI), inbox ideas, and the
        # per-file idempotency markers.
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query",
        ]
        Resource = [aws_dynamodb_table.content.arn, "${aws_dynamodb_table.content.arn}/index/*"]
      },
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"]
        Resource = "${aws_s3_bucket.contentMedia.arn}/content/*/ideas/*"
      },
      {
        # Drive service-account JSON ONLY (owner-created SecureString).
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = local.contentDriveParamArn
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = data.aws_kms_alias.ssm.target_key_arn
        Condition = {
          StringEquals = { "kms:ViaService" = "ssm.${var.awsRegion}.amazonaws.com" }
        }
      },
    ]
  })
}

resource "aws_lambda_function" "contentDrivePoller" {
  filename         = data.archive_file.content.output_path
  function_name    = "fus-content-drive-poller"
  role             = aws_iam_role.lambdaContentDrive.arn
  handler          = "content.drive_poller.handler"
  source_code_hash = data.archive_file.content.output_base64sha256
  runtime          = "python3.13"
  timeout          = 300
  memory_size      = 512
  layers           = [aws_lambda_layer_version.toolsCrt.arn]

  environment {
    variables = {
      CONTENT_TABLE        = aws_dynamodb_table.content.name
      CONTENT_MEDIA_BUCKET = aws_s3_bucket.contentMedia.bucket
    }
  }
}

resource "aws_cloudwatch_event_rule" "contentDrivePoll" {
  name                = "fus-content-drive-poll"
  description         = "Copy new files from Content Studio accounts' Google Drive folders every 15 minutes"
  schedule_expression = "rate(15 minutes)"
}

resource "aws_cloudwatch_event_target" "contentDrivePoll" {
  rule      = aws_cloudwatch_event_rule.contentDrivePoll.name
  target_id = "contentDrivePoller"
  arn       = aws_lambda_function.contentDrivePoller.arn
}

resource "aws_lambda_permission" "contentDrivePoll" {
  statement_id  = "AllowExecutionFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.contentDrivePoller.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.contentDrivePoll.arn
}

# ------------------------------------------------------------------------------
# Additive permissions for the EXISTING content API role (content.tf). The
# kms:Decrypt Deny there stays in force.
# ------------------------------------------------------------------------------
resource "aws_iam_role_policy" "lambdaContentApiGenerate" {
  name = "fus-content-lambda-generate"
  role = aws_iam_role.lambdaContent.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Enqueue generation (script pack submit, sonovid attach, Generate).
        Effect   = "Allow"
        Action   = ["sqs:SendMessage"]
        Resource = aws_sqs_queue.contentGenerate.arn
      },
      {
        # Machine-token gate: the token owner must still exist, be enabled,
        # and be in Content (main-table check) or the Cognito admin group.
        Effect   = "Allow"
        Action   = ["cognito-idp:AdminGetUser", "cognito-idp:AdminListGroupsForUser"]
        Resource = aws_cognito_user_pool.main.arn
      },
    ]
  })
}

# Browser uploads go straight to S3 with a presigned POST from the SPA.
resource "aws_s3_bucket_cors_configuration" "contentMedia" {
  bucket = aws_s3_bucket.contentMedia.id

  cors_rule {
    allowed_headers = ["*"]
    allowed_methods = ["GET", "HEAD", "POST"]
    allowed_origins = [for host in concat(local.staging_aliases, local.production_aliases) : "https://${host}"]
    expose_headers  = ["ETag"]
    max_age_seconds = 3000
  }
}

# ------------------------------------------------------------------------------
# Deploy roles: manage the ECR repo (and push the image), the SQS queues and
# the SQS event source mapping. Inline role policies because the shared
# managed policy (main.tf terraformManage) is at IAM's 6,144-char limit; the
# deploy roles may PutRolePolicy on themselves (TerraformManageRoles). The
# staging role (AdministratorAccess) creates these on its first apply, so
# the production role already has them when it next applies.
# ------------------------------------------------------------------------------
data "aws_iam_policy_document" "terraformManageContentGenerate" {
  statement {
    sid       = "EcrAuth"
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "EcrContentRepos"
    effect    = "Allow"
    actions   = ["ecr:*"]
    resources = ["arn:aws:ecr:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:repository/fus-content-*"]
  }
  statement {
    sid       = "SqsContentQueues"
    effect    = "Allow"
    actions   = ["sqs:*"]
    resources = ["arn:aws:sqs:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:fus-content-*"]
  }
  statement {
    # Event source mapping APIs don't support function-scoped resources for
    # every action (CreateEventSourceMapping is "*").
    sid    = "LambdaEventSourceMappings"
    effect = "Allow"
    actions = [
      "lambda:CreateEventSourceMapping", "lambda:GetEventSourceMapping", "lambda:UpdateEventSourceMapping",
      "lambda:DeleteEventSourceMapping", "lambda:ListEventSourceMappings",
    ]
    resources = ["*"]
  }
  statement {
    # AWS provider 5.x manages tags on event source mappings: every refresh
    # calls lambda:ListTags on the mapping ARN (and Tag/Untag on change).
    sid    = "LambdaEventSourceMappingTags"
    effect = "Allow"
    actions = [
      "lambda:ListTags", "lambda:TagResource", "lambda:UntagResource",
    ]
    resources = ["arn:aws:lambda:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:event-source-mapping:*"]
  }
}

resource "aws_iam_role_policy" "githubStagingContentGenerate" {
  name   = "terraform-manage-content-generate"
  role   = aws_iam_role.githubStaging.name
  policy = data.aws_iam_policy_document.terraformManageContentGenerate.json
}

resource "aws_iam_role_policy" "githubProductionContentGenerate" {
  name   = "terraform-manage-content-generate"
  role   = aws_iam_role.githubProduction.name
  policy = data.aws_iam_policy_document.terraformManageContentGenerate.json
}

# ------------------------------------------------------------------------------
# API routes (shared HTTP API). JWT routes are additionally gated in
# content/routes.py (Content group or admin). The /content/machine/* routes
# are authorization NONE on purpose: content/machine.py authenticates every
# call with a per-user API token (scope check + Content gate re-check).
# ------------------------------------------------------------------------------
resource "aws_apigatewayv2_route" "contentIdeasPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/ideas"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentIdeaDetailGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/ideas/{ideaId}/detail"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentIdeaMediaUploadUrlPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/ideas/{ideaId}/media/upload-url"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentIdeaMediaConfirmPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/ideas/{ideaId}/media/{mediaId}/confirm"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentIdeaGeneratePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/ideas/{ideaId}/generate"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentTokensGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/tokens"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentTokensPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/tokens"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentTokenDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /content/tokens/{tokenId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentIntegrationsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/integrations"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentMusicGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/music"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentMusicUploadUrlPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/music/upload-url"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentMusicDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /content/music/{trackId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# --- machine API (authorization NONE; token-authenticated in the Lambda) ------

resource "aws_apigatewayv2_route" "contentMachineIdeasGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/machine/ideas"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "NONE"
}

resource "aws_apigatewayv2_route" "contentMachineIdeaGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/machine/ideas/{ideaId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "NONE"
}

resource "aws_apigatewayv2_route" "contentMachineScriptPackPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /content/machine/ideas/{ideaId}/script-pack"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "NONE"
}

resource "aws_apigatewayv2_route" "contentMachineSonovidRequestsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/machine/sonovid-requests"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "NONE"
}

resource "aws_apigatewayv2_route" "contentMachineMediaUploadUrlPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/machine/ideas/{ideaId}/media/upload-url"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "NONE"
}

resource "aws_apigatewayv2_route" "contentMachineMediaConfirmPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/machine/ideas/{ideaId}/media/{mediaId}/confirm"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "NONE"
}
