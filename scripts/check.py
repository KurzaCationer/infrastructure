#!/usr/bin/env python3
"""Cross-platform single local validation entrypoint (Windows PowerShell and Linux)."""
from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON_DIRS = (".github/scripts", "scripts", "tests")
SHELL_SCRIPTS = (
    "images/build.sh",
    "terraform/layers/01-cluster/update-tailscale.sh",
    "terraform/layers/01-cluster/tests/update-tailscale.sh",
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # "PASS", "FAIL", "SKIP"
    detail: str = ""


def python_cmd_with_yaml(*args: str) -> list[str]:
    """Return a Python command that can import PyYAML (falling back to `uv run --no-project --with pyyaml`)."""
    if importlib.util.find_spec("yaml") is not None:
        return [sys.executable, *args]
    uv = shutil.which("uv")
    if uv is not None:
        return [uv, "run", "--no-project", "--with", "pyyaml", "python", *args]
    return [sys.executable, *args]


def _pythonpath_env() -> dict[str, str]:
    env = os.environ.copy()
    scripts_dir = str(REPO_ROOT / ".github" / "scripts")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{scripts_dir}{os.pathsep}{existing}" if existing else scripts_dir
    return env


def _run_step(name: str, cmd: list[str], *, env: dict[str, str] | None = None) -> CheckResult:
    print(f"==> {name}: {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=REPO_ROOT, env=env, check=False)
    if result.returncode == 0:
        return CheckResult(name, "PASS")
    return CheckResult(name, "FAIL", f"exit {result.returncode}")


def _run_optional_tool(name: str, tool: str, args: list[str]) -> CheckResult:
    binary = shutil.which(tool)
    if binary is None:
        print(f"==> {name}: SKIP ({tool} not installed on PATH)", flush=True)
        return CheckResult(name, "SKIP", f"{tool} not installed")
    return _run_step(name, [binary, *args])


def _run_terraform_checks() -> list[CheckResult]:
    terraform = shutil.which("terraform")
    if terraform is None:
        return [CheckResult("terraform", "FAIL", "terraform not installed on PATH")]

    results: list[CheckResult] = [
        _run_step("terraform fmt", [terraform, "fmt", "-check", "-recursive", "terraform"]),
    ]
    layers_dir = REPO_ROOT / "terraform" / "layers"
    for layer_dir in sorted(p for p in layers_dir.iterdir() if p.is_dir()):
        rel = layer_dir.relative_to(REPO_ROOT).as_posix()
        init_res = _run_step(
            f"terraform init ({layer_dir.name})",
            [terraform, f"-chdir={rel}", "init", "-backend=false", "-input=false", "-lockfile=readonly"],
        )
        results.append(init_res)
        if init_res.status != "PASS":
            continue
        results.append(_run_step(f"terraform validate ({layer_dir.name})", [terraform, f"-chdir={rel}", "validate"]))
        results.append(_run_step(f"terraform test ({layer_dir.name})", [terraform, f"-chdir={rel}", "test"]))
    return results


def _run_manifest_checks() -> list[CheckResult]:
    missing = [tool for tool in ("terraform", "helm") if shutil.which(tool) is None]
    if missing:
        return [CheckResult("manifests", "FAIL", f"missing required tool(s): {', '.join(missing)}")]
    terraform = shutil.which("terraform")
    assert terraform is not None
    init_res = _run_step(
        "terraform init (02-bootstrap)",
        [terraform, "-chdir=terraform/layers/02-bootstrap", "init", "-backend=false", "-input=false", "-lockfile=readonly"],
    )
    if init_res.status != "PASS":
        return [init_res]
    env = _pythonpath_env()
    with tempfile.TemporaryDirectory(prefix="infra-check-helm-") as tmp:
        if "HELM_REPOSITORY_CONFIG" not in env:
            repo_cfg = Path(tmp) / "repositories.yaml"
            repo_cfg.write_text("", encoding="utf-8")
            env["HELM_REPOSITORY_CONFIG"] = str(repo_cfg)
        manifest_res = _run_step(
            "check_manifests",
            python_cmd_with_yaml("tests/check_manifests.py"),
            env=env,
        )
    return [init_res, manifest_res]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--terraform",
        action="store_true",
        help="Also run terraform fmt/init/validate/test across all terraform/layers/*.",
    )
    parser.add_argument(
        "--manifests",
        action="store_true",
        help="Also render and verify GitOps manifests via tests/check_manifests.py (requires terraform and helm).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if any optional lint/type tool (ruff, pyright, shellcheck, actionlint) is not installed.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    results: list[CheckResult] = [
        _run_step(
            "unittest",
            python_cmd_with_yaml("-m", "unittest", "discover", "-s", "tests"),
            env=_pythonpath_env(),
        ),
        _run_optional_tool("ruff", "ruff", ["check", *PYTHON_DIRS]),
        _run_optional_tool("pyright", "pyright", []),
        _run_optional_tool("shellcheck", "shellcheck", list(SHELL_SCRIPTS)),
        _run_optional_tool("actionlint", "actionlint", []),
    ]

    if args.terraform:
        results.extend(_run_terraform_checks())
    if args.manifests:
        results.extend(_run_manifest_checks())

    print("\nSummary:", flush=True)
    for item in results:
        suffix = f" ({item.detail})" if item.detail else ""
        print(f"  [{item.status}] {item.name}{suffix}", flush=True)

    failed = [item for item in results if item.status == "FAIL"]
    skipped = [item for item in results if item.status == "SKIP"]
    if failed:
        return 1
    if args.strict and skipped:
        print("Failing because --strict was set and optional tools were skipped.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
