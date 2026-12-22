mock_provider "aws" {
  mock_data "aws_iam_role" {
    defaults = {
      name = "kurza-infrastructure-github-actions-role"
      arn  = "arn:aws:iam::154009488279:role/kurza-infrastructure-github-actions-role"
    }
  }
  mock_resource "aws_iam_policy" {
    defaults = {
      arn = "arn:aws:iam::154009488279:policy/mock-policy"
    }
  }
}

run "foundation_buckets_and_iam_policies" {
  command = apply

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
      strcontains(aws_iam_policy.ci_ssm_identity_rw.policy, "ssm:DescribeParameters") &&
      !strcontains(aws_iam_policy.ci_ssm_identity_rw.policy, "/networking/") &&
      !strcontains(aws_iam_policy.ci_ssm_identity_rw.policy, "/provisioning/")
    )
    error_message = "CI identity SSM policy must stay scoped to identity/* plus metadata-only DescribeParameters."
  }
}

run "isolated_name_prefix" {
  command = plan
  variables {
    name_prefix      = "kurza-recovery-test"
    parameter_prefix = "/kurza-recovery-test"
  }

  assert {
    condition = (
      aws_iam_policy.backup_access.name == "kurza-recovery-test-backup-access" &&
      aws_iam_policy.ci_ssm_provisioning_read.name == "kurza-recovery-test-ssm-ci-provisioning-read" &&
      aws_iam_policy.ci_ssm_identity_rw.name == "kurza-recovery-test-ssm-ci-identity-rw" &&
      aws_iam_policy.eso_ssm_read.name == "kurza-recovery-test-ssm-eso-read"
    )
    error_message = "Isolated foundation instances must not collide with production IAM policy names."
  }
}
