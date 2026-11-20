#!/usr/bin/env python3
"""Run a command via an ephemeral Hetzner SSH proxy, then delete the owned VM."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import importlib.util
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid

import requests


API_URL = "https://api.hetzner.cloud/v1"
OWNER = "portugal-running-proxy"
SCRIPT_DIR = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("hetzner_ssh_proxy", SCRIPT_DIR / "with-proxy.py")
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class CloudError(RuntimeError):
    pass


class Hetzner:
    """Control-plane traffic is direct: deleting a VM must not depend on its proxy."""

    def __init__(self, token):
        if not token or any(c.isspace() for c in token):
            raise CloudError("Set HCLOUD_TOKEN to a single Hetzner API token")
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["Authorization"] = "Bearer " + token

    def close(self):
        self.session.close()

    def request(self, method, path, *, missing_ok=False, **kwargs):
        try:
            with self.session.request(method, API_URL + path, timeout=30, allow_redirects=False, **kwargs) as response:
                if missing_ok and response.status_code == 404:
                    return None
                if not 200 <= response.status_code < 300:
                    raise CloudError(f"Hetzner {method} {path}: HTTP {response.status_code}")
                if response.status_code == 204:
                    return {}
                result = response.json()
                if not isinstance(result, dict):
                    raise CloudError("Invalid Hetzner response object")
                return result
        except requests.RequestException as error:
            # Do not expose request headers, cloud-init private keys, or response bodies.
            raise CloudError(f"Hetzner {method} {path} failed ({type(error).__name__})") from None
        except ValueError:
            raise CloudError("Invalid Hetzner JSON response") from None

    def servers(self, run_id=None):
        selector = f"managed-by={OWNER}" + (f",run-id={run_id}" if run_id else "")
        page = 1
        while True:
            body = self.request("GET", "/servers", params={"label_selector": selector, "page": page, "per_page": 50})
            if not isinstance(body.get("servers"), list):
                raise CloudError("Invalid Hetzner server listing")
            yield from body["servers"]
            meta = body.get("meta")
            pagination = meta.get("pagination") if isinstance(meta, dict) else None
            if not isinstance(pagination, dict) or "next_page" not in pagination:
                raise CloudError("Missing Hetzner pagination metadata")
            next_page = pagination["next_page"]
            if next_page is None:
                break
            if type(next_page) is not int or next_page <= page:
                raise CloudError("Invalid Hetzner pagination")
            page = next_page

    def server(self, server_id):
        body = self.request("GET", f"/servers/{positive_id(server_id)}", missing_ok=True)
        if body is None:
            return None
        if not isinstance(body.get("server"), dict) or body["server"].get("id") != server_id:
            raise CloudError("Invalid or mismatched Hetzner server response")
        return body["server"]


def positive_id(value):
    if type(value) is not int or value <= 0:
        raise CloudError("Invalid Hetzner server ID")
    return value


def owned_server(server, run_id=None):
    """Require our reserved labels AND the exact generated name before any deletion."""
    if not isinstance(server, dict) or not isinstance(server.get("labels"), dict):
        raise CloudError("Invalid proxy ownership metadata")
    labels = server["labels"]
    owner_run = labels.get("run-id", "")
    expires = labels.get("expires-at", "")
    if not isinstance(owner_run, str) or not isinstance(expires, str):
        raise CloudError("Invalid proxy ownership metadata")
    if (labels.get("managed-by") != OWNER or not re.fullmatch(r"[0-9a-f]{32}", owner_run)
            or server.get("name") != "pr-proxy-" + owner_run
            or not re.fullmatch(r"[0-9]{1,12}", expires)
            or (run_id is not None and owner_run != run_id)):
        raise CloudError("Refusing to act on a server without matching proxy ownership metadata")
    positive_id(server.get("id"))
    return int(expires)


def delete_server(api, server, *, run_id=None, timeout=90, expired_before=None):
    owned_server(server, run_id)
    server_id = server["id"]
    current = api.server(server_id)
    if current is None:
        return False
    expiry = owned_server(current, run_id or server["labels"]["run-id"])
    if expired_before is not None and expiry > expired_before:
        return False
    # Also cover interrupted/ambiguous creation, before run_ephemeral checked the IP.
    require_auto_delete_ip(api, server_id, run_id or server["labels"]["run-id"])
    current = api.server(server_id)
    if current is None:
        return False
    expiry = owned_server(current, run_id or server["labels"]["run-id"])
    if expired_before is not None and expiry > expired_before:
        return False
    failure = None
    try:
        api.request("DELETE", f"/servers/{server_id}", missing_ok=True)
    except CloudError as error:
        failure = error  # The delete may have succeeded despite a lost response; verify.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = api.server(server_id)
        if current is None:
            print(f"Deleted proxy VM {server_id}.", flush=True)
            return True
        owned_server(current, run_id or server["labels"]["run-id"])
        if failure is not None:
            raise failure
        time.sleep(2)
    raise CloudError(f"Deletion of proxy VM {server_id} was not confirmed; run cleanup")


def cleanup_run(api, run_id, server_id=None):
    # Use the known ID when available; discover by label after an ambiguous POST.
    candidates = [api.server(server_id)] if server_id is not None else list(api.servers(run_id))
    failures = []
    for server in candidates:
        if server is None:
            continue
        try:
            delete_server(api, server, run_id=run_id)
        except CloudError as error:
            failures.append(str(error))
    if failures:
        raise CloudError("; ".join(failures))


def cleanup_expired(api, *, apply=False, now=None):
    now = int(time.time()) if now is None else now
    expired = [server for server in api.servers() if owned_server(server) <= now]
    deleted = 0
    for server in expired:
        print(f"{'Check' if apply else 'Would delete'} expired proxy VM {server['id']} ({server['name']}).")
        if apply and delete_server(api, server, run_id=server["labels"]["run-id"], expired_before=now):
            deleted += 1
    return deleted if apply else len(expired)


def create_keys(directory):
    for name in ("client", "host"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", OWNER,
                        "-f", str(directory / name)], check=True, capture_output=True, timeout=15)
    return directory / "client", directory / "host"


def cloud_config(client_key, host_key):
    """Inject only an ephemeral client PUBLIC key and our per-VM host key for pinning."""
    data = {
        "disable_root": False, "ssh_pwauth": False, "ssh_deletekeys": True,
        "chpasswd": {"expire": False},
        "ssh_genkeytypes": [],
        "users": [{"name": "root", "ssh_authorized_keys": [client_key.with_suffix(".pub").read_text().strip()]}],
        "ssh_keys": {"ed25519_private": host_key.read_text(),
                     "ed25519_public": host_key.with_suffix(".pub").read_text().strip()},
        "write_files": [{"path": "/etc/ssh/sshd_config.d/00-running-proxy.conf", "permissions": "0600",
                         "content": "PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\nAllowTcpForwarding local\nGatewayPorts no\nAllowAgentForwarding no\nX11Forwarding no\n"}],
        # Hetzner may initially expire root\'s generated password. PAM would then
        # block key-based command execution too, despite PasswordAuthentication=no.
        "runcmd": [["sh", "-c",
                    'chage -d "$(date +%Y-%m-%d)" -M -1 -E -1 root && '
                    # Ubuntu socket activation may not have created the runtime dir yet.
                    "install -d -o root -g root -m 0755 /run/sshd && "
                    "/usr/sbin/sshd -t && systemctl restart ssh && touch /run/running-proxy-ready"]],
    }
    # JSON is valid YAML; avoid a YAML dependency and quoting mistakes in key material.
    return "#cloud-config\n" + json.dumps(data)


def wait_for_server(api, server_id, run_id, deadline):
    while time.monotonic() < deadline:
        server = api.server(server_id)
        if server is None:
            raise CloudError("Proxy VM disappeared during startup")
        owned_server(server, run_id)
        if server.get("status") == "running":
            try:
                address = ipaddress.IPv4Address(server["public_net"]["ipv4"]["ip"])
                if not address.is_global:
                    raise ValueError("not public")
            except (ValueError, KeyError, TypeError):
                raise CloudError("Proxy VM has no valid public IPv4 address") from None
            return str(address)
        if server.get("status") not in {"initializing", "starting", "off"}:
            raise CloudError("Unexpected proxy VM startup status")
        time.sleep(3)
    raise CloudError("Timed out waiting for proxy VM startup")


def allocated_ipv4(api, ip_id, server_id):
    primary = api.request("GET", f"/primary_ips/{ip_id}").get("primary_ip")
    if (not isinstance(primary, dict) or primary.get("id") != ip_id
            or primary.get("type") != "ipv4" or primary.get("assignee_type") != "server"
            or primary.get("assignee_id") != server_id):
        raise CloudError("Refusing to modify an IP not assigned to our proxy VM")
    return primary


def require_auto_delete_ip(api, server_id, run_id):
    """Ensure the automatically allocated primary IP is removed with our VM."""
    server = api.server(server_id)
    owned_server(server, run_id)
    try:
        ip_id = positive_id(server["public_net"]["ipv4"]["id"])
    except (KeyError, TypeError):
        raise CloudError("Missing automatically allocated primary IPv4 ID") from None
    primary = allocated_ipv4(api, ip_id, server_id)
    if primary.get("auto_delete") is not True:
        api.request("PUT", f"/primary_ips/{ip_id}", json={"auto_delete": True})
        if allocated_ipv4(api, ip_id, server_id).get("auto_delete") is not True:
            raise CloudError("Primary IP auto-deletion could not be confirmed")


def wait_for_ssh(address, identity, known_hosts, deadline):
    command = ["ssh", *proxy.ssh_options(identity_file=identity, known_hosts_file=known_hosts),
               "-o", "ConnectTimeout=5", "-T", "root@" + address,
               "test -f /run/running-proxy-ready"]
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                    timeout=min(10, max(0.1, deadline - time.monotonic())))
            if result.returncode == 0:
                return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(2)
    raise CloudError("Timed out waiting for verified SSH/cloud-init readiness")


@contextmanager
def cleanup_signals():
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run_ephemeral(api, command, *, server_type, location, image="ubuntu-24.04", startup_timeout=300,
                  max_runtime=21600, firewall_id=None):
    if not command:
        raise ValueError("A foreground command is required")
    for value in (startup_timeout, max_runtime):
        if not math.isfinite(value) or not 0 < value <= 86400:
            raise ValueError("Timeouts must be finite, positive, and at most 24 hours")
    run_id = uuid.uuid4().hex
    expires = int(time.time() + startup_timeout + max_runtime + 600)
    labels = {"managed-by": OWNER, "run-id": run_id, "expires-at": str(expires)}
    with tempfile.TemporaryDirectory(prefix="running-proxy-") as temporary:
        directory = Path(temporary)
        identity, host_key = create_keys(directory)
        payload = {"name": "pr-proxy-" + run_id, "server_type": server_type, "location": location,
                   "image": image, "labels": labels, "start_after_create": True, "automount": False,
                   "public_net": {"enable_ipv4": True, "enable_ipv6": False},
                   "user_data": cloud_config(identity, host_key)}
        if firewall_id is not None:
            payload["firewalls"] = [{"firewall": positive_id(firewall_id)}]
        print(f"Creating ephemeral proxy VM ({server_type}, {location}); run {run_id}.", flush=True)
        server_id = None
        try:
            deadline = time.monotonic() + startup_timeout
            body = api.request("POST", "/servers", json=payload)
            server = body.get("server", {})
            owned_server(server, run_id)
            server_id = server["id"]
            address = wait_for_server(api, server_id, run_id, deadline)
            require_auto_delete_ip(api, server_id, run_id)
            known_hosts = directory / "known_hosts"
            known_hosts.write_text(address + " " + host_key.with_suffix(".pub").read_text().strip() + "\n")
            known_hosts.chmod(0o600)
            wait_for_ssh(address, identity, known_hosts, deadline)
            environment = os.environ.copy()
            environment.pop("HCLOUD_TOKEN", None)
            return proxy.run_command(command, "root@" + address, identity_file=identity,
                                     known_hosts_file=known_hosts, max_runtime=max_runtime, environment=environment)
        finally:
            with cleanup_signals():
                try:
                    cleanup_run(api, run_id, server_id)
                except (CloudError, OSError) as error:
                    raise CloudError(f"Cleanup failed for run {run_id}: {error}. Run with-hetzner.py cleanup --apply after expiry; check the Hetzner console now.") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run", help="Create a billable VM, run the command, delete the VM")
    run.add_argument("--server-type", required=True)
    run.add_argument("--location", required=True)
    run.add_argument("--image", default="ubuntu-24.04")
    run.add_argument("--firewall-id", type=int, help="Attach an existing firewall; never create/delete it")
    run.add_argument("--startup-timeout", type=float, default=300)
    run.add_argument("--max-runtime", type=float, default=21600)
    run.add_argument("command", nargs=argparse.REMAINDER)
    cleanup = commands.add_parser("cleanup", help="List expired owned VMs; add --apply to delete")
    cleanup.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.action == "run":
        args.command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not args.command:
            parser.error("Provide a foreground command after --")
    def stop(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    api = None
    try:
        api = Hetzner(os.environ.get("HCLOUD_TOKEN"))
        if args.action == "cleanup":
            count = cleanup_expired(api, apply=args.apply)
            print(f"Expired proxy VMs: {count}; mode: {'delete' if args.apply else 'dry-run'}.")
            return 0
        return run_ephemeral(api, args.command, server_type=args.server_type, location=args.location,
                             image=args.image, startup_timeout=args.startup_timeout,
                             max_runtime=args.max_runtime, firewall_id=args.firewall_id)
    except KeyboardInterrupt:
        print("Interrupted; proxy teardown attempted.", file=sys.stderr)
        return 130
    except (CloudError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"Hetzner proxy failed: {error}", file=sys.stderr)
        return 1
    finally:
        if api is not None:
            api.close()


if __name__ == "__main__":
    raise SystemExit(main())
