# Use default credential chain (env vars in CI, AWS_PROFILE locally).
provider "aws" {
  region = var.awsRegion
}

# ACM for CloudFront must be in us-east-1
provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"
}

# Text-paste sharing tool (FUNK-40) stores content in ca-central-1 for Canada
# data residency — the first multi-region resource in this repo. Only the
# DynamoDB table (aws_dynamodb_table.textShare, infra/tools.tf) uses this
# alias; the fus-tools Lambda that reads/writes it stays in the primary
# region (var.awsRegion) and talks cross-region via a second boto3 client
# (TEXT_TABLE_REGION env var).
provider "aws" {
  alias  = "ca_central"
  region = "ca-central-1"
}

data "aws_caller_identity" "current" {}

# ------------------------------------------------------------------------------
# GitHub OIDC provider (for Actions to assume IAM roles without long-lived keys)
# If this already exists in the account, import it: see docs/bootstrap-terraform-backend.md
# ------------------------------------------------------------------------------
data "tls_certificate" "github" {
  url = "https://token.actions.githubusercontent.com"
}

resource "aws_iam_openid_connect_provider" "github" {
  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = [data.tls_certificate.github.certificates[0].sha1_fingerprint]
}

# ------------------------------------------------------------------------------
# IAM role: GitHub Actions – Staging (development branch)
# ------------------------------------------------------------------------------
data "aws_iam_policy_document" "githubStagingAssume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.githubOrgRepo}:ref:refs/heads/development"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "githubStaging" {
  name               = "github-actions-funkedupshift-staging"
  assume_role_policy = data.aws_iam_policy_document.githubStagingAssume.json
}

# ------------------------------------------------------------------------------
# IAM role: GitHub Actions – Production (main branch)
# ------------------------------------------------------------------------------
data "aws_iam_policy_document" "githubProductionAssume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.githubOrgRepo}:ref:refs/heads/main"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "githubProduction" {
  name               = "github-actions-funkedupshift-production"
  assume_role_policy = data.aws_iam_policy_document.githubProductionAssume.json
}

# ------------------------------------------------------------------------------
# Policy: Terraform state (S3 + DynamoDB lock) – shared by both roles
# ------------------------------------------------------------------------------
data "aws_iam_policy_document" "terraformState" {
  statement {
    sid    = "TerraformStateS3"
    effect = "Allow"
    actions = [
      "s3:GetObject",
      "s3:PutObject",
      "s3:DeleteObject",
      "s3:ListBucket"
    ]
    resources = [
      "arn:aws:s3:::${var.terraformStateBucket}",
      "arn:aws:s3:::${var.terraformStateBucket}/*"
    ]
  }
  statement {
    sid    = "TerraformStateLock"
    effect = "Allow"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:DeleteItem",
      "dynamodb:ConditionCheckItem",
      "dynamodb:DescribeTable"
    ]
    resources = [
      "arn:aws:dynamodb:${var.awsRegion}:*:table/${var.terraformStateLockTable}"
    ]
  }
}

resource "aws_iam_policy" "terraformState" {
  name        = "github-actions-funkedupshift-terraform-state"
  description = "Terraform state bucket and lock table for funkedupshift GitHub Actions."
  policy      = data.aws_iam_policy_document.terraformState.json
}

resource "aws_iam_role_policy_attachment" "stagingTerraformState" {
  role       = aws_iam_role.githubStaging.name
  policy_arn = aws_iam_policy.terraformState.arn
}

resource "aws_iam_role_policy_attachment" "productionTerraformState" {
  role       = aws_iam_role.githubProduction.name
  policy_arn = aws_iam_policy.terraformState.arn
}

# ------------------------------------------------------------------------------
# Policy: Terraform manage (read/write all managed resources for plan/apply)
# ------------------------------------------------------------------------------
data "aws_iam_policy_document" "terraformManage" {
  # IAM OIDC provider
  statement {
    sid    = "TerraformManageOIDC"
    effect = "Allow"
    actions = [
      "iam:GetOpenIDConnectProvider",
      "iam:CreateOpenIDConnectProvider",
      "iam:UpdateOpenIDConnectProvider",
      "iam:DeleteOpenIDConnectProvider"
    ]
    resources = [
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:oidc-provider/token.actions.githubusercontent.com"
    ]
  }
  # IAM managed policies (terraform state + terraform manage)
  statement {
    sid    = "TerraformManagePolicy"
    effect = "Allow"
    actions = [
      "iam:GetPolicy",
      "iam:CreatePolicy",
      "iam:DeletePolicy",
      "iam:GetPolicyVersion",
      "iam:CreatePolicyVersion",
      "iam:DeletePolicyVersion"
    ]
    resources = [
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/github-actions-funkedupshift-terraform-state",
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/github-actions-funkedupshift-terraform-manage"
    ]
  }
  # IAM roles (staging + production) and inline role policies
  statement {
    sid    = "TerraformManageRoles"
    effect = "Allow"
    actions = [
      "iam:GetRole",
      "iam:CreateRole",
      "iam:UpdateRole",
      "iam:DeleteRole",
      "iam:PassRole",
      "iam:AttachRolePolicy",
      "iam:DetachRolePolicy",
      "iam:ListAttachedRolePolicies",
      "iam:ListRolePolicies",
      "iam:GetRolePolicy",
      "iam:PutRolePolicy",
      "iam:DeleteRolePolicy"
    ]
    resources = [
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/github-actions-funkedupshift-staging",
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/github-actions-funkedupshift-production",
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/fus-*"
    ]
  }
  # S3 website buckets – full manage for Terraform (s3:* avoids provider refresh whack-a-mole)
  statement {
    sid     = "TerraformManageWebsiteBuckets"
    effect  = "Allow"
    actions = ["s3:*"]
    resources = [
      "arn:aws:s3:::${var.websiteStagingBucket}",
      "arn:aws:s3:::${var.websiteStagingBucket}/*",
      "arn:aws:s3:::${var.websiteProductionBucket}",
      "arn:aws:s3:::${var.websiteProductionBucket}/*",
      "arn:aws:s3:::${var.toolsSiteBucket}",
      "arn:aws:s3:::${var.toolsSiteBucket}/*"
    ]
  }
  # S3 media bucket (logos/uploads) – create and full manage
  statement {
    sid     = "TerraformManageMediaBucket"
    effect  = "Allow"
    actions = ["s3:*"]
    resources = [
      "arn:aws:s3:::${var.mediaBucketName}",
      "arn:aws:s3:::${var.mediaBucketName}/*"
    ]
  }
  # Account-suffixed module buckets (cf-logs, social-media, lipsync-media,
  # tools-qr, ...) in ONE wildcard statement. The managed policy is capped at
  # 6144 chars (IAM PolicySize) — adding a statement per bucket hit that limit
  # on FUNK-65. New fus-<name>-<account_id> buckets need no change here.
  statement {
    sid     = "TerraformManageModuleBuckets"
    effect  = "Allow"
    actions = ["s3:*"]
    resources = [
      "arn:aws:s3:::fus-*-${data.aws_caller_identity.current.account_id}",
      "arn:aws:s3:::fus-*-${data.aws_caller_identity.current.account_id}/*"
    ]
  }
  # DynamoDB main table – full manage (covers DescribeContinuousBackups and any future provider APIs)
  # Also covers the isolated tools table (fus-tools, see infra/tools.tf) — a
  # separate table, not shared data, just the same CI role provisioning it.
  statement {
    sid     = "TerraformManageDynamo"
    effect  = "Allow"
    actions = ["dynamodb:*"]
    resources = [
      "arn:aws:dynamodb:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:table/${var.dynamoTableName}",
      "arn:aws:dynamodb:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:table/${var.toolsDynamoTableName}",
      "arn:aws:dynamodb:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:table/fus-*",
      "arn:aws:dynamodb:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:table/fus-*/index/*"
    ]
  }
  # Text-share table (FUNK-40) — Canada data residency, so this table lives
  # in ca-central-1 (not var.awsRegion) via the aws.ca_central provider
  # alias above. A separate statement rather than folding into
  # TerraformManageDynamo above since the region differs from every other
  # entry there.
  statement {
    sid     = "TerraformManageDynamoTextShareCaCentral"
    effect  = "Allow"
    actions = ["dynamodb:*"]
    resources = [
      "arn:aws:dynamodb:ca-central-1:${data.aws_caller_identity.current.account_id}:table/${var.textShareDynamoTableName}",
      "arn:aws:dynamodb:ca-central-1:${data.aws_caller_identity.current.account_id}:table/${var.textShareDynamoTableName}/index/*"
    ]
  }
  # Cognito User Pool – full manage (covers GetUserPoolMfaConfig and any future provider APIs)
  statement {
    sid     = "TerraformManageCognito"
    effect  = "Allow"
    actions = ["cognito-idp:*"]
    resources = [
      "arn:aws:cognito-idp:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:userpool/*"
    ]
  }
  # Cognito User Pool Domain – domain APIs use resource * in IAM
  statement {
    sid       = "TerraformManageCognitoDomain"
    effect    = "Allow"
    actions   = ["cognito-idp:DescribeUserPoolDomain", "cognito-idp:CreateUserPoolDomain", "cognito-idp:DeleteUserPoolDomain"]
    resources = ["*"]
  }
  # Lambda functions (for Terraform plan/apply)
  statement {
    sid     = "TerraformManageLambda"
    effect  = "Allow"
    actions = ["lambda:*"]
    resources = [
      "arn:aws:lambda:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:function:${var.lambdaApiFunctionName}",
      "arn:aws:lambda:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:function:fus-*",
      "arn:aws:lambda:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:layer:fus-*",
      "arn:aws:lambda:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:layer:fus-*:*"
    ]
  }
  # EventBridge, MediaConvert, IAM roles for thumb pipeline; AWS Backup vaults/
  # plans/selections (infra/backup.tf, FUNK-80) folded in here (all resource "*")
  # because a separate statement left only 1 char of headroom under 6,144.
  statement {
    sid       = "TerraformManageEventBridge"
    effect    = "Allow"
    actions   = ["events:*", "backup:*", "backup-storage:*"]
    resources = ["*"]
  }
  statement {
    sid       = "TerraformManageMediaConvert"
    effect    = "Allow"
    actions   = ["mediaconvert:*"]
    resources = ["*"]
  }
  # API Gateway HTTP API (for Terraform plan/apply)
  statement {
    sid       = "TerraformManageAPIGateway"
    effect    = "Allow"
    actions   = ["apigateway:*", "execute-api:*"]
    resources = ["*"]
  }
  # CloudFront (for custom domains)
  statement {
    sid       = "TerraformManageCloudFront"
    effect    = "Allow"
    actions   = ["cloudfront:*"]
    resources = ["*"]
  }
  # ACM (certificates for CloudFront, must be us-east-1)
  statement {
    sid       = "TerraformManageACM"
    effect    = "Allow"
    actions   = ["acm:*"]
    resources = ["*"]
  }
  # Route 53 (hosted zones and records)
  statement {
    sid       = "TerraformManageRoute53"
    effect    = "Allow"
    actions   = ["route53:*"]
    resources = ["*"]
  }
  # --- social scheduling / lipsync modules (infra/social.tf, lipsync.tf) -----
  # The staging deploy role also carries AdministratorAccess (attached outside
  # Terraform), so it applies new modules without needing these statements.
  # The production role only has this policy, so a green staging deploy is NOT
  # evidence that production has the permissions it needs. (Their buckets are
  # covered by TerraformManageModuleBuckets above.)
  statement {
    sid     = "TerraformManageSocialSns"
    effect  = "Allow"
    actions = ["sns:*"]
    resources = [
      "arn:aws:sns:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:fus-social-alerts",
      "arn:aws:sns:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:fus-lipsync-alerts"
    ]
  }
  statement {
    sid    = "TerraformManageSocialScheduler"
    effect = "Allow"
    actions = [
      "scheduler:GetScheduleGroup",
      "scheduler:CreateScheduleGroup",
      "scheduler:DeleteScheduleGroup",
      "scheduler:ListTagsForResource",
      "scheduler:TagResource",
      "scheduler:UntagResource"
    ]
    resources = [
      "arn:aws:scheduler:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:schedule-group/fus-social",
      "arn:aws:scheduler:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:schedule-group/fus-lipsync"
    ]
  }
  statement {
    # Lookup: data.aws_kms_alias.ssm resolves alias/aws/ssm for the social
    # Lambda's SecureString decryption. Manage: the finances field-encryption
    # key (FUNK-78). CreateKey/ListAliases have no resource-level permissions,
    # hence "*". Deliberately no Encrypt/Decrypt/GenerateDataKey: the deployer
    # can manage the key but never use it on data. One statement because this
    # policy is close to IAM's 6,144-character managed-policy limit.
    sid    = "TerraformManageKms"
    effect = "Allow"
    actions = [
      "kms:CreateKey", "kms:CreateAlias", "kms:DeleteAlias", "kms:UpdateAlias",
      "kms:Describe*", "kms:Get*", "kms:List*", "kms:EnableKeyRotation",
      "kms:PutKeyPolicy", "kms:ScheduleKeyDeletion", "kms:TagResource",
      "kms:UntagResource", "kms:UpdateKeyDescription",
    ]
    resources = ["*"]
  }
  # Lambda log groups (infra/logs.tf)
  statement {
    sid       = "TerraformManageLogs"
    effect    = "Allow"
    actions   = ["logs:*"]
    resources = ["arn:aws:logs:*:${data.aws_caller_identity.current.account_id}:log-group:*"]
  }
}

resource "aws_iam_policy" "terraformManage" {
  name        = "github-actions-funkedupshift-terraform-manage"
  description = "Allow GitHub Actions to run Terraform plan/apply on funkedupshift infra."
  policy      = data.aws_iam_policy_document.terraformManage.json
}

resource "aws_iam_role_policy_attachment" "stagingTerraformManage" {
  role       = aws_iam_role.githubStaging.name
  policy_arn = aws_iam_policy.terraformManage.arn
}

resource "aws_iam_role_policy_attachment" "productionTerraformManage" {
  role       = aws_iam_role.githubProduction.name
  policy_arn = aws_iam_policy.terraformManage.arn
}

# ------------------------------------------------------------------------------
# Policy: Deploy frontend to website S3 buckets (for GitHub Actions)
# ------------------------------------------------------------------------------
data "aws_iam_policy_document" "websiteStagingDeploy" {
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject",
      "s3:DeleteObject",
      "s3:ListBucket"
    ]
    resources = [
      aws_s3_bucket.websiteStaging.arn,
      "${aws_s3_bucket.websiteStaging.arn}/*"
    ]
  }
}

data "aws_iam_policy_document" "websiteProductionDeploy" {
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject",
      "s3:DeleteObject",
      "s3:ListBucket"
    ]
    resources = [
      aws_s3_bucket.websiteProduction.arn,
      "${aws_s3_bucket.websiteProduction.arn}/*"
    ]
  }
}

resource "aws_iam_role_policy" "githubStagingWebsiteDeploy" {
  name   = "website-deploy"
  role   = aws_iam_role.githubStaging.id
  policy = data.aws_iam_policy_document.websiteStagingDeploy.json
}

resource "aws_iam_role_policy" "githubProductionWebsiteDeploy" {
  name   = "website-deploy"
  role   = aws_iam_role.githubProduction.id
  policy = data.aws_iam_policy_document.websiteProductionDeploy.json
}

# ------------------------------------------------------------------------------
# S3 website buckets (frontend hosting)
# ------------------------------------------------------------------------------
resource "aws_s3_bucket" "websiteStaging" {
  bucket = var.websiteStagingBucket
}

resource "aws_s3_bucket_public_access_block" "websiteStaging" {
  bucket = aws_s3_bucket.websiteStaging.id

  block_public_acls       = false
  block_public_policy     = false
  ignore_public_acls      = false
  restrict_public_buckets = false
}

data "aws_iam_policy_document" "websiteStagingPublicRead" {
  statement {
    sid       = "PublicReadGetObject"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.websiteStaging.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
  }
}

resource "aws_s3_bucket_policy" "websiteStaging" {
  bucket = aws_s3_bucket.websiteStaging.id
  policy = data.aws_iam_policy_document.websiteStagingPublicRead.json
}

resource "aws_s3_bucket_website_configuration" "websiteStaging" {
  bucket = aws_s3_bucket.websiteStaging.id

  index_document {
    suffix = "index.html"
  }
  error_document {
    key = "index.html"
  }
}

resource "aws_s3_bucket" "websiteProduction" {
  bucket = var.websiteProductionBucket
}

resource "aws_s3_bucket_public_access_block" "websiteProduction" {
  bucket = aws_s3_bucket.websiteProduction.id

  block_public_acls       = false
  block_public_policy     = false
  ignore_public_acls      = false
  restrict_public_buckets = false
}

data "aws_iam_policy_document" "websiteProductionPublicRead" {
  statement {
    sid       = "PublicReadGetObject"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.websiteProduction.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
  }
}

resource "aws_s3_bucket_policy" "websiteProduction" {
  bucket = aws_s3_bucket.websiteProduction.id
  policy = data.aws_iam_policy_document.websiteProductionPublicRead.json
}

resource "aws_s3_bucket_website_configuration" "websiteProduction" {
  bucket = aws_s3_bucket.websiteProduction.id

  index_document {
    suffix = "index.html"
  }
  error_document {
    key = "index.html"
  }
}

# ------------------------------------------------------------------------------
# S3 media bucket (user uploads: site logos; presigned PUT/GET, Lambda delete)
# ------------------------------------------------------------------------------
resource "aws_s3_bucket" "media" {
  bucket = var.mediaBucketName
}

# FUNK-80: versioning + 35d noncurrent expiry so deletes/overwrites are recoverable
# (and picked up by AWS Backup, backup.tf).
resource "aws_s3_bucket_versioning" "media" {
  bucket = aws_s3_bucket.media.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "media" {
  bucket = aws_s3_bucket.media.id

  # Versioning must exist first or the lifecycle API can reject noncurrent rules.
  depends_on = [aws_s3_bucket_versioning.media]

  rule {
    id     = "expire-noncurrent-and-abort-mpu"
    status = "Enabled"
    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 35
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

resource "aws_s3_bucket_cors_configuration" "media" {
  bucket = aws_s3_bucket.media.id

  cors_rule {
    allowed_headers = ["*"]
    allowed_methods = ["GET", "PUT", "HEAD"]
    allowed_origins = ["*"]
    expose_headers  = ["ETag"]
  }
}

# ------------------------------------------------------------------------------
# DynamoDB single table (sites, user metadata, ratings, tags)
# ------------------------------------------------------------------------------
resource "aws_dynamodb_table" "main" {
  name         = var.dynamoTableName
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "PK"
  range_key    = "SK"

  # FUNK-80: 3-day PITR + delete guard; AWS Backup (backup.tf) covers the rest.
  point_in_time_recovery {
    enabled                 = true
    recovery_period_in_days = 3
  }
  deletion_protection_enabled = true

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
    name = "entitySk"
    type = "S"
  }
  attribute {
    name = "tag"
    type = "S"
  }
  attribute {
    name = "siteId"
    type = "S"
  }
  attribute {
    name = "starRating"
    type = "N"
  }
  attribute {
    name = "groupName"
    type = "S"
  }
  attribute {
    name = "userId"
    type = "S"
  }
  attribute {
    name = "squashDate"
    type = "S"
  }
  attribute {
    name = "matchId"
    type = "S"
  }

  # Expiring squash share pages (expiresAt = epoch seconds; reads also check it)
  ttl {
    attribute_name = "expiresAt"
    enabled        = true
  }

  # List all sites: query GSI byEntity where entityType = SITE
  global_secondary_index {
    name            = "byEntity"
    hash_key        = "entityType"
    range_key       = "entitySk"
    projection_type = "ALL"
  }

  # Query sites by tag: query GSI byTag where tag = <tagValue>
  global_secondary_index {
    name            = "byTag"
    hash_key        = "tag"
    range_key       = "siteId"
    projection_type = "ALL"
  }

  # Query by star rating: query GSI byStars where starRating = 1..5
  global_secondary_index {
    name            = "byStars"
    hash_key        = "starRating"
    range_key       = "siteId"
    projection_type = "ALL"
  }

  # Query group members: query GSI byGroup where groupName = <name>
  global_secondary_index {
    name            = "byGroup"
    hash_key        = "groupName"
    range_key       = "userId"
    projection_type = "ALL"
  }

  # Query squash matches by date: query GSI bySquashDate where squashDate = YYYY-MM-DD
  global_secondary_index {
    name            = "bySquashDate"
    hash_key        = "squashDate"
    range_key       = "matchId"
    projection_type = "ALL"
  }
}

# ------------------------------------------------------------------------------
# Cognito User Pool (auth for admin / manager / user roles)
# ------------------------------------------------------------------------------
resource "aws_cognito_user_pool" "main" {
  name = var.cognitoUserPoolName

  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  password_policy {
    minimum_length    = 8
    require_lowercase = true
    require_uppercase = true
    require_numbers   = true
    require_symbols   = true
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  schema {
    name                = "email"
    attribute_data_type = "String"
    required            = true
    mutable             = true
  }
  schema {
    name                = "preferred_username"
    attribute_data_type = "String"
    required            = false
    mutable             = true
  }

  verification_message_template {
    default_email_option = "CONFIRM_WITH_LINK"
    email_subject        = "Funkedupshift - Verify your email"
    email_message        = "Please click the link to verify your email: {##Verify Email##}. Code: {####}"
  }

  mfa_configuration = "OFF"

  user_attribute_update_settings {
    attributes_require_verification_before_update = ["email"]
  }

  lifecycle {
    ignore_changes = [schema]
  }
}

resource "aws_cognito_user_pool_client" "web" {
  name         = var.cognitoAppClientName
  user_pool_id = aws_cognito_user_pool.main.id

  generate_secret = false

  explicit_auth_flows = [
    "ALLOW_USER_PASSWORD_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
    "ALLOW_USER_SRP_AUTH"
  ]

  prevent_user_existence_errors = "ENABLED"

  access_token_validity  = 1
  id_token_validity      = 1
  refresh_token_validity = 30

  token_validity_units {
    access_token  = "hours"
    id_token      = "hours"
    refresh_token = "days"
  }

  # Name attributes are only added when Google SSO is on: Cognito requires the
  # app client to be able to write every attribute an IdP maps onto, and
  # reading them puts the names in the ID token (used to create the WeVideo user).
  read_attributes  = concat(["email", "email_verified", "preferred_username"], local.googleSsoEnabled ? local.googleNameAttributes : [])
  write_attributes = concat(["email", "preferred_username"], local.googleSsoEnabled ? local.googleNameAttributes : [])

  # --- Sign in with Google (hosted-UI authorization-code + PKCE flow) ---------
  # Every attribute below is null when Google SSO is disabled, which is the
  # same as leaving it unset -- i.e. exactly the pre-existing configuration, so
  # a deploy without the Google credentials plans no change to this client.
  allowed_oauth_flows_user_pool_client = local.googleSsoEnabled ? true : null
  allowed_oauth_flows                  = local.googleSsoEnabled ? ["code"] : null
  allowed_oauth_scopes                 = local.googleSsoEnabled ? ["openid", "email", "profile"] : null
  callback_urls                        = local.googleSsoEnabled ? local.oauthCallbackUrls : null
  logout_urls                          = local.googleSsoEnabled ? local.oauthLogoutUrls : null
  supported_identity_providers         = local.googleSsoEnabled ? ["COGNITO", aws_cognito_identity_provider.google[0].provider_name] : null
}

locals {
  # Google SSO needs both OAuth credentials AND a hosted-UI domain.
  # nonsensitive(): whether a secret is set is not itself secret, and a value
  # derived from a sensitive var can't be used in an output or count otherwise.
  googleSsoEnabled     = var.googleOauthClientId != "" && nonsensitive(var.googleOauthClientSecret != "") && length(var.cognitoDomainPrefix) > 0
  googleNameAttributes = ["name", "given_name", "family_name"]

  oauthSiteOrigins = [for host in concat(local.staging_aliases, local.production_aliases) : "https://${host}"]
  oauthCallbackUrls = length(var.oauthCallbackUrls) > 0 ? var.oauthCallbackUrls : concat(
    [for o in local.oauthSiteOrigins : "${o}/auth/callback"],
    ["http://localhost:5173/auth/callback"],
  )
  oauthLogoutUrls = concat(
    [for o in local.oauthSiteOrigins : "${o}/auth"],
    ["http://localhost:5173/auth"],
  )
}

# Google as a federated identity provider. Created only when both
# googleOauthClientId and googleOauthClientSecret are set (see variables.tf).
# Google's "Authorized redirect URI" must be
# https://<cognitoDomainPrefix>.auth.<region>.amazoncognito.com/oauth2/idpresponse.
resource "aws_cognito_identity_provider" "google" {
  count         = local.googleSsoEnabled ? 1 : 0
  user_pool_id  = aws_cognito_user_pool.main.id
  provider_name = "Google"
  provider_type = "Google"

  provider_details = {
    client_id        = var.googleOauthClientId
    client_secret    = var.googleOauthClientSecret
    authorize_scopes = "openid email profile"
  }

  # email_verified is deliberately not mapped: Cognito requires mapped
  # attributes to be writable by the app client, and email_verified can't be.
  attribute_mapping = {
    email       = "email"
    name        = "name"
    given_name  = "given_name"
    family_name = "family_name"
    username    = "sub"
  }

  lifecycle {
    # Cognito adds computed endpoint keys (attributes_url, authorize_url,
    # token_url, oidc_issuer, ...) to provider_details after creation.
    ignore_changes = [provider_details["attributes_url"], provider_details["attributes_url_add_attributes"], provider_details["authorize_url"], provider_details["oidc_issuer"], provider_details["token_request_method"], provider_details["token_url"]]
  }
}

resource "aws_cognito_user_pool_domain" "main" {
  count        = length(var.cognitoDomainPrefix) > 0 ? 1 : 0
  domain       = var.cognitoDomainPrefix
  user_pool_id = aws_cognito_user_pool.main.id
}

resource "aws_cognito_user_group" "admin" {
  name         = "admin"
  user_pool_id = aws_cognito_user_pool.main.id
  description  = "Admins can add new website items"
  precedence   = 1
}

resource "aws_cognito_user_group" "manager" {
  name         = "manager"
  user_pool_id = aws_cognito_user_pool.main.id
  description  = "Managers"
  precedence   = 2
}

resource "aws_cognito_user_group" "user" {
  name         = "user"
  user_pool_id = aws_cognito_user_pool.main.id
  description  = "Users can add own metadata and comments"
  precedence   = 3
}

# ------------------------------------------------------------------------------
# Lambda API handler (health, list sites)
# ------------------------------------------------------------------------------
data "archive_file" "api" {
  type        = "zip"
  source_dir  = "${path.module}/../src/lambda"
  output_path = "${path.module}/build/api.zip"
  excludes    = ["**/__pycache__/**", "**/*.pyc"]
}

# Pillow layer for logo-from-url dimension check (min 100x100)
# Lambdas run python3.12 on x86_64, so wheels are resolved for that target regardless of the
# machine running terraform (cryptography/cffi ship compiled extensions; Pillow too).
resource "null_resource" "pillow_layer" {
  triggers = {
    requirements = file("${path.module}/layer_requirements.txt")
  }
  provisioner "local-exec" {
    command     = "mkdir -p build/layer/python/lib/python3.12/site-packages && python3 -m pip install -r ${path.module}/layer_requirements.txt -t build/layer/python/lib/python3.12/site-packages --platform manylinux2014_x86_64 --only-binary=:all: --python-version 3.12 --implementation cp --quiet && cd build/layer && zip -r ../pillow_layer.zip python"
    working_dir = path.module
  }
}

resource "aws_lambda_layer_version" "pillow" {
  filename            = "${path.module}/build/pillow_layer.zip"
  layer_name          = "fus-pillow-layer"
  compatible_runtimes = ["python3.12"]
  # Without this a rebuilt zip is not republished (no diff on the layer version).
  source_code_hash = base64sha256(file("${path.module}/layer_requirements.txt"))
  depends_on       = [null_resource.pillow_layer]
}

# ------------------------------------------------------------------------------
# Personal Finances field-level encryption (FUNK-78). Per-user data keys are
# generated/unwrapped under this key (see api/bpf_crypto.py); access is by IAM only.
# ------------------------------------------------------------------------------
resource "aws_kms_key" "finances" {
  description             = "Personal Finances envelope encryption (per-user data keys)"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "Enable IAM policies"
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
      Action    = "kms:*"
      Resource  = "*"
    }]
  })
}

resource "aws_kms_alias" "finances" {
  name          = "alias/fus-finances"
  target_key_id = aws_kms_key.finances.key_id
}

resource "aws_iam_role" "lambdaApi" {
  name = "fus-api-lambda-role"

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

resource "aws_iam_role_policy" "lambdaApi" {
  name = "fus-api-lambda"
  role = aws_iam_role.lambdaApi.id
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
          "dynamodb:Query",
          "dynamodb:GetItem",
          "dynamodb:BatchGetItem",
          "dynamodb:PutItem",
          "dynamodb:BatchWriteItem",
          "dynamodb:UpdateItem",
          "dynamodb:DeleteItem"
        ]
        Resource = [aws_dynamodb_table.main.arn, "${aws_dynamodb_table.main.arn}/index/*"]
      },
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.media.arn}/*"
      },
      {
        Effect = "Allow"
        Action = [
          "cognito-idp:AdminListGroupsForUser",
          "cognito-idp:AdminAddUserToGroup",
          "cognito-idp:AdminRemoveUserFromGroup",
          "cognito-idp:ListUsers",
          "cognito-idp:AdminGetUser",
          "cognito-idp:ListGroups"
        ]
        Resource = [aws_cognito_user_pool.main.arn]
      },
      {
        Effect = "Allow"
        Action = ["bedrock:InvokeModel"]
        Resource = [
          "arn:aws:bedrock:${var.awsRegion}::foundation-model/amazon.nova-micro-*",
          # Claude Sonnet requires an inference profile (us.*), which fans out
          # to regional foundation models — both ARNs must be allowed.
          "arn:aws:bedrock:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:inference-profile/us.anthropic.claude-sonnet*",
          "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-*",
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = [aws_lambda_function.thumb.arn, aws_lambda_function.collector.arn]
      },
      {
        Effect   = "Allow"
        Action   = ["textract:AnalyzeExpense", "textract:AnalyzeDocument"]
        Resource = "*"
      },
      {
        # Finances data keys: only calls carrying the finances encryption context
        Effect    = "Allow"
        Action    = ["kms:GenerateDataKey", "kms:Decrypt"]
        Resource  = aws_kms_key.finances.arn
        Condition = { StringEquals = { "kms:EncryptionContext:purpose" = "fus-finances" } }
      },
      {
        # MCP bearer token (SecureString, set manually; see mcp/handler.py).
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = "arn:aws:ssm:${var.awsRegion}:${data.aws_caller_identity.current.account_id}:parameter/funkedupshift/finances/*"
      },
      {
        # Default aws/ssm key; kms:ViaService keeps Decrypt SSM-only.
        Effect    = "Allow"
        Action    = ["kms:Decrypt"]
        Resource  = data.aws_kms_alias.ssm.target_key_arn
        Condition = { StringEquals = { "kms:ViaService" = "ssm.${var.awsRegion}.amazonaws.com" } }
      }
    ]
  })
}

resource "aws_lambda_function" "api" {
  filename         = data.archive_file.api.output_path
  function_name    = var.lambdaApiFunctionName
  role             = aws_iam_role.lambdaApi.arn
  handler          = "api.handler.handler"
  source_code_hash = data.archive_file.api.output_base64sha256
  runtime          = "python3.12"
  timeout          = 60
  memory_size      = 512
  layers           = [aws_lambda_layer_version.pillow.arn]

  environment {
    variables = {
      TABLE_NAME              = aws_dynamodb_table.main.name
      MEDIA_BUCKET            = aws_s3_bucket.media.id
      COGNITO_USER_POOL_ID    = aws_cognito_user_pool.main.id
      THUMB_FUNCTION_NAME     = aws_lambda_function.thumb.function_name
      COLLECTOR_FUNCTION_NAME = aws_lambda_function.collector.function_name
      ERA_API_KEY             = var.eraApiKey
      FINANCE_KMS_KEY_ID      = aws_kms_key.finances.arn
    }
  }
}

# ------------------------------------------------------------------------------
# Thumbnail Lambda (S3 trigger + MediaConvert completion)
# ------------------------------------------------------------------------------
resource "aws_iam_role" "mediaconvert" {
  name = "fus-mediaconvert-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "mediaconvert.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "mediaconvert" {
  name = "fus-mediaconvert-s3"
  role = aws_iam_role.mediaconvert.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
      Resource = "${aws_s3_bucket.media.arn}/*"
    }]
  })
}

resource "aws_iam_role" "lambdaThumb" {
  name = "fus-thumb-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "lambdaThumb" {
  name = "fus-thumb-lambda"
  role = aws_iam_role.lambdaThumb.id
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
        Action   = ["s3:GetObject", "s3:PutObject", "s3:CopyObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.media.arn}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
        Resource = aws_dynamodb_table.main.arn
      },
      {
        Effect   = "Allow"
        Action   = ["mediaconvert:CreateJob", "mediaconvert:GetJob", "mediaconvert:DescribeEndpoints"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["iam:PassRole"]
        Resource = aws_iam_role.mediaconvert.arn
        Condition = {
          StringEquals = { "iam:PassedToService" = "mediaconvert.amazonaws.com" }
        }
      }
    ]
  })
}

resource "aws_lambda_function" "thumb" {
  filename         = data.archive_file.api.output_path
  function_name    = "fus-thumb"
  role             = aws_iam_role.lambdaThumb.arn
  handler          = "thumb.handler.handler"
  source_code_hash = data.archive_file.api.output_base64sha256
  runtime          = "python3.12"
  timeout          = 120

  environment {
    variables = {
      TABLE_NAME            = aws_dynamodb_table.main.name
      MEDIA_BUCKET          = aws_s3_bucket.media.id
      MEDIACONVERT_ROLE_ARN = aws_iam_role.mediaconvert.arn
    }
  }
}

resource "aws_lambda_permission" "thumb_s3" {
  statement_id  = "AllowS3Invoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.thumb.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.media.arn
}

resource "aws_s3_bucket_notification" "media" {
  bucket = aws_s3_bucket.media.id

  lambda_function {
    lambda_function_arn = aws_lambda_function.thumb.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "media/images/"
  }

  lambda_function {
    lambda_function_arn = aws_lambda_function.thumb.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "media/videos/"
  }

  depends_on = [aws_lambda_permission.thumb_s3]
}

resource "aws_cloudwatch_event_rule" "mediaconvert_complete" {
  name           = "fus-mediaconvert-complete"
  description    = "MediaConvert job state change"
  event_bus_name = "default"

  event_pattern = jsonencode({
    source      = ["aws.mediaconvert"]
    detail-type = ["MediaConvert Job State Change"]
    detail      = { status = ["COMPLETE", "ERROR"] }
  })
}

resource "aws_cloudwatch_event_target" "thumb" {
  rule      = aws_cloudwatch_event_rule.mediaconvert_complete.name
  target_id = "ThumbLambda"
  arn       = aws_lambda_function.thumb.arn
}

resource "aws_lambda_permission" "thumb_eventbridge" {
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.thumb.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.mediaconvert_complete.arn
}

# ------------------------------------------------------------------------------
# API Gateway HTTP API
# ------------------------------------------------------------------------------
resource "aws_apigatewayv2_api" "main" {
  name          = var.apiGatewayName
  protocol_type = "HTTP"

  cors_configuration {
    allow_origins     = ["*"]
    allow_methods     = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    allow_headers     = ["Authorization", "Content-Type", "X-Amz-Date", "X-Api-Key", "X-Amz-Security-Token", "X-Impersonate-User", "X-Impersonate-Role"]
    expose_headers    = []
    allow_credentials = false
  }
}

resource "aws_apigatewayv2_authorizer" "cognito" {
  api_id           = aws_apigatewayv2_api.main.id
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]
  name             = "cognito-authorizer"
  jwt_configuration {
    audience = [aws_cognito_user_pool_client.web.id]
    issuer   = "https://cognito-idp.${var.awsRegion}.amazonaws.com/${aws_cognito_user_pool.main.id}"
  }
}

resource "aws_apigatewayv2_integration" "lambda" {
  api_id                 = aws_apigatewayv2_api.main.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.api.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "health" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /health"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

# Branding: public logo metadata (no auth)
resource "aws_apigatewayv2_route" "brandingLogoGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /branding/logo"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

# Branding: admin-only logo upload
resource "aws_apigatewayv2_route" "brandingLogoPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /branding/logo"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Branding: admin-only logo alt text update
resource "aws_apigatewayv2_route" "brandingLogoPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /branding/logo"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Branding: admin-only hero config
resource "aws_apigatewayv2_route" "brandingHeroPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /branding/hero"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Branding: admin/manager-only marquee banner text
resource "aws_apigatewayv2_route" "brandingBannerPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /branding/banner"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Branding: admin-only hero image upload
resource "aws_apigatewayv2_route" "brandingHeroImagePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /branding/hero-image"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Branding: admin-only hero image remove
resource "aws_apigatewayv2_route" "brandingHeroImageDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /branding/hero-image"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "internetDashboard" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /internet-dashboard"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "adminStatsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/stats"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminStatsRecomputePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /admin/stats/recompute"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# My Info page: server-side ipwho.is (browser free plan blocks direct calls)
resource "aws_apigatewayv2_route" "visitorNetworkInfo" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /visitor-network-info"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "ourProperties" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /recommended/highlights"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "highestRated" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /recommended/highest-rated"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "sites" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /sites"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "sitesLatest" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /sites/latest"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

# Admin only: return all sites (no limit) for debugging
resource "aws_apigatewayv2_route" "sitesAll" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /sites/all"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "sitesPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Update existing site (admin only)
resource "aws_apigatewayv2_route" "sitesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Delete site (admin only)
resource "aws_apigatewayv2_route" "sitesDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Presigned URL for logo upload (admin only)
resource "aws_apigatewayv2_route" "sitesLogoUpload" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /sites/logo-upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Logo import from URL (download + store in S3, admin only)
resource "aws_apigatewayv2_route" "sitesLogoFromUrl" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /sites/logo-from-url"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Generate AI description (admin only)
resource "aws_apigatewayv2_route" "sitesGenerateDescription" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /sites/generate-description"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Current user info
resource "aws_apigatewayv2_route" "me" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /me"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Self-service group membership (any logged-in user)
resource "aws_apigatewayv2_route" "groupsList" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /groups"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "meGroupsJoin" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /me/groups"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "meGroupsLeave" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /me/groups/{groupName}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Themes + site settings (reads public; writes admin-only, enforced in handler)
resource "aws_apigatewayv2_route" "themesGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /themes"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "themesPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /themes"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "themeGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /themes/{id}"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "themePut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /themes/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "themeDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /themes/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "siteSettingsGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /site-settings"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "siteSettingsPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /site-settings"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# User profile (any logged-in user)
resource "aws_apigatewayv2_route" "profileGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /profile"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "profilePut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /profile"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "profileAvatarUpload" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /profile/avatar-upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "profileAvatarFromUrl" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /profile/avatar-from-url"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "profileAvatarDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /profile/avatar"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Get the current user's star rating for a site (used by SiteDetailPage)
resource "aws_apigatewayv2_route" "starsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /stars"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Set star rating
resource "aws_apigatewayv2_route" "starsPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /stars"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Categories (GET public for browse; POST/PUT/DELETE require auth)
resource "aws_apigatewayv2_route" "categoriesGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /categories"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "categoriesPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /categories"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "categoriesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /categories"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "categoriesDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /categories"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# OPTIONS routes for CORS preflight (HTTP API handles CORS automatically, but explicit routes ensure they work)
resource "aws_apigatewayv2_route" "sitesOptions" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "OPTIONS /sites"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

# Media section
resource "aws_apigatewayv2_route" "mediaGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /media"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "mediaGetAll" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /media/all"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /media"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /media"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /media"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaUpload" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /media/upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaThumbnailUpload" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /media/thumbnail-upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaRegenerateThumbnail" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /media/regenerate-thumbnail"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaStars" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /media/stars"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# GET public for browse; POST/PUT/DELETE require auth
resource "aws_apigatewayv2_route" "mediaCategoriesGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /media-categories"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "mediaCategoriesPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /media-categories"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaCategoriesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /media-categories"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "mediaCategoriesDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /media-categories"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Memes: GET /memes/cache is public (guests view cache); GET /memes requires JWT (logged-in search/mine)
resource "aws_apigatewayv2_route" "memesCacheGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /memes/cache"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "memesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /memes"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "memesTagsGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /memes/tags"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

resource "aws_apigatewayv2_route" "memesPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /memes"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "memesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /memes"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "memesDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /memes"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "memesUploadPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /memes/upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "memesValidateUrlPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /memes/validate-url"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "memesImportFromUrlPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /memes/import-from-url"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "memesGenerateTitlePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /memes/generate-title"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "memesStarsPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /memes/stars"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Squash doubles section
resource "aws_apigatewayv2_route" "squashPlayersGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /squash/players"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashPlayersPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /squash/players"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashPlayersPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /squash/players"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashPlayersDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /squash/players"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashMatchesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /squash/matches"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashMatchesPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /squash/matches"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashMatchesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /squash/matches"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashMatchesDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /squash/matches"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashSharesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /squash/shares"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashSharesPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /squash/shares"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashSharesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /squash/shares"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "squashSharesDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /squash/shares"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# PUBLIC: read an expiring squash share page. No authorization_type/authorizer_id.
resource "aws_apigatewayv2_route" "squashPublicGet" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "GET /squash/public/{id}"
  target    = "integrations/${aws_apigatewayv2_integration.lambda.id}"
}

# Investing section (Financial custom group required, JWT)
resource "aws_apigatewayv2_route" "investingSearchGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /investing/search"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "investingSuggestPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /investing/suggest"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "investingTickerGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /investing/ticker"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "investingAnalyzePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /investing/analyze"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "investingTrackerGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /investing/tracker"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "investingTrackerPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /investing/tracker"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Personal Finances / B&PF (any logged-in user, JWT; sharing enforced in the lambda)
resource "aws_apigatewayv2_route" "financesOverviewGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/overview"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesAccountsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/accounts"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesAccountsPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /finances/accounts"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesAccountPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /finances/accounts/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesAccountDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /finances/accounts/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesTransactionsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/transactions"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesTransactionsPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /finances/transactions"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesTransactionPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /finances/transactions/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesTransactionDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /finances/transactions/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesTransfersPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /finances/transfers"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesImportPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /finances/import"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesBulkCategorizePost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /finances/transactions/bulk-categorize"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesCategoriesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /finances/categories"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesRulesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/rules"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesRulesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /finances/rules"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesRulesApplyPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /finances/rules/apply"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesBudgetsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/budgets"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesBudgetsPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /finances/budgets"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesInsightsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/insights"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesInsightsSummaryPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /finances/insights/summary"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesSharesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/shares"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesSharesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /finances/shares"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesShareDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /finances/shares/{granteeId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesSharedWithMeGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/shared-with-me"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "financesConfigGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /finances/config"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Vehicles expenses (expenses group required, JWT)
resource "aws_apigatewayv2_route" "vehiclesExpensesList" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesCreate" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /vehicles-expenses"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /vehicles-expenses/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /vehicles-expenses/{id}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesImport" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /vehicles-expenses/import"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesReceiptUpload" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /vehicles-expenses/receipt-upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesScanReceipt" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /vehicles-expenses/scan-receipt"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenanceTags" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/maintenance-tags"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenanceVendors" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/maintenance-vendors"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesFuelList" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/{vehicleId}/fuel"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesFuelExport" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/{vehicleId}/fuel/export"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesFuelCreate" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /vehicles-expenses/{vehicleId}/fuel"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesFuelGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/{vehicleId}/fuel/{fillupId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesFuelPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /vehicles-expenses/{vehicleId}/fuel/{fillupId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesFuelDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /vehicles-expenses/{vehicleId}/fuel/{fillupId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenanceList" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/{vehicleId}/maintenance"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenanceExport" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/{vehicleId}/maintenance/export"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenanceCreate" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /vehicles-expenses/{vehicleId}/maintenance"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenanceGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/{vehicleId}/maintenance/{maintenanceId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenancePut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /vehicles-expenses/{vehicleId}/maintenance/{maintenanceId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenanceDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /vehicles-expenses/{vehicleId}/maintenance/{maintenanceId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesMaintenanceUpload" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /vehicles-expenses/{vehicleId}/maintenance/upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "vehiclesExpensesExportAll" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /vehicles-expenses/{vehicleId}/export-all"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# General expenses receipt scanning
resource "aws_apigatewayv2_route" "generalExpensesReceiptUpload" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /general-expenses/receipt-upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesScanReceipt" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /general-expenses/scan-receipt"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# General expenses (expenses group required, JWT)
resource "aws_apigatewayv2_route" "generalExpensesSectionsList" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /general-expenses"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesSectionsCreate" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /general-expenses"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesSectionGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /general-expenses/{sectionId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesSectionPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /general-expenses/{sectionId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesSectionDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /general-expenses/{sectionId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesEntriesList" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /general-expenses/{sectionId}/entries"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesEntriesCreate" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /general-expenses/{sectionId}/entries"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesEntryGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /general-expenses/{sectionId}/entries/{entryId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesEntryPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /general-expenses/{sectionId}/entries/{entryId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesEntryDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /general-expenses/{sectionId}/entries/{entryId}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "generalExpensesEntryUpload" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /general-expenses/{sectionId}/entries/upload"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Admin user & group management (SuperAdmin or Manager)
resource "aws_apigatewayv2_route" "adminUsersGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/users"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminUserGroupsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/users/{username}/groups"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminUserGroupsPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /admin/users/{username}/groups"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminUserDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /admin/users/{username}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminUserGroupsDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /admin/users/{username}/groups/{groupName}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminGroupsGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/groups"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminGroupsPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /admin/groups"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminGroupsPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /admin/groups/{name}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminGroupsDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /admin/groups/{name}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

# Admin roles (SuperAdmin only)
resource "aws_apigatewayv2_route" "adminRolesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/roles"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminRolesPost" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /admin/roles"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminRolesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /admin/roles/{name}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminRolesDelete" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "DELETE /admin/roles/{name}"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminInternetDashboardSitesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/internet-dashboard/sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminInternetDashboardSitesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /admin/internet-dashboard/sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminOurPropertiesSitesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/recommended/highlights/sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminOurPropertiesSitesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /admin/recommended/highlights/sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminOurPropertiesGenerate" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /admin/recommended/highlights/generate"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminHighestRatedSitesGet" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "GET /admin/recommended/highest-rated/sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminHighestRatedSitesPut" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "PUT /admin/recommended/highest-rated/sites"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_route" "adminHighestRatedGenerate" {
  api_id             = aws_apigatewayv2_api.main.id
  route_key          = "POST /admin/recommended/highest-rated/generate"
  target             = "integrations/${aws_apigatewayv2_integration.lambda.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.cognito.id
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.main.id
  name        = "$default"
  auto_deploy = true
}

resource "aws_lambda_permission" "apiGateway" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.main.execution_arn}/*/*"
}

# ------------------------------------------------------------------------------
# Finances MCP server lambda (bearer-token auth inside the lambda — no Cognito
# authorizer; MCP clients can't do the Cognito flow)
# ------------------------------------------------------------------------------
resource "aws_lambda_function" "mcp" {
  filename         = data.archive_file.api.output_path
  function_name    = "fus-finances-mcp"
  role             = aws_iam_role.lambdaApi.arn
  handler          = "mcp.handler.handler"
  source_code_hash = data.archive_file.api.output_base64sha256
  runtime          = "python3.12"
  timeout          = 30
  layers           = [aws_lambda_layer_version.pillow.arn] # cryptography (bpf imports it)

  environment {
    variables = {
      TABLE_NAME             = aws_dynamodb_table.main.name
      ERA_API_KEY            = var.eraApiKey
      MCP_BEARER_TOKEN_PARAM = "/funkedupshift/finances/mcp/bearer-token"
      MCP_OWNER_USER_ID      = var.mcpOwnerUserId
      FINANCE_KMS_KEY_ID     = aws_kms_key.finances.arn
    }
  }
}

resource "aws_apigatewayv2_integration" "mcp" {
  api_id                 = aws_apigatewayv2_api.main.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.mcp.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "mcpPost" {
  api_id    = aws_apigatewayv2_api.main.id
  route_key = "POST /mcp"
  target    = "integrations/${aws_apigatewayv2_integration.mcp.id}"
}

resource "aws_lambda_permission" "mcpGateway" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.mcp.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.main.execution_arn}/*/*"
}

# ------------------------------------------------------------------------------
# CloudFront Logs Bucket & Collector Lambda
# ------------------------------------------------------------------------------
resource "aws_s3_bucket" "cloudfrontLogs" {
  bucket = "fus-cf-logs-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_ownership_controls" "cloudfrontLogs" {
  bucket = aws_s3_bucket.cloudfrontLogs.id
  rule {
    object_ownership = "BucketOwnerPreferred"
  }
}

resource "aws_iam_role" "collector" {
  name = "fus-collector-lambda-role"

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

resource "aws_iam_role_policy" "collector" {
  name = "fus-collector-lambda"
  role = aws_iam_role.collector.id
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
        Action   = ["s3:GetObject", "s3:ListBucket"]
        Resource = [aws_s3_bucket.cloudfrontLogs.arn, "${aws_s3_bucket.cloudfrontLogs.arn}/*"]
      },
      {
        Effect   = "Allow"
        Action   = ["cloudwatch:GetMetricData", "cloudwatch:GetMetricStatistics"]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "logs:StartQuery",
          "logs:GetQueryResults",
          "logs:StopQuery",
          "logs:DescribeLogGroups"
        ]
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "dynamodb:PutItem",
          "dynamodb:Query"
        ]
        Resource = [aws_dynamodb_table.main.arn, "${aws_dynamodb_table.main.arn}/index/*"]
      }
    ]
  })
}

resource "aws_lambda_function" "collector" {
  filename         = data.archive_file.api.output_path
  function_name    = "fus-collector"
  role             = aws_iam_role.collector.arn
  handler          = "collector.handler.handler"
  source_code_hash = data.archive_file.api.output_base64sha256
  runtime          = "python3.12"
  timeout          = 300

  environment {
    variables = {
      TABLE_NAME            = aws_dynamodb_table.main.name
      CLOUDFRONT_LOG_BUCKET = aws_s3_bucket.cloudfrontLogs.bucket
      CLOUDFRONT_LOG_PREFIX = "production/"
      API_ID                = aws_apigatewayv2_api.main.id
    }
  }
}

resource "aws_cloudwatch_event_rule" "collector_daily" {
  name                = "collector-daily"
  description         = "Trigger collector lambda daily"
  schedule_expression = "cron(0 6 * * ? *)"
}

resource "aws_cloudwatch_event_target" "collector_target" {
  rule      = aws_cloudwatch_event_rule.collector_daily.name
  target_id = "collector"
  arn       = aws_lambda_function.collector.arn
}

resource "aws_lambda_permission" "allow_eventbridge_collector" {
  statement_id  = "AllowExecutionFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.collector.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.collector_daily.arn
}
