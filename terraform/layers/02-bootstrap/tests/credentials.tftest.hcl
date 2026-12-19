mock_provider "kubernetes" {}
mock_provider "helm" {}
mock_provider "bitwarden-secrets" {
  mock_resource "bitwarden-secrets_secret" {
    defaults = {
      id    = "00000000-0000-0000-0000-000000000004"
      value = "mock-generated-encryption-key"
    }
  }
}

override_resource {
  target = bitwarden-secrets_secret.pocket_id_api
  values = {
    id    = "00000000-0000-0000-0000-000000000005"
    value = "mock-generated-provisioning-key"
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
  bitwarden_organization_id       = "00000000-0000-0000-0000-000000000001"
  bitwarden_operator_access_token = "local-test-token"
  bitwarden_identity_project_id   = "00000000-0000-0000-0000-000000000006"
  tailscale_operator_secret_ids = {
    client_id     = "00000000-0000-0000-0000-000000000002"
    client_secret = "00000000-0000-0000-0000-000000000003"
  }
}

run "fresh_credentials" {
  command = apply

  assert {
    condition = (
      alltrue([for secret in kubernetes_secret_v1.bitwarden_auth : secret.data_wo_revision == 1]) &&
      toset([for secret in kubernetes_secret_v1.bitwarden_auth : secret.metadata[0].namespace]) ==
      toset(["tailscale", "cert-manager", "external-dns", "external-dns-melanie", "pocket-id"]) &&
      output.argocd_url == "https://argocd.test.ts.net" &&
      output.pocket_id.url == "https://${local.pocket_host}" &&
      output.pocket_id.project_id == var.bitwarden_identity_project_id &&
      module.argocd.namespace == "argocd"
    )
    error_message = "Fresh bootstrap must initialize BWS auth in all five namespaces and wire Argo CD bootstrap."
  }
}

run "rotate_credentials" {
  command = apply
  variables {
    bitwarden_operator_access_token          = "local-rotated-token"
    bitwarden_operator_access_token_revision = 2
  }

  assert {
    condition = (
      alltrue([for secret in kubernetes_secret_v1.bitwarden_auth : secret.data_wo_revision == 2])
    )
    error_message = "One operator-token revision must rotate all five auth Secrets."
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

run "invalid_organization" {
  command = plan
  variables { bitwarden_organization_id = "invalid" }
  expect_failures = [var.bitwarden_organization_id]
}

run "null_organization" {
  command = plan
  variables { bitwarden_organization_id = null }
  expect_failures = [var.bitwarden_organization_id]
}

run "null_identity_project" {
  command = plan
  variables { bitwarden_identity_project_id = null }
  expect_failures = [var.bitwarden_identity_project_id]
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

run "null_operator_token" {
  command = plan
  variables { bitwarden_operator_access_token = null }
  expect_failures = [var.bitwarden_operator_access_token]
}

run "invalid_token_revision" {
  command = plan
  variables { bitwarden_operator_access_token_revision = 1.5 }
  expect_failures = [var.bitwarden_operator_access_token_revision]
}

run "invalid_bitwarden_api_url" {
  command = plan
  variables { bitwarden_api_url = "http://api.bitwarden.com" }
  expect_failures = [var.bitwarden_api_url]
}

run "null_bitwarden_identity_url" {
  command = plan
  variables { bitwarden_identity_url = null }
  expect_failures = [var.bitwarden_identity_url]
}

run "null_operator_oauth_ids" {
  command = plan
  variables { tailscale_operator_secret_ids = null }
  expect_failures = [var.tailscale_operator_secret_ids]
}

run "invalid_operator_oauth_id" {
  command = plan
  variables { tailscale_operator_secret_ids = merge(var.tailscale_operator_secret_ids, { client_secret = "not-a-uuid" }) }
  expect_failures = [var.tailscale_operator_secret_ids]
}

run "generated_identity_secrets" {
  command = apply

  assert {
    condition = (
      bitwarden-secrets_secret.pocket_id_encryption.project_id == var.bitwarden_identity_project_id &&
      bitwarden-secrets_secret.pocket_id_encryption.length == 64 &&
      bitwarden-secrets_secret.pocket_id_api.length == 64 &&
      !strcontains(helm_release.argocd_root.values[0], "mock-generated-encryption-key") &&
      !strcontains(helm_release.argocd_root.values[0], "mock-generated-provisioning-key") &&
      strcontains(helm_release.argocd_root.values[0], bitwarden-secrets_secret.pocket_id_encryption.id) &&
      strcontains(helm_release.argocd_root.values[0], bitwarden-secrets_secret.pocket_id_api.id) &&
      yamldecode(helm_release.argocd_root.values[0]).name == local.root_application_name &&
      yamldecode(helm_release.argocd_root.values[0]).bitwardenApiUrl == "https://api.bitwarden.com" &&
      yamldecode(helm_release.argocd_root.values[0]).bitwardenIdentityUrl == "https://identity.bitwarden.com" &&
      yamldecode(helm_release.argocd_root.values[0]).tailscaleClientIdSecretId == "00000000-0000-0000-0000-000000000002" &&
      yamldecode(helm_release.argocd_root.values[0]).tailscaleClientSecretSecretId == "00000000-0000-0000-0000-000000000003" &&
      yamldecode(helm_release.argocd_root.values[0]).publicIPv4 == "192.0.2.10" &&
      yamldecode(helm_release.argocd_root.values[0]).pocketHost == local.pocket_host &&
      yamldecode(helm_release.argocd_root.values[0]).argocdUrl == "https://argocd.test.ts.net" &&
      yamldecode(helm_release.argocd_root.values[0]).argocdAdminGroup == "argocd-admins"
    )
    error_message = "Generate strong keys in Bitwarden and give Helm only their UUIDs."
  }
}
