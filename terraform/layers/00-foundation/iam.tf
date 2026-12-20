locals {
  ssm_arn_base = "arn:aws:ssm:${var.aws_region}:${var.account_id}:parameter${var.parameter_prefix}"
}

data "aws_iam_role" "github_actions" {
  name = var.github_actions_role_name
}

# Existing backup access policy (no delete permissions).
resource "aws_iam_policy" "backup_access" {
  name = "kurza-infrastructure-backup-access"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.backups.arn
        Condition = {
          StringLike = {
            "s3:prefix" = ["pocket-id/*"]
          }
        }
      },
      {
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.backups.arn}/pocket-id/*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "github_actions_backup" {
  role       = data.aws_iam_role.github_actions.name
  policy_arn = aws_iam_policy.backup_access.arn
}

# CI reads provisioning inputs only; it cannot read networking tokens or modify provisioning inputs.
resource "aws_iam_policy" "ci_ssm_provisioning_read" {
  name        = "kurza-infrastructure-ssm-ci-provisioning-read"
  description = "Allows GitHub Actions to read provisioning SSM parameters."

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ssm:GetParameter",
          "ssm:GetParameters",
        ]
        Resource = "${local.ssm_arn_base}/provisioning/*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "github_actions_ssm_provisioning_read" {
  role       = data.aws_iam_role.github_actions.name
  policy_arn = aws_iam_policy.ci_ssm_provisioning_read.arn
}

# CI manages generated identity parameters in 02-bootstrap and 03-identity.
resource "aws_iam_policy" "ci_ssm_identity_rw" {
  name        = "kurza-infrastructure-ssm-ci-identity-rw"
  description = "Allows GitHub Actions to manage generated identity SSM parameters."

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ssm:GetParameter",
          "ssm:GetParameters",
          "ssm:PutParameter",
          "ssm:DeleteParameter",
          "ssm:AddTagsToResource",
          "ssm:ListTagsForResource",
          "ssm:RemoveTagsFromResource",
        ]
        Resource = "${local.ssm_arn_base}/identity/*"
      },
      {
        Effect   = "Allow"
        Action   = "ssm:DescribeParameters"
        Resource = "*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "github_actions_ssm_identity_rw" {
  role       = data.aws_iam_role.github_actions.name
  policy_arn = aws_iam_policy.ci_ssm_identity_rw.arn
}

# Dedicated read-only IAM user for External Secrets Operator inside k3s.
# Access keys are created and rotated out-of-band so secret keys never enter Terraform state.
resource "aws_iam_user" "eso_reader" {
  name = var.eso_reader_user_name
}

resource "aws_iam_policy" "eso_ssm_read" {
  name        = "kurza-infrastructure-ssm-eso-read"
  description = "Allows External Secrets Operator to read networking and Pocket ID SSM parameters only."

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ssm:GetParameter",
          "ssm:GetParameters",
        ]
        Resource = [
          "${local.ssm_arn_base}/networking/*",
          "${local.ssm_arn_base}/identity/pocket-id-*",
        ]
      },
    ]
  })
}

resource "aws_iam_user_policy_attachment" "eso_reader_ssm" {
  user       = aws_iam_user.eso_reader.name
  policy_arn = aws_iam_policy.eso_ssm_read.arn
}
