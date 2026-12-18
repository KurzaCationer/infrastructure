# Access

Health checks require kubectl and a tailnet connection. Kubeconfig retrieval also
requires Terraform, AWS authentication and a checkout at the deployed commit.
Set `TF_STATE_BUCKET` and `AWS_REGION`, or authenticate `gh` to read them from
the repository variables.

AWS access must allow listing the state bucket, reading cluster state and
decrypting it when a customer-managed KMS key is used. `AWS_PROFILE` is supported.

## Kubeconfig

Retrieve or refresh the admin kubeconfig from the repository root:

```sh
bash scripts/get-kubeconfig.sh
export KUBECONFIG="$HOME/.kube/kurza-infrastructure.yaml"
```

Windows PowerShell:

```powershell
.\scripts\get-kubeconfig.bat
$env:KUBECONFIG = "$env:USERPROFILE\.kube\kurza-infrastructure.yaml"
```

Run retrieval again after node replacement or credential changes. Failed retrieval
preserves the existing file. Use absolute paths for `CLUSTER_DIR` and
`KUBECONFIG_PATH` overrides.

## Health checks

```sh
bash scripts/check-cluster.sh
```

```powershell
.\scripts\check-cluster.bat
```

Checks reuse the kubeconfig, retrieving it automatically if missing or empty.
An existing kubeconfig requires no Terraform, AWS or GitHub access.

Checks cover node readiness, Cilium, platform deployments, Argo CD application
sync and health, certificates and the public Gateway. Run after all layers are
deployed. A failed check exits nonzero. Override `REQUEST_TIMEOUT` (default `30s`)
or `ROLLOUT_TIMEOUT` (default `120s`) for slower connections or rollouts.

## Tailscale SSH

Use an approved operator's untagged device on the tailnet. Get the full
MagicDNS name from the kubeconfig server URL (omit the scheme and port) or
from the initialized cluster backend. Confirm it matches the current server
in Hetzner and Tailscale, especially after replacement.

```sh
host=$(terraform -chdir=terraform/cluster output -raw control_plane_hostname)
tailscale ssh "root@$host"
```

Complete Tailscale reauthentication if prompted. A recent check may still be
valid. The [access policy](setup.md#cluster-access-policy) authorizes the
login. Leave the deployment private key in Bitwarden. For local Terraform,
complete the operator check first and keep console access available.

### Rebuild verification

Use the next planned rebuild and maintenance window. Record the date, commit,
policy revision, Actions run and pass/fail results in
[#47](https://github.com/KurzaCationer/infrastructure/issues/47).
Keep raw state, journals, identity details and sign-in links private.

1. Check the [full policy and firewall](setup.md#cluster-access-policy) and
   [console access](#hetzner-console-recovery). Confirm the new node has
   `tag:kurza-cluster` and the ephemeral runner has only `tag:ci`.
2. During the first **Terraform Apply**, use the console to correlate
   `journalctl -b -u tailscaled --utc` with the runner's identity and apply
   interval. Check for root SSH sessions from that runner without a human
   check, starting with kube-hetzner's `terraform_data.initial_readiness`.
   The workflow suppresses provider output. A successful apply alone cannot
   identify the SSH server. If evidence is missing, record that as unverified.
3. After the fresh cluster apply, run `terraform -chdir=terraform/cluster state list`.
   Check for `initial_readiness`, `terraform_data.cilium_tailscale_sysctl`
   and `terraform_data.tailscale_version` on the new node. Verify
   `sysctl -n net.ipv4.conf.all.accept_local` returns `1` and
   `tailscale version --daemon` matches the pin in
   [main.tf](../terraform/cluster/main.tf).
4. Verify the operator login above and run the probe below. Repeat it with
   the original invocation ID on the **same node** after an actual
   [daemon update](development.md#dependency-updates). Check the journal for
   the restart and the runner's new session from the second `remote-exec` in
   [tailscale.tf](../terraform/cluster/tailscale.tf). An already healthy
   install skips the restart. Leave this check pending in that case.
5. Test a known unauthorized identity in both network and SSH policy tests.
   From a tailnet device approved for this test but outside the allowed
   sources, confirm that root login fails while the operator still succeeds.
   Check the policy decision
   for that source. DNS failure, an offline peer or a timeout alone cannot
   establish denial. Stop and review all matching rules if access succeeds.

Run with Python 3, Tailscale and OpenSSH from the repository root. Use the
hostname above. Add `--ci` only on a runner tagged solely `tag:ci` with
direct tailnet connectivity. The probe opens a fresh session to the matched
peer's tailnet IP, pins its advertised Ed25519 host key and disables client
key and password authentication. It reads the UID and systemd invocation ID
without restarting anything.

```sh
python3 scripts/check-tailscale-ssh.py "$host"
# After maintenance, set previous_id to the ID printed before the restart.
python3 scripts/check-tailscale-ssh.py "$host" --after-restart "$previous_id"
```

### Hetzner console recovery

Keep independent Hetzner project access and second-factor recovery available
even if Pocket ID, Kubernetes and Tailscale are down. Before maintenance,
select the server by ID in [Hetzner Console](https://console.hetzner.cloud/),
open its [VNC console](https://docs.hetzner.com/cloud/servers/getting-started/vnc-console/)
and verify a local root login. A deployment SSH key cannot log in at this
prompt. If necessary use **Rescue → Reset root password** and protect the
new password. This requires a working guest agent. If unavailable, plan
downtime for [Rescue system recovery](https://docs.hetzner.com/cloud/servers/how-to-rescue/reset-password/)
through the console. Keep public SSH and API ingress closed throughout.

Check `systemctl status tailscaled`, `journalctl -b -u tailscaled` and
`tailscale status`. Compare enrollment, node tags and policy to the last
working revision. Correct the failing component, verify a new operator
session and check cluster health before leaving the console. Retire any
temporary password according to the recovery plan.

## Argo CD

Open `https://argocd.<your-tailnet>.ts.net` through Tailscale.
For SSO, complete [Pocket ID enrollment](pocket-id.md#administrator-enrollment).

For initial local admin access, retrieve the password in a local terminal:

```sh
argocd admin initial-password -n argocd
argocd login argocd.<your-tailnet>.ts.net --grpc-web
argocd account update-password --grpc-web
kubectl -n argocd delete secret argocd-initial-admin-secret
```

The CLI requires `--grpc-web`. Retain local admin access for recovery.

If the ingress has no address, check Tailscale operator logs, Service host
approval, MagicDNS, HTTPS certificates and tailnet grants.
