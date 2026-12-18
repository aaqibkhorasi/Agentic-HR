locals {
  # Identity claims read by every tool. Users must never be able to write them.
  identity_attributes = {
    tenant_id   = { mutable = false, max_length = 64 }
    employee_id = { mutable = false, max_length = 64 }
    role        = { mutable = true, max_length = 32 }
  }
}

resource "aws_cognito_user_pool" "this" {
  name                = "${var.name_prefix}-users"
  user_pool_tier      = var.user_pool_tier
  deletion_protection = var.deletion_protection ? "ACTIVE" : "INACTIVE"

  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  mfa_configuration        = "OFF"

  username_configuration {
    case_sensitive = false
  }

  # Users are created by admins or the onboarding workflow, never by self sign-up,
  # so nobody can choose their own tenant.
  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 7
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  dynamic "schema" {
    for_each = local.identity_attributes
    content {
      name                     = schema.key
      attribute_data_type      = "String"
      mutable                  = schema.value.mutable
      developer_only_attribute = false
      required                 = false

      string_attribute_constraints {
        min_length = 1
        max_length = schema.value.max_length
      }
    }
  }

  # Copies tenant_id, employee_id and role into every access token (see lambda.tf).
  lambda_config {
    pre_token_generation_config {
      lambda_arn     = aws_lambda_function.pre_token.arn
      lambda_version = "V2_0"
    }
  }
}

resource "aws_cognito_user_pool_client" "web" {
  name         = "${var.name_prefix}-web"
  user_pool_id = aws_cognito_user_pool.this.id

  generate_secret = false
  explicit_auth_flows = [
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]
  prevent_user_existence_errors = "ENABLED"
  enable_token_revocation       = true

  access_token_validity  = var.access_token_validity_minutes
  id_token_validity      = var.access_token_validity_minutes
  refresh_token_validity = var.refresh_token_validity_days

  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }

  read_attributes = concat(
    ["email", "email_verified", "name"],
    [for k in keys(local.identity_attributes) : "custom:${k}"],
  )

  # Set explicitly: an empty list would fall back to Cognito's defaults.
  # Identity attributes are left out so users cannot change their own claims.
  write_attributes = ["name"]

  # Hosted sign-in: authorization code flow (with PKCE in the page), no implicit grant.
  # Hosted OAuth is switched on only when a callback URL is given: Cognito rejects the
  # code flow without one, so a caller that does not use the hosted page still applies.
  allowed_oauth_flows                  = length(var.callback_urls) > 0 ? ["code"] : []
  allowed_oauth_flows_user_pool_client = length(var.callback_urls) > 0
  allowed_oauth_scopes                 = length(var.callback_urls) > 0 ? ["openid", "email", "profile"] : []
  supported_identity_providers         = ["COGNITO"]

  callback_urls = var.callback_urls
  logout_urls   = var.logout_urls
}

# Short random suffix keeps the domain prefix unique without an account id in code.
resource "random_id" "domain" {
  byte_length = 4
}

# Classic hosted UI (managed login version 1); no branding resource.
resource "aws_cognito_user_pool_domain" "this" {
  domain                = "${var.name_prefix}-${random_id.domain.hex}"
  user_pool_id          = aws_cognito_user_pool.this.id
  managed_login_version = 1
}

data "aws_region" "current" {}
