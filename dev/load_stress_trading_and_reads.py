"""Local integration and load-stress harness for the Trading diagnostics and the read surfaces.

It creates synthetic instances in a temporary directory, starts a real control server and the
real Remote Web server on free loopback ports, seeds them, sends concurrent reads as the owner
and as an enrolled person, and checks invariants. Everything is synthetic and paper-only. The
harness refuses any URL that is not on 127.0.0.1 and starts no runner, provider or connector.

Scenario A has 6 contestants with 40 paper days each. Scenario B has 10 contestants with 60 days
each, some 75 MiB of day files. One answer reads up to 58 MiB of them, as it skips files behind a
missing or damaged day, and must not reach its limit. The scenario includes pending, abandoned,
missing and damaged days. The server's cache holds compact records of verified paper days without
the forecasts, not the day files, and the records of either scenario fit in it.

The exit status is 0 when every invariant holds, 1 when one fails (the results are still
written) and 2 when the harness itself could not finish.

Usage::

    .venv/bin/python dev/load_stress_trading_and_reads.py --quick
    .venv/bin/python dev/load_stress_trading_and_reads.py --scenario both --out results.json

See ``docs/load-stress-harness.md`` for what is measured and how to read it.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import math
import os
import platform
import random
import re
import resource
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SOURCES = [ROOT / "src", *sorted(ROOT.glob("packages/*/src"))]
for _source in reversed(SOURCES):
    if str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

import httpx  # noqa: E402

EXPECTED_SCHEMA = 107
RSS_LIMIT_MIB = 1536.0
COLD_BATCH = 2  # cold samples whose servers run at the same time
START_ATTEMPTS = 4  # for a cold sample whose port another program took
OWNER_LABEL = {"X-Tessera-Automation": "desktop-owner"}
DESTINATION = "planner.local"
CSRF_HEADER = "X-Tessera-Web-CSRF"
MIB = 1024 * 1024

# Distinctive limits, so that a copy of one in an enrolled person's answer is recognized.
PLAN_GROSS, PLAN_NAME_CAP = 0.7313, 0.0577
DAY_GROSS, DAY_NAME_CAP = 0.9137, 0.0619
ABANDON_REASON = "synthetic operator note: the simulated feed stopped"

TRADING = {
    "summary": "/trading/summary",
    "risk-limits": "/trading/diagnostics/risk-limits",
    "policy-history": "/trading/diagnostics/policy-history",
    "exposure": "/trading/diagnostics/exposure",
    "order-health": "/trading/diagnostics/order-health",
    "performance": "/trading/diagnostics/performance",
    "contestants": "/trading/diagnostics/contestants",
}
# The fields that docs/trading-api-and-mcp.md reserves for the instance owner. Lists are [].
_ROW = "latest_paper_season.contestants[]."
_BOOK = "latest_paper_season.books[]."
OWNER_ONLY = {
    "summary": (),
    "risk-limits": ("guardrails.", "policy."),
    "policy-history": ("policy.", "history."),
    "exposure": (_BOOK + "max_gross", _BOOK + "max_position_weight", _BOOK + "record_digest"),
    "order-health": (_ROW + "recent_abandoned[].", _ROW + "record_digest"),
    "performance": (_ROW + "record_digest",),
    "contestants": (_ROW + "record_digest",),
}

CONTROL_CHILD = """
import sys
from pathlib import Path
import uvicorn
from tessera_control.api import create_app
from tessera_control.research_modules import configure_modules
state = Path(sys.argv[1])
configure_modules(database_path=state / "tessera.sqlite3")  # as the serve command does
uvicorn.run(create_app(state), host="127.0.0.1", port=int(sys.argv[2]),
            access_log=False)
"""


class HarnessError(Exception):
    """The harness could not do its work. This is not a failed invariant."""


class PortTaken(HarnessError):
    """Another program took the port before the server could bind it."""


def say(text: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {text}", flush=True)


def sealed(body: dict[str, Any]) -> tuple[bytes, str]:
    """A paper-day file as the strategy package writes it, and the digest in it."""

    def canonical(value: Any) -> bytes:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return text.encode("ascii")

    digest = hashlib.sha256(canonical(body)).hexdigest()
    return canonical({**body, "record_digest": digest}) + b"\n", digest


# -- processes -------------------------------------------------------------------------------


# Below Linux's default range for outgoing connections (from 32768), so that no client connection
# takes a port between its choice and the server's bind. Shuffled, as another harness may run.
_PORTS = iter(random.sample(range(20000, 32000), 12000))


def free_port() -> int:
    """A port that nothing uses now and that this process has not handed out before."""
    for port in _PORTS:
        with socket.socket() as probe, contextlib.suppress(OSError):
            probe.bind(("127.0.0.1", port))
            return port
    raise HarnessError("No free port is left.")


def process_tree(pid: int) -> list[int]:
    found = [pid]
    for parent in found:
        for listing in Path(f"/proc/{parent}/task").glob("*/children"):
            with contextlib.suppress(OSError):
                found += [int(child) for child in listing.read_text().split()]
    return found


def rss_mib(pid: int) -> float:
    """Resident memory of a process and its children. Shared pages count once for each."""
    total = 0
    for one in process_tree(pid):
        with contextlib.suppress(OSError, ValueError):
            for line in Path(f"/proc/{one}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1])
    return total / 1024


def usage(pid: int) -> tuple[float, int]:
    """``(CPU seconds, bytes that read calls returned)``. The bytes include cached pages."""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    cpu = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    counters = dict(
        line.split(": ") for line in Path(f"/proc/{pid}/io").read_text().strip().splitlines()
    )
    return cpu, int(counters["rchar"])


# Every server process that runs now, by process ID: for the memory samples and the final cleanup.
RUNNING: dict[int, Server] = {}


class Server:
    """One real server process with its log file."""

    def __init__(self, name: str, command: list[str], port: int, ready: str, env: dict, log: Path):
        self.name, self.command, self.port, self.ready = name, command, port, ready
        self.env, self.log = env, log
        self.process: subprocess.Popen | None = None
        self.exits: list[int] = []
        self.forced_stops = self.starts = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def pid(self) -> int:
        assert self.process is not None
        return self.process.pid

    def start(self) -> float:
        began = time.perf_counter()
        with self.log.open("ab") as log:
            written = log.tell()
            self.process = subprocess.Popen(
                self.command, cwd=self.log.parent, env=self.env, stdout=log, stderr=log,
                stdin=subprocess.DEVNULL,
            )  # fmt: skip
        RUNNING[self.process.pid] = self
        self.starts += 1
        while time.perf_counter() - began < 90:
            if self.process.poll() is not None:
                tail = self.log.read_bytes()[written:].decode(errors="replace")[-3000:]
                kind = PortTaken if "address already in use" in tail else HarnessError
                raise kind(f"The {self.name} server stopped while starting:\n{tail}")
            with contextlib.suppress(httpx.TransportError):
                if httpx.get(self.url + self.ready, timeout=5).status_code == 200:
                    return time.perf_counter() - began
            time.sleep(0.05)
        raise HarnessError(f"The {self.name} server was not ready in 90 seconds.")

    def stop(self) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                self.forced_stops += 1
                self.process.kill()
                self.process.wait(10)
        self.exits.append(self.process.returncode)
        RUNNING.pop(self.process.pid, None)
        self.process = None


def write_site(site: Path) -> int:
    """``dist-info`` folders for the packages in this checkout, as an install would leave them.
    Without them the server cannot discover the optional modules."""
    count = 0
    for source in sorted(ROOT.glob("packages/*/pyproject.toml")):
        project = tomllib.loads(source.read_text(encoding="utf-8"))["project"]
        info = site / f"{project['name'].replace('-', '_')}-{project['version']}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {project['name']}\nVersion: {project['version']}\n"
        )
        lines = []
        for group, entries in project.get("entry-points", {}).items():
            lines += [f"[{group}]", *(f"{name} = {value}" for name, value in entries.items())]
        (info / "entry_points.txt").write_text("\n".join(lines) + "\n")
        count += 1
    return count


# -- the synthetic paper season --------------------------------------------------------------


@dataclass(frozen=True)
class Shape:
    """What one scenario's paper season holds."""

    name: str
    contestants: int
    days: int
    forecast_rows: int  # sets the size of a day file
    edges: bool


SHAPES = {
    "A": Shape("A", contestants=6, days=40, forecast_rows=1000, edges=False),
    "B": Shape("B", contestants=10, days=60, forecast_rows=2700, edges=True),
}


def weekdays(first: date, count: int) -> list[str]:
    found: list[str] = []
    while len(found) < count:
        if first.weekday() < 5:
            found.append(first.isoformat())
        first += timedelta(days=1)
    return found


def edge_of(shape: Shape, contestant: int, day: int) -> str | None:
    """How a day (both numbers from 1) differs from a completed one, or None."""
    if not shape.edges:
        return None
    last = shape.days
    return {
        (6, last): "pending",
        (7, last // 2): "abandoned",
        (7, last): "abandoned",
        (8, last - 1): "missing",
        (8, last): "missing",
        (9, last): "damaged",
        (10, last - 19): "damaged",
    }.get((contestant, day))


def expected_states(shape: Shape) -> dict[str, dict[str, str]]:
    """What the contracts say each contestant's state is, for each diagnostic."""
    labels = [f"contestant-{n:02d}" for n in range(1, shape.contestants + 1)]
    plain = {
        "contestants": dict.fromkeys(labels, "active"),
        "performance": dict.fromkeys(labels, "recorded"),
        "exposure": dict.fromkeys(labels, "recorded"),
        "order-health": dict.fromkeys(labels, "recorded"),
    }
    if shape.edges:
        plain["contestants"] |= {
            labels[5]: "waiting_on_paper_day",
            labels[6]: "abandoned",
            labels[7]: "day_missing",
            labels[8]: "damaged",
            labels[9]: "damaged",
        }
        plain["performance"] |= {
            labels[7]: "day_missing",
            labels[8]: "damaged",
            labels[9]: "damaged",
        }
        # Exposure reads the newest day only, and order health the newest 30.
        plain["exposure"] |= {labels[8]: "damaged"}
        plain["order-health"] |= {labels[8]: "damaged", labels[9]: "damaged"}
    return plain


def build_season(root: Path, shape: Shape) -> dict[str, Any]:
    """A started paper season: its ledger through the tournament package, and its day files."""
    from tessera_trading_tournament.commitments import commit_forecast, forecast_bytes
    from tessera_trading_tournament.daily_scores import score_day
    from tessera_trading_tournament.freeze import register_contestant
    from tessera_trading_tournament.gate_card import GateCard
    from tessera_trading_tournament.season_ledger import SeasonLedger

    season_id = f"synthetic-{shape.name.lower()}"
    dates = weekdays(date(2026, 1, 5), shape.days + 1)
    sessions = dates[:-1]
    names = [f"SYN{n:03d}" for n in range(40)]
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    card = GateCard(
        question="Does the synthetic primary beat the synthetic comparator?",
        universe="synthetic-40",
        a_comparator="contestant-01",
        daily_statistic="rank_ic",
        test="one_sided_hac_pocock",
        look_sizes=(250, 500),
        clip_level=4.0,
        clip_scale=0.1,
        minimum_detectable_edge=0.01,
        alpha_slice=0.05,
        mid_test_event_rules="None change the test.",
        void_day_rule="A failed shared data check voids the day.",
        what_a_pass_would_not_show="Anything about a real market. The data is synthetic.",
        provenance="replay",
        primary_comparison="contestant-02",
    )
    counts: Counter[str] = Counter()
    digests: list[str] = []
    sizes: list[int] = []
    with SeasonLedger.create(
        root,
        season_id,
        gate_card=card,
        universe=names,
        schedule=[{"trading_date": d, "cutoff": f"{d}T14:00:00+00:00"} for d in sessions],
        clock=lambda: now[0],
    ) as ledger:
        ledger.start(card)
        idents = [
            register_contestant(
                ledger, f"contestant-{n:02d}", {"model": "synthetic", "seed": n}
            )["contestant_id"]
            for n in range(1, shape.contestants + 1)
        ]  # fmt: skip
        previous: dict[str, str | None] = dict.fromkeys(idents)
        for number, session in enumerate(sessions, 1):
            now[0] = datetime.fromisoformat(f"{session}T13:00:00+00:00")
            fill = dates[number]
            for who, ident in enumerate(idents, 1):
                signal_of = [
                    round(math.sin(n * who + number) + n / 20 * (who % 3), 6)
                    for n in range(len(names))
                ]
                rows = [
                    {"name": n, "forecast": v} for n, v in zip(names, signal_of, strict=True)
                ]  # fmt: skip
                commit_forecast(ledger, ident, session, forecast_bytes(rows), universe=names)
                folder = root / "tournament" / season_id / "paper-days" / ident
                folder.mkdir(parents=True, exist_ok=True)
                edge = edge_of(shape, who, number)
                counts[edge or "completed"] += 1
                if edge == "missing":
                    continue
                if edge == "pending":
                    (folder / f"{session}.pending.json").write_text("{}\n")
                    continue
                if edge == "abandoned":
                    content, digest = sealed(_abandoned(season_id, ident, session))
                    (folder / f"{session}.abandoned.json").write_bytes(content)
                    digests.append(digest)
                    sizes.append(len(content))
                    continue
                few = shape.edges and who == shape.contestants
                body = _paper_day(
                    season_id, ident, session, fill, previous[ident], names, who, number,
                    shape.forecast_rows // (10 if few else 1),
                )  # fmt: skip
                content, digest = sealed(body)
                previous[ident] = digest
                if edge == "damaged":  # one changed digit: still JSON, no longer what it says
                    content = content.replace(b'"starting_cash":100000.0', b'"starting_cash":1.0')
                else:
                    digests.append(digest)
                (folder / f"{session}.json").write_bytes(content)
                sizes.append(len(content))
            now[0] = datetime.fromisoformat(f"{session}T21:00:00+00:00")
            outcomes = [
                {"name": n, "outcome": round(math.cos(i + number), 6)}
                for i, n in enumerate(names)
            ]  # fmt: skip
            ledger.add_outcome(session, forecast_bytes(outcomes))
            score_day(ledger, session)
    return {
        "season_id": season_id,
        "contestant_ids": idents,
        "record_digests": digests,
        "counts": {
            "contestants": shape.contestants,
            "paper_days_each": shape.days,
            "contestant_days": shape.contestants * shape.days,
            "day_files_on_disk": sum(counts.values()) - counts["missing"],
            "day_file_bytes": sum(sizes),
            "largest_day_file_bytes": max(sizes),
            **{f"{kind}_days": counts[kind] for kind in
               ("completed", "pending", "abandoned", "missing", "damaged")},
        },
    }  # fmt: skip


def _abandoned(season_id: str, ident: str, session: str) -> dict[str, Any]:
    return {
        "format": "tessera-trading-strategy-paper-day-abandoned-v1",
        "status": "abandoned",
        "mode": "paper",
        "season_id": season_id,
        "contestant_id": ident,
        "session": session,
        "inputs": None,
        "reason": ABANDON_REASON,
    }


def _paper_day(
    season_id: str, ident: str, session: str, fill: str, previous: str | None,
    names: list[str], who: int, number: int, forecast_rows: int,
) -> dict[str, Any]:  # fmt: skip
    held = {name: float(10 + (i * who + number) % 90) for i, name in enumerate(names[:30])}
    marks = {n: round(20 + 5 * math.sin(i + number / 7), 4) for i, n in enumerate(names[:30])}
    orders = []
    for i, name in enumerate(names[:24]):
        quantity = float(1 + (i + number) % 9)
        filled = 0.0 if i % 11 == 10 else quantity / 2 if i % 7 == 6 else quantity
        order = {
            "order_id": f"{session}-{who:02d}-{i:03d}",
            "plan_id": f"{session}-{who:02d}",
            "name": name,
            "side": "sell" if i % 3 == 0 else "buy",
            "quantity": quantity,
            "filled_quantity": filled,
            "source": "paper_simulated",
        }
        orders.append({**order, "fill_price": marks[name]} if filled else order)
    forecast = [
        {"name": f"SYN{i:04d}", "forecast": round(math.sin(i * who + number), 6), "rank": i}
        for i in range(forecast_rows)
    ]
    trimmed = number % 10 == 0
    guard = {"trimmed": trimmed, "interventions": [{"rule": "max_gross"}] if trimmed else []}
    return {
        "format": "tessera-trading-strategy-paper-day-v1",
        "status": "completed",
        "mode": "paper",
        "synthetic": True,
        "season_id": season_id,
        "contestant_id": ident,
        "session": session,
        "fill_session": fill,
        "previous_record": previous,
        "inputs": {
            "settings": {
                "guard_limits": {"max_gross": DAY_GROSS, "max_position_weight": DAY_NAME_CAP},
                "starting_cash": 100000.0,
            }
        },
        "stages": [
            {"stage": "forecast", "output": {"rows": forecast}},
            {"stage": "guard", "output": guard},
            {"stage": "paper_fill", "output": {"execution": {"orders": orders}}},
            {"stage": "reconcile", "output": {"orders": len(orders)}},
        ],
        "book_after": {
            "session": fill,
            "positions": held,
            "cash": round(60000 + 900 * math.sin(number / 5 + who), 2),
            "marks": marks,
        },
    }


# -- seeding an instance ---------------------------------------------------------------------


@dataclass(frozen=True)
class Amounts:
    """How many records to seed in one instance."""

    agents: int = 12
    memories: int = 240
    contexts: int = 60
    withdrawn: int = 12
    inbox_new: int = 60
    inbox_seen: int = 40
    inbox_snoozed: int = 30
    connectors: int = 5
    approvals: int = 30
    calls: int = 240


class Api:
    """The control API as one caller, for seeding."""

    def __init__(self, url: str, headers: dict[str, str]):
        self.client = httpx.Client(base_url=url, headers=headers, timeout=60)

    def send(self, method: str, path: str, body: Any = None) -> Any:
        headers = {"Idempotency-Key": secrets.token_hex(12)}
        answer = self.client.request(method, path, json=body, headers=headers)
        if answer.status_code not in (200, 201, 202):
            # Never the request: it may hold a credential.
            raise HarnessError(f"{method} {path}: {answer.status_code} {answer.text[:600]}")
        return answer.json()

    def post(self, path: str, body: Any) -> Any:
        return self.send("POST", path, body)

    def get(self, path: str) -> Any:
        return self.send("GET", path)


def ahead(**delta: float) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


@dataclass
class Instance:
    """One scenario's state directory, servers, credentials and seeded identifiers."""

    shape: Shape
    folder: Path
    env: dict[str, str]
    control: Server
    web: Server
    owner_token: str = ""
    person_token: str = ""
    project: str = ""
    churn: str = ""
    host_tokens: list[str] = field(default_factory=list)
    secrets: dict[str, list[str]] = field(default_factory=dict)
    season: dict[str, Any] = field(default_factory=dict)
    seeded: dict[str, dict[str, Any]] = field(default_factory=dict)
    with_web: bool = True

    def start_servers(self) -> None:
        self.control.start()
        if self.with_web:
            self.web.start()

    def stop_servers(self) -> None:
        self.web.stop()
        self.control.stop()

    @property
    def state(self) -> Path:
        return self.folder / "state"

    def record(self, name: str, count: int, method: str, **more: Any) -> None:
        self.seeded[name] = {"count": count, "method": method, **more}


def create_instance(work: Path, shape: Shape, site: Path) -> Instance:
    from tessera_control import research_data_config
    from tessera_control.migrations import LATEST_SCHEMA_VERSION
    from tessera_control.store import initialize_state

    if LATEST_SCHEMA_VERSION != EXPECTED_SCHEMA:
        raise HarnessError(f"The schema is {LATEST_SCHEMA_VERSION}, not {EXPECTED_SCHEMA}.")
    folder = work / f"scenario-{shape.name.lower()}"
    folder.mkdir()
    state = folder / "state"
    initialize_state(state)
    with contextlib.closing(sqlite3.connect(state / "tessera.sqlite3")) as connection:
        version = connection.execute("SELECT schema_version FROM schema_meta").fetchone()[0]
    if version != EXPECTED_SCHEMA:
        raise HarnessError(f"The new state directory has schema {version}.")
    data = folder / "research-data"
    data.mkdir()
    research_data_config.write_private(
        state / "research-data.json", json.dumps({"data_root": str(data), "connectors": {}})
    )
    # No ambient credential or setting of the operator reaches the servers.
    env = {name: os.environ[name] for name in ("PATH", "LANG", "LC_ALL") if name in os.environ}
    home = folder / "home"
    home.mkdir()
    env |= {
        "HOME": str(home),
        "PYTHONPATH": os.pathsep.join([str(site), *map(str, SOURCES)]),
        # Compiled once for all the restarts, and never into the checkout.
        "PYTHONPYCACHEPREFIX": str(work / "pycache"),
    }
    port, web_port = free_port(), free_port()
    control = Server(
        "control", [sys.executable, "-c", CONTROL_CHILD, str(state), str(port)],
        port, "/health/ready", env, folder / "control.log",
    )  # fmt: skip
    web = Server(
        "web",
        [sys.executable, "-m", "tessera_control.web_server", "--host", "127.0.0.1",
         "--port", str(web_port), "--upstream", control.url],
        web_port, "/login", env, folder / "web.log",
    )  # fmt: skip
    made = Instance(shape, folder, env, control, web)
    made.owner_token = (state / "owner.header").read_text().split("Bearer ", 1)[1].strip()
    began = time.perf_counter()
    made.season = build_season(data, shape)
    made.record(
        "trading_paper_season", 1,
        "season ledger through the tournament package; day files written in the strategy "
        "package's sealed format",
        build_seconds=round(time.perf_counter() - began, 1), **made.season["counts"],
    )  # fmt: skip
    return made


def lock_plan(owner: Api, module: str, title: str, extension: dict[str, Any]) -> tuple[str, str]:
    content = {
        "kind": "plan",
        "title": title,
        "question": "Does the synthetic model beat the synthetic null?",
        "universe": "Synthetic names only.",
        "dates": {
            "start": "2004-01-01", "end": "2006-12-31", "test_dates": ["2005-01-03"],
            "look_dates": [],
        },
        "comparison": "model against null",
        "statistic": "mean daily difference",
        "test": "one-sided",
        "mid_test_event_rules": "None change the test.",
        "void_day_rules": "A failed data check voids the day.",
        "evidence_class": "confirmatory",
        "what_a_pass_would_not_show": "Anything about a real market.",
        "metric_categories": ["calibration"],
        "extensions": {module: extension},
        "kill_conditions": [{"metric": "lift_vs_null", "comparison": "le", "threshold": 0}],
    }  # fmt: skip
    made = owner.post("/experiments", {"content": content})
    version = made["version"]
    body = {"expected_content_digest": version["content_digest"]}
    owner.post(f"/experiments/versions/{version['id']}/lock", body)
    return made["id"], version["content_digest"]


def enable_modules(instance: Instance, owner: Api) -> None:
    import tessera_materials
    import tessera_trading

    trading = tessera_trading.example_experiment()
    policy = hashlib.sha256(b"synthetic-policy").hexdigest()
    trading |= {
        "status": "LOCKED",
        "status_note": "Synthetic plan of the load-stress harness.",
        "delisting_policy_ref": {"policy_digest": policy, "accept_assumed": False},
        "sealed_holdout": {
            **trading["sealed_holdout"], "seal_waiver": "Synthetic data: there is nothing to seal.",
        },
        "portfolio": {
            **trading["portfolio"], "gross_exposure": PLAN_GROSS, "single_name_cap": PLAN_NAME_CAP,
        },
    }  # fmt: skip
    plan, digest = lock_plan(owner, "trading", "Synthetic Trading plan", trading)
    instance.secrets["locked Trading plan"] = [plan, digest]

    materials = tessera_materials.example_experiment()
    materials |= {"status": "LOCKED", "status_note": "Synthetic plan of the load-stress harness."}
    materials["cascade"]["spec_digest"] = "1" * 64
    materials["hazard_screen"]["policy_digest"] = "2" * 64
    materials["reference_set"]["digest"] = "3" * 64
    materials["sibling_packages"]["tessera-materials-structures"]["digest"] = "4" * 64
    materials["sealed_holdout"] |= {
        "snapshot": {"snapshot_id": "snap_example", "digest": "5" * 64},
        "claim_scope": "materials-example",
    }
    other, other_digest = lock_plan(owner, "materials", "Synthetic Materials plan", materials)
    configs = {
        "tessera.trading": {"experiment_ref": f"{plan}@{digest}"},
        "tessera.materials": {
            "experiment_ref": f"{other}@{other_digest}",
            "hazard_screen_policy": materials["hazard_screen"],
            "reference_set": materials["reference_set"],
        },
        "tessera.robotics": {"mode": "data_only"},
        "tessera.worldsim": {},
    }
    for module, config in configs.items():
        proposal = owner.post(f"/modules/{module}/enable", {"config": config})
        body = {"expected_proposal_digest": proposal["proposal_digest"]}
        owner.post(f"/modules/proposals/{proposal['id']}/approve", body)
    instance.record(
        "modules_enabled", len(configs), "API: propose, then approve as the owner",
        modules=sorted(configs),
    )  # fmt: skip


def seed_projects(instance: Instance, owner: Api) -> list[str]:
    """Projects with their modules. The servers must have restarted after the modules were
    enabled, as a module's routes are mounted at start."""
    wanted = {
        "Synthetic all modules": ("trading", "materials", "robotics", "worldsim"),
        "Synthetic trading": ("trading",),
        "Synthetic materials": ("materials",),
        "Synthetic robotics": ("robotics", "worldsim"),
        "Synthetic writes": (),
    }
    made, active = [], 0
    for name, modules in wanted.items():
        made.append(owner.post("/projects", {"name": name})["id"])
        for module in modules:
            owner.post(f"/projects/{made[-1]}/modules/tessera.{module}/activate", {})
            active += 1
    instance.project, instance.churn = made[0], made[-1]
    instance.record("projects", len(made), "API", module_activations=active)
    return made


def agent_credential(owner: Api, project: str, actions: list[str]) -> tuple[str, dict[str, Any]]:
    token = secrets.token_urlsafe(48)
    body = {
        "token": token,
        "kind": "agent",
        "audience": "control",
        "project_id": project,
        "expires_at": ahead(hours=12),
        "external_agent": {"actions": actions, "destination": DESTINATION},
    }
    return token, owner.post("/credentials", body)


def agent_api(instance: Instance, token: str) -> Api:
    headers = {"Authorization": f"Bearer {token}", "X-Agent-Destination": DESTINATION}
    return Api(instance.control.url, headers)


def seed_records(instance: Instance, owner: Api, projects: list[str], amounts: Amounts) -> None:
    """The people, agents, memory, shared context and inbox, all through the API."""
    instance.person_token = secrets.token_urlsafe(48)
    person = {"token": instance.person_token, "label": "Synthetic person"}
    owner.post("/people", {**person, "expires_at": ahead(days=2)})
    instance.record("enrolled_people", 1, "API", note="beside the one instance owner")

    science = projects[:4]
    hosts: list[tuple[str, str, Api, dict[str, Any]]] = []
    for number in range(amounts.agents):
        project = science[0] if number % 2 == 0 else science[1 + number // 2 % 3]
        token, credential = agent_credential(owner, project, ["loop:pause", "context:read"])
        host = agent_api(instance, token)
        name = f"synthetic-agent-{number + 1:02d}"
        state = ("running", "idle", "waiting_owner")[number % 3]
        status = {"state": state, "open_runs": [f"run-{number}"]}
        host.post(f"/projects/{project}/agents/{name}/reports", {"status": status})
        hosts.append((project, name, host, credential))
        instance.host_tokens.append(token)
    instance.record("hosted_agents", len(hosts), "API: one credential and one report each")

    kinds = ("fact", "lesson", "hypothesis")
    for number in range(amounts.memories):
        project, name, host, _ = hosts[number % len(hosts)]
        host.post(
            f"/projects/{project}/memory-records",
            {"kind": kinds[number % 3], "title": f"Synthetic note {number}",
             "body": f"Synthetic observation {number}. " + "It decides nothing. " * 20,
             "tags": ["synthetic", f"group-{number % 7}"], "author_agent": name,
             "run_id": f"run-{number % len(hosts)}"},
        )  # fmt: skip
    instance.record("memory_records", amounts.memories, "API, as the hosting agents")

    for number in range(amounts.contexts):
        project, _, _, credential = hosts[number % len(hosts)]
        owner.post(
            f"/projects/{project}/agent-contexts",
            {"credential_id": credential["credential_id"], "destination": DESTINATION,
             "title": f"Synthetic context {number}", "body": "Synthetic shared text. " * 60,
             "classification": "project", "disclosure_approved": True},
        )  # fmt: skip

    total = amounts.inbox_new + amounts.inbox_seen + amounts.inbox_snoozed
    for number in range(total):
        project = science[0] if number % 2 == 0 else science[1 + number // 2 % 3]
        owner.post(
            f"/projects/{project}/owner-decision-requests",
            {"subject_kind": "note", "subject_id": f"synthetic-{number}",
             "subject_digest": hashlib.sha256(str(number).encode()).hexdigest(),
             "title": f"Synthetic escalation {number}", "question": "Proceed?",
             "risk": ("low", "medium", "high")[number % 3]},
        )  # fmt: skip
    items, cursor = [], ""
    while len(items) < total:
        page = owner.get(f"/inbox?limit=100&include_snoozed=true{cursor}")
        items += [i for i in page["items"] if i["kind"] == "decision_request"]
        if not page.get("next_cursor"):
            break
        cursor = f"&cursor={page['next_cursor']}"
    if len(items) != total:
        raise HarnessError(f"The inbox lists {len(items)} of {total} escalations.")
    seen = items[: amounts.inbox_seen]
    for item in seen:
        owner.post(f"/inbox/{item['item_id']}/acknowledge", {})
    for item in items[len(seen) : len(seen) + amounts.inbox_snoozed]:
        owner.post(f"/inbox/{item['item_id']}/snooze", {"snoozed_until": ahead(days=2)})
    instance.record(
        "owner_inbox_escalations", total, "API: owner decision requests, then marks",
        new=amounts.inbox_new, seen=amounts.inbox_seen, snoozed=amounts.inbox_snoozed,
    )  # fmt: skip


def released_artifact(instance: Instance, project: str) -> dict[str, Any]:
    """A released artifact manifest. It takes the stores' whole path of one finished worker
    lease, recorded in process: no worker runs and nothing is executed."""
    from tessera_control.artifact_custody import ArtifactCustodyStore
    from tessera_control.artifact_dispositions import ArtifactDispositionStore
    from tessera_control.artifact_manifests import ArtifactManifestStore
    from tessera_control.artifacts import ArtifactStore
    from tessera_control.execution import ExecutionStore
    from tessera_control.project_artifact_store import ProjectArtifactStore
    from tessera_control.snapshot_releases import SnapshotReleaseStore
    from tessera_control.snapshots import SnapshotStore
    from tessera_control.store import (
        Store,
        _connected,
        _token_hash,
        _utc_string,
        canonical_digest,
    )
    from tessera_control.workspace import capture_workspace, inventory_digest

    state, store = instance.state, Store(instance.state)
    owner = store.authenticate(instance.owner_token)

    def send(function: Callable, *subject: Any, body: dict[str, Any]) -> Any:
        return function(*subject, secrets.token_hex(8), canonical_digest(body), body)[1]

    now = datetime.now(UTC)
    token, created = secrets.token_urlsafe(48), _utc_string(now)
    with _connected(state / "tessera.sqlite3") as connection:
        connection.execute(
            "INSERT INTO principals (id, org_id, role, token_hash, revoked_at, created_at) "
            "VALUES ('synthetic-worker', ?, 'agent', ?, NULL, ?)",
            (owner["org_id"], _token_hash(token), created),
        )
        connection.execute(
            "INSERT INTO credentials (id, principal_id, kind, audience, project_id, parent_id, "
            "expires_at, revoked_at, created_at, created_by_principal_id) VALUES "
            "('synthetic-worker-credential', 'synthetic-worker', 'worker', 'worker', ?, ?, ?, "
            "NULL, ?, ?)",
            (project, owner["credential_id"], _utc_string(now + timedelta(hours=12)), created,
             owner["id"]),
        )  # fmt: skip
        connection.execute(
            "INSERT INTO worker_registry (id, org_id, project_id, worker_principal_id, "
            "credential_id, approved_build_identifier, approved_build_digest, trust_class, "
            "region, lifecycle_state, revision, registered_at, heartbeat_at, last_seen_at, "
            "retired_at, retired_by_principal_id) VALUES ('synthetic-worker-entry', ?, ?, "
            "'synthetic-worker', 'synthetic-worker-credential', 'synthetic-test-worker', ?, "
            "'test', 'local', 'ready', 1, ?, ?, ?, NULL, NULL)",
            (owner["org_id"], project, "a" * 64, created, created, created),
        )
    worker = store.authenticate_worker(token)

    source = instance.folder / "workspace"
    source.mkdir()
    (source / "input.txt").write_bytes(b"synthetic input")
    capture = capture_workspace(source.absolute())
    digest = inventory_digest(capture.inventory)
    snapshot = SnapshotStore(state).adopt_snapshot(owner, project, "snapshot", digest, capture)[1]
    release = {
        "expected_digest": digest,
        "worker_principal_id": worker["id"],
        "classification": "public",
        "permits_worker_transfer": True,
        "rationale": "Synthetic input.",
        "expires_at": ahead(minutes=30),
    }
    send(SnapshotReleaseStore(state).release_snapshot, owner, snapshot["id"], body=release)
    plan = {
        "title": "Synthetic task",
        "purpose": "Give the harness one released artifact.",
        "budget_cents": 100,
        "max_duration_seconds": 60,
    }
    task = send(store.create_task, owner, project, body=plan)
    spec = {
        "argv": ["python", "-c", "pass"],
        "input_snapshot_digest": digest,
        "pinned_skill_digests": [],
        "output_paths": ["result.txt"],
        "profile": "local-cpu",
        "network_enabled": False,
        "max_output_bytes": 1024,
    }
    revision = {"expected_revision": task["revision"], **plan, "execution_spec": spec}
    task = send(store.revise_task_plan, owner, task["id"], body=revision)
    approval = canonical_digest({"expected_revision": task["revision"]})
    task = store.approve_task(
        owner, task["id"], "approve", approval, task["revision"], task["current_plan_digest"]
    )[1]
    execution = ExecutionStore(state)
    limits = {
        "expected_revision": 0,
        "currency": "USD",
        "monetary_limit_cents": 100,
        "max_concurrency": 1,
    }
    send(execution.configure_project_execution, owner, project, body=limits)
    terms = {
        "task_id": task["id"],
        "expected_task_revision": task["revision"],
        "expected_plan_digest": task["current_plan_digest"],
        "worker_principal_id": worker["id"],
        "snapshot_id": snapshot["id"],
        "pinned_image": "python@sha256:" + "a" * 64,
        "expires_at": ahead(minutes=20),
        "max_exposure_cents": 60,
        "currency": "USD",
        "acknowledges_unmeasured_infrastructure": True,
    }
    grant = send(execution.issue_execution_grant, owner, project, body=terms)
    lease = execution.acquire_execution_lease(worker, grant["id"], "lease", "lease")[1]
    operation = hashlib.sha256(f"tessera-cpu-v1:{lease['id']}".encode()).hexdigest()[:32]
    content = b"synthetic output"
    upload = {
        "expected_epoch": lease["epoch"],
        "operation_id": operation,
        "relative_path": "result.txt",
        "sha256": hashlib.sha256(content).hexdigest(),
        "content_base64": base64.b64encode(content).decode(),
    }
    artifact = send(ArtifactStore(state).upload_artifact, worker, lease["id"], body=upload)
    named = {"expected_epoch": lease["epoch"], "operation_id": operation}
    placed = {name: artifact[name] for name in ("id", "sha256", "size")}
    send(
        ProjectArtifactStore(state).commit_project_artifacts, worker, lease["id"],
        body={**named, "artifacts": [placed]},
    )  # fmt: skip
    manifest = send(
        ArtifactManifestStore(state).create_manifest, worker, lease["id"],
        body={**named, "artifacts": [{**placed, "relative_path": "result.txt"}]},
    )  # fmt: skip
    expected = {"expected_manifest_digest": manifest["manifest_digest"], "expected_revision": 0}
    send(
        ArtifactDispositionStore(state).record_disposition, owner, manifest["id"],
        body={**expected, "disposition": "retain_quarantined", "rationale": "Synthetic."},
    )  # fmt: skip
    custody = ArtifactCustodyStore(state)
    send(
        custody.record_release, owner, manifest["id"],
        body={**expected, "action": "release", "rationale": "Synthetic."},
    )  # fmt: skip

    def revoke() -> None:
        body = {**expected, "expected_revision": 1, "action": "revoke", "rationale": "Synthetic."}
        send(custody.record_release, owner, manifest["id"], body=body)

    return {"manifest": manifest, "artifact": artifact, "revoke": revoke}


def seed_withdrawn(instance: Instance, owner: Api, amounts: Amounts) -> None:
    """Shared context files of a retained output, withdrawn by revoking the output's release."""
    found = released_artifact(instance, instance.project)
    body = {
        "destination": DESTINATION,
        "classification": "project",
        "disclosure_approved": True,
        "manifest_id": found["manifest"]["id"],
        "artifact_id": found["artifact"]["id"],
        "expected_manifest_digest": found["manifest"]["manifest_digest"],
        "max_bytes": 1024,
    }
    path = f"/projects/{instance.project}/agent-artifact-contexts"
    for number in range(amounts.withdrawn):
        _, credential = agent_credential(owner, instance.project, ["context:read"])
        named = {"credential_id": credential["credential_id"], "title": f"Withdrawn {number}"}
        owner.post(path, {**body, **named})
    listing = f"/projects/{instance.project}/agent-contexts?limit=200"
    before = len(owner.get(listing)["contexts"])
    found["revoke"]()
    withdrawn = before - len(owner.get(listing)["contexts"])
    instance.record(
        "agent_contexts", amounts.contexts + amounts.withdrawn,
        "API; for the withdrawn ones the released artifact and the revocation were recorded "
        "through the storage classes, as no worker runs here",
        live=amounts.contexts, withdrawn=withdrawn,
    )  # fmt: skip


def seed_mcp(instance: Instance, owner_api: Api, amounts: Amounts) -> None:
    """Connectors, connections, grants, approvals and calls through the hub's storage class. No
    broker runs, no connector is contacted and no secret exists: only its metadata is stored."""
    from tessera_control.mcp_connector_store import McpConnectorStore
    from tessera_control.store import Store
    from tessera_mcp_broker.snapshot import build_snapshot

    store, project = McpConnectorStore(instance.state), instance.project
    auth = Store(instance.state)
    owner = auth.authenticate(instance.owner_token)
    person = auth.authenticate(instance.person_token)
    agents = []
    for _ in range(3):
        token, _credential = agent_credential(owner_api, project, ["mcp_tools"])
        agents.append({**auth.authenticate(token), "agent_destination": DESTINATION})
    host = "mcp.chat.example"

    def key() -> str:
        return secrets.token_hex(8)

    grants: list[tuple[dict[str, Any], dict[str, Any], dict[str, str], dict[str, str]]] = []
    counts: Counter[str] = Counter()
    pinned: dict[str, dict[str, str]] = {}
    for number in range(amounts.connectors):
        personal = number == amounts.connectors - 1
        body = (
            {"kind": "catalog", "catalog_key": "slack", "auth_mode": "static_token"}
            if personal
            else {"kind": "custom", "auth_mode": "static_token", "slug": f"chat{number}",
                  "display_name": f"Synthetic chat {number}",
                  "endpoint_url": f"https://{host}/mcp", "egress_hosts": [f"{host}:443"]}
        )  # fmt: skip
        made = store.create_connector(owner, key(), body)[1]
        ident = made["connector_id"]
        admission = {"expected_row_version": made["row_version"],
                     "admission_digest": made["current_admission_digest"]}  # fmt: skip
        made = store.admit_connector(owner, ident, key(), admission)[1]
        read, post = ("list_channels", "post_message") if personal else ("read", "post")
        schema = {"type": "object", "properties": {"text": {"type": "string"}}}
        document = build_snapshot(
            connector_id=ident,
            connector=made["slug"],
            server_info={"name": "chat", "version": "1"},
            protocol_version="2025-06-18",
            tls_host_set=[entry["host"] for entry in made["egress_policy"]],
            tools=[{"name": n, "description": "Synthetic.", "inputSchema": schema}
                   for n in (read, post)],
        ).as_dict()  # fmt: skip
        snapshot = store.record_snapshot(owner, ident, key(), document)[1]
        decision = {"decision": "approve",
                    "expected_catalog_sha256": snapshot["upstream_catalog_sha256"]}  # fmt: skip
        store.review_snapshot(owner, ident, snapshot["snapshot_id"], key(), decision)
        for tool, effect in ((read, "read_only"), (post, "write_external")):
            policy = {"snapshot_id": snapshot["snapshot_id"], "upstream_name": tool,
                      "confirm_loosening": True, "effect_class": effect}  # fmt: skip
            store.set_tool_policy(owner, ident, key(), policy)
        policies = store.list_tool_policies(owner, ident)["tool_policies"]
        pins = {
            row["exposed_name"]: {k: row[k] for k in ("snapshot_id", "tool_sha256")}
            for row in policies
        }
        names = {"read": next(n for n in pins if n.endswith(read)),
                 "post": next(n for n in pins if n.endswith(post))}  # fmt: skip
        holder = person if personal else owner
        link = {"connector_id": ident, "external_account_label": "synthetic@chat",
                "principal_kind": "user_delegated" if personal else "service_account",
                "secret": {"secret_version": 1, "kek_id": "synthetic",
                           "secret_blob_sha256": "a" * 64}}  # fmt: skip
        connection = store.create_connection(holder, key(), link)[1]
        expected = {"expected_account_label": "synthetic@chat"}
        connection = store.confirm_connection(
            holder, connection["connection_id"], key(), expected
        )[1]  # fmt: skip
        for agent in agents[: 1 if personal else 2]:
            terms = {"agent_principal_id": agent["id"],
                     "connection_id": connection["connection_id"],
                     "tool_names": list(names.values()), "max_effect_class": "write_external",
                     "max_calls_per_day": 1000, "expires_at": ahead(days=5)}  # fmt: skip
            grant = store.create_grant(holder, project, key(), terms)[1]
            # A call on a person's own connection names that person.
            present = {"on_behalf_of_principal_id": person["id"]} if personal else {}
            grants.append((grant, agent, names, present))
            counts["grants"] += 1
        for name in names.values():
            pinned[name] = pins[name]
    for number in range(amounts.approvals):
        grant, agent, names, _ = grants[number % len(grants)]
        text = {"text": f"Synthetic message {number}"}
        ask = {"run_id": f"run-{number}", "run_root_id": f"run-{number}",
               "grant_id": grant["grant_id"], "exposed_name": names["post"],
               "args_sha256": hashlib.sha256(json.dumps(text).encode()).hexdigest(),
               "args_preview": text, "effect_class": "write_external",
               "expires_at": ahead(days=2)}  # fmt: skip
        store.request_call_approval(agent, project, key(), ask)
    for number in range(amounts.calls):
        grant, agent, names, present = grants[number % len(grants)]
        tool = names["read"]
        call = {"run_id": f"run-{number}", "run_root_id": f"run-{number}",
                "grant_id": grant["grant_id"], "exposed_name": tool,
                "args_sha256": hashlib.sha256(f"call {number}".encode()).hexdigest(),
                "effect_class": "read_only", **pinned[tool], **present}  # fmt: skip
        made_call = store.record_call_intent(agent, project, key(), call)[1]["call"]
        store.complete_call(agent, project, made_call["call_id"], {"outcome": "succeeded"})
    method = "MCP hub storage class, in process: no broker ran and no connector was contacted"
    instance.record("mcp_connectors", amounts.connectors, method)
    instance.record("mcp_connections", amounts.connectors, method, held_by_the_person=1)
    instance.record("mcp_grants", counts["grants"], method)
    instance.record("mcp_pending_tool_approvals", amounts.approvals, method)
    instance.record("mcp_call_audit_rows", amounts.calls, method)


def verify_seeding(instance: Instance) -> None:
    """Replace what was asked for with what the database really holds."""
    counted = {
        "projects": "SELECT count(*) FROM projects",
        "memory_records": "SELECT count(*) FROM agent_memory_records",
        "agent_contexts": "SELECT count(*) FROM external_agent_contexts",
        "owner_inbox_escalations": "SELECT count(*) FROM owner_decision_requests",
        "mcp_connectors": "SELECT count(*) FROM mcp_connectors",
        "mcp_grants": "SELECT count(*) FROM mcp_grants WHERE status='active'",
        "mcp_pending_tool_approvals":
            "SELECT count(*) FROM mcp_call_approvals WHERE status='pending'",
        "mcp_call_audit_rows": "SELECT count(*) FROM mcp_call_ledger",
    }  # fmt: skip
    path = instance.state / "tessera.sqlite3"
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as connection:
        for name, query in counted.items():
            found = connection.execute(query).fetchone()[0]
            if found != instance.seeded[name]["count"]:
                raise HarnessError(f"{name}: {found} stored, {instance.seeded[name]} recorded.")
            instance.seeded[name]["counted_in_database"] = True


def seed(instance: Instance, amounts: Amounts) -> None:
    headers = {"Authorization": f"Bearer {instance.owner_token}", **OWNER_LABEL}
    instance.control.start()
    owner = Api(instance.control.url, headers)
    enable_modules(instance, owner)
    instance.control.stop()
    instance.control.start()
    projects = seed_projects(instance, owner)
    seed_records(instance, owner, projects, amounts)
    seed_withdrawn(instance, owner, amounts)
    seed_mcp(instance, owner, amounts)
    verify_seeding(instance)
    instance.secrets |= {
        "paper-day record digest": instance.season["record_digests"],
        "abandoned-day reason": [ABANDON_REASON] if instance.shape.edges else [],
        "server path": [str(instance.folder)],
    }


# -- requests and what is kept of them -------------------------------------------------------

_GENERATED = re.compile(rb'"generated_at":"[^"]*"')
_LOCKED = re.compile(r"database (?:table )?is locked|store_busy", re.IGNORECASE)


@dataclass(frozen=True)
class Target:
    """One endpoint, with the status that each role must get."""

    name: str
    path: str
    owner: int = 200
    person: int = 200
    proxied: bool = True

    def expected(self, role: str) -> int:
        return self.owner if role == "owner" else self.person


@dataclass(frozen=True)
class Caller:
    """A role on a path. ``view`` names callers whose answers must be the same.

    Remote Web does not pass on the owner's automation label for a read, so a proxied owner is
    compared with a direct owner that sends no label.
    """

    role: str
    route: str  # direct or proxy
    view: str
    client: httpx.AsyncClient


@dataclass
class Group:
    """The requests of one endpoint, phase, path and role."""

    latencies: list[float] = field(default_factory=list)
    statuses: Counter[str] = field(default_factory=Counter)
    unexpected: int = 0
    size: int = 0
    began: float = math.inf
    ended: float = 0.0


def quantile(ordered: list[float], share: float) -> float:
    """The nearest-rank quantile."""
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


class Ledger:
    """Everything that the load phases of one scenario saw."""

    def __init__(self) -> None:
        self.groups: dict[tuple[str, str, str, str], Group] = defaultdict(Group)
        self.bodies: dict[tuple[str, str], dict[str, bytes]] = defaultdict(dict)
        self.first_seen: dict[tuple[str, str, str], str] = {}
        self.answers: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        self.problems: list[dict[str, Any]] = []
        self.totals: Counter[str] = Counter()
        self.server_cost: list[dict[str, Any]] = []

    def problem(self, kind: str, **more: Any) -> None:
        self.totals[f"problem:{kind}"] += 1
        if sum(1 for one in self.problems if one["kind"] == kind) < 20:
            self.problems.append({"kind": kind, **more})

    async def request(self, phase: str, caller: Caller, target: Target) -> bytes | None:
        group = self.groups[(phase, target.name, caller.route, caller.role)]
        where = {
            "phase": phase, "endpoint": target.name, "path": caller.route, "role": caller.role,
        }  # fmt: skip
        began = time.perf_counter()
        group.began = min(group.began, began)
        try:
            answer = await caller.client.get(target.path)
            status, content = answer.status_code, answer.content
        except httpx.TimeoutException:
            status, content = "timeout", b""
        except httpx.TransportError as error:
            status, content = "transport_error", b""
            where["error"] = type(error).__name__
        ended = time.perf_counter()
        group.ended = max(group.ended, ended)
        group.latencies.append((ended - began) * 1000)
        group.statuses[str(status)] += 1
        group.size = max(group.size, len(content))
        self.totals["requests"] += 1
        if isinstance(status, str):
            self.totals[status] += 1
            self.problem(status, **where, after_ms=round((ended - began) * 1000))
            return None
        self.totals[f"{status // 100}xx"] += 1
        if status >= 500:
            text = content[:300].decode(errors="replace")
            if _LOCKED.search(content.decode(errors="replace")):
                self.totals["sqlite_lock_answers"] += 1
            self.problem("5xx", status=status, body=text, **where)
            return None
        if status != target.expected(caller.role):
            group.unexpected += 1
            self.problem("unexpected_status", status=status, **where)
            return None
        if status != 200:
            self.totals["expected_refusals"] += 1
            return content
        steady = _GENERATED.sub(b'"generated_at":""', content)
        digest = hashlib.sha256(steady).hexdigest()
        kept = self.bodies[(target.name, caller.view)]
        if digest not in kept and len(kept) < 4:
            kept[digest] = content
        self.answers[(target.name, caller.view, f"{phase}/{caller.route}")].add(digest)
        return content

    def rows(self, scenario: str) -> list[dict[str, Any]]:
        found = []
        for (phase, name, route, role), group in sorted(self.groups.items()):
            ordered = sorted(group.latencies)
            wall = max(group.ended - group.began, 1e-9)
            found.append({
                "scenario": scenario, "phase": phase,
                "cache": "cold" if phase == "cold" else "warm",
                "endpoint": name, "path": route, "role": role, "count": len(ordered),
                "p50_ms": round(quantile(ordered, 0.5), 2),
                "p95_ms": round(quantile(ordered, 0.95), 2),
                "p99_ms": round(quantile(ordered, 0.99), 2),
                "max_ms": round(ordered[-1], 2),
                # Cold requests come one at a time between restarts, so they have no rate.
                "requests_per_second": None if phase == "cold" else round(len(ordered) / wall, 2),
                "statuses": dict(group.statuses), "unexpected_statuses": group.unexpected,
                "largest_body_bytes": group.size,
            })  # fmt: skip
        return found


class Sampler:
    """Resident memory of this process and of every server it runs, sampled during the load.

    ``control`` and ``web`` are the main servers. ``cold_servers`` is the sum of the additional
    servers of the cold phase. ``total`` is everything."""

    def __init__(self, instance: Instance) -> None:
        self.instance, self.series = instance, []
        self.peaks: dict[str, float] = defaultdict(float)
        self.began = time.perf_counter()

    def sample(self) -> dict[str, float]:
        found = {"generator": rss_mib_self()}
        main = (self.instance.control, self.instance.web)
        for pid, server in list(RUNNING.items()):  # threads start and stop the cold servers
            name = server.name if server in main else "cold_servers"
            found[name] = found.get(name, 0.0) + rss_mib(pid)
        found["total"] = sum(found.values())
        for name, value in found.items():
            self.peaks[name] = max(self.peaks[name], value)
        return {name: round(value, 1) for name, value in found.items()}

    async def run(self) -> None:
        while True:
            at = round(time.perf_counter() - self.began, 1)
            self.series.append({"at_seconds": at, **self.sample()})
            await asyncio.sleep(0.5)

    def report(self) -> dict[str, float]:
        return {name: round(value, 1) for name, value in self.peaks.items()}


def rss_mib_self() -> float:
    """This process only: the servers are its children and are counted by themselves."""
    return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE") / MIB


# -- load ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """How long and how hard each phase runs."""

    concurrency: int
    warm_seconds: float
    mixed_seconds: float
    cold_repeats: int
    requests: int | None = None  # for each warm group, instead of a time


def core_targets(instance: Instance) -> list[Target]:
    base = f"/projects/{instance.project}"
    return [
        Target("me", "/me"),
        Target("projects", "/projects?limit=50"),
        Target("modules", "/modules"),
        Target("agents", f"{base}/agents"),
        Target("memory-records", f"{base}/memory-records?limit=50"),
        Target("agent-contexts", f"{base}/agent-contexts?limit=50"),
        Target("inbox", "/inbox?limit=50"),
        Target("project-inbox", f"{base}/inbox?limit=50&include_snoozed=true"),
        Target("mcp-connectors", "/mcp-connectors"),
        Target("mcp-connections", "/mcp-connections?limit=50"),
        Target("mcp-grants", f"{base}/mcp-grants?limit=50"),
        Target("mcp-approvals", f"{base}/agent-tool-approvals?limit=50&status=pending"),
        # Refusals that must stay refusals under load. Only the root owner reads the call audit.
        # Remote Web relays that 403 as it is, and only a 401 ends its session.
        Target("mcp-calls", f"{base}/mcp-calls?limit=50", person=403),
        Target("people", "/people", person=403, proxied=False),
        Target("unknown-project", "/projects/project_unknown/agents", owner=404, person=404),
    ]


def trading_targets() -> list[Target]:
    return [Target(name, path) for name, path in TRADING.items()]


@contextlib.asynccontextmanager
async def signed_in(instance: Instance, plan: Plan, only: str | None = None):
    """The callers: each role directly, and each through a real Remote Web browser session."""
    limits = httpx.Limits(
        max_connections=plan.concurrency, max_keepalive_connections=plan.concurrency
    )

    def client(url: str, headers: dict[str, str]) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=url, headers=headers, limits=limits, timeout=60, trust_env=False
        )

    owner = {"Authorization": f"Bearer {instance.owner_token}"}
    person = {"Authorization": f"Bearer {instance.person_token}"}
    callers = {
        "owner/direct": Caller(
            "owner", "direct", "owner", client(instance.control.url, owner | OWNER_LABEL)
        ),
        "owner-unlabelled/direct": Caller(
            "owner", "direct", "owner-unlabelled", client(instance.control.url, owner)
        ),
        "person/direct": Caller(
            "person", "direct", "person", client(instance.control.url, person)
        ),
    }  # fmt: skip
    origin = {"Origin": instance.web.url}
    try:
        for role, view, token in (
            ("owner", "owner-unlabelled", instance.owner_token),
            ("person", "person", instance.person_token),
        ):
            if only not in (None, f"{role}/proxy"):
                continue
            web = client(instance.web.url, origin)
            callers[f"{role}/proxy"] = Caller(role, "proxy", view, web)
            answer = await web.post("/web/auth/login", json={"token": token})
            if answer.status_code != 200:
                raise HarnessError(f"Remote Web sign-in as the {role}: {answer.status_code}")
            session = (await web.get("/web/auth/session")).json()
            web.headers[CSRF_HEADER] = session["csrf"]
            web.base_url = httpx.URL(instance.web.url + "/web/api")
        yield callers
    finally:
        for caller in callers.values():
            await caller.client.aclose()


async def expect_csrf_and_sign_in(instance: Instance, callers: dict[str, Caller]) -> list[str]:
    """Remote Web refuses a read without a session and one without the CSRF header."""
    found = []
    async with httpx.AsyncClient(base_url=instance.web.url, timeout=30, trust_env=False) as bare:
        if (await bare.get("/web/api/me")).status_code != 401:
            found.append("a read without a session was not refused with 401")
    client = callers["person/proxy"].client
    token = client.headers.pop(CSRF_HEADER)
    try:
        if (await client.get("/me")).status_code != 403:
            found.append("a read without the CSRF header was not refused with 403")
    finally:
        client.headers[CSRF_HEADER] = token
    return found


class Cost:
    """What the control server spent on a block of requests, from ``/proc``."""

    def __init__(self, instance: Instance, ledger: Ledger, **about: Any) -> None:
        self.instance, self.ledger, self.about = instance, ledger, about

    def __enter__(self) -> None:
        self.before = usage(self.instance.control.pid)
        self.requests = self.ledger.totals["requests"]
        self.began = time.perf_counter()
        mine = resource.getrusage(resource.RUSAGE_SELF)
        self.mine = mine.ru_utime + mine.ru_stime

    def __exit__(self, kind: Any, *_rest: object) -> None:
        if kind is not None:
            return
        wall = time.perf_counter() - self.began
        cpu, read = usage(self.instance.control.pid)
        count = max(self.ledger.totals["requests"] - self.requests, 1)
        mine = resource.getrusage(resource.RUSAGE_SELF)
        self.ledger.server_cost.append({
            **self.about,
            "requests": count,
            "control_cpu_ms_per_request": round((cpu - self.before[0]) * 1000 / count, 2),
            "control_cores_used": round((cpu - self.before[0]) / wall, 2),
            "control_read_mib_per_request": round((read - self.before[1]) / MIB / count, 3),
            "generator_cores_used": round((mine.ru_utime + mine.ru_stime - self.mine) / wall, 2),
        })  # fmt: skip


async def sustain(
    ledger: Ledger, phase: str, work: list[tuple[Caller, Target]], plan: Plan, seconds: float,
    requests: int | None = None,
) -> None:  # fmt: skip
    """``plan.concurrency`` workers go through ``work`` in turn until the time or count is up."""
    deadline, issued = time.perf_counter() + seconds, 0

    async def worker() -> None:
        nonlocal issued
        while issued < requests if requests else time.perf_counter() < deadline:
            caller, target = work[issued % len(work)]
            issued += 1
            await ledger.request(phase, caller, target)

    await asyncio.gather(*(worker() for _ in range(plan.concurrency)))


async def cold_phase(
    instance: Instance, ledger: Ledger, callers: dict[str, Caller], plan: Plan
) -> None:
    """Each sample is the first Trading request of a control server that has just started.

    Every sample has its own control server, and its own web server if it is proxied. They start
    in small batches, which bounds the memory, and the requests go out one at a time, once all of
    a batch is ready and idle."""
    targets = trading_targets()
    batches = [targets[at : at + COLD_BATCH] for at in range(0, len(targets), COLD_BATCH)]
    for repeat in range(plan.cold_repeats):
        role = ("owner", "person")[repeat % 2]
        for route in ("direct", "proxy"):
            for batch in batches:
                await cold_batch(instance, ledger, plan, role, route, batch)
        say(f"  cold, {role}: done")


async def cold_batch(
    instance: Instance, ledger: Ledger, plan: Plan, role: str, route: str, batch: list[Target]
) -> None:
    # Every start ends before a failed one is raised, so that none is still running unnoticed.
    started = await asyncio.gather(
        *(asyncio.to_thread(start_fresh, instance, route) for _ in batch), return_exceptions=True
    )
    fresh = [one for one in started if isinstance(one, Instance)]
    try:
        for one in started:
            if isinstance(one, BaseException):
                raise one
        await asyncio.sleep(0.5)
        for target, one in zip(batch, fresh, strict=True):
            async with signed_in(one, plan, only=f"{role}/{route}") as own:
                caller = own[f"{role}/{route}"]
                await ledger.request("sign-in", caller, Target("me", "/me"))
                with Cost(one, ledger, phase="cold", endpoint=target.name, path=route,
                          role=role):  # fmt: skip
                    await ledger.request("cold", caller, target)
    finally:
        await asyncio.gather(*(asyncio.to_thread(one.stop_servers) for one in fresh))
        for one in fresh:
            instance.control.starts += one.control.starts
            instance.control.forced_stops += one.control.forced_stops
            instance.web.forced_stops += one.web.forced_stops


def start_fresh(instance: Instance, route: str) -> Instance:
    """Running servers for one cold sample, on other ports if a port was taken meanwhile."""
    for attempt in range(1, START_ATTEMPTS + 1):
        one = fresh_servers(instance, route)
        try:
            one.start_servers()
            return one
        except Exception as error:
            one.stop_servers()
            if not isinstance(error, PortTaken) or attempt == START_ATTEMPTS:
                raise
            say("  a port was taken: starting a cold sample again on other ports")
    raise AssertionError("unreachable")


def fresh_servers(instance: Instance, route: str) -> Instance:
    """The same instance behind servers of its own. They write to the same two log files."""
    port, web_port = free_port(), free_port()
    control = Server("control", [*instance.control.command[:-1], str(port)], port,
                     instance.control.ready, instance.env, instance.control.log)  # fmt: skip
    command = [*instance.web.command[:-3], str(web_port), "--upstream", control.url]
    web = Server("web", command, web_port, instance.web.ready, instance.env, instance.web.log)
    return replace(instance, control=control, web=web, with_web=route == "proxy")


async def warm_phase(
    instance: Instance, ledger: Ledger, callers: dict[str, Caller], plan: Plan
) -> None:
    for target in trading_targets():
        for name in ("owner/direct", "person/direct", "owner/proxy", "person/proxy"):
            caller = callers[name]
            await ledger.request("prime", caller, target)
            with Cost(instance, ledger, phase="warm", endpoint=target.name, path=caller.route,
                      role=caller.role):  # fmt: skip
                await sustain(
                    ledger, "warm", [(caller, target)], plan, plan.warm_seconds, plan.requests
                )
        # The reference for the proxied owner, whose reads carry no automation label.
        await ledger.request("prime", callers["owner-unlabelled/direct"], target)
        say(f"  warm {target.name}: done")


async def core_phase(
    instance: Instance, ledger: Ledger, callers: dict[str, Caller], plan: Plan
) -> None:
    targets = core_targets(instance)
    for target in targets:
        await ledger.request("prime", callers["owner-unlabelled/direct"], target)
    for route in ("direct", "proxy"):
        work = [
            (callers[f"{role}/{route}"], target)
            for target in targets
            if target.proxied or route == "direct"
            for role in ("owner", "person")
        ]
        with Cost(instance, ledger, phase="core", endpoint="(all core reads)", path=route,
                  role="both"):  # fmt: skip
            await sustain(ledger, "core", work, plan, plan.mixed_seconds)


async def write_steadily(instance: Instance, ledger: Ledger, done: asyncio.Event) -> None:
    """A slow writer to a project that nobody polls, so that reads meet real write locks."""
    headers = {"Authorization": f"Bearer {instance.owner_token}", **OWNER_LABEL}
    async with httpx.AsyncClient(
        base_url=instance.control.url, headers=headers, timeout=60, trust_env=False
    ) as client:
        number = 0
        while not done.is_set():
            number += 1
            body = {"title": f"Synthetic write {number}", "purpose": "Take the write lock.",
                    "budget_cents": 0, "max_duration_seconds": 60}  # fmt: skip
            key = {"Idempotency-Key": secrets.token_hex(12)}
            try:
                answer = await client.post(
                    f"/projects/{instance.churn}/tasks", json=body, headers=key
                )
                ledger.totals["writes"] += 1
                if answer.status_code not in (200, 201):
                    ledger.totals["failed_writes"] += 1
                    if _LOCKED.search(answer.text):
                        ledger.totals["sqlite_lock_answers"] += 1
                    ledger.problem("write", status=answer.status_code, body=answer.text[:300])
            except httpx.HTTPError as error:
                ledger.totals["failed_writes"] += 1
                ledger.problem("write", error=type(error).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done.wait(), 0.1)


async def mixed_phase(
    instance: Instance, ledger: Ledger, callers: dict[str, Caller], plan: Plan
) -> None:
    """Both roles on both paths, over the Trading and the core reads, while rows are written."""
    work = [
        (callers[f"{role}/{route}"], target)
        for target in [*trading_targets(), *core_targets(instance)]
        for route in ("direct", "proxy")
        if target.proxied or route == "direct"
        for role in ("owner", "person")
    ]
    done = asyncio.Event()
    writer = asyncio.create_task(write_steadily(instance, ledger, done))
    try:
        with Cost(instance, ledger, phase="mixed", endpoint="(all reads)", path="both",
                  role="both"):  # fmt: skip
            await sustain(ledger, "mixed", work, plan, plan.mixed_seconds)
    finally:
        done.set()
        await writer


# -- invariants ------------------------------------------------------------------------------


def leaves(value: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    """``(path, value)`` of every scalar; a list adds ``[]`` and keeps no position."""
    if isinstance(value, dict) and value:
        for name, inner in value.items():
            yield from leaves(inner, f"{path}.{name}" if path else name)
    elif isinstance(value, list) and value:
        for inner in value:
            yield from leaves(inner, path + "[]")
    else:
        yield path, value


def grouped(value: Any) -> dict[str, list[Any]]:
    found: dict[str, list[Any]] = defaultdict(list)
    for path, one in leaves(value):
        if path != "generated_at":
            found[path].append(one)
    return found


def differing(first: Any, second: Any) -> list[str]:
    one, two = grouped(first), grouped(second)
    return sorted(path for path in one.keys() | two.keys() if one.get(path) != two.get(path))


def contains(text: str, secret: str) -> bool:
    return secret in text


def has_number(text: str, number: float) -> bool:
    return re.search(rf"(?<![\d.]){re.escape(repr(number))}(?!\d)", text) is not None


def check(name: str, problems: list[Any], **detail: Any) -> dict[str, Any]:
    return {"name": name, "passed": not problems, "problems": problems[:20], **detail}


def body_of(ledger: Ledger, name: str, view: str) -> Any:
    kept = ledger.bodies.get((name, view))
    return json.loads(next(iter(kept.values()))) if kept else None


def role_differences(instance: Instance, ledger: Ledger) -> tuple[dict[str, Any], ...]:
    """The owner's Trading answers against the enrolled person's, and what must not be there."""
    compared: dict[str, Any] = {}
    leaked: list[str] = []
    unseen: list[str] = []
    undocumented: list[str] = []
    owner_text = ""
    limits = {"plan gross limit": PLAN_GROSS, "plan name cap": PLAN_NAME_CAP,
              "day gross limit": DAY_GROSS, "day name cap": DAY_NAME_CAP}  # fmt: skip
    for name in TRADING:
        owner, person = body_of(ledger, name, "owner"), body_of(ledger, name, "person")
        if owner is None or person is None:
            unseen.append(f"{name}: no answer to compare")
            continue
        owner_text += json.dumps(owner)
        fields = differing(owner, person)
        extra = [f for f in fields if not f.startswith(OWNER_ONLY[name] or ("\0",))]
        undocumented += [f"{name}: {f}" for f in extra]
        unlabelled = body_of(ledger, name, "owner-unlabelled")
        compared[name] = {
            "fields_that_differ": fields,
            "undocumented_differences": extra,
            "proxied_owner_sees_the_person_view":
                None if unlabelled is None else not differing(unlabelled, person),
            "proxied_owner_differs_from_labelled_owner_in":
                None if unlabelled is None else differing(owner, unlabelled),
        }  # fmt: skip
    for (name, view), kept in ledger.bodies.items():
        if view != "person":
            continue
        for content in kept.values():
            text = content.decode(errors="replace")
            for kind, values in instance.secrets.items():
                if kind == "locked Trading plan" and name not in TRADING:
                    continue  # only the Trading contract reserves it
                leaked += [f"{name}: {kind}" for v in values if contains(text, v)]
            if name in TRADING:
                leaked += [f"{name}: {kind}" for kind, v in limits.items() if has_number(text, v)]
    # The check means something only if the owner does see these values.
    plan, digest = instance.secrets["locked Trading plan"]
    unseen += [f"{kind} is not in any owner answer" for kind, v in limits.items()
               if not has_number(owner_text, v)]  # fmt: skip
    for kind, value in (("plan id", plan), ("plan digest", digest)):
        if value not in owner_text:
            unseen.append(f"{kind} is not in any owner answer")
    if not any(d in owner_text for d in instance.season["record_digests"]):
        unseen.append("no paper-day digest is in any owner answer")
    if instance.shape.edges and ABANDON_REASON not in owner_text:
        unseen.append("the abandoned-day reason is not in any owner answer")
    return compared, check(
        "no owner-only value reaches the enrolled person", sorted(set(leaked)),
        answers_checked=sum(len(k) for (_, v), k in ledger.bodies.items() if v == "person"),
    ), check("the owner does see the values that the leak check looks for", unseen), check(
        "the roles differ only in documented owner-only fields", undocumented
    )  # fmt: skip


def consistency(ledger: Ledger) -> list[dict[str, Any]]:
    """One answer for each endpoint and view, over cold, warm, direct and proxied."""
    from tessera_control.web_proxy import relayed_facts

    projected = {
        "memory-records": "/projects/{id}/memory-records",
        "agent-contexts": "/projects/{id}/agent-contexts",
    }
    by_time: list[str] = []
    by_path: list[str] = []
    compared = 0
    places: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(dict)
    for (name, view, place), digests in ledger.answers.items():
        places[(name, view)][place] = digests
    for (name, view), found in sorted(places.items()):
        for route, problems in (("direct", by_time), ("proxy", by_time)):
            seen = set().union(*(d for place, d in found.items() if place.endswith(route)), set())
            compared += bool(seen)
            if len(seen) > 1:
                problems.append(f"{name} as {view} ({route}): {len(seen)} different answers")
        direct = set().union(*(d for p, d in found.items() if p.endswith("direct")), set())
        proxied = set().union(*(d for p, d in found.items() if p.endswith("proxy")), set())
        if not proxied:
            continue
        if not direct:
            by_path.append(f"{name} as {view}: no direct answer to compare with")
        elif name in projected:
            kept = ledger.bodies[(name, view)]
            wanted = {relayed_facts(projected[name], kept[d]) for d in direct if d in kept}
            relayed = {kept[d] for d in proxied if d in kept}
            if {canonical(w) for w in wanted} != {canonical(r) for r in relayed}:
                by_path.append(f"{name} as {view}: not the documented projection")
        elif direct != proxied:
            kept = ledger.bodies[(name, view)]
            pair = [json.loads(kept[next(iter(d))]) for d in (direct, proxied)
                    if next(iter(d)) in kept]  # fmt: skip
            fields = differing(*pair)[:5] if len(pair) == 2 else []
            by_path.append(f"{name} as {view}: direct and proxied differ in {fields}")
    return [
        check("answers stay the same from cold to warm", by_time, answers_compared=compared),
        check("proxied answers equal direct ones", by_path),
    ]


def canonical(content: bytes) -> str:
    return json.dumps(json.loads(content), sort_keys=True)


def season_states(instance: Instance, ledger: Ledger) -> dict[str, Any]:
    """Each diagnostic's state for every contestant, against what its contract says."""
    wrong: list[str] = []
    seen: dict[str, Any] = {}
    budget: dict[str, int] = {}
    for name, wanted in expected_states(instance.shape).items():
        for view in ("owner", "person"):
            body = body_of(ledger, name, view)
            season = (body or {}).get("latest_paper_season") or {}
            rows = {
                r["contestant"]: r
                for r in season.get("books" if name == "exposure" else "contestants", [])
            }
            found = {label: row["state"] for label, row in rows.items()}
            if season.get("season_id") != instance.season["season_id"]:
                wrong.append(f"{name} as {view}: another season or none")
            wrong += [f"{name} as {view}: {label} is {found.get(label)}, not {state}"
                      for label, state in wanted.items() if found.get(label) != state]  # fmt: skip
            if view == "owner":
                seen[name] = dict(Counter(found.values()))
            if any("budget_reached" in row for row in rows.values()):
                cut = sum(bool(row.get("budget_reached")) for row in rows.values())
                budget[f"{name} as {view}"] = cut
            wrong += _left_out(name, rows, view, instance.shape)
            if name == "contestants" and instance.shape.edges:
                wrong += _edge_details(rows, view)
    if any(budget.values()):
        wrong.append("an answer reached its read budget")
    return check(
        "paper days are reported by their contracts", wrong, states=seen,
        contestants_cut_by_the_read_budget=budget,
    )  # fmt: skip


def _left_out(name: str, rows: dict[str, Any], view: str, shape: Shape) -> list[str]:
    """Days that an answer left out although its limits have room for them."""
    wanted: dict[str, Any] = {
        "contestants": {"verification_truncated": False},
        "performance": {"paper_days_truncated": False},
        # Order health reads the newest 30 days by contract, so older ones are always left out.
        "order-health": {"paper_days": 30, "paper_days_truncated": shape.days > 30},
    }.get(name, {})
    return [
        f"{name} as {view}: {label} has {key} {row.get(key)!r}, not {value!r}"
        for label, row in rows.items()
        # The others say nothing of their days: a damaged one has no figures, and no file of one
        # with a missing day is opened for these two routes.
        if row["state"] != "damaged" and (name == "order-health" or row["state"] != "day_missing")
        for key, value in wanted.items()
        if row.get(key) != value
    ]


def _edge_details(rows: dict[str, Any], view: str) -> list[str]:
    wanted = {
        ("contestant-06", "pending_days"): 1,
        ("contestant-07", "abandoned_days"): 2,
        ("contestant-08", "missing_days"): 2,
        ("contestant-09", "problem"): "day_record_damaged",
        ("contestant-10", "problem"): "day_record_damaged",
    }
    return [
        f"contestants as {view}: {label} has {key} {rows.get(label, {}).get(key)!r}, not {value!r}"
        for (label, key), value in wanted.items()
        if rows.get(label, {}).get(key) != value
    ]


def scan_logs(instance: Instance) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for server in (instance.control, instance.web):
        text = server.log.read_text(errors="replace") if server.log.exists() else ""
        lines = text.splitlines()
        found[server.name] = {
            "lines": len(lines),
            "sqlite_lock_lines": sum(bool(_LOCKED.search(line)) for line in lines),
            "tracebacks": sum("Traceback (most recent call last)" in line for line in lines),
            "last_exception_lines": [
                line[:300] for line in lines if re.match(r"[\w.]+(?:Error|Exception|Busy)\b", line)
            ][-5:],
        }
    return found


def invariants(
    instance: Instance, ledger: Ledger, logs: dict[str, Any], sampler: Sampler, refused: list[str]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    totals = ledger.totals
    lock_lines = sum(one["sqlite_lock_lines"] for one in logs.values())
    tracebacks = sum(one["tracebacks"] for one in logs.values())

    def seen(*kinds: str) -> list[dict[str, Any]]:
        return [p for p in ledger.problems if p["kind"] in kinds]

    locks = totals["sqlite_lock_answers"] + lock_lines
    compared, leaked, control, documented = role_differences(instance, ledger)
    servers = (instance.control, instance.web)
    forced = [f"{s.name}: killed {s.forced_stops} times" for s in servers if s.forced_stops]
    peak = sampler.peaks["total"]
    return compared, [
        check("no 5xx answers", seen("5xx"), count=totals["5xx"]),
        check("no timeouts or transport errors", seen("timeout", "transport_error"),
              count=totals["timeout"] + totals["transport_error"]),
        check("no SQLite lock errors", [f"{locks} answers or log lines"] if locks else [],
              answers=totals["sqlite_lock_answers"], log_lines=lock_lines),
        check("no tracebacks in the server logs",
              [f"{tracebacks} tracebacks"] if tracebacks else []),
        check("every status is the expected one for its role", seen("unexpected_status"),
              expected_refusals=totals["expected_refusals"]),
        check("the background writes succeeded", seen("write"), writes=totals["writes"]),
        check("Remote Web refuses reads without a session or CSRF header", refused),
        leaked, control, documented,
        *consistency(ledger),
        season_states(instance, ledger),
        check("memory stays below 1.5 GiB",
              [f"peak {peak:.0f} MiB"] if peak >= RSS_LIMIT_MIB else [],
              peak_mib=round(peak, 1), limit_mib=RSS_LIMIT_MIB),
        check("the servers stop when asked", forced),
    ]  # fmt: skip


# -- one scenario, the report and the command line -------------------------------------------


async def put_under_load(instance: Instance, plan: Plan) -> dict[str, Any]:
    ledger, sampler = Ledger(), Sampler(instance)
    memory: dict[str, Any] = {"before_load_mib": sampler.sample()}
    sampling = asyncio.create_task(sampler.run())
    marks: dict[str, Any] = {}
    try:
        async with signed_in(instance, plan) as callers:
            refused = await expect_csrf_and_sign_in(instance, callers)
            for name, phase in (("cold", cold_phase), ("warm", warm_phase),
                                ("core", core_phase), ("mixed", mixed_phase)):  # fmt: skip
                say(f"Scenario {instance.shape.name}: {name} phase")
                began = time.perf_counter()
                await phase(instance, ledger, callers, plan)
                marks[name] = {
                    "seconds": round(time.perf_counter() - began, 1), "rss_mib": sampler.sample(),
                }  # fmt: skip
            # A second pass of the heaviest reads: memory that grows again was not reused.
            heavy = [t for t in trading_targets() if t.name in ("performance", "contestants")]
            work = [(callers["owner/direct"], target) for target in heavy]
            await sustain(ledger, "repeat", work, plan, plan.warm_seconds)
            marks["repeat"] = {"rss_mib": sampler.sample()}
        await asyncio.sleep(3)
        memory["after_load_mib"] = sampler.sample()
    finally:
        sampling.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sampling
    memory |= {"peak_mib": sampler.report(), "after_each_phase": marks, "series": sampler.series}
    return {"ledger": ledger, "sampler": sampler, "memory": memory, "refused": refused}


def prepare(work: Path, shape: Shape, site: Path) -> Instance:
    """A seeded instance with its servers stopped."""
    began = time.perf_counter()
    instance = create_instance(work, shape, site)
    try:
        seed(instance, Amounts())
    finally:
        instance.control.stop()
    say(f"Scenario {shape.name}: seeded in {time.perf_counter() - began:.0f} s")
    return instance


def run_scenario(instance: Instance, work: Path, plan: Plan, keep: bool) -> dict[str, Any]:
    shape, began = instance.shape, time.perf_counter()
    try:
        instance.start_servers()
        found = asyncio.run(put_under_load(instance, plan))
    finally:
        instance.stop_servers()
    ledger, sampler = found["ledger"], found["sampler"]
    logs = scan_logs(instance)
    compared, checks = invariants(instance, ledger, logs, sampler, found["refused"])
    totals = {
        name: ledger.totals[name]
        for name in ("requests", "2xx", "3xx", "4xx", "5xx", "expected_refusals", "timeout",
                     "transport_error", "sqlite_lock_answers", "writes", "failed_writes")
    }  # fmt: skip
    result = {
        "scenario": shape.name,
        "seconds": round(time.perf_counter() - began, 1),
        "seeded": instance.seeded,
        "totals": totals,
        "memory": found["memory"],
        "server_logs": logs,
        "control_server_starts": instance.control.starts,
        "exit_codes": {s.name: dict(Counter(s.exits)) for s in (instance.control, instance.web)},
        "endpoints": ledger.rows(shape.name),
        "server_cost": ledger.server_cost,
        "owner_against_enrolled_person": compared,
        "problems": ledger.problems,
        "invariants": checks,
    }
    tokens = [instance.owner_token, instance.person_token, *instance.host_tokens]
    if any(token in json.dumps(result) for token in tokens):
        raise HarnessError("A credential is in the results, so they are not written.")
    if not keep:
        shutil.rmtree(instance.folder)
    return json.loads(json.dumps(result).replace(str(work), "<work-dir>"))


def machine() -> dict[str, Any]:
    memory = Path("/proc/meminfo").read_text()
    model = re.search(r"model name\s*: (.+)", Path("/proc/cpuinfo").read_text())
    return {
        "cpus": os.cpu_count(),
        "cpu_model": model[1] if model else None,
        "memory_mib": int(re.search(r"MemTotal:\s+(\d+)", memory)[1]) // 1024,
        "available_memory_mib_at_start": int(re.search(r"MemAvailable:\s+(\d+)", memory)[1])
        // 1024,
        "load_average_at_start": os.getloadavg(),
        "system": f"{platform.system()} {platform.release()}",
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "httpx": httpx.__version__,
    }


def summarize(result: dict[str, Any]) -> str:
    lines = [f"\n=== Scenario {result['scenario']} ({result['seconds']} s) ===", "Seeded:"]
    for name, one in result["seeded"].items():
        more = ", ".join(
            f"{k} {v}" for k, v in one.items() if k not in ("count", "method") and v is not True
        )
        lines.append(f"  {name}: {one['count']}{f' ({more})' if more else ''}")
    lines.append(f"Totals: {result['totals']}")
    head = f"{'phase':<7}{'endpoint':<17}{'path':<8}{'role':<8}{'count':>7}"
    lines.append(head + "".join(f"{n:>10}" for n in ("p50 ms", "p95 ms", "p99 ms", "max", "req/s")))
    for row in result["endpoints"]:
        if row["phase"] in ("prime", "repeat", "sign-in"):
            continue
        rate = row["requests_per_second"]
        lines.append(
            f"{row['phase']:<7}{row['endpoint']:<17}{row['path']:<8}{row['role']:<8}"
            f"{row['count']:>7}"
            + "".join(f"{row[k]:>10.1f}" for k in ("p50_ms", "p95_ms", "p99_ms", "max_ms"))
            + (f"{rate:>10.1f}" if rate is not None else f"{'-':>10}")
        )
    lines.append("Control server cost of a warm request (owner, direct):")
    for row in result["server_cost"]:
        if (row["phase"], row["path"], row["role"]) == ("warm", "direct", "owner"):
            lines.append(
                f"  {row['endpoint']:<17}{row['control_cpu_ms_per_request']:>9.1f} ms CPU"
                f"{row['control_read_mib_per_request']:>9.2f} MiB read"
            )
    memory = result["memory"]
    lines.append("Resident memory in MiB:")
    for name in ("before_load_mib", "peak_mib", "after_load_mib"):
        lines.append(f"  {name.removesuffix('_mib')}: {memory[name]}")
    lines.append("Invariants:")
    for one in result["invariants"]:
        lines.append(f"  {'PASS' if one['passed'] else 'FAIL'}  {one['name']}")
        lines += [f"          {str(problem)[:220]}" for problem in one["problems"][:5]]
    return "\n".join(lines)


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0], epilog="See docs/load-stress-harness.md."
    )
    parser.add_argument("--scenario", choices=("A", "B", "both"), default="both")
    parser.add_argument("--quick", action="store_true", help="a smoke run with short phases")
    parser.add_argument("--concurrency", type=int, default=12, help="requests in flight (12)")
    parser.add_argument("--duration", type=float, metavar="SECONDS",
                        help="length of each warm group (2.5, quick 1)")  # fmt: skip
    parser.add_argument("--requests", type=int, metavar="N",
                        help="requests in each warm group, instead of --duration")  # fmt: skip
    parser.add_argument("--mixed-duration", type=float, metavar="SECONDS",
                        help="length of each core and mixed phase (12, quick 4)")  # fmt: skip
    parser.add_argument("--cold-repeats", type=int, metavar="N",
                        help="new servers for each route and path (4, quick 2)")  # fmt: skip
    parser.add_argument("--work-dir", type=Path,
                        help="an empty or new directory (default: under /tmp)")  # fmt: skip
    parser.add_argument("--out", type=Path, help="write the results to this JSON file")
    parser.add_argument("--keep", action="store_true", help="keep the work directory")
    options = parser.parse_args(argv)
    if not 1 <= options.concurrency <= 64:
        parser.error("--concurrency is from 1 to 64")
    if options.cold_repeats is not None and options.cold_repeats < 2:
        parser.error("--cold-repeats is at least 2, one for each role")
    for name in ("duration", "requests", "mixed_duration"):
        if (value := getattr(options, name)) is not None and value <= 0:
            parser.error(f"--{name.replace('_', '-')} is above 0")
    return options


def save(out: Path | None, results: dict[str, Any]) -> None:
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        say(f"Results: {out}")


def main(argv: list[str] | None = None) -> int:
    options = parse(argv)
    if not Path("/proc/self/status").exists():
        print("This harness reads /proc, so it needs Linux.", file=sys.stderr)
        return 2
    plan = Plan(
        concurrency=options.concurrency,
        warm_seconds=options.duration or (1 if options.quick else 2.5),
        mixed_seconds=options.mixed_duration or (4 if options.quick else 12),
        cold_repeats=options.cold_repeats or (2 if options.quick else 4),
        requests=options.requests,
    )
    made = options.work_dir is None
    if made:
        work = Path(tempfile.mkdtemp(prefix="tessera-load-stress-"))
    else:
        work = options.work_dir.absolute()
        if work.exists() and (not work.is_dir() or any(work.iterdir())):
            print(f"{work} is not an empty directory.", file=sys.stderr)
            return 2
        work.mkdir(parents=True, exist_ok=True)
    results: dict[str, Any] = {
        "harness": "load_stress_trading_and_reads",
        "synthetic": True,
        "schema_version": EXPECTED_SCHEMA,
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "settings": {"quick": options.quick, "scenario": options.scenario, **vars(plan)},
        "machine": machine(),
        "scenarios": [],
    }
    status = 0
    try:
        site = work / "site"
        results["packages_discoverable"] = write_site(site)
        names = ("A", "B") if options.scenario == "both" else (options.scenario,)
        say(f"Seeding: {', '.join(names)}")
        # Nothing is measured while seeding, so the instances are seeded side by side.
        with ThreadPoolExecutor(len(names)) as pool:
            instances = list(pool.map(lambda name: prepare(work, SHAPES[name], site), names))
        for instance in instances:
            result = run_scenario(instance, work, plan, options.keep)
            results["scenarios"].append(result)
            print(summarize(result), flush=True)
            save(options.out, results)  # a later scenario that fails does not lose this one
            if not all(one["passed"] for one in result["invariants"]):
                status = 1
    except KeyboardInterrupt:
        results["error"], status = "interrupted", 2
    except Exception as error:
        traceback.print_exc()
        results["error"], status = f"{type(error).__name__}: {error}"[:2000], 2
    finally:
        for server in list(RUNNING.values()):  # only after an interruption
            server.stop()
        if options.keep:
            say(f"Kept {work}. It holds throwaway credentials.")
        elif made:
            shutil.rmtree(work, ignore_errors=True)
        else:
            for entry in ("site", "pycache", "scenario-a", "scenario-b"):
                shutil.rmtree(work / entry, ignore_errors=True)
    results["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    results["passed"] = status == 0
    save(options.out, results)
    say({0: "All invariants hold.", 1: "An invariant FAILED.", 2: "The harness failed."}[status])
    return status


if __name__ == "__main__":
    raise SystemExit(main())
