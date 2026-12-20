mock_provider "kubernetes" {}
mock_provider "helm" {}
mock_provider "aws" {}
mock_provider "random" {
  mock_resource "random_password" {
    defaults = {
      result = "mock-generated-encryption-key"
    }
  }
}

override_resource {
  target = random_password.pocket_id_api
  values = {
    result = "mock-generated-provisioning-key"
  }
}

override_data {
  target = data.terraform_remote_state.cluster
  values = {
    outputs = {
      public_ingress_ipv4 = "192.0.2.10"
      kubeconfig = yamlencode({
        clusters = [{ cluster = {
          server                     = "https://192.0.2.10:6443"
          certificate-authority-data = base64encode("test-ca")
        } }]
        users = [{ user = {
          client-certificate-data = base64encode("test-cert")
          client-key-data         = base64encode("test-key")
        } }]
      })
    }
  }
}

variables {
  state_bucket                    = "test-state"
  aws_region                      = "eu-central-1"
  tailscale_magicdns_domain       = "test.ts.net"
  eso_aws_access_key_id           = "AKIAEXAMPLEKEYID"
  eso_aws_secret_access_key       = "mock-secret-access-key"
  bitwarden_operator_access_token = "local-test-token"
}

run "fresh_credentials" {
  command = apply

  assert {
    condition = (
      kubernetes_secret_v1.aws_ssm_auth.metadata[0].namespace == "external-secrets" &&
      kubernetes_secret_v1.aws_ssm_auth.data_wo_revision == 1 &&
      alltrue([for secret in kubernetes_secret_v1.bitwarden_auth : secret.data_wo_revision == 1]) &&
      output.argocd_url == "https://argocd.test.ts.net" &&
      output.pocket_id.url == "https://${local.pocket_host}" &&
      output.pocket_id.api_key_parameter_name == "/kurza-infrastructure/identity/pocket-id-provisioning-api-key" &&
      output.pocket_id.encryption_key_parameter_name == "/kurza-infrastructure/identity/pocket-id-encryption-key" &&
      helm_release.argocd.namespace == "argocd" &&
      strcontains(helm_release.argocd.values[0], "g, argocd-admins, role:admin") &&
      yamldecode(helm_release.argocd.values[1]).configs.cm.url == "https://argocd.test.ts.net"
    )
    error_message = "Fresh bootstrap must configure ESO auth in external-secrets and wire Argo CD bootstrap."
  }
}

run "rotate_credentials" {
  command = apply
  variables {
    eso_aws_access_key_id                    = "AKIAEXAMPLEKEYID2"
    eso_aws_secret_access_key                = "mock-rotated-secret-access-key"
    eso_aws_credentials_revision             = 2
    bitwarden_operator_access_token          = "local-rotated-token"
    bitwarden_operator_access_token_revision = 2
  }

  assert {
    condition = (
      kubernetes_secret_v1.aws_ssm_auth.data_wo_revision == 2 &&
      alltrue([for secret in kubernetes_secret_v1.bitwarden_auth : secret.data_wo_revision == 2])
    )
    error_message = "Bumping revisions must rotate ESO credentials and temporary BWS auth Secrets."
  }
}

run "invalid_state_bucket" {
  command = plan
  variables { state_bucket = " " }
  expect_failures = [var.state_bucket]
}

run "null_aws_region" {
  command = plan
  variables { aws_region = null }
  expect_failures = [var.aws_region]
}

run "invalid_parameter_prefix" {
  command = plan
  variables { parameter_prefix = "/kurza/nested" }
  expect_failures = [var.parameter_prefix]
}

run "invalid_domain" {
  command = plan
  variables { tailscale_magicdns_domain = "test-.ts.net" }
  expect_failures = [var.tailscale_magicdns_domain]
}

run "null_domain" {
  command = plan
  variables { tailscale_magicdns_domain = null }
  expect_failures = [var.tailscale_magicdns_domain]
}

run "null_eso_key_id" {
  command = plan
  variables { eso_aws_access_key_id = null }
  expect_failures = [var.eso_aws_access_key_id]
}

run "invalid_eso_revision" {
  command = plan
  variables { eso_aws_credentials_revision = 1.5 }
  expect_failures = [var.eso_aws_credentials_revision]
}

run "generated_identity_secrets" {
  command = apply

  assert {
    condition = (
      aws_ssm_parameter.pocket_id_encryption.type == "SecureString" &&
      aws_ssm_parameter.pocket_id_encryption.tier == "Standard" &&
      aws_ssm_parameter.pocket_id_encryption.overwrite == true &&
      aws_ssm_parameter.pocket_id_api.type == "SecureString" &&
      aws_ssm_parameter.pocket_id_api.tier == "Standard" &&
      aws_ssm_parameter.pocket_id_api.overwrite == true &&
      random_password.pocket_id_encryption.length == 64 &&
      random_password.pocket_id_api.length == 64 &&
      !strcontains(helm_release.argocd_root.values[0], "mock-generated-encryption-key") &&
      !strcontains(helm_release.argocd_root.values[0], "mock-generated-provisioning-key") &&
      yamldecode(helm_release.argocd_root.values[0]).applications.infrastructure.source.helm.valuesObject == {
        publicIPv4                 = "192.0.2.10"
        encryptionKeyParameterName = aws_ssm_parameter.pocket_id_encryption.name
        apiKeyParameterName        = aws_ssm_parameter.pocket_id_api.name
        argocdUrl                  = "https://argocd.test.ts.net"
      }
    )
    error_message = "Generate strong keys in SSM Standard tier and pass only the 4 dynamic values to argocd-apps."
  }
}
