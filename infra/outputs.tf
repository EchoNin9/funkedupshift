output "githubStagingRoleArn" {
  description = "ARN of the IAM role for GitHub Actions (staging / development branch)."
  value       = aws_iam_role.githubStaging.arn
}

output "githubProductionRoleArn" {
  description = "ARN of the IAM role for GitHub Actions (production / main branch)."
  value       = aws_iam_role.githubProduction.arn
}

output "websiteStagingBucket" {
  description = "S3 bucket name for staging frontend."
  value       = aws_s3_bucket.websiteStaging.id
}

output "websiteStagingUrl" {
  description = "Staging website URL (S3 website endpoint)."
  value       = "http://${aws_s3_bucket_website_configuration.websiteStaging.website_endpoint}"
}

output "websiteProductionBucket" {
  description = "S3 bucket name for production frontend."
  value       = aws_s3_bucket.websiteProduction.id
}

output "websiteProductionUrl" {
  description = "Production website URL (S3 website endpoint)."
  value       = "http://${aws_s3_bucket_website_configuration.websiteProduction.website_endpoint}"
}

output "cloudfrontStagingId" {
  description = "CloudFront distribution ID for staging (for cache invalidation)."
  value       = aws_cloudfront_distribution.staging.id
}

output "cloudfrontProductionId" {
  description = "CloudFront distribution ID for production (for cache invalidation)."
  value       = aws_cloudfront_distribution.production.id
}

output "websiteStagingDomains" {
  description = "Staging custom domains (HTTPS)."
  value       = [for a in local.staging_aliases : "https://${a}"]
}

output "websiteProductionDomains" {
  description = "Production custom domains (HTTPS)."
  value       = [for a in local.production_aliases : "https://${a}"]
}

output "route53NameserversCom" {
  description = "Route 53 nameservers for funkedupshift.com – update these at your domain registrar."
  value       = aws_route53_zone.com.name_servers
}

output "route53NameserversCa" {
  description = "Route 53 nameservers for funkedupshift.ca – update these at your domain registrar."
  value       = aws_route53_zone.ca.name_servers
}

output "dynamoTableName" {
  description = "DynamoDB main table name (single table)."
  value       = aws_dynamodb_table.main.name
}

output "dynamoTableArn" {
  description = "DynamoDB main table ARN (for Lambda IAM)."
  value       = aws_dynamodb_table.main.arn
}

output "cognitoUserPoolId" {
  description = "Cognito User Pool ID (for frontend and Lambda)."
  value       = aws_cognito_user_pool.main.id
}

output "cognitoUserPoolArn" {
  description = "Cognito User Pool ARN (for Lambda authorizer)."
  value       = aws_cognito_user_pool.main.arn
}

output "cognitoClientId" {
  description = "Cognito App Client ID (for frontend)."
  value       = aws_cognito_user_pool_client.web.id
}

output "cognitoDomain" {
  description = "Cognito hosted UI domain (if domain prefix set)."
  value       = length(aws_cognito_user_pool_domain.main) > 0 ? aws_cognito_user_pool_domain.main[0].domain : ""
}

output "cognitoHostedUiUrl" {
  description = "Cognito hosted UI base URL (login/signup)."
  value       = length(var.cognitoDomainPrefix) > 0 ? "https://${var.cognitoDomainPrefix}.auth.${var.awsRegion}.amazoncognito.com" : ""
}

output "googleSsoEnabled" {
  description = "True when Google federation is configured on the Cognito app client (written to the SPA's config.js)."
  value       = local.googleSsoEnabled
}

output "apiInvokeUrl" {
  description = "API Gateway HTTP API invoke URL (for frontend)."
  value       = aws_apigatewayv2_stage.default.invoke_url
}

output "socialPostsTableName" {
  description = "DynamoDB table name for scheduled social posts (infra/social.tf)."
  value       = aws_dynamodb_table.socialPosts.name
}

output "socialMediaBucketName" {
  description = "S3 bucket name for social post media uploads (infra/social.tf)."
  value       = aws_s3_bucket.socialMedia.bucket
}

output "socialAlertsTopicArn" {
  description = "SNS topic ARN for social publish failures and the daily heartbeat (infra/social.tf)."
  value       = aws_sns_topic.socialAlerts.arn
}

output "socialScheduleGroupName" {
  description = "EventBridge Scheduler group name for one-shot social post schedules (infra/social.tf)."
  value       = aws_scheduler_schedule_group.social.name
}

output "socialPublisherArn" {
  description = "ARN of the social publisher Lambda, the EventBridge Scheduler target (infra/social.tf)."
  value       = local.socialPublisherArn
}

output "socialSchedulerRoleArn" {
  description = "IAM role ARN EventBridge Scheduler assumes to invoke the social publisher Lambda (infra/social.tf)."
  value       = aws_iam_role.socialScheduler.arn
}

output "lipsyncJobsTableName" {
  description = "DynamoDB table name for lipsync jobs (infra/lipsync.tf)."
  value       = aws_dynamodb_table.lipsyncJobs.name
}

output "lipsyncMediaBucketName" {
  description = "S3 bucket name for lipsync input uploads and generated clips (infra/lipsync.tf)."
  value       = aws_s3_bucket.lipsyncMedia.bucket
}

output "lipsyncAlertsTopicArn" {
  description = "SNS topic ARN for lipsync reconciliation alerts and the daily heartbeat (infra/lipsync.tf)."
  value       = aws_sns_topic.lipsyncAlerts.arn
}

output "lipsyncRunnerArn" {
  description = "ARN of the lipsync runner Lambda, the EventBridge Scheduler target (infra/lipsync.tf)."
  value       = local.lipsyncRunnerArn
}

output "lipsyncSchedulerRoleArn" {
  description = "IAM role ARN EventBridge Scheduler assumes to invoke the lipsync runner Lambda (infra/lipsync.tf)."
  value       = aws_iam_role.lipsyncScheduler.arn
}

output "contentTableName" {
  description = "DynamoDB table for the Content Studio module (accounts, ideas, drafts)"
  value       = aws_dynamodb_table.content.name
}

output "contentMediaBucketName" {
  description = "Private S3 bucket for Content Studio media (keys content/{sub}/...)"
  value       = aws_s3_bucket.contentMedia.bucket
}

output "wevideoTableName" {
  description = "DynamoDB table for the WeVideo module (infra/wevideo.tf)."
  value       = aws_dynamodb_table.wevideo.name
}

output "wevideoMediaBucketName" {
  description = "S3 bucket for WeVideo uploads and copied renders (infra/wevideo.tf)."
  value       = aws_s3_bucket.wevideoMedia.bucket
}
