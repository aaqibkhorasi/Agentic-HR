mock_provider "aws" {
  mock_resource "aws_cognito_user_pool" {
    defaults = {
      id       = "us-east-1_TestPool"
      endpoint = "cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool"
    }
  }
}

variables {
  name_prefix = "agentic-hr-test"
}

run "users_cannot_sign_themselves_up" {
  assert {
    condition     = aws_cognito_user_pool.this.admin_create_user_config[0].allow_admin_create_user_only
    error_message = "Self sign-up must be off: only admins or onboarding create users."
  }
}

run "identity_attributes_are_not_writable_by_users" {
  assert {
    condition = length(setintersection(
      aws_cognito_user_pool_client.web.write_attributes,
      ["custom:tenant_id", "custom:employee_id", "custom:role"],
    )) == 0
    error_message = "The app client must not be able to write tenant_id, employee_id or role."
  }

  assert {
    condition     = length(aws_cognito_user_pool_client.web.write_attributes) > 0
    error_message = "write_attributes must be set explicitly; an empty list falls back to Cognito's defaults."
  }

  assert {
    condition = length(setsubtract(
      ["custom:tenant_id", "custom:employee_id", "custom:role"],
      aws_cognito_user_pool_client.web.read_attributes,
    )) == 0
    error_message = "The app client must be able to read tenant_id, employee_id and role."
  }
}

run "tenant_and_employee_ids_are_immutable" {
  assert {
    condition = length([
      for s in aws_cognito_user_pool.this.schema : s.name
      if contains(["tenant_id", "employee_id"], s.name) && !s.mutable
    ]) == 2
    error_message = "tenant_id and employee_id must be immutable custom attributes."
  }

  assert {
    condition = length([
      for s in aws_cognito_user_pool.this.schema : s.name
      if s.name == "role" && s.mutable
    ]) == 1
    error_message = "role must be a mutable custom attribute."
  }
}

run "web_client_is_public_with_srp_only" {
  assert {
    condition     = !aws_cognito_user_pool_client.web.generate_secret
    error_message = "The web client is public and must not have a secret."
  }

  assert {
    condition = toset(aws_cognito_user_pool_client.web.explicit_auth_flows) == toset([
      "ALLOW_USER_SRP_AUTH",
      "ALLOW_REFRESH_TOKEN_AUTH",
    ])
    error_message = "Only SRP and refresh token flows are allowed."
  }

  assert {
    condition     = aws_cognito_user_pool_client.web.prevent_user_existence_errors == "ENABLED"
    error_message = "User existence errors must be hidden."
  }
}

run "deletion_protection_follows_variable" {
  variables {
    deletion_protection = true
  }

  assert {
    condition     = aws_cognito_user_pool.this.deletion_protection == "ACTIVE"
    error_message = "deletion_protection = true must set the pool to ACTIVE."
  }
}

run "no_pre_token_trigger_by_default" {
  assert {
    condition     = length(aws_cognito_user_pool.this.lambda_config) == 0
    error_message = "No Lambda trigger should be attached unless an ARN is given."
  }
}

run "pre_token_trigger_attached_when_given" {
  variables {
    pre_token_generation_lambda_arn = "arn:aws:lambda:us-east-1:111111111111:function:pre-token"
  }

  assert {
    condition     = aws_cognito_user_pool.this.lambda_config[0].pre_token_generation_config[0].lambda_version == "V2_0"
    error_message = "The pre token generation trigger must use V2_0 so it can change access tokens."
  }
}

run "outputs_point_at_the_pool" {
  assert {
    condition     = output.issuer_url == "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool"
    error_message = "issuer_url must be the pool's https endpoint."
  }

  assert {
    condition     = output.jwks_url == "${output.issuer_url}/.well-known/jwks.json"
    error_message = "jwks_url must be the issuer's well-known JWKS path."
  }

  assert {
    condition     = output.client_id != "" && output.user_pool_id != ""
    error_message = "client_id and user_pool_id must be set."
  }
}
