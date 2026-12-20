provider "aws" {
  region = var.aws_region
}

provider "hcloud" {
  token = data.aws_ssm_parameter.hcloud_token.value
}
