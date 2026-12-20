data "aws_ssm_parameter" "hcloud_token" {
  name            = "${var.parameter_prefix}/provisioning/hcloud-token"
  with_decryption = true
}

data "aws_ssm_parameter" "ssh_public_key" {
  name            = "${var.parameter_prefix}/provisioning/ssh-public-key"
  with_decryption = true
}

data "aws_ssm_parameter" "ssh_private_key" {
  name            = "${var.parameter_prefix}/provisioning/ssh-private-key"
  with_decryption = true
}
