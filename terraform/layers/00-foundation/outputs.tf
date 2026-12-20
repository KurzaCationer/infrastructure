output "backup_bucket_name" {
  description = "S3 bucket storing encrypted Pocket ID backups."
  value       = aws_s3_bucket.backups.bucket
}

output "state_bucket_name" {
  description = "S3 bucket storing Terraform remote state."
  value       = aws_s3_bucket.state.bucket
}

output "eso_reader_user_name" {
  description = "IAM user name for External Secrets Operator."
  value       = aws_iam_user.eso_reader.name
}

output "eso_reader_user_arn" {
  description = "IAM user ARN for External Secrets Operator."
  value       = aws_iam_user.eso_reader.arn
}

output "parameter_prefixes" {
  description = "SSM Parameter Store prefixes managed under this foundation."
  value = {
    provisioning = "${var.parameter_prefix}/provisioning"
    networking   = "${var.parameter_prefix}/networking"
    identity     = "${var.parameter_prefix}/identity"
  }
}
