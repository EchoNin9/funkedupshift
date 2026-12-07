variable "awsRegion" {
  description = "AWS region for resources."
  type        = string
  default     = "us-east-1"
}

variable "githubOrgRepo" {
  description = "GitHub org/repo for OIDC trust (e.g. EchoNin9/funkedupshift)."
  type        = string
}

variable "terraformStateBucket" {
  description = "S3 bucket name for Terraform state."
  type        = string
  default     = "fus-aws-s3-terraform-state"
}

variable "terraformStateLockTable" {
  description = "DynamoDB table name for Terraform state locking."
  type        = string
  default     = "fus-terraform-state-lock"
}

variable "websiteStagingBucket" {
  description = "S3 bucket name for staging frontend (JS website)."
  type        = string
  default     = "fus-website-staging"
}

variable "websiteProductionBucket" {
  description = "S3 bucket name for production frontend (JS website)."
  type        = string
  default     = "fus-website-production"
}

variable "dynamoTableName" {
  description = "DynamoDB table name (single table for sites, users, ratings, etc.)."
  type        = string
  default     = "fus-main"
}

variable "cognitoUserPoolName" {
  description = "Cognito User Pool name."
  type        = string
  default     = "fus-user-pool"
}

variable "cognitoAppClientName" {
  description = "Cognito User Pool App Client name (frontend)."
  type        = string
  default     = "fus-web"
}

variable "cognitoDomainPrefix" {
  description = "Cognito hosted UI domain prefix (e.g. fus-auth). Empty to skip domain."
  type        = string
  default     = "fus-auth"
}

variable "lambdaApiFunctionName" {
  description = "Lambda function name for the API handler."
  type        = string
  default     = "fus-api"
}

variable "apiGatewayName" {
  description = "API Gateway HTTP API name."
  type        = string
  default     = "fus-api"
}

variable "mediaBucketName" {
  description = "S3 bucket name for user uploads (logos, media)."
  type        = string
  default     = "fus-media"
}

variable "toolsSiteBucket" {
  description = "S3 bucket name for the tools.e9.cx standalone frontend (JS website)."
  type        = string
  default     = "fus-tools-site"
}

# ------------------------------------------------------------------------------
# Custom domains (Route 53 + CloudFront)
# ------------------------------------------------------------------------------
variable "domainCom" {
  description = "Primary domain (e.g. funkedupshift.com)."
  type        = string
  default     = "funkedupshift.com"
}

variable "domainCa" {
  description = "Secondary domain (e.g. funkedupshift.ca)."
  type        = string
  default     = "funkedupshift.ca"
}

variable "stagingSubdomain" {
  description = "Subdomain for staging (e.g. stage)."
  type        = string
  default     = "stage"
}

variable "eraApiKey" {
  description = "Era.app API key for read-only finance sync (optional; app runs on local data if empty)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "mcpOwnerUserId" {
  description = "Cognito sub of the user whose finance data the MCP lambda serves (single-owner by design)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "socialAlertEmail" {
  description = "Email address subscribed to fus-social-alerts (SNS) for publish failures and the daily heartbeat."
  type        = string
}

variable "lipsyncAlertEmail" {
  description = "Email address subscribed to fus-lipsync-alerts (SNS) for reconciliation alerts and the daily heartbeat."
  type        = string
}

# ------------------------------------------------------------------------------
# Sign in with Google (Cognito federation). Both empty (the default) = feature
# OFF and the Cognito app client is left exactly as before. CI passes them from
# the GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET GitHub secrets as
# TF_VAR_* env vars. See docs/wevideo-integration.md.
# ------------------------------------------------------------------------------
variable "googleOauthClientId" {
  description = "Google Cloud OAuth 2.0 client ID for Cognito federation (empty = Google SSO disabled)."
  type        = string
  default     = ""
}

variable "googleOauthClientSecret" {
  description = "Google Cloud OAuth 2.0 client secret for Cognito federation (empty = Google SSO disabled)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "oauthCallbackUrls" {
  description = "Allowed OAuth redirect URIs for the web app client. Empty = derived from the staging/production site domains (+ localhost dev)."
  type        = list(string)
  default     = []
}
