# Customer managed key for application data: the DynamoDB table now, S3 Vectors later.
# The default key policy delegates access to IAM, so roles get decrypt rights
# through their own policies.
resource "aws_kms_key" "data" {
  description             = "${var.name_prefix} application data"
  enable_key_rotation     = true
  deletion_window_in_days = var.kms_deletion_window_days
}

resource "aws_kms_alias" "data" {
  name          = "alias/${var.name_prefix}-data"
  target_key_id = aws_kms_key.data.key_id
}
