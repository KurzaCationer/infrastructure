output "argocd_url" {
  description = "Private HTTPS URL, reachable from authorized tailnet devices after service approval."
  value       = local.argocd_url
}

output "pocket_id" {
  description = "Non-secret references used by the identity layer."
  value = {
    url                           = "https://${local.pocket_host}"
    api_key_parameter_name        = aws_ssm_parameter.pocket_id_api.name
    encryption_key_parameter_name = aws_ssm_parameter.pocket_id_encryption.name
  }
}
