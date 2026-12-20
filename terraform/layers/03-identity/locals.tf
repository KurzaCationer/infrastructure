locals {
  kubeconfig = yamldecode(data.terraform_remote_state.cluster.outputs.kubeconfig)
  cluster    = local.kubeconfig.clusters[0].cluster
  user       = local.kubeconfig.users[0].user
  pocket_id  = data.terraform_remote_state.bootstrap.outputs.pocket_id
  argocd_url = data.terraform_remote_state.bootstrap.outputs.argocd_url
}
