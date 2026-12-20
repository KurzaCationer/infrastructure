mock_provider "aws" {
  mock_data "aws_iam_role" {
    defaults = {
      name = "kurza-infrastructure-github-actions-role"
      arn  = "arn:aws:iam::154009488279:role/kurza-infrastructure-github-actions-role"
    }
  }
}

# Temporary override_resource blocks while imports.tf is present.
# Remove alongside imports.tf in PR 2 after local import completes.
override_resource {
  target = aws_s3_bucket.backups
  values = {
    id     = "kurza-infrastructure-backups"
    bucket = "kurza-infrastructure-backups"
    arn    = "arn:aws:s3:::kurza-infrastructure-backups"
  }
}

override_resource {
  target = aws_s3_bucket_versioning.backups
  values = {
    id = "kurza-infrastructure-backups"
  }
}

override_resource {
  target = aws_s3_bucket_server_side_encryption_configuration.backups
  values = {
    id = "kurza-infrastructure-backups"
  }
}

override_resource {
  target = aws_s3_bucket_public_access_block.backups
  values = {
    id = "kurza-infrastructure-backups"
  }
}

override_resource {
  target = aws_s3_bucket_ownership_controls.backups
  values = {
    id = "kurza-infrastructure-backups"
  }
}

override_resource {
  target = aws_s3_bucket_lifecycle_configuration.backups
  values = {
    id = "kurza-infrastructure-backups"
  }
}

override_resource {
  target = aws_s3_bucket.state
  values = {
    id     = "kurza-infrastructure-tf-state"
    bucket = "kurza-infrastructure-tf-state"
    arn    = "arn:aws:s3:::kurza-infrastructure-tf-state"
  }
}

override_resource {
  target = aws_s3_bucket_versioning.state
  values = {
    id = "kurza-infrastructure-tf-state"
  }
}

override_resource {
  target = aws_s3_bucket_server_side_encryption_configuration.state
  values = {
    id = "kurza-infrastructure-tf-state"
  }
}

override_resource {
  target = aws_s3_bucket_public_access_block.state
  values = {
    id = "kurza-infrastructure-tf-state"
  }
}

override_resource {
  target = aws_s3_bucket_ownership_controls.state
  values = {
    id = "kurza-infrastructure-tf-state"
  }
}

override_resource {
  target = aws_iam_policy.backup_access
  values = {
    id  = "arn:aws:iam::154009488279:policy/kurza-infrastructure-backup-access"
    arn = "arn:aws:iam::154009488279:policy/kurza-infrastructure-backup-access"
  }
}

override_resource {
  target = aws_iam_role_policy_attachment.github_actions_backup
  values = {
    id = "kurza-infrastructure-github-actions-role/arn:aws:iam::154009488279:policy/kurza-infrastructure-backup-access"
  }
}

run "foundation_buckets_and_iam_policies" {
  command = plan

  assert {
    condition     = aws_s3_bucket_versioning.backups.versioning_configuration[0].status == "Enabled"
    error_message = "Backup bucket must have versioning enabled."
  }

  assert {
    condition     = aws_s3_bucket_versioning.state.versioning_configuration[0].status == "Enabled"
    error_message = "State bucket must have versioning enabled."
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.backups.block_public_acls &&
      aws_s3_bucket_public_access_block.backups.block_public_policy &&
      aws_s3_bucket_public_access_block.backups.ignore_public_acls &&
      aws_s3_bucket_public_access_block.backups.restrict_public_buckets
    )
    error_message = "Backup bucket must block all public access."
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.state.block_public_acls &&
      aws_s3_bucket_public_access_block.state.block_public_policy &&
      aws_s3_bucket_public_access_block.state.ignore_public_acls &&
      aws_s3_bucket_public_access_block.state.restrict_public_buckets
    )
    error_message = "State bucket must block all public access."
  }

  assert {
    condition = (
      length(aws_s3_bucket_lifecycle_configuration.backups.rule) == 1 &&
      aws_s3_bucket_lifecycle_configuration.backups.rule[0].id == "pocket-id-retention" &&
      aws_s3_bucket_lifecycle_configuration.backups.rule[0].filter[0].prefix == "pocket-id/" &&
      aws_s3_bucket_lifecycle_configuration.backups.rule[0].expiration[0].days == 30 &&
      aws_s3_bucket_lifecycle_configuration.backups.rule[0].noncurrent_version_expiration[0].noncurrent_days == 35 &&
      aws_s3_bucket_lifecycle_configuration.backups.rule[0].abort_incomplete_multipart_upload[0].days_after_initiation == 7
    )
    error_message = "Backup bucket lifecycle must enforce 30d/35d/7d retention under pocket-id/."
  }

  assert {
    condition     = !strcontains(aws_iam_policy.backup_access.policy, "Delete")
    error_message = "Backup access policy must not grant delete permissions."
  }

  assert {
    condition = (
      strcontains(aws_iam_policy.eso_ssm_read.policy, "/networking/*") &&
      strcontains(aws_iam_policy.eso_ssm_read.policy, "/identity/pocket-id-*") &&
      !strcontains(aws_iam_policy.eso_ssm_read.policy, "/provisioning/") &&
      !strcontains(aws_iam_policy.eso_ssm_read.policy, "argocd-pocket-id-client-secret") &&
      !strcontains(aws_iam_policy.eso_ssm_read.policy, "PutParameter") &&
      !strcontains(aws_iam_policy.eso_ssm_read.policy, "DeleteParameter") &&
      !strcontains(aws_iam_policy.eso_ssm_read.policy, "GetParametersByPath")
    )
    error_message = "ESO IAM policy must be read-only on networking/* and identity/pocket-id-* only."
  }

  assert {
    condition = (
      strcontains(aws_iam_policy.ci_ssm_provisioning_read.policy, "/provisioning/*") &&
      !strcontains(aws_iam_policy.ci_ssm_provisioning_read.policy, "PutParameter") &&
      !strcontains(aws_iam_policy.ci_ssm_provisioning_read.policy, "DeleteParameter") &&
      !strcontains(aws_iam_policy.ci_ssm_provisioning_read.policy, "/networking/")
    )
    error_message = "CI provisioning SSM policy must be read-only on provisioning/*."
  }

  assert {
    condition = (
      strcontains(aws_iam_policy.ci_ssm_identity_rw.policy, "/identity/*") &&
      !strcontains(aws_iam_policy.ci_ssm_identity_rw.policy, "/networking/") &&
      !strcontains(aws_iam_policy.ci_ssm_identity_rw.policy, "/provisioning/")
    )
    error_message = "CI identity SSM policy must stay scoped to identity/*."
  }
}
