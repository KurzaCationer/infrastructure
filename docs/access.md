# Operator access

Use a trusted checkout at the deployed revision, an approved tailnet device, Python 3.12+, Terraform and kubectl. Fetching credentials requires AWS access to list and read cluster state, plus KMS decryption if applicable. Set `TF_STATE_BUCKET` and `AWS_REGION` or sign in to `gh` to read repository variables. `AWS_PROFILE` is supported.

## Kubeconfig and health

Run from the repository root. Fetch first so the local file matches the current installation.

**PowerShell**

```powershell
$env:KUBECONFIG = "$env:USERPROFILE\.kube\kurza-infrastructure.yaml"
python scripts/cluster.py fetch --file "$env:KUBECONFIG"
kubectl config current-context
kubectl cluster-info
```

**Bash**

```bash
export KUBECONFIG="$HOME/.kube/kurza-infrastructure.yaml"
python3 scripts/cluster.py fetch --file "$KUBECONFIG"
kubectl config current-context
kubectl cluster-info
```

Confirm the expected MagicDNS host on port 6443. **Stop if the target differs.** [Fetch](../scripts/cluster.py) copies the admin certificate from state. Repeating it cannot renew an expired certificate. Keep [console access](#hetzner-console-recovery) available.

After enrollment, run the health check for your shell.

```bash
python3 scripts/cluster.py check --file "$KUBECONFIG"
```

```powershell
python scripts/cluster.py check --file "$env:KUBECONFIG"
```

Expect ready nodes, available deployments including both DNS controllers, healthy and synced Applications, ready certificates and a programmed Gateway. The script lists routes. Verify their hostnames and public responses [separately](operations.md#application-ingress).

## Tailscale SSH

Use an untagged operator device. Match the node’s full MagicDNS name against Hetzner and Tailscale. With the cluster backend initialized, run in Bash.

```bash
host=$(terraform -chdir=terraform/layers/01-cluster output -raw control_plane_hostname)
tailscale ssh "root@$host"
```

Complete the [operator check](setup.md#cluster-access-policy) if prompted. Leave the provisioning key in AWS SSM Parameter Store.

### Rebuild verification

1. Confirm the attached firewall has no public TCP 22 or 6443 rule on either IP family. Check the node carries `tag:kurza-cluster` and the runner only `tag:ci`.
2. Correlate `journalctl -b -u tailscaled --utc` with the runner’s initial provisioning and [daemon update](../terraform/layers/01-cluster/tailscale.tf). An apply success alone cannot establish which SSH server handled the session.
3. With OpenSSH installed, run the probe below from the operator device. Save the invocation ID in `previous_id`. Run the second command only after a real daemon restart on the same node.

```bash
python3 scripts/check-tailscale-ssh.py "$host"
python3 scripts/check-tailscale-ssh.py "$host" --after-restart "$previous_id"
```

The [probe](../scripts/check-tailscale-ssh.py) checks the advertised host key, a fresh root login without client keys and the daemon invocation. Use `--ci` only on a runner tagged solely `tag:ci`. Confirm a known unauthorized identity is denied by policy. A timeout alone proves nothing. Record sanitized results and outstanding checks in [#47](https://github.com/KurzaCationer/infrastructure/issues/47).

### Hetzner console recovery

Keep Hetzner account and second-factor recovery independent of Pocket ID. Before maintenance, match the server ID and test local root login through the [Hetzner console](https://docs.hetzner.com/cloud/servers/getting-started/vnc-console/). An SSH key cannot authenticate at that prompt.

If needed, request a root password reset through Rescue. If unavailable, plan a maintenance window for rescue boot. Check `systemctl status tailscaled`, the journal and `tailscale status`. Confirm a new SSH session before closing the console. Retire temporary credentials and keep public management ports closed.

## Argo CD

Open `https://argocd.<your-tailnet>.ts.net`. For first access, use the [Argo CD CLI](https://argo-cd.readthedocs.io/en/stable/getting_started/) in a private terminal. Replace the hostname and store the new password securely.

```bash
argocd admin initial-password -n argocd
argocd login argocd.example-tailnet.ts.net --grpc-web
argocd account update-password --grpc-web
```

Verify a fresh local admin login before deleting the initial secret with `kubectl -n argocd delete secret argocd-initial-admin-secret`. Retain independent access after [enabling SSO](pocket-id.md#administrator-enrollment). If the hostname is unavailable, check Tailscale operator logs, service approval and HTTPS certificates.
