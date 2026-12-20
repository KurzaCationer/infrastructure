# Temporary import blocks for adopting pre-existing foundation resources.
# Remove this file in PR 2 after local `terraform apply` confirms zero drift.

import {
  to = aws_s3_bucket.backups
  id = "kurza-infrastructure-backups"
}

import {
  to = aws_s3_bucket_versioning.backups
  id = "kurza-infrastructure-backups"
}

import {
  to = aws_s3_bucket_server_side_encryption_configuration.backups
  id = "kurza-infrastructure-backups"
}

import {
  to = aws_s3_bucket_public_access_block.backups
  id = "kurza-infrastructure-backups"
}

import {
  to = aws_s3_bucket_ownership_controls.backups
  id = "kurza-infrastructure-backups"
}

import {
  to = aws_s3_bucket_lifecycle_configuration.backups
  id = "kurza-infrastructure-backups"
}

import {
  to = aws_s3_bucket.state
  id = "kurza-infrastructure-tf-state"
}

import {
  to = aws_s3_bucket_versioning.state
  id = "kurza-infrastructure-tf-state"
}

import {
  to = aws_s3_bucket_server_side_encryption_configuration.state
  id = "kurza-infrastructure-tf-state"
}

import {
  to = aws_s3_bucket_public_access_block.state
  id = "kurza-infrastructure-tf-state"
}

import {
  to = aws_s3_bucket_ownership_controls.state
  id = "kurza-infrastructure-tf-state"
}

import {
  to = aws_iam_policy.backup_access
  id = "arn:aws:iam::154009488279:policy/kurza-infrastructure-backup-access"
}

import {
  to = aws_iam_role_policy_attachment.github_actions_backup
  id = "kurza-infrastructure-github-actions-role/arn:aws:iam::154009488279:policy/kurza-infrastructure-backup-access"
}
