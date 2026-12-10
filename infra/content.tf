# ------------------------------------------------------------------------------
# Content Studio module (JIN-11, task 1 of 4: foundation). Multi-user
# Instagram account / idea / draft management. See docs/content/README.md
# and src/lambda/content/ (routes.py, access.py, storage.py, secrets.py,
# models.py).
#
# Isolation is the security model, same precedent as infra/lipsync.tf and
# infra/social.tf: the content Lambda gets its OWN IAM role, table and
# bucket. Its ONLY reach outside this file is:
#   - dynamodb:GetItem on aws_dynamodb_table.main, restricted to partition
#     keys USER#* (dynamodb:LeadingKeys) -- the `Content` custom-group
#     membership check (PK=USER#{sub}, SK=MEMBERSHIP#Content). No Query,
#     Scan or any write on the main table.
#   - ssm:GetParametersByPath on /funkedupshift/social/instagram (admin
#     import; String params only).
#   - lambda:InvokeFunction on aws_lambda_function.socialApi ONLY (JIN-13:
#     the createContentPost / cancelContentPost direct-invoke actions). The
#     content role still has no access to the social table, bucket or
#     scheduler; social owns all of that.
#
# JIN-13 also lets the SOCIAL role (infra/social.tf) reach into this module,
# narrowly: s3:GetObject on contentMedia content/*, ssm:GetParameter on
# /funkedupshift/content/*/*/access-token, and lambda:InvokeFunction on
# contentApi (publish-result callback; content/routes.py accepts that event
# only without an API Gateway requestContext).
#
# kms:Decrypt on the aws/ssm key is EXPLICITLY DENIED (see the Deny
# statement in aws_iam_role_policy.lambdaContent). Merely not granting it is
# not enough: the AWS-managed aws/ssm key policy lets any principal in the
# account use the key via SSM, so without the Deny this role could still
# read /funkedupshift/content/* or /funkedupshift/social/instagram/*
# SecureStrings with WithDecryption=True.
#
# data.aws_caller_identity.current (main.tf) and data.aws_kms_alias.ssm
# (social.tf) are declared once and reused here.
# ------------------------------------------------------------------------------

# ------------------------------------------------------------------------------
# DynamoDB — single table. Items (src/lambda/content/storage.py):
#   IGAccount  PK=OWNER#{sub}  SK=ACCOUNT#{accountId}
#   Idea       PK=OWNER#{sub}  SK=IDEA#{ideaId}
#   Draft      PK=OWNER#{sub}  SK=DRAFT#{draftId}
# ------------------------------------------------------------------------------
resource "aws_dynamodb_table" "content" {
  name         = "fus-content"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  attribute {
    name = "PK"
    type = "S"
  }
  attribute {
    name = "SK"
    type = "S"
  }
  attribute {
    name = "entityType"
    type = "S"
  }
  attribute {
    name = "createdAt"
    type = "S"
  }

  # Admin "view all" (?all=true) lists one entity type across every owner
  # without a Scan.
  global_secondary_index {
    name            = "byEntity"
    hash_key        = "entityType"
    range_key       = "createdAt"
    projection_type = "ALL"
  }

  # Admin lookup of a single item by id when the owner isn't known. SK
  # embeds a server-generated uuid4, so it is unique across owners.
  global_secondary_index {
    name            = "byId"
    hash_key        = "SK"
    projection_type = "ALL"
  }

  point_in_time_recovery {
    enabled                 = true
    recovery_period_in_days = 7
  }
  deletion_protection_enabled = true
}

# ------------------------------------------------------------------------------
# S3 — content media (keys content/{sub}/...). Private; no routes use it yet
# (later tasks add generation/upload). Same style as the lipsync bucket.
# ------------------------------------------------------------------------------
resource "aws_s3_bucket" "contentMedia" {
  bucket = "fus-content-media-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "contentMedia" {
  bucket = aws_s3_bucket.contentMedia.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "contentMedia" {
  bucket = aws_s3_bucket.contentMedia.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "contentMedia" {
  bucket = aws_s3_bucket.contentMedia.id

  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

# ------------------------------------------------------------------------------
# Lambda zip — content/ + common/ only. Excludes every other feature
# directory so this bundle can never import another module's code.
# ------------------------------------------------------------------------------
data "archive_file" "content" {
  type        = "zip"
  source_dir  = "${path.module}/../src/lambda"
  output_path = "${path.module}/build/content.zip"
  excludes = [
    "**/__pycache__/**",
    "**/*.pyc",
    "api/**",
    "mcp/**",
    "thumb/**",
    "collector/**",
    "tools/**",
    "social/**",
    "lipsync/**",
    "feeds/**",
    "wevideo/**",
    "tests/**",
    "requirements-test.txt",
  ]
}

# Static name, so infra/social.tf can reference the content Lambda (callback
# env var + invoke grant) without a dependency cycle: contentApi itself
# references aws_lambda_function.socialApi below.
locals {
  contentApiFunctionName = "fus-content-api"
  contentApiArn          = "arn:aws:lambda:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:function:${local.contentApiFunctionName}"
}

# ------------------------------------------------------------------------------
# IAM — lambdaContent role.
# ------------------------------------------------------------------------------
resource "aws_iam_role" "lambdaContent" {
  name = "fus-content-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRole"
      Effect = "Allow"
      Principal = {
        Service = "lambda.amazonaws.com"
      }
    }]
  })
}

resource "aws_iam_role_policy" "lambdaContent" {
  name = "fus-content-lambda"
  role = aws_iam_role.lambdaContent.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:*"
      },
      {
        Effect = "Allow"
        Action = [
          "dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
          "dynamodb:Query", "dynamodb:ConditionCheckItem",
        ]
        Resource = [aws_dynamodb_table.content.arn, "${aws_dynamodb_table.content.arn}/index/*"]
      },
      {
        # Content-group membership check ONLY: one GetItem on the main
        # table, and only for USER#* partitions (PK=USER#{sub},
        # SK=MEMBERSHIP#Content). No Query/Scan/writes on the main table.
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem"]
        Resource = aws_dynamodb_table.main.arn
        Condition = {
          "ForAllValues:StringLike" = {
            "dynamodb:LeadingKeys" = ["USER#*"]
          }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.contentMedia.arn}/content/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.contentMedia.arn
        Condition = {
          StringLike = {
            "s3:prefix" = ["content/*"]
          }
        }
      },
      {
        # Per-account access tokens: write-only from the API (PutParameter),
        # batched existence check without decryption (GetParameters
        # WithDecryption=False), cleanup on account delete. A decrypting
        # read is impossible because of the kms:Decrypt Deny below.
        Effect   = "Allow"
        Action   = ["ssm:PutParameter", "ssm:GetParameters", "ssm:DeleteParameter"]
        Resource = "arn:aws:ssm:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:parameter/funkedupshift/content/*"
      },
      {
        # Writing a SecureString with the aws/ssm key. Standard-tier
        # parameters use kms:Encrypt, advanced-tier use kms:GenerateDataKey
        # (envelope); both are granted, only via SSM.
        Effect   = "Allow"
        Action   = ["kms:Encrypt", "kms:GenerateDataKey"]
        Resource = data.aws_kms_alias.ssm.target_key_arn
        Condition = {
          StringEquals = {
            "kms:ViaService" = "ssm.${var.awsRegion}.amazonaws.com"
          }
        }
      },
      {
        # This Lambda never reads a token value back, so decryption with the
        # aws/ssm key is DENIED outright. An explicit Deny is required: the
        # AWS-managed aws/ssm key policy allows every in-account principal to
        # use the key through SSM, so omitting kms:Decrypt from the Allows
        # would NOT stop GetParameter(s) WithDecryption=True. Scoped to the
        # aws/ssm key only (not "*") so it can't affect any other key, e.g.
        # an S3 bucket key.
        Effect   = "Deny"
        Action   = ["kms:Decrypt"]
        Resource = data.aws_kms_alias.ssm.target_key_arn
      },
      {
        # Admin import (POST /content/admin/import-social): list the social
        # module's Instagram String params (handle / ig-user-id). Read with
        # WithDecryption=False and a Type=String filter; the kms:Decrypt Deny
        # above means SecureStrings here could not be decrypted anyway.
        Effect = "Allow"
        Action = ["ssm:GetParametersByPath"]
        Resource = [
          "arn:aws:ssm:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:parameter/funkedupshift/social/instagram",
          "arn:aws:ssm:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:parameter/funkedupshift/social/instagram/*",
        ]
      },
      {
        # JIN-13 hand-off: approve / reject / account force-delete invoke the
        # social API Lambda's createContentPost / cancelContentPost actions.
        # That one function only.
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = aws_lambda_function.socialApi.arn
      },
    ]
  })
}

# ------------------------------------------------------------------------------
# Lambda
# ------------------------------------------------------------------------------
resource "aws_lambda_function" "contentApi" {
  filename         = data.archive_file.content.output_path
  function_name    = local.contentApiFunctionName
  role             = aws_iam_role.lambdaContent.arn
  handler          = "content.routes.handler"
  source_code_hash = data.archive_file.content.output_base64sha256
  runtime          = "python3.13"
  timeout          = 30

  environment {
    variables = {
      CONTENT_TABLE        = aws_dynamodb_table.content.name
      CONTENT_MEDIA_BUCKET = aws_s3_bucket.contentMedia.bucket
      MAIN_TABLE           = aws_dynamodb_table.main.name
      SOCIAL_API_FUNCTION  = aws_lambda_function.socialApi.function_name
      # JIN-12 (infra/content_generate.tf): generate queue + machine-token gate
      CONTENT_GENERATE_QUEUE_URL = aws_sqs_queue.contentGenerate.url
      COGNITO_USER_POOL_ID       = aws_cognito_user_pool.main.id
    }
  }
}

# ------------------------------------------------------------------------------
# API Gateway routes — shared HTTP API + Cognito JWT authorizer (main.tf).
# Every route is additionally gated in content/routes.py (Content group or
# admin). Each literal route in routes.py must appear here
# (tests/test_route_coverage.py).
# ------------------------------------------------------------------------------
resource "aws_apigatewayv2_integration" "content" {
  api_id                 = aws_apigatewayv2_api.main.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.contentApi.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "contentMeGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/me"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentAccountsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/accounts"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentAccountsPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/accounts"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentAccountGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/accounts/{accountId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentAccountPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /content/accounts/{accountId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentAccountDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /content/accounts/{accountId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentAccountTokenPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /content/accounts/{accountId}/token"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentAdminImportSocialPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/admin/import-social"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentIdeasGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/ideas"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentIdeaGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/ideas/{ideaId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentDraftsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/drafts"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentDraftGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /content/drafts/{draftId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentDraftPatch" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PATCH /content/drafts/{draftId}"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentDraftApprovePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/drafts/{draftId}/approve"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentDraftRejectPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/drafts/{draftId}/reject"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "contentDraftRegeneratePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /content/drafts/{draftId}/regenerate"
  target             = "integrations/${aws_apigatewayv2_integration.content.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_lambda_permission" "contentApiGateway" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.contentApi.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.main.execution_arn}/*/*"
}
