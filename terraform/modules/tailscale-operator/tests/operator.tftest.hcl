mock_provider "helm" {}

variables {
  bitwarden_organization_id = "00000000-0000-0000-0000-000000000001"
  oauth_secret_ids = {
    client_id     = "00000000-0000-0000-0000-000000000002"
    client_secret = "00000000-0000-0000-0000-000000000003"
  }
}

run "valid_configuration" {
  command = apply

  assert {
    condition = (
      output.namespace == "tailscale" &&
      output.release_name == "tailscale-operator" &&
      yamldecode(helm_release.tailscale_credentials.values[0]) == {
        organizationId = "00000000-0000-0000-0000-000000000001"
        clientId       = "00000000-0000-0000-0000-000000000002"
        clientSecret   = "00000000-0000-0000-0000-000000000003"
        authSecretName = "bitwarden-auth"
      } &&
      yamldecode(helm_release.tailscale_operator.values[0]).oauthSecretVolume.secret.secretName == "operator-oauth" &&
      yamldecode(helm_release.tailscale_operator.values[0]).apiServerProxyConfig.mode == "false"
    )
    error_message = "Operator must mount Bitwarden-populated operator-oauth and keep the API server proxy disabled."
  }
}

run "reject_null_oauth_ids" {
  command = plan
  variables {
    oauth_secret_ids = null
  }
  expect_failures = [var.oauth_secret_ids]
}

run "reject_malformed_oauth_id" {
  command = plan
  variables {
    oauth_secret_ids = merge(var.oauth_secret_ids, { client_secret = "not-a-uuid" })
  }
  expect_failures = [var.oauth_secret_ids]
}

run "reject_null_oauth_field" {
  command = plan
  variables {
    oauth_secret_ids = merge(var.oauth_secret_ids, { client_id = null })
  }
  expect_failures = [var.oauth_secret_ids]
}

run "reject_invalid_organization" {
  command = plan
  variables {
    bitwarden_organization_id = "invalid"
  }
  expect_failures = [var.bitwarden_organization_id]
}

run "reject_untagged_operator" {
  command = plan
  variables {
    operator_tags = ["kurza-k8s-operator"]
  }
  expect_failures = [var.operator_tags]
}

run "reject_untagged_proxy" {
  command = plan
  variables {
    proxy_default_tags = "kurza-k8s-proxy"
  }
  expect_failures = [var.proxy_default_tags]
}
