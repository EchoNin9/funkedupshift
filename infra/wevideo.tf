# ------------------------------------------------------------------------------
# WeVideo integration module (JIN-29). See docs/wevideo-integration.md and
# src/lambda/wevideo/ (routes.py, client.py, storage.py, media.py, timeline.py,
# secrets.py).
#
# Same isolation model as infra/lipsync.tf: its own table, bucket and IAM role,
# with NO access to aws_dynamodb_table.main, aws_s3_bucket.media, Cognito or
# any other module's resources. The WeVideo partner API credentials live in
# SSM under /funkedupshift/wevideo/* and are set by hand (never by Terraform).
#
# Safe to apply with no WeVideo credentials configured: the API answers
# GET /wevideo/status with {configured:false} and every WeVideo-calling route
# returns 503 until the SSM parameters exist.
# ------------------------------------------------------------------------------

# One partition per user (PK = USER#<sub>); SK = WEVIDEO_USER | PROJECT#.. |
# MEDIA#.. | RENDER#<projectId>#<jobId>. See src/lambda/wevideo/storage.py.
resource "aws_dynamodb_table" "wevideo" {
  name         = "fus-wevideo"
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

  point_in_time_recovery {
    enabled = false
  }
}

# ------------------------------------------------------------------------------
# S3 -- user uploads (media/<sub>/<mediaId>/<file>) and finished renders copied
# from WeVideo (renders/<sub>/<projectId>/<jobId>.mp4|.jpg). Private; browsers
# only ever get presigned URLs.
# ------------------------------------------------------------------------------
resource "aws_s3_bucket" "wevideoMedia" {
  bucket = "fus-wevideo-media-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "wevideoMedia" {
  bucket = aws_s3_bucket.wevideoMedia.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "wevideoMedia" {
  bucket = aws_s3_bucket.wevideoMedia.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Browser uploads go straight to S3 with a presigned PUT; previews/downloads
# use presigned GETs. WeVideo's renderer fetches presigned GETs server-side
# (no CORS involved).
resource "aws_s3_bucket_cors_configuration" "wevideoMedia" {
  bucket = aws_s3_bucket.wevideoMedia.id

  cors_rule {
    allowed_headers = ["*"]
    allowed_methods = ["GET", "PUT", "HEAD"]
    allowed_origins = concat(
      [for host in concat(local.staging_aliases, local.production_aliases) : "https://${host}"],
      ["http://localhost:5173"],
    )
    expose_headers  = ["ETag"]
    max_age_seconds = 3000
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "wevideoMedia" {
  bucket = aws_s3_bucket.wevideoMedia.id

  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # Uploads are PUT with the tag wevideo-state=pending (signed into the
  # presigned URL) and re-tagged complete by POST /wevideo/media/{id}/complete.
  # Anything never completed expires here (src/lambda/wevideo/media.py).
  rule {
    id     = "expire-pending-uploads"
    status = "Enabled"

    filter {
      tag {
        key   = "wevideo-state"
        value = "pending"
      }
    }

    expiration {
      days = 2
    }
  }
}

# ------------------------------------------------------------------------------
# Lambda zip -- wevideo/ + common/ only.
# ------------------------------------------------------------------------------
data "archive_file" "wevideo" {
  type        = "zip"
  source_dir  = "${path.module}/../src/lambda"
  output_path = "${path.module}/build/wevideo.zip"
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
    "content/**",
    "tests/**",
    "requirements-test.txt",
  ]
}

# ------------------------------------------------------------------------------
# IAM -- scoped to this file's table/bucket and the /funkedupshift/wevideo/*
# SSM path only.
# ------------------------------------------------------------------------------
resource "aws_iam_role" "lambdaWevideo" {
  name = "fus-wevideo-lambda-role"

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

resource "aws_iam_role_policy" "lambdaWevideo" {
  name = "fus-wevideo-lambda"
  role = aws_iam_role.lambdaWevideo.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:*"
      },
      {
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:DeleteItem", "dynamodb:Query"]
        Resource = aws_dynamodb_table.wevideo.arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:PutObjectTagging", "s3:GetObjectTagging"]
        Resource = "${aws_s3_bucket.wevideoMedia.arn}/*"
      },
      {
        # HeadObject on a missing key returns 403 instead of 404 without this.
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.wevideoMedia.arn
      },
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:GetParameters"]
        Resource = "arn:aws:ssm:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:parameter/funkedupshift/wevideo/*"
      },
      {
        # SecureStrings use the default aws/ssm key; decrypt only via SSM
        # (same pattern as infra/lipsync.tf; data.aws_kms_alias.ssm is in social.tf).
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = data.aws_kms_alias.ssm.target_key_arn
        Condition = {
          StringEquals = {
            "kms:ViaService" = "ssm.${var.awsRegion}.amazonaws.com"
          }
        }
      },
    ]
  })
}

resource "aws_lambda_function" "wevideoApi" {
  filename         = data.archive_file.wevideo.output_path
  function_name    = "fus-wevideo-api"
  role             = aws_iam_role.lambdaWevideo.arn
  handler          = "wevideo.routes.handler"
  source_code_hash = data.archive_file.wevideo.output_base64sha256
  runtime          = "python3.13"
  # Render polling copies the finished MP4 from WeVideo into our bucket inside
  # the request; API Gateway gives up after 30s but the copy carries on, and
  # the copy-claim in storage.claimRenderCopy keeps later polls from starting
  # a second one.
  timeout     = 300
  memory_size = 512

  environment {
    variables = {
      WEVIDEO_TABLE        = aws_dynamodb_table.wevideo.name
      WEVIDEO_MEDIA_BUCKET = aws_s3_bucket.wevideoMedia.bucket
    }
  }
}

# ------------------------------------------------------------------------------
# API Gateway routes -- shared HTTP API + Cognito JWT authorizer (main.tf).
# Every route is JWT-protected; any signed-in user may call them (per-user
# ownership is enforced in the handler).
# ------------------------------------------------------------------------------
resource "aws_apigatewayv2_integration" "wevideo" {
  api_id                 = aws_apigatewayv2_api.main.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.wevideoApi.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "wevideoStatusGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /wevideo/status"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoProjectsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /wevideo/projects"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoProjectsPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /wevideo/projects"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoProjectGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /wevideo/projects/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoProjectPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /wevideo/projects/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoProjectDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /wevideo/projects/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoProjectRenderPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /wevideo/projects/{id}/render"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoProjectRenderGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /wevideo/projects/{id}/renders/{jobId}"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoMediaGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /wevideo/media"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoMediaUploadUrlPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /wevideo/media/upload-url"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoMediaCompletePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /wevideo/media/{id}/complete"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoMediaDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /wevideo/media/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "wevideoEmbedSessionPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /wevideo/embed/session"
  target             = "integrations/${aws_apigatewayv2_integration.wevideo.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_lambda_permission" "wevideoApiGateway" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.wevideoApi.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.main.execution_arn}/*/*"
}
