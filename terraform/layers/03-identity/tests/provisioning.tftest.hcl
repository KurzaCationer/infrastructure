mock_provider "pocketid" {
  mock_resource "pocketid_group" {
    defaults = { id = "00000000-0000-0000-0000-000000000010" }
  }
  mock_resource "pocketid_client" {
    defaults = {
      id            = "argocd"
      client_secret = "mock-generated-client-secret"
    }
  }
}
mock_provider "aws" {
  mock_data "aws_ssm_parameter" {
    defaults = {
      value = "mock-provisioning-api-key"
    }
  }
}
mock_provider "kubernetes" {}

override_data {
  target = data.terraform_remote_state.cluster
  values = {
    outputs = {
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

override_data {
  target = data.terraform_remote_state.bootstrap
  values = {
    outputs = {
      argocd_url = "https://argocd.test.ts.net"
      pocket_id = {
        url                           = "https://auth.kurza.nl"
        api_key_parameter_name        = "/kurza-infrastructure/identity/pocket-id-provisioning-api-key"
        encryption_key_parameter_name = "/kurza-infrastructure/identity/pocket-id-encryption-key"
      }
    }
  }
}

variables {
  state_bucket = "test-state"
  aws_region   = "eu-central-1"
}

run "provision_sso" {
  command = apply

  assert {
    condition = (
      pocketid_client.argocd.client_id == "argocd" &&
      pocketid_client.argocd.callback_urls == tolist(["https://argocd.test.ts.net/auth/callback"]) &&
      pocketid_client.argocd.launch_url == "https://argocd.test.ts.net" &&
      pocketid_client.argocd.pkce_enabled &&
      !pocketid_client.argocd.is_public &&
      pocketid_client.argocd.is_group_restricted &&
      pocketid_client.argocd.allowed_user_groups == toset([pocketid_group.argocd_admins.id])
    )
    error_message = "Argo CD must use a confidential PKCE client restricted to its administrator group and private callback."
  }

  assert {
    condition = (
      aws_ssm_parameter.argocd_client.type == "SecureString" &&
      aws_ssm_parameter.argocd_client.tier == "Standard" &&
      aws_ssm_parameter.argocd_client.overwrite == true &&
      aws_ssm_parameter.argocd_client.value == pocketid_client.argocd.client_secret &&
      kubernetes_secret_v1.argocd_oidc.data["client-secret"] == aws_ssm_parameter.argocd_client.value &&
      kubernetes_secret_v1.argocd_oidc.metadata[0].labels["app.kubernetes.io/part-of"] == "argocd"
    )
    error_message = "The generated client secret must reach SSM Standard tier and the labelled Argo CD Secret without manual inputs."
  }

  assert {
    condition = (
      kubernetes_config_map_v1_data.argocd_oidc.field_manager == "terraform-identity" &&
      toset(keys(kubernetes_config_map_v1_data.argocd_oidc.data)) == toset(["oidc.config"]) &&
      yamldecode(kubernetes_config_map_v1_data.argocd_oidc.data["oidc.config"]).clientSecret == "$argocd-pocket-id:client-secret" &&
      yamldecode(kubernetes_config_map_v1_data.argocd_oidc.data["oidc.config"]).issuer == "https://auth.kurza.nl" &&
      yamldecode(kubernetes_config_map_v1_data.argocd_oidc.data["oidc.config"]).requestedScopes == ["openid", "profile", "email", "groups"] &&
      yamldecode(kubernetes_config_map_v1_data.argocd_oidc.data["oidc.config"]).requestedIDTokenClaims == { groups = { essential = true } } &&
      yamldecode(kubernetes_config_map_v1_data.argocd_oidc.data["oidc.config"]).enablePKCEAuthentication &&
      output.argocd_group_id == pocketid_group.argocd_admins.id &&
      output.argocd_client_id == "argocd" &&
      output.argocd_issuer_url == "https://auth.kurza.nl"
    )
    error_message = "Identity must own only oidc.config, enable PKCE with groups claim, reference the Secret, and expose non-secret outputs."
  }
}

run "repeat_plan" {
  command = plan

  assert {
    condition = (
      aws_ssm_parameter.argocd_client.value == "mock-generated-client-secret" &&
      kubernetes_secret_v1.argocd_oidc.data["client-secret"] == "mock-generated-client-secret"
    )
    error_message = "A subsequent plan must reuse the client secret retained in state."
  }
}

run "reject_non_https_urls" {
  command = plan

  override_data {
    target = data.terraform_remote_state.bootstrap
    values = {
      outputs = {
        argocd_url = "http://argocd.test.ts.net"
        pocket_id = {
          url                           = "https://auth.kurza.nl"
          api_key_parameter_name        = "/kurza-infrastructure/identity/pocket-id-provisioning-api-key"
          encryption_key_parameter_name = "/kurza-infrastructure/identity/pocket-id-encryption-key"
        }
      }
    }
  }

  expect_failures = [pocketid_client.argocd]
}

run "reject_empty_state_bucket" {
  command = plan
  variables { state_bucket = "" }
  expect_failures = [var.state_bucket]
}

run "reject_null_aws_region" {
  command = plan
  variables { aws_region = null }
  expect_failures = [var.aws_region]
}

run "test_ephemeral_requires_ci_flag" {
  command = plan
  variables {
    profile = "test-ephemeral"
  }
  expect_failures = [var.allow_test_ephemeral_apply]
}

run "test_ephemeral_profile" {
  command = apply
  variables {
    profile                    = "test-ephemeral"
    allow_test_ephemeral_apply = true
  }

  override_data {
    target = data.terraform_remote_state.bootstrap
    values = {
      outputs = {
        argocd_url = "https://argocd-rebuild.test.ts.net"
        pocket_id = {
          url                           = "https://auth.kurza.click"
          api_key_parameter_name        = "/kurza-recovery-test/identity/pocket-id-provisioning-api-key"
          encryption_key_parameter_name = "/kurza-recovery-test/identity/pocket-id-encryption-key"
        }
      }
    }
  }

  assert {
    condition = (
      aws_ssm_parameter.argocd_client.name == "/kurza-recovery-test/identity/argocd-pocket-id-client-secret" &&
      pocketid_client.argocd.callback_urls == tolist(["https://argocd-rebuild.test.ts.net/auth/callback"]) &&
      output.argocd_issuer_url == "https://auth.kurza.click"
    )
    error_message = "test-ephemeral identity must use the recovery-test SSM prefix, callback URL, and issuer URL."
  }
}
