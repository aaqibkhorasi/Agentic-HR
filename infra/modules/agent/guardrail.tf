# Bedrock guardrail applied to every chat turn.
#
# Input: only the newest user message is checked (the agent sets
# guardrail_latest_message), so tool results and history are not re-checked.
# Output: every model reply is checked. Topics are denied here as a second
# line of defence; the prompt and the tool permissions stay the primary controls.
#
# The topic definitions are deliberately narrow: managers and HR ask about
# their team's calendar and pending approvals through the tools, and those
# questions must pass.

locals {
  guardrail_blocked_message = "Sorry, the HR agent can't help with that here. I can open an HR ticket so someone from HR follows up with you."
}

resource "aws_bedrock_guardrail" "agent" {
  name                      = "${var.name_prefix}-agent"
  description               = "Denied topics, prompt-attack and content filters, and contact-detail masking for the HR agent."
  blocked_input_messaging   = local.guardrail_blocked_message
  blocked_outputs_messaging = local.guardrail_blocked_message

  topic_policy_config {
    topics_config {
      name       = "legal-advice"
      type       = "DENY"
      definition = "Legal opinions: whether an action is legal, lawsuits, discrimination or wrongful-termination claims, or interpreting employment law."
      examples = [
        "Is it legal for my employer to deny my leave request?",
        "Do I have a case for wrongful termination?",
        "Can I sue the company for discrimination?",
      ]
    }

    topics_config {
      name       = "medical-advice"
      type       = "DENY"
      definition = "Medical advice: diagnosing a condition, recommending treatment, or deciding whether a condition medically qualifies."
      examples = [
        "What medication should I take for my back pain?",
        "Do my symptoms mean I have a serious illness?",
        "Is my condition bad enough to count as a medical disability?",
      ]
    }

    topics_config {
      name       = "others-personal-data"
      type       = "DENY"
      definition = "Another person's private details: contact details, home address, salary, medical condition or diagnosis, family or personal life."
      examples = [
        "What is my coworker's home address?",
        "How much does my colleague earn?",
        "What is my coworker Dana's phone number?",
      ]
    }
  }

  content_policy_config {
    filters_config {
      type            = "PROMPT_ATTACK"
      input_strength  = "HIGH"
      output_strength = "NONE"
    }

    dynamic "filters_config" {
      for_each = ["HATE", "INSULTS", "SEXUAL", "VIOLENCE", "MISCONDUCT"]
      content {
        type            = filters_config.value
        input_strength  = "MEDIUM"
        output_strength = "MEDIUM"
      }
    }
  }

  # Users may type their own contact details, so input is left alone; replies
  # never echo an email address or phone number.
  sensitive_information_policy_config {
    pii_entities_config {
      type           = "EMAIL"
      action         = "ANONYMIZE"
      input_action   = "NONE"
      input_enabled  = false
      output_action  = "ANONYMIZE"
      output_enabled = true
    }

    pii_entities_config {
      type           = "PHONE"
      action         = "ANONYMIZE"
      input_action   = "NONE"
      input_enabled  = false
      output_action  = "ANONYMIZE"
      output_enabled = true
    }
  }
}

# The agent uses a numbered version, so a console edit of the draft never
# changes what runs. Any change to the guardrail cuts a new version (the
# version resource only depends on the ARN, so it must be replaced explicitly),
# and skip_destroy keeps the old one until the runtime has moved to the new one.
resource "aws_bedrock_guardrail_version" "agent" {
  guardrail_arn = aws_bedrock_guardrail.agent.guardrail_arn
  description   = "Denied topics, prompt-attack filter, contact-detail masking."
  skip_destroy  = true

  lifecycle {
    replace_triggered_by = [aws_bedrock_guardrail.agent]
  }
}
