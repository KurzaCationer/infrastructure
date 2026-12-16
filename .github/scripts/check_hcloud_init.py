"""Check the Packer pins and manifest coverage without running the build."""

import re
from pathlib import Path


def pin(path, pattern):
    matches = re.findall(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
    if len(matches) != 1 or not re.fullmatch(r"\d+\.\d+\.\d+", matches[0]):
        raise SystemExit(f"{path}: expected one exact Packer version")
    return matches[0]


bundle = Path("terraform/cluster/hcloud-init")
installer = bundle / "scripts/install-verified-packer-plugin-hcloud.sh"
required = pin(installer, r"^readonly required_packer_version=(\S+)$")
workflow = Path(".github/workflows/hcloud-init.yml")
versions = {
    workflow: pin(
        workflow,
        r"^ +- uses: hashicorp/setup-packer@\S+ *(?:#.*)?\n"
        r" +with: *\n +version: *['\"]?([\d.]+)['\"]? *(?:#.*)?$",
    )
}
for image in ("leapmicro", "microos"):
    template = bundle / f"hcloud-{image}-snapshots.pkr.hcl"
    versions[template] = pin(template, r'^ +required_version *= *"= *([\d.]+)" *$')

for path, version in versions.items():
    if version != required:
        raise SystemExit(f"{path}: Packer {version} conflicts with installer pin {required}")

# sha256sum alone succeeds if a manifest entry is removed.
manifest = bundle / "security-bundle.sha256"
entries = [
    line.partition("  ")[2]
    for line in manifest.read_text(encoding="utf-8").splitlines()
    if line and not line.startswith("#")
]
files = [*bundle.glob("*.pkr.hcl"), *bundle.glob("keys/*.asc"), *bundle.glob("scripts/*.sh")]
expected = [path.relative_to(bundle).as_posix() for path in files]
if sorted(entries) != sorted(expected):
    raise SystemExit(f"{manifest}: expected each template, key and script exactly once")

print(f"Packer {required} matches the installer and both templates")
