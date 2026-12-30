# ------------------------------------------------------------------------------
# Site health checker (JIN-599): daily batch of site URL checks -> SITE#<id>/HEALTH items.
# Code ships in the shared api zip (src/lambda/sitehealth + src/lambda/common/sitehealth.py).
# Admin view/recheck routes are served by the main API Lambda. See docs/site-health.md.
# ------------------------------------------------------------------------------
resource "aws_iam_role" "siteHealth" {
  name = "fus-site-health-lambda-role"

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

resource "aws_iam_role_policy" "siteHealth" {
  name = "fus-site-health-lambda"
  role = aws_iam_role.siteHealth.id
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
        Action   = ["dynamodb:Query"]
        Resource = [aws_dynamodb_table.main.arn, "${aws_dynamodb_table.main.arn}/index/*"]
      },
      {
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem",
          "dynamodb:PutItem",
          "dynamodb:UpdateItem",
          "dynamodb:DeleteItem"
        ]
        Resource = aws_dynamodb_table.main.arn
      }
    ]
  })
}

resource "aws_lambda_function" "siteHealth" {
  filename         = data.archive_file.api.output_path
  function_name    = "fus-site-health"
  role             = aws_iam_role.siteHealth.arn
  handler          = "sitehealth.handler.handler"
  source_code_hash = data.archive_file.api.output_base64sha256
  runtime          = "python3.12"
  timeout          = 900
  memory_size      = 256

  environment {
    variables = {
      TABLE_NAME  = aws_dynamodb_table.main.name
      MAX_BATCH   = "150"
      MIN_BATCH   = "25"
      TARGET_DAYS = "7"
      CONCURRENCY = "10"
    }
  }
}

# Async (EventBridge) invokes: no automatic retries. A failed or timed-out run must not be re-run
# twice more back to back; the next day's run picks up where it left off.
resource "aws_lambda_function_event_invoke_config" "siteHealth" {
  function_name          = aws_lambda_function.siteHealth.function_name
  maximum_retry_attempts = 0
}

resource "aws_cloudwatch_event_rule" "siteHealthDaily" {
  name                = "site-health-daily"
  description         = "Trigger the site health checker daily (07:00 UTC)"
  schedule_expression = "cron(0 7 * * ? *)"
}

resource "aws_cloudwatch_event_target" "siteHealth" {
  rule      = aws_cloudwatch_event_rule.siteHealthDaily.name
  target_id = "siteHealth"
  arn       = aws_lambda_function.siteHealth.arn

  # Create the managed log group before the first scheduled invoke can auto-create it.
  depends_on = [aws_cloudwatch_log_group.lambda]
}

resource "aws_lambda_permission" "allowEventBridgeSiteHealth" {
  statement_id  = "AllowExecutionFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.siteHealth.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.siteHealthDaily.arn
}

# Superadmin routes on the main API (handled by api/site_health_admin.py).
resource "aws_apigatewayv2_route" "adminSiteHealthGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/site-health"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminSiteHealthCheckPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /admin/site-health/check"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}
