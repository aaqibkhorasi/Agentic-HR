mock_provider "aws" {
  mock_resource "aws_cloudfront_distribution" {
    defaults = {
      domain_name = "d111.cloudfront.net"
      arn         = "arn:aws:cloudfront::111111111111:distribution/E1"
    }
  }

  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::agentic-hr-test-web-1" }
  }

  mock_data "aws_cloudfront_cache_policy" {
    defaults = { id = "policy-id" }
  }

  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
}

variables {
  name_prefix = "agentic-hr-test"
  site_dir    = "tests/site"
}

run "bucket_is_private" {
  command = apply

  assert {
    condition = alltrue([
      aws_s3_bucket_public_access_block.site.block_public_acls,
      aws_s3_bucket_public_access_block.site.block_public_policy,
      aws_s3_bucket_public_access_block.site.ignore_public_acls,
      aws_s3_bucket_public_access_block.site.restrict_public_buckets,
    ])
    error_message = "All four public access blocks must be on."
  }

  assert {
    condition     = aws_s3_bucket_ownership_controls.site.rule[0].object_ownership == "BucketOwnerEnforced"
    error_message = "ACLs must be disabled."
  }
}

run "origin_access_control_signs_every_request" {
  command = apply

  assert {
    condition     = aws_cloudfront_origin_access_control.site.signing_behavior == "always" && aws_cloudfront_origin_access_control.site.signing_protocol == "sigv4"
    error_message = "OAC must always sign with sigv4."
  }

  assert {
    condition     = jsondecode(aws_s3_bucket_policy.site.policy).Statement[0].Condition.StringEquals["AWS:SourceArn"] == aws_cloudfront_distribution.site.arn
    error_message = "The bucket policy must be limited to this distribution."
  }
}

run "viewers_are_redirected_to_https" {
  command = apply

  assert {
    condition     = aws_cloudfront_distribution.site.default_cache_behavior[0].viewer_protocol_policy == "redirect-to-https"
    error_message = "HTTP must redirect to HTTPS."
  }

  assert {
    condition     = aws_cloudfront_distribution.site.default_root_object == "index.html" && aws_cloudfront_distribution.site.price_class == "PriceClass_100"
    error_message = "Root object index.html and price class 100 expected."
  }
}

run "csp_forbids_framing_and_inline_scripts" {
  command = apply

  assert {
    condition     = strcontains(aws_cloudfront_response_headers_policy.site.security_headers_config[0].content_security_policy[0].content_security_policy, "frame-ancestors 'none'")
    error_message = "CSP must forbid framing."
  }

  assert {
    condition     = strcontains(aws_cloudfront_response_headers_policy.site.security_headers_config[0].content_security_policy[0].content_security_policy, "script-src 'self';")
    error_message = "Scripts must be limited to the site itself."
  }

  assert {
    condition     = aws_cloudfront_response_headers_policy.site.security_headers_config[0].frame_options[0].frame_option == "DENY"
    error_message = "X-Frame-Options must be DENY."
  }
}

run "config_example_is_not_uploaded" {
  command = apply

  assert {
    condition     = contains(keys(aws_s3_object.file), "index.html") && !contains(keys(aws_s3_object.file), "config.example.json")
    error_message = "Upload the site files but not config.example.json."
  }

  assert {
    condition     = aws_s3_object.file["index.html"].content_type == "text/html; charset=utf-8"
    error_message = "HTML must have a content type."
  }
}

run "config_json_is_written_by_the_root_only" {
  command = apply

  variables {
    site_dir = "tests/site_with_config"
  }

  assert {
    condition     = !contains(keys(aws_s3_object.file), "config.json") && contains(keys(aws_s3_object.file), "index.html")
    error_message = "The module must not upload config.json from site_dir."
  }
}

run "pages_and_scripts_revalidate" {
  command = apply

  assert {
    condition     = aws_s3_object.file["index.html"].cache_control == "no-cache"
    error_message = "html must be served with Cache-Control no-cache."
  }
}

run "dotfiles_are_not_uploaded" {
  command = apply

  variables {
    site_dir = "tests/site_with_dotfiles"
  }

  assert {
    condition     = contains(keys(aws_s3_object.file), "index.html") && contains(keys(aws_s3_object.file), "docs/page.html")
    error_message = "Normal files must still be uploaded."
  }

  assert {
    condition     = !contains(keys(aws_s3_object.file), ".htaccess") && !contains(keys(aws_s3_object.file), ".hidden/secret.html")
    error_message = "Dotfiles and files under dot directories must not be uploaded."
  }
}
