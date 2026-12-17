# Operations

Push or merge to `main` for infrastructure changes. **Terraform Apply** runs
automatically while `HCLOUD_INITIALIZED=true`; manual runs use the same gate.
Argo CD syncs application changes from `main`.

OS and Kubernetes upgrades are manual. The single node has no redundancy;
maintenance and replacement cause downtime. Rebuilding snapshots does not
update existing nodes.

## Application ingress

Before upgrading Cilium, check its required Gateway API versions and CRDs.
Pin the bundle in [cluster Terraform](../terraform/cluster/main.tf).
Kube-hetzner 3.2.1 installs five CRDs. The [supplemental Kustomization](../terraform/cluster/gateway-api/kustomization.yaml.tpl)
installs TLSRoute and BackendTLSPolicy from the same release, then Terraform
restarts the operator so it discovers them. Apply new CRD requirements before
upgrading Cilium when possible. The supplemental step runs after cluster setup.

If Cloudflare returns 525 despite Ready certificates, check Gateway registration
and TLS secret synchronization. Gateway status can remain stale after an upgrade.

```sh
kubectl -n kube-system logs deployment/cilium-operator | grep -E 'Required GatewayAPI|Setting up Secret synchronization'
kubectl -n cilium-secrets get secrets
curl --fail https://auth.kurza.nl/.well-known/openid-configuration
```

Cloudflare settings for `dylannas.nl` and `kurza.nl`:

- API token: **Zone / DNS / Edit** and **Zone / Zone / Read**, limited to these zones.
- Store its UUID in [cloudflare-credentials.yaml](../argocd/platform/ingress/cloudflare-credentials.yaml);
  grant the Bitwarden operator machine account read access.
- Enable **Full (strict)** and Universal SSL.
- Remove conflicting DNS records. If CAA records exist, allow `letsencrypt.org`.

New applications must use the shared Gateway and the namespace/route opt-in
labels in the test manifests.

With the [cluster kubeconfig](access.md):

```sh
kubectl -n argocd get applications
kubectl -n public-ingress get certificates
curl --fail https://test.kurza.nl
```

Certificates should be Ready. Direct-origin HTTPS should fail outside the tailnet:

```sh
ORIGIN_IP=$(terraform -chdir=terraform/cluster output -raw public_ingress_ipv4)
curl --connect-timeout 5 --max-time 10 --resolve "test.kurza.nl:443:$ORIGIN_IP" https://test.kurza.nl
```

Remove retired DNS names and their ownership TXT records manually; ExternalDNS
retains them. Keep the ranges in
[cloudflare.tf](../terraform/cluster/cloudflare.tf) current with Cloudflare's
published IP ranges.

## Databases and applications

CloudNativePG must be healthy before deploying databases:

```sh
kubectl -n cnpg-system rollout status deployment/cloudnative-pg --timeout=180s
```

Retire database clusters before removing the operator Application. Its removal
can delete CRDs and their custom resources.

Deploy Quad assignment changes through its repository's
`deploy/overlays/production` on `main`. Retired resources require manual removal.
Configure Argo CD read credentials if that repository is private.

[Pocket ID](pocket-id.md) has separate enrollment, backup and recovery requirements.

## Protected Terraform resources

Routine applies, including Pocket ID enrollment, inspect the saved plan before
applying it. Creation and in-place updates run unattended. Deleting or replacing
any of these resources stops the layer and its dependents.

| Layer | Protected addresses | What Git cannot restore |
| --- | --- | --- |
| Cluster | `module.cluster.module.control_planes[*].hcloud_server.server` | The single node and its local storage |
| Bootstrap | `kubernetes_namespace_v1.pocket_id` | Pocket ID database claim |
| Bootstrap | `bitwarden-secrets_secret.pocket_id_encryption`, `bitwarden-secrets_secret.pocket_id_api` | Generated Pocket ID keys |
| Identity | `pocketid_group.argocd_admins`, `pocketid_client.argocd`, `bitwarden-secrets_secret.argocd_client` | Group memberships and OIDC credentials |

Terraform can still replace deployment triggers and recreate the Kubernetes
copies of the OIDC settings. The check cannot prevent out-of-band deletion,
data loss from in-place changes or a missing resource being created from scratch.
CI stops if inspection fails. Plan JSON stays in memory and CI suppresses plan
and apply output, including provider errors. Reproduce failures privately with
the [local inputs and commands](development.md#commands).

### Intentional replacement

1. Schedule downtime. Pause automatic applies by setting `HCLOUD_INITIALIZED`
   to `false`, wait for active workflows to finish and coordinate a freeze on
   initialization, enrollment and destroy. Local commands do not hold the Actions lock.
2. Verify [off-cluster backups and recovery](pocket-id.md#verify-recovery-before-maintenance),
   including the matching key. Keep console and local Argo CD admin access.
3. From a trusted checkout, create a private saved plan for the affected layer
   using the local commands. Review it with `terraform show deployment.tfplan`
   in that layer. Stop on any unexpected change. Apply only that reviewed file.
   Keep plans out of logs and Git and remove them after use.
4. Restore data and access as needed, verify the cluster and Pocket ID login,
   then set `HCLOUD_INITIALIZED` back to `true` if previously enabled. Run
   **Terraform Apply** on `main` to reconcile all layers.

Only the separate confirmed teardown below uses a destroy plan and skips this check.

## Destroy

Export any persistent application data you need before teardown. To restore
Pocket ID, also save its [encryption key](pocket-id-encryption-key.md#retirement)
before bootstrap deletes it.

Run **Terraform Destroy** on the default branch with confirmation input `destroy`.
Keep deployment credentials and tailnet access available. Destruction runs
**identity → bootstrap → cluster**; Pocket ID must remain reachable until identity
finishes. For manual teardown, skip identity only if its state is empty.

Before teardown, the workflow sets `HCLOUD_INITIALIZED=destroying`, blocking
applies and new initialization while allowing destroy retries. Once all three
layers succeed, it sets the variable to `false`. Pushes and manual applies then
remain disabled until **Hetzner Cloud Initialization** succeeds again.

If teardown fails or is cancelled, leave `destroying` in place and retry
**Terraform Destroy**. If only the final variable update fails, rerun failed jobs
to complete it. Keep `INFRASTRUCTURE_VARIABLE_TOKEN` valid throughout teardown.

If Argo CD cleanup fails, inspect its Job logs in `argocd` before retrying.
Keep the Tailscale operator running until its resources are removed.

The S3 state bucket and separately built Hetzner snapshots remain after destroy.
