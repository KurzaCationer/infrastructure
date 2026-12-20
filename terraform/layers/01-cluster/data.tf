data "aws_ssm_parameter" "hcloud_token" {
  name            = "${local.effective_parameter_prefix}/provisioning/hcloud-token"
  with_decryption = true
}

data "aws_ssm_parameter" "ssh_public_key" {
  name            = "${local.effective_parameter_prefix}/provisioning/ssh-public-key"
  with_decryption = true
}

data "aws_ssm_parameter" "ssh_private_key" {
  name            = "${local.effective_parameter_prefix}/provisioning/ssh-private-key"
  with_decryption = true
}
