# One dead-letter queue for the async hops that can drop work silently: the pipe from
# the table stream to the approval machine, the nightly nudge schedule, the event publisher's
# stream mapping, and the PTO event rules (calendar and webhooks). A message here means a
# record, a start or an event was given up on after its retries. Replay is manual (README).

resource "aws_sqs_queue" "async_dlq" {
  name                      = "${var.name_prefix}-async-dlq"
  sqs_managed_sse_enabled   = true
  message_retention_seconds = 1209600
}

# Allows the pipe role, the scheduler role, the event publisher role (its on-failure
# destination) and the PTO event rules (their targets) to send. This is an Allow only: other principals
# in the account with sqs:SendMessage in their own IAM policy can still send.
resource "aws_sqs_queue_policy" "async_dlq" {
  queue_url = aws_sqs_queue.async_dlq.url

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "PipeSendsFailedRecords"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.pipe.arn }
        Action    = "sqs:SendMessage"
        Resource  = aws_sqs_queue.async_dlq.arn
      },
      {
        Sid       = "SchedulerSendsFailedStarts"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.nudges_scheduler.arn }
        Action    = "sqs:SendMessage"
        Resource  = aws_sqs_queue.async_dlq.arn
      },
      {
        Sid       = "PublisherSendsFailedBatches"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.publisher.arn }
        Action    = "sqs:SendMessage"
        Resource  = aws_sqs_queue.async_dlq.arn
      },
      {
        Sid       = "EventRulesSendFailedEvents"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "sqs:SendMessage"
        Resource  = aws_sqs_queue.async_dlq.arn
        Condition = {
          ArnEquals = { "aws:SourceArn" = local.event_rule_arns }
        }
      },
    ]
  })
}
