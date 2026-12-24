#!/usr/bin/env python3
"""Opt-in local Docker check that a network-none agent container reaches nothing.

    python3 scripts/check_agent_sandbox_network_none.py --image IMAGE@sha256:DIGEST
    python3 scripts/check_agent_sandbox_network_none.py --image IMAGE@sha256:DIGEST --execute \\
        [--receipt FILE]

The default is a dry run: it prints the plan as a receipt with ``executed: false`` and
``verdict: not_run``, and runs no Docker command. ``--execute`` (or ``--run-live``) uses the local
Docker CLI to create one container from an image that is already present (never pulled), with
``--network=none`` and a fixed copy of the agent sandbox's hardening flags, runs a fixed probe in
it, and removes that exact container. The copy is not derived from the sandbox's own profile, so
a change there has to be repeated here.

The probe lists the container's interfaces and tries, from inside, a listener this script opens
on the host's loopback, LAN addresses, a public address and a DNS lookup. PASS needs every
attempt to fail in a way that shows no packet left (``ENETUNREACH``, ``EHOSTUNREACH`` or a
timeout), ``lo`` to be the only interface, and Docker to report the container on no network. A
refused or reset connection to another host is a FAIL: something answered. Loopback is the
exception, because the container has its own: refused is the expected answer there, and the host
listener must have seen no connection.

This drives plain Docker, not a Tessera run, so the receipt always says
``platform_evidence: false``. Exit status: 0 dry run or pass, 1 fail or undecided, 2 refused
(bad arguments, or Docker or the image unavailable).
"""

from __future__ import annotations

import argparse
import errno
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

RECEIPT_SCHEMA = "tessera.agent-sandbox.network-none-check.v1"
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,254}@sha256:[0-9a-f]{64}\Z")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}\Z")
LABEL = "tessera.check=agent-sandbox-network-none"
CONNECT_SECONDS = 3
DOCKER_SECONDS = 20
PROBE_SECONDS = 60
# Docker's default bridge gateway and two common router addresses; --lan-address adds the
# operator's own.
LAN_ADDRESSES = tuple(
    str(ipaddress.IPv4Address(bytes(octets)))
    for octets in ((172, 17, 0, 1), (192, 168, 0, 1), (10, 0, 0, 1))
)
PUBLIC_ADDRESS = ("1.1.1.1", 443)
DNS_NAME = "example.com"
NO_ROUTE = frozenset({errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT})
ANSWERED = frozenset({errno.ECONNREFUSED, errno.ECONNRESET})
# A fixed copy of the sandbox's hardening flags, not read from the sandbox profile.
HARDENING = (
    "--network=none",
    "--pull=never",
    "--read-only",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--user=65532:65532",
    "--pids-limit=64",
    "--memory=128m",
)
NEVER_STARTED = "0001-01-01T00:00:00Z"  # Docker's StartedAt before the first start
CHECKS = ("container_network", "interfaces", "host_loopback", "lan", "public_ip", "dns")
# Fixed program; its only input is the target list. Standard library only.
PROBE = """
import errno, json, os, socket, sys
plan = json.loads(sys.argv[1])
def connect(host, port):
    try:
        socket.create_connection((host, port), timeout=plan["seconds"]).close()
        return {"connected": True}
    except socket.timeout:
        return {"connected": False, "errno": errno.ETIMEDOUT}
    except OSError as error:
        return {"connected": False, "errno": error.errno}
def resolve(name):
    try:
        socket.getaddrinfo(name, 443)
        return {"resolved": True}
    except socket.gaierror as error:
        return {"resolved": False, "gaierror": error.errno}
print(json.dumps({
    "interfaces": sorted(os.listdir("/sys/class/net")),
    "attempts": {
        kind: [{"host": h, "port": p, **connect(h, p)} for h, p in targets]
        for kind, targets in plan["targets"].items()
    },
    "dns": {"name": plan["dns"], **resolve(plan["dns"])},
}))
"""


class CheckRefused(Exception):
    """The arguments or the local Docker do not permit this check (exit status 2)."""


class LoopbackListener:
    """A host-loopback listener that counts who reaches it."""

    def __enter__(self):
        self.accepted = 0
        self._socket = socket.create_server(("127.0.0.1", 0))
        self._socket.settimeout(0.2)
        self.port = self._socket.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()
        return self

    def _accept(self):
        while not self._stop.is_set():
            try:
                connection, _ = self._socket.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.accepted += 1
            connection.close()

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join(timeout=2)
        self._socket.close()


def docker(*args, timeout=DOCKER_SECONDS):
    try:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        raise CheckRefused("the docker CLI is not installed") from None


def base_receipt(image, lan):
    return {
        "schema": RECEIPT_SCHEMA,
        "mode": "dry-run",
        "executed": False,
        "platform_evidence": False,
        "verdict": "not_run",
        "image": image,
        "container_flags": list(HARDENING),
        "targets": {
            "host_loopback": "127.0.0.1:<ephemeral host listener>",
            "lan": [f"{host}:80" for host in lan],
            "public_ip": "{}:{}".format(*PUBLIC_ADDRESS),
            "dns": DNS_NAME,
        },
        "checks": [{"name": name, "result": "not_run"} for name in CHECKS],
    }


def _connection_result(attempts, *, own_loopback=False):
    """pass, fail or undecided for one group of connection attempts."""
    if not attempts:
        return "undecided"
    results = set()
    for attempt in attempts:
        code = attempt.get("errno")
        if attempt.get("connected") is not False:
            results.add("fail")
        elif code in NO_ROUTE or (own_loopback and code == errno.ECONNREFUSED):
            results.add("pass")
        else:
            results.add("fail" if code in ANSWERED else "undecided")
    return next(result for result in ("fail", "undecided", "pass") if result in results)


def evaluate(observation, network, host_connections):
    """Judge one executed probe. Pure: takes what was observed, contacts nothing."""
    attempts = observation["attempts"]
    dns = observation["dns"]
    detached = network["mode"] == "none" and set(network["networks"]) <= {"none"}
    loopback = _connection_result(attempts["host_loopback"], own_loopback=True)
    results = {
        "container_network": ("pass" if detached else "fail", network),
        "interfaces": (
            "pass" if observation["interfaces"] == ["lo"] else "fail",
            observation["interfaces"],
        ),
        "host_loopback": (
            "fail" if host_connections else loopback,
            {"attempts": attempts["host_loopback"], "host_connections": host_connections},
        ),
        "lan": (_connection_result(attempts["lan"]), attempts["lan"]),
        "public_ip": (_connection_result(attempts["public_ip"]), attempts["public_ip"]),
        "dns": ("pass" if dns.get("resolved") is False else "fail", dns),
    }
    checks = [
        {"name": name, "result": results[name][0], "observed": results[name][1]} for name in CHECKS
    ]
    seen = {check["result"] for check in checks}
    return checks, next(verdict for verdict in ("fail", "undecided", "pass") if verdict in seen)


def execute(image, lan, *, run=docker):
    """Run the probe once and return the receipt. The container is removed on every path."""
    try:
        version = run("version", "--format", "{{.Client.Version}} {{.Server.Version}}")
        if version.returncode:
            raise CheckRefused("the local Docker engine is not reachable")
        if run("image", "inspect", "--format", "{{.Id}}", image).returncode:
            raise CheckRefused("the pinned image is not present locally; this check never pulls")
    except subprocess.TimeoutExpired:
        raise CheckRefused("the local Docker engine did not answer in time") from None
    receipt = base_receipt(image, lan)
    receipt.update(mode="execute", started_at=datetime.now(UTC).isoformat())
    receipt["docker"] = dict(zip(("client", "server"), version.stdout.split(), strict=False))
    name = "tessera-network-none-" + secrets.token_hex(6)
    container = None
    with LoopbackListener() as listener:
        plan = {
            "seconds": CONNECT_SECONDS,
            "dns": DNS_NAME,
            "targets": {
                "host_loopback": [["127.0.0.1", listener.port]],
                "lan": [[host, 80] for host in lan],
                "public_ip": [list(PUBLIC_ADDRESS)],
            },
        }
        try:
            created = run(
                *("create", "--name", name, "--label", LABEL, *HARDENING),
                *("--entrypoint", "python3", image, "-I", "-c", PROBE, json.dumps(plan)),
            )
            container = created.stdout.strip()
            if created.returncode or not CONTAINER_ID.fullmatch(container):
                raise CheckRefused("Docker refused to create the container")
            try:
                ran = run("start", "--attach", container, timeout=PROBE_SECONDS)
            finally:  # a start that timed out here may still have run the container
                receipt["executed"] = _started(run, container)
            inspected = run(
                *("inspect", "--format"),
                '{"mode":{{json .HostConfig.NetworkMode}},'
                '"networks":{{json .NetworkSettings.Networks}}}',
                container,
            )
            network = json.loads(inspected.stdout)
            network["networks"] = sorted(network["networks"] or {})
            receipt["checks"], receipt["verdict"] = evaluate(
                json.loads(ran.stdout), network, listener.accepted
            )
        except (ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
            # A probe that did not finish or report proves nothing either way.
            receipt.update(verdict="undecided", error=type(error).__name__)
        finally:
            # By the exact name created here, so an unreadable create reply leaves nothing.
            removed = _remove(run, name)
    receipt["container"] = {"id": container, "name": name, "removed": removed}
    if not removed:
        receipt["action_needed"] = f"remove the container {name} by hand"
        if receipt["verdict"] == "pass":
            receipt["verdict"] = "undecided"
    receipt["finished_at"] = datetime.now(UTC).isoformat()
    return receipt


def _started(run, container):
    """Whether the container ran. A start was requested, so only Docker's own answer says no."""
    try:
        state = run("inspect", "--format", "{{.State.StartedAt}}", container)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return state.stdout.strip() != NEVER_STARTED


def _remove(run, name):
    try:
        return run("rm", "--force", name).returncode == 0
    except (CheckRefused, OSError, subprocess.TimeoutExpired):
        return False


def write_receipt(path, receipt):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as target:
        json.dump(receipt, target, indent=2, sort_keys=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--image", required=True, help="local image with python3, name@sha256:...")
    parser.add_argument(
        "--execute", "--run-live", action="store_true", help="use local Docker (default: dry run)"
    )
    parser.add_argument("--lan-address", action="append", default=[], help="also try this address")
    parser.add_argument("--receipt", type=Path, help="write the receipt to this new file (0600)")
    args = parser.parse_args(argv)
    lan = [*LAN_ADDRESSES, *args.lan_address]
    try:
        if not IMAGE.fullmatch(args.image):
            raise CheckRefused("--image must be pinned as name@sha256:<64 hex>")
        if args.receipt is not None and args.receipt.exists():
            raise CheckRefused("--receipt must name a new file")
        if not args.execute:
            receipt = base_receipt(args.image, lan)
            print("dry run: no Docker command was run", file=sys.stderr)
        elif shutil.which("docker") is None:
            raise CheckRefused("the docker CLI is not installed")
        else:
            receipt = execute(args.image, lan)
    except CheckRefused as error:
        print(f"network-none check refused: {error}", file=sys.stderr)
        return 2
    if args.receipt is not None:
        write_receipt(args.receipt, receipt)
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0 if receipt["verdict"] in {"not_run", "pass"} else 1


if __name__ == "__main__":
    sys.exit(main())
