"""Read and update the live S3 switch under the shared Actions concurrency lock."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

KEY = "cluster/deployment-status"
STATES = {"disabled", "installing", "enabled", "destroying"}
# A pause belongs to one workflow run and one volume. Coalesce pushes until resume.
MAINTENANCE = re.compile(r"maintenance:([1-9]\d*):([a-f0-9-]{36})(:pending)?")
TRANSITIONS = {
    "start": ({"disabled", "installing"}, "installing"),
    "enable": ({"installing"}, "enabled"),
    "begin-destroy": ({"enabled", "installing", "destroying"}, "destroying"),
    "finish-destroy": ({"destroying"}, "disabled"),
}


def aws(verb, *args):
    command = ["aws", "s3api", verb, "--bucket", os.environ["TF_STATE_BUCKET"], "--output", "json"]
    return subprocess.check_output([*command, *args], text=True)


def read(*, require_fresh=False):
    listing = json.loads(aws("list-objects-v2", "--prefix", KEY))
    marker = next((item for item in listing.get("Contents", []) if item["Key"] == KEY), None)
    if not marker:
        return "disabled"
    if require_fresh:
        # A first attempt can also be stale after waiting behind a teardown or install.
        run = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        created = subprocess.check_output(["gh", "api", run, "--jq", ".created_at"], text=True)
        if datetime.fromisoformat(created.strip()) <= datetime.fromisoformat(marker["LastModified"]):
            sys.exit("Deployment status changed since dispatch. Review it and dispatch again.")
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "status"
        aws("get-object", "--key", KEY, str(path))
        value = path.read_text(encoding="ascii").strip()
    if value not in STATES and not MAINTENANCE.fullmatch(value):
        sys.exit("Unknown deployment status. Inspect the S3 marker.")
    return value


def write(target):
    if target not in STATES and not MAINTENANCE.fullmatch(target):
        sys.exit("Invalid deployment marker.")
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "status"
        path.write_text(target, encoding="ascii")
        aws("put-object", "--key", KEY, "--body", str(path))
    if read() != target:
        sys.exit("Could not verify the deployment marker.")
    print(f"Deployment status is {target}")


def transition(event):
    if event == "pause":
        if read() != "enabled":
            sys.exit("Maintenance requires an enabled installation.")
        write(f"maintenance:{os.environ['GITHUB_RUN_ID']}:{os.environ['CLAIM_UID']}")
        return
    allowed, target = TRANSITIONS[event]
    if read() not in allowed:
        sys.exit(f"Invalid deployment transition for {event}")
    write(target)


def admit(operation, status, manual, rebuild=False):
    if operation == "destroy":
        return status in {"installing", "enabled", "destroying"} and manual
    if operation in {"pause", "restrict", "release", "adopt", "reconcile-identity"}:
        return manual and (status == "enabled" or (operation == "restrict" and status == "installing"))
    if operation != "deploy" or status == "destroying":
        return False
    if rebuild and (not manual or status == "enabled"):
        return False
    return status == "enabled" or (manual and status in {"disabled", "installing"})


def check(operation):
    env = os.environ
    manual = env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
    rebuild = env.get("REBUILD") == "true"
    owner = env.get("MAINTENANCE_RUN", "")
    if env.get("PROFILE") == "test-ephemeral":
        import environment_profile
        environment_profile.require_ci_apply_authorization("test-ephemeral", env.get("REHEARSAL_ENV", ""), env=env)
    elif env["GITHUB_REF"] != "refs/heads/main":
        sys.exit("Use main.")
    if env.get("MODE") and operation not in {"pause", "restrict", "release", "adopt", "reconcile-identity"}:
        sys.exit("Unknown enrollment action.")
    if operation == "destroy" and (env["CONFIRMATION"] != "destroy" or
                                   env["RECOVERY"] not in {"verified", "retire"}):
        sys.exit("Type destroy and either verified or retire exactly.")
    if manual and env["GITHUB_RUN_ATTEMPT"] != "1":
        sys.exit("Start a fresh manual dispatch with current inputs.")
    status = read(require_fresh=manual and operation in {"deploy", "destroy"} and not owner)
    paused = MAINTENANCE.fullmatch(status)
    resuming = bool(owner) and operation == "deploy"
    if owner:
        if not manual or not paused or owner != paused[1] or rebuild:
            sys.exit("Wrong maintenance run or incompatible operation.")
        if resuming:
            write("enabled")
            status = "enabled"
            allowed = bool(paused[3])
            print("Maintenance ended.", "Reconciling pending changes." if allowed else "No pending changes.")
        else:
            allowed = operation in {"restrict", "release"} and env["CLAIM_UID"] == paused[2]
    else:
        if paused and operation == "deploy" and not manual and not paused[3]:
            write(status + ":pending")
        allowed = admit(operation, status, manual, rebuild)
    if not allowed and not resuming and (manual or operation != "deploy"):
        sys.exit(f"{operation} unavailable while {status}. Check deployment and maintenance status.")
    print(f"{operation} requested while {status}. Allowed = {allowed}")
    with open(env["GITHUB_OUTPUT"], "a") as out:
        print(f"allowed={str(allowed).lower()}", file=out)
        print(f"status={status}", file=out)


if __name__ == "__main__":
    if sys.argv[1] == "check":
        check(sys.argv[2])
    else:
        transition(sys.argv[1])
