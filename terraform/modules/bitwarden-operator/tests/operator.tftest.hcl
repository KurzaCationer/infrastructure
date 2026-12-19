mock_provider "helm" {}

run "default_endpoints" {
  command = apply

  assert {
    condition = (
      output.namespace == "sm-operator-system" &&
      output.release_name == "sm-operator" &&
      yamldecode(helm_release.bitwarden_operator.values[0]).settings == {
        cloudRegion           = ""
        bwApiUrlOverride      = "https://api.bitwarden.com"
        bwIdentityUrlOverride = "https://identity.bitwarden.com"
      }
    )
    error_message = "Default configuration must use US Bitwarden endpoints and disable cloudRegion."
  }
}

run "eu_endpoints" {
  command = plan
  variables {
    api_url      = "https://api.bitwarden.eu"
    identity_url = "https://identity.bitwarden.eu"
  }

  assert {
    condition = (
      yamldecode(helm_release.bitwarden_operator.values[0]).settings.bwApiUrlOverride == "https://api.bitwarden.eu" &&
      yamldecode(helm_release.bitwarden_operator.values[0]).settings.bwIdentityUrlOverride == "https://identity.bitwarden.eu"
    )
    error_message = "Custom Bitwarden endpoints must be passed through to the Helm chart."
  }
}

run "reject_http_api_url" {
  command = plan
  variables {
    api_url = "http://api.bitwarden.com"
  }
  expect_failures = [var.api_url]
}

run "reject_null_identity_url" {
  command = plan
  variables {
    identity_url = null
  }
  expect_failures = [var.identity_url]
}

run "reject_invalid_chart_version" {
  command = plan
  variables {
    chart_version = "latest"
  }
  expect_failures = [var.chart_version]
}

run "reject_invalid_namespace" {
  command = plan
  variables {
    namespace = "Bad_Namespace"
  }
  expect_failures = [var.namespace]
}
