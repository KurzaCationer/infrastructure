data "terraform_remote_state" "cluster" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    region = var.aws_region
    key    = "cluster/terraform.tfstate"
  }
}

data "terraform_remote_state" "bootstrap" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    region = var.aws_region
    key    = "bootstrap/terraform.tfstate"
  }
}

data "bitwarden-secrets_secret" "pocket_id_api" {
  id = local.pocket_id.api_key_secret_id
}
