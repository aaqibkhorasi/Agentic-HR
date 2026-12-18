mock_provider "aws" {
  mock_resource "aws_cognito_user_pool" {
    defaults = {
      id       = "us-east-1_TestPool"
      endpoint = "cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool"
      arn      = "arn:aws:cognito-idp:us-east-1:111111111111:userpool/us-east-1_TestPool"
    }
  }

  mock_resource "aws_lambda_function" {
    defaults = {
      arn = "arn:aws:lambda:us-east-1:111111111111:function:agentic-hr-test-pre-token"
    }
  }

  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::111111111111:role/agentic-hr-test-pre-token"
    }
  }

  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = {
      arn = "arn:aws:logs:us-east-1:111111111111:log-group:/aws/lambda/agentic-hr-test-pre-token"
    }
  }
}

mock_provider "archive" {
  mock_data "archive_file" {
    defaults = {
      output_path         = "build/pre_token.zip"
      output_base64sha256 = "dGVzdA=="
    }
  }
}

variables {
  name_prefix       = "agentic-hr-test"
  lambda_source_dir = "../../../auth"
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

run "pre_token_trigger_is_this_function_with_v2" {
  assert {
    condition     = aws_cognito_user_pool.this.lambda_config[0].pre_token_generation_config[0].lambda_version == "V2_0"
    error_message = "The pre token generation trigger must use V2_0 so it can change access tokens."
  }

  assert {
    condition     = aws_cognito_user_pool.this.lambda_config[0].pre_token_generation_config[0].lambda_arn == aws_lambda_function.pre_token.arn
    error_message = "The trigger must point at the module's pre token function."
  }
}

run "only_this_pool_can_invoke_the_function" {
  assert {
    condition     = aws_lambda_permission.cognito.principal == "cognito-idp.amazonaws.com"
    error_message = "Only Cognito may invoke the function."
  }

  assert {
    condition     = aws_lambda_permission.cognito.source_arn == aws_cognito_user_pool.this.arn
    error_message = "The invoke permission must be limited to this user pool."
  }
}

run "function_runtime_and_limits" {
  assert {
    condition     = aws_lambda_function.pre_token.runtime == "python3.12"
    error_message = "The function must run on Python 3.12."
  }

  assert {
    condition     = aws_lambda_function.pre_token.handler == "pre_token.handler"
    error_message = "The handler must be pre_token.handler."
  }

  assert {
    condition     = aws_lambda_function.pre_token.timeout <= 5
    error_message = "Cognito waits at most 5 seconds for a trigger."
  }

  assert {
    condition     = aws_cloudwatch_log_group.pre_token.retention_in_days == 14
    error_message = "Logs must be kept for 14 days."
  }
}

run "function_role_can_only_write_its_own_logs" {
  assert {
    condition = alltrue([
      for st in jsondecode(aws_iam_role_policy.pre_token_logs.policy).Statement :
      st.Effect == "Allow" && alltrue([for r in flatten([st.Resource]) : r != "*"])
    ])
    error_message = "The function role must not use wildcard resources."
  }

  assert {
    condition = toset(flatten([
      for st in jsondecode(aws_iam_role_policy.pre_token_logs.policy).Statement : flatten([st.Action])
    ])) == toset(["logs:CreateLogStream", "logs:PutLogEvents"])
    error_message = "The function role may only write log events."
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

run "hosted_sign_in_uses_the_code_flow" {
  variables {
    callback_urls = ["https://site.example.com/index.html", "http://localhost:8000/index.html"]
    logout_urls   = ["https://site.example.com/index.html"]
  }

  assert {
    condition     = aws_cognito_user_pool_client.web.allowed_oauth_flows == toset(["code"])
    error_message = "Only the authorization code flow may be enabled."
  }

  assert {
    condition     = aws_cognito_user_pool_client.web.allowed_oauth_flows_user_pool_client
    error_message = "OAuth flows must be enabled on the web client."
  }

  assert {
    condition     = aws_cognito_user_pool_client.web.allowed_oauth_scopes == toset(["openid", "email", "profile"])
    error_message = "Scopes must be openid, email and profile."
  }

  assert {
    condition     = aws_cognito_user_pool_client.web.supported_identity_providers == toset(["COGNITO"])
    error_message = "Only the user pool itself may sign users in."
  }

  assert {
    condition     = aws_cognito_user_pool_client.web.callback_urls == toset(var.callback_urls)
    error_message = "Callback URLs must come from the variable."
  }

  assert {
    condition     = aws_cognito_user_pool_client.web.logout_urls == toset(var.logout_urls)
    error_message = "Logout URLs must come from the variable."
  }
}

run "hosted_oauth_is_off_without_callback_urls" {
  assert {
    condition     = !aws_cognito_user_pool_client.web.allowed_oauth_flows_user_pool_client && length(aws_cognito_user_pool_client.web.allowed_oauth_flows) == 0
    error_message = "With no callback URLs the code flow must not be enabled."
  }
}

run "hosted_domain_has_a_random_suffix" {
  assert {
    condition     = startswith(aws_cognito_user_pool_domain.this.domain, "agentic-hr-test-")
    error_message = "The domain prefix must start with the name prefix."
  }

  assert {
    condition     = aws_cognito_user_pool_domain.this.managed_login_version == 1
    error_message = "The classic hosted UI (managed login version 1) is expected."
  }

  assert {
    condition     = endswith(output.domain, ".auth.us-east-1.amazoncognito.com")
    error_message = "The domain output must be the full hosted sign-in host."
  }
}
