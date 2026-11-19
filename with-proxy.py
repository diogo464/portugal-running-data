#!/usr/bin/env python3
"""Run a command through a private SSH SOCKS proxy, then close the tunnel."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import math
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time

from http_client import PROXY_ENV


def unused_local_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def stop_process(process):
    if process is not None and process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


def wait_for_proxy(process, port, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("SSH tunnel exited before the proxy was ready")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2) as connection:
                connection.sendall(b"\x05\x01\x00")  # SOCKS5, no authentication, loopback only.
                response = b""
                while len(response) < 2:
                    chunk = connection.recv(2 - len(response))
                    if not chunk:
                        break
                    response += chunk
                if response == b"\x05\x00" and process.poll() is None:
                    return
        except OSError:
            pass  # SSH may still be authenticating; this does not retry any HTTP request.
        time.sleep(0.1)
    raise RuntimeError("Timed out waiting for the SSH SOCKS proxy")


def ssh_options(*, identity_file=None, known_hosts_file=None):
    options = [
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no",
        "-o", "ControlMaster=no", "-o", "ControlPath=none",
    ]
    if identity_file is not None:
        options += ["-i", str(identity_file), "-o", "IdentitiesOnly=yes"]
    if known_hosts_file is not None:
        path = str(known_hosts_file)
        if any(c.isspace() or ord(c) in (34, 39, 92) for c in path):
            raise ValueError("Pinned known-hosts path must not contain whitespace or quotes")
        options = ["-F", "/dev/null"] + options
        options += ["-o", f"UserKnownHostsFile={path}", "-o", "GlobalKnownHostsFile=/dev/null"]
        if identity_file is not None:
            options += ["-o", "IdentityAgent=none"]  # Fresh VM keys never need the user\'s agent.
    return options


@contextmanager
def ssh_proxy(host, *, port=None, startup_timeout=30, identity_file=None, known_hosts_file=None):
    if not host or host.startswith("-") or any(c.isspace() or ord(c) < 32 for c in host):
        raise ValueError("Expected a nonempty SSH host, optionally user@host")
    if not math.isfinite(startup_timeout) or startup_timeout <= 0:
        raise ValueError("Proxy startup timeout must be finite and positive")
    port = unused_local_port() if port is None else port
    if not 1 <= port <= 65535:
        raise ValueError("Proxy port must be between 1 and 65535")
    command = [
        "ssh", "-N", "-T", "-D", f"127.0.0.1:{port}",
        *ssh_options(identity_file=identity_file, known_hosts_file=known_hosts_file),
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
        "-o", f"ConnectTimeout={max(1, int(startup_timeout))}", host,
    ]
    process = None
    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=errors, start_new_session=True)
            try:
                wait_for_proxy(process, port, startup_timeout)
            except RuntimeError as error:
                errors.seek(0)
                detail = errors.read(4096).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"{error}: {detail}" if detail else str(error)) from None
            yield f"socks5h://127.0.0.1:{port}", process
        finally:
            stop_process(process)


def run_command(command, host, *, port=None, startup_timeout=30, identity_file=None,
                known_hosts_file=None, max_runtime=None, environment=None):
    if not command:
        raise ValueError("A foreground command is required")
    if max_runtime is not None and (not math.isfinite(max_runtime) or max_runtime <= 0):
        raise ValueError("Maximum runtime must be finite and positive")
    child = None
    with ssh_proxy(host, port=port, startup_timeout=startup_timeout,
                   identity_file=identity_file, known_hosts_file=known_hosts_file) as (proxy, tunnel):
        environment = os.environ.copy() if environment is None else environment.copy()
        environment[PROXY_ENV] = proxy
        for name in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
            environment[name] = proxy
        environment["NO_PROXY"] = environment["no_proxy"] = ""
        print(f"Private SSH proxy ready through {host} (remote DNS; loopback listener).", flush=True)
        try:
            child = subprocess.Popen(command, env=environment, start_new_session=True)
            deadline = time.monotonic() + max_runtime if max_runtime is not None else None
            while True:
                result = child.poll()
                if result is not None:
                    return result if result >= 0 else 128 - result
                if tunnel.poll() is not None:
                    raise RuntimeError("SSH tunnel stopped; terminating the command, not falling back to a direct connection")
                if deadline is not None and time.monotonic() >= deadline:
                    raise RuntimeError("Maximum command runtime exceeded; terminating command and tunnel")
                time.sleep(0.2)
        finally:
            stop_process(child)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="SSH destination, e.g. root@2.29.208.212")
    parser.add_argument("--port", type=int, help="Local loopback port (default: an available port)")
    parser.add_argument("--startup-timeout", type=float, default=30)
    parser.add_argument("--identity-file")
    parser.add_argument("--known-hosts-file")
    parser.add_argument("--max-runtime", type=float, help="Terminate the command after this many seconds")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Foreground command after --")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("Provide a command after --")

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        return run_command(command, args.host, port=args.port, startup_timeout=args.startup_timeout,
                           identity_file=args.identity_file, known_hosts_file=args.known_hosts_file,
                           max_runtime=args.max_runtime)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Proxy command failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Proxy command interrupted; closing command and tunnel", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
