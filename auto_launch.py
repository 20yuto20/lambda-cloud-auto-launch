#!/usr/bin/env python3
"""Lambda Labs GPU monitor + auto-launch + auto-setup.

Polls Lambda Cloud API every N seconds, and when a target GPU becomes
available:
  1. Sends Gmail notification
  2. Automatically launches the instance via POST /instance-operations/launch
  3. Waits for the instance to enter 'active' state
  4. SSHes in, clones the repo, runs setup.sh, and kicks off make prepare-data
  5. Sends completion notification

All configuration is via .env (no command-line secrets).

Required env vars
-----------------
LAMBDA_API_KEY              Your Lambda Cloud API key
LAMBDA_SSH_KEY_NAME         SSH key name registered in Lambda (must already exist)
LAMBDA_SSH_PRIVATE_KEY_PATH Path to the matching private key on THIS machine
LAMBDA_TARGETS              Comma-separated instance type names (default: A100 + H100 1x)
LAMBDA_REGIONS              Comma-separated preferred regions (optional; default: any)

GIT_REPO_URL                Repo to git clone on the instance
GIT_TOKEN                   GitHub personal access token (inserted into URL)
DATA_URL                    Roboflow dataset URL for `make prepare-data`

Optional
--------
ROBOFLOW_API_KEY            Copied to the instance's .env
WANDB_API_KEY               Copied to the instance's .env
WANDB_PROJECT, WANDB_ENTITY

GMAIL_USER                  Gmail address for notifications (sender & receiver)
GMAIL_APP_PASSWORD          Gmail App Password (NOT your regular password)
                            https://support.google.com/accounts/answer/185833

Usage
-----
    python auto_launch.py                   # run monitor + auto-launch
    python auto_launch.py --poll 10         # poll every 10 seconds
    python auto_launch.py --dry-run         # detect & notify, but don't launch
    python auto_launch.py --no-auto-setup   # launch but skip SSH automation
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import ssl
import subprocess
import sys
import time
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path

import requests
from dotenv import load_dotenv

# ----------------------------------------------------------------------------
# Defaults
# ----------------------------------------------------------------------------
API_BASE = "https://cloud.lambda.ai/api/v1"

DEFAULT_TARGETS = [
    "gpu_1x_a100",           # A100 40GB PCIe
    "gpu_1x_a100_sxm4",      # A100 40GB SXM
    "gpu_1x_h100_pcie",      # H100 80GB PCIe
    "gpu_1x_h100_sxm5",      # H100 80GB SXM
]


# ============================================================================
# Env loading
# ============================================================================
def load_env() -> None:
    for path in [Path.cwd(), Path.cwd().parent, Path(__file__).parent]:
        env_file = path / ".env"
        if env_file.exists():
            load_dotenv(env_file)
            return


def getenv(name: str, default: str | None = None, required: bool = False) -> str | None:
    val = os.environ.get(name, default)
    if required and not val:
        sys.exit(f"ERROR: env var {name} is required (add it to .env)")
    return val


# ============================================================================
# Lambda API client
# ============================================================================
class LambdaAPI:
    def __init__(self, api_key: str) -> None:
        self.session = requests.Session()
        self.session.auth = (api_key, "")
        self.session.headers.update({"Content-Type": "application/json"})

    def _req(self, method: str, path: str, **kwargs) -> dict:
        url = f"{API_BASE}{path}"
        resp = self.session.request(method, url, timeout=30, **kwargs)
        if not resp.ok:
            print(f"[api] {method} {path} -> {resp.status_code}: {resp.text[:500]}")
        resp.raise_for_status()
        return resp.json()

    def list_instance_types(self) -> dict:
        return self._req("GET", "/instance-types")["data"]

    def launch(
        self,
        region: str,
        instance_type: str,
        ssh_key_names: list[str],
        name: str | None = None,
    ) -> dict:
        body = {
            "region_name": region,
            "instance_type_name": instance_type,
            "ssh_key_names": ssh_key_names,
        }
        if name:
            body["name"] = name
        return self._req("POST", "/instance-operations/launch", data=json.dumps(body))

    def get_instance(self, instance_id: str) -> dict:
        return self._req("GET", f"/instances/{instance_id}")["data"]

    def list_instances(self) -> list[dict]:
        return self._req("GET", "/instances")["data"]

    def terminate(self, instance_ids: list[str]) -> dict:
        body = {"instance_ids": instance_ids}
        return self._req("POST", "/instance-operations/terminate", data=json.dumps(body))


# ============================================================================
# Gmail notifications
# ============================================================================
def send_gmail(subject: str, body: str) -> None:
    user = os.environ.get("GMAIL_USER")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    if not (user and pw):
        print(f"[gmail] skipped (GMAIL_USER / GMAIL_APP_PASSWORD not set): {subject}")
        return

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = user

    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=10) as server:
            server.login(user, pw)
            server.send_message(msg)
        print(f"[gmail] sent: {subject}")
    except Exception as exc:
        print(f"[gmail] failed: {exc}")


# ============================================================================
# SSH automation
# ============================================================================
def ssh_exec(ip: str, key_path: str, command: str, *, user: str = "ubuntu") -> int:
    """Run a command on the remote instance via SSH.

    Returns the process exit code (0 = success).
    """
    ssh_args = [
        "ssh",
        "-i", key_path,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=15",
        f"{user}@{ip}",
        command,
    ]
    print(f"[ssh] {user}@{ip}: {command[:80]}{'...' if len(command) > 80 else ''}")
    proc = subprocess.run(ssh_args, capture_output=False)
    return proc.returncode


def scp_put(ip: str, key_path: str, local: Path, remote: str, *, user: str = "ubuntu") -> int:
    """Copy a local file to the instance."""
    args = [
        "scp",
        "-i", key_path,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        str(local),
        f"{user}@{ip}:{remote}",
    ]
    print(f"[scp] {local} -> {user}@{ip}:{remote}")
    return subprocess.run(args).returncode


def wait_for_ssh(ip: str, key_path: str, *, timeout: int = 300) -> bool:
    """Poll until the instance accepts SSH connections."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        rc = ssh_exec(ip, key_path, "echo ready", user="ubuntu")
        if rc == 0:
            return True
        time.sleep(10)
    return False


# ============================================================================
# Monitor + launch loop
# ============================================================================
def find_available(
    api: LambdaAPI,
    targets: list[str],
    preferred_regions: list[str] | None,
) -> tuple[str, str] | None:
    """Return (instance_type_name, region_name) if a target is available."""
    types_info = api.list_instance_types()

    for name in targets:
        info = types_info.get(name)
        if not info:
            continue
        regions = info.get("regions_with_capacity_available", [])
        if not regions:
            continue

        region_names = [r["name"] for r in regions]

        if preferred_regions:
            for pref in preferred_regions:
                if pref in region_names:
                    return name, pref
            continue

        return name, region_names[0]

    return None


def format_availability_message(name: str, region: str, types_info: dict) -> str:
    price = types_info[name]["instance_type"]["price_cents_per_hour"] / 100
    desc = types_info[name]["instance_type"]["description"]
    return (
        f"GPU: {desc}\n"
        f"Type:   {name}\n"
        f"Region: {region}\n"
        f"Price:  ${price:.2f}/hr\n"
    )


def launch_and_setup(
    api: LambdaAPI,
    instance_type: str,
    region: str,
    ssh_key_name: str,
    ssh_key_path: str,
    *,
    git_repo_url: str,
    data_url: str,
    auto_setup: bool,
    hostname: str | None = None,
) -> dict | None:
    """Launch, wait for active, then run auto-setup steps over SSH."""
    print(f"[launch] {instance_type} in {region}")
    try:
        result = api.launch(
            region=region,
            instance_type=instance_type,
            ssh_key_names=[ssh_key_name],
            name=hostname,
        )
    except requests.HTTPError as exc:
        print(f"[launch] failed: {exc}")
        send_gmail("Lambda launch FAILED", f"{instance_type} in {region}\n\n{exc}")
        return None

    instance_ids = result["data"]["instance_ids"]
    instance_id = instance_ids[0]
    print(f"[launch] ok, instance_id={instance_id}")

    # Wait for 'active' status
    ip = None
    for _ in range(60):  # up to 10 minutes
        inst = api.get_instance(instance_id)
        status = inst.get("status")
        ip = inst.get("ip")
        print(f"[wait] status={status} ip={ip}")
        if status == "active" and ip:
            break
        time.sleep(10)
    else:
        send_gmail("Lambda instance stuck", f"instance_id={instance_id}, never became active")
        return {"instance_id": instance_id, "ip": None}

    send_gmail(
        "Lambda instance is LIVE",
        f"IP: {ip}\n"
        f"ID: {instance_id}\n"
        f"Type: {instance_type}\n"
        f"SSH: ssh -i {ssh_key_path} ubuntu@{ip}\n",
    )

    if not auto_setup:
        print("[setup] --no-auto-setup set; skipping SSH setup")
        return {"instance_id": instance_id, "ip": ip}

    # Wait for SSH
    print(f"[ssh] waiting for {ip} to accept SSH")
    if not wait_for_ssh(ip, ssh_key_path, timeout=600):
        send_gmail("Lambda SSH unreachable", f"IP {ip} did not accept SSH")
        return {"instance_id": instance_id, "ip": ip}

    # Setup script: clone repo, run setup.sh, create .env, run prepare-data
    env_lines = [
        f'ROBOFLOW_API_KEY={os.environ.get("ROBOFLOW_API_KEY", "")}',
        f'WANDB_API_KEY={os.environ.get("WANDB_API_KEY", "")}',
        f'WANDB_PROJECT={os.environ.get("WANDB_PROJECT", "epinu-rfdetr")}',
        f'WANDB_ENTITY={os.environ.get("WANDB_ENTITY", "")}',
        f'DATA_URL={data_url}',
    ]
    env_contents = "\n".join(env_lines)

    # Escape single quotes for safe heredoc
    env_escaped = env_contents.replace("'", "'\\''")

    commands = [
        # 1. Clone
        f"test -d epinu-rfdetr-training || git clone {git_repo_url} epinu-rfdetr-training",
        # 2. Create .env from our local values
        f"cd epinu-rfdetr-training && cat > .env <<'__ENV_EOF__'\n{env_contents}\n__ENV_EOF__",
        # 3. Run setup.sh (installs Docker, NVIDIA toolkit, builds image)
        "cd epinu-rfdetr-training && sudo bash experiment/runners/lambda/setup.sh",
        # 4. Prepare data
        f"cd epinu-rfdetr-training && sudo make prepare-data DATA_URL='{data_url}'",
    ]

    for cmd in commands:
        rc = ssh_exec(ip, ssh_key_path, cmd)
        if rc != 0:
            send_gmail(
                "Lambda auto-setup FAILED",
                f"Command returned non-zero: {cmd[:200]}\n\nInstance: {ip} (id={instance_id})",
            )
            return {"instance_id": instance_id, "ip": ip, "failed_at": cmd}

    send_gmail(
        "Lambda auto-setup DONE",
        f"Instance {ip} is ready.\n"
        f"Next: ssh -i {ssh_key_path} ubuntu@{ip}\n"
        f"Then: cd epinu-rfdetr-training && make train-lambda EXP=baseline\n",
    )
    return {"instance_id": instance_id, "ip": ip}


# ============================================================================
# Main
# ============================================================================
def main() -> None:
    load_env()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--poll", type=int, default=30, help="Polling interval (s)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Detect and notify, but do not launch anything")
    parser.add_argument("--no-auto-setup", action="store_true",
                        help="Launch instance but skip SSH automation")
    parser.add_argument("--hostname", default=None, help="Optional hostname for the instance")
    args = parser.parse_args()

    api_key = getenv("LAMBDA_API_KEY", required=True)
    ssh_key_name = getenv("LAMBDA_SSH_KEY_NAME", required=not args.dry_run)
    ssh_key_path = getenv("LAMBDA_SSH_PRIVATE_KEY_PATH", required=not args.dry_run)
    git_token = getenv("GIT_TOKEN", required=not (args.dry_run or args.no_auto_setup))
    git_repo_url_base = getenv("GIT_REPO_URL", required=not (args.dry_run or args.no_auto_setup))
    # Insert token into URL: https://github.com/... -> https://<token>@github.com/...
    if git_token and git_repo_url_base:
        git_repo_url = git_repo_url_base.replace("https://", f"https://{git_token}@", 1)
    else:
        git_repo_url = git_repo_url_base
    data_url = getenv("DATA_URL", required=not (args.dry_run or args.no_auto_setup))

    targets_raw = getenv("LAMBDA_TARGETS")
    targets = (
        [t.strip() for t in targets_raw.split(",") if t.strip()]
        if targets_raw else DEFAULT_TARGETS
    )

    regions_raw = getenv("LAMBDA_REGIONS")
    preferred_regions = (
        [r.strip() for r in regions_raw.split(",") if r.strip()]
        if regions_raw else None
    )

    if ssh_key_path:
        ssh_key_path = os.path.expanduser(ssh_key_path)

    print("[config] Targets:          ", targets)
    print("[config] Preferred regions:", preferred_regions or "(any)")
    print("[config] Poll interval:    ", args.poll, "seconds")
    print("[config] Dry run:          ", args.dry_run)
    print("[config] Auto-setup:       ", not args.no_auto_setup)
    print()

    api = LambdaAPI(api_key)

    while True:
        try:
            now = datetime.now().strftime("%H:%M:%S")
            found = find_available(api, targets, preferred_regions)

            if found:
                instance_type, region = found
                print(f"\n[{now}] AVAILABLE: {instance_type} in {region}")

                types_info = api.list_instance_types()
                body = format_availability_message(instance_type, region, types_info)

                if args.dry_run:
                    send_gmail("Lambda GPU available (DRY RUN)", body + "\n(dry run; not launching)")
                    print("[dry-run] not launching")
                    return

                send_gmail("Lambda GPU available — launching", body)

                result = launch_and_setup(
                    api,
                    instance_type=instance_type,
                    region=region,
                    ssh_key_name=ssh_key_name,
                    ssh_key_path=ssh_key_path,
                    git_repo_url=git_repo_url or "",
                    data_url=data_url or "",
                    auto_setup=not args.no_auto_setup,
                    hostname=args.hostname,
                )
                print(f"[done] {result}")
                return

            print(f"[{now}] no target GPUs available", end="\r")

        except requests.HTTPError as exc:
            print(f"\n[{now}] HTTP error: {exc}")
        except requests.RequestException as exc:
            print(f"\n[{now}] network error: {exc}")
        except KeyboardInterrupt:
            print("\n[main] interrupted by user")
            return
        except Exception as exc:
            print(f"\n[{now}] unexpected: {exc}")

        time.sleep(args.poll)


if __name__ == "__main__":
    main()
