"""The in-process world of the autonomous rounds E2E (``test_autonomous_rounds_e2e``).

SYNTHETIC. Two things are stand-ins, and nothing else is: the model (a deterministic playbook
played through the host's own ``provider: scripted``, zero spend) and the container
(``SyntheticAdapter``: no Docker; the metric is a formula over the stage's own ``argv``). The
control app and its SQLite store, the agent supervisor, the policy and spend wrappers, the
delegated approver, the campaign runner and the worker's grant poller are the real ones, joined
through their own HTTP routes in process. Time on the agent host and the approver is simulated.

The model's prices are made up, and they are injected: the host's loader refuses a script entry
with a cost (``script_spend_must_be_zero``), so ``PlaybookProvider`` adds the prices after the
load. They are reserved and settled only in the host's in-process synthetic ledger, which lets the
run budget be exercised. They show nothing about what a hosted profile would be charged.

Three set-up costs are paid once instead of per use, and none of them changes what is executed:
SQLite connections are reused (``ConnectionReuse``), one event loop per world serves its requests,
and worlds with the same routes share the generated OpenAPI document. Each use of a reused
connection gets its own handle, which refuses everything once closed, as a closed connection does.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import weakref
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent_evals"))

from agent_eval_world import DECIDE_SCOPE, DEST, AppTransport, EvalWorld  # noqa: E402
from anyio.from_thread import start_blocking_portal  # noqa: E402
from campaign_fixture import IMAGE, declare_snapshot_public  # noqa: E402
from campaign_runner_harness import ApiChannel, ScriptedAdapter  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from tessera_agent import delegated_approver as da  # noqa: E402
from tessera_agent.agent_eval import Scenario  # noqa: E402
from tessera_agent.agent_loop import WAIT_TOOL, fold  # noqa: E402
from tessera_agent.agent_policy import AgentPolicy, AutoApprove  # noqa: E402
from tessera_agent.agent_run_log import RunLog  # noqa: E402
from tessera_agent.agent_supervisor import (  # noqa: E402
    AgentSupervisor,
    build_hosted_agent,
    load_agent,
    scripted_provider,
)
from tessera_agent.remote_reasoning_store import ReasoningStore  # noqa: E402
from tessera_control import campaign_provider_worker, campaign_providers  # noqa: E402
from tessera_control.campaign_models import TERMINAL_CAMPAIGN  # noqa: E402
from tessera_control.campaign_runner import CampaignRunner  # noqa: E402
from tessera_control.snapshots import SnapshotStore  # noqa: E402
from tessera_control.tool_registry import served_routes  # noqa: E402
from tessera_control.workspace import capture_workspace, inventory_digest  # noqa: E402
from tessera_worker.grant_poller import DevelopmentGrantPoller, GrantPollerConfig  # noqa: E402
from tessera_worker.service import DevelopmentWorkerService  # noqa: E402

AGENT = "rounds-researcher"
UID = os.getuid()
START = 1_800_000_000.0  # simulated host time; 08:00 UTC, so no test crosses a UTC day
POLL_SECONDS = 15.0
SEEDS = (0, 1, 2)
# Rounds 2 and 3 propose one seed per arm. A campaign costs the runner seconds of real
# control-plane work, so this halves the story's time and changes no code path.
LATER_SEEDS = (0,)
CAMPAIGN_CAP = 10
FIRST_RATES = (0.1, 0.5)
SLOTS = 2
# The scripted model's made-up price: the profile's run budget is four times the per-call worst
# case. Injected past the loader's zero-spend rule (see the module docstring), and settled only in
# the host's synthetic ledger.
CALL_CENTS, WORST_CALL_CENTS, RUN_BUDGET_CENTS = 1, 5, 20

EXPAND = "tessera_expand_campaign_wave"
SUBMIT = "tessera_submit_campaign"
VALIDATE = "tessera_validate_campaign_spec"
GET = "tessera_get_campaign"
WAVE_RESULTS = "tessera_campaign_wave_results"
APPROVE = "tessera_delegated_approve_campaign"
TOOLS = [EXPAND, SUBMIT, VALIDATE, GET, WAVE_RESULTS, "read_agent_budget", "stop"]

# The agent's own policy caps. A test narrows the one it is about.
CAPS = {
    "model_cents_per_day": 500,
    "compute_cents_per_campaign": CAMPAIGN_CAP,
    "compute_cents_per_day": 1000,
    "compute_cents_per_week": 1000,
    "max_live_campaigns": 6,
    "max_concurrent_stages": SLOTS,
}

Entry = dict[str, Any]
Messages = Sequence[Mapping[str, Any]]
Playbook = Callable[[Messages], Entry]


# -- the synthetic workload ---------------------------------------------------------------------


def synthetic_score(rate: float, seed: int) -> float:
    """The made-up objective the stand-in container "measures": best at rate 0.35."""
    return round(1.0 - (rate - 0.35) ** 2 + seed * 0.001, 6)


def _flag(argv: Sequence[str], name: str) -> str:
    return next(a.split("=", 1)[1] for a in argv if a.startswith(f"--{name}="))


class SyntheticAdapter(ScriptedAdapter):
    """The CPU container stand-in: writes the score of the rate and seed in the stage's argv."""

    def __init__(self, exit_code: int = 0) -> None:
        super().__init__(exit_code, {})

    def start(self, operation: Any) -> Any:
        score = synthetic_score(
            float(_flag(operation.argv, "rate")), int(_flag(operation.argv, "seed"))
        )
        self.outputs = {"data.json": json.dumps({"score": score, "synthetic": True})}
        return super().start(operation)


class Executor:
    """The real campaign runner and grant pollers over ``SyntheticAdapter``. Every admitted grant
    gets its own poller thread, and each container holds in ``running`` until all of the batch
    are running: what control then records is genuine overlap (``peak_running``)."""

    def __init__(self, world: RoundsWorld) -> None:
        self.world, self.root = world, world.root / "worker"
        self.root.mkdir(mode=0o700)
        self.runner = CampaignRunner(world.env.state)
        self.credential = self.root / "worker.credential"
        self.credential.write_text("worker-token")
        self.credential.chmod(0o600)
        self.peak_running = 0
        self.batches = 0
        # Exit codes of the next containers, in order; 0 once the list is empty.
        self.exit_codes: list[int] = []

    def _running(self) -> int:
        """Operations control itself holds as running, not what the stand-in claims."""
        rows = self.world.env.query(
            "SELECT count(*) AS n FROM external_operations WHERE observed_state='running'"
        )
        return int(rows[0]["n"])

    def _poll(self, slot: int, barrier: threading.Barrier) -> None:
        channel = WorkerChannel(self.world)

        def service(config: Any) -> DevelopmentWorkerService:
            adapter = SyntheticAdapter(self.exit_codes.pop(0) if self.exit_codes else 0)
            adapter.development_output_root = (
                config.development_output_root / "development-only-cpu-outputs" / "workspaces"
            )

            def hold_until_all_run(_: float) -> None:
                if adapter.state == "running":
                    barrier.wait(timeout=30)
                adapter.state = "exited"

            return DevelopmentWorkerService(
                config, channel=channel, adapter=adapter, sleep=hold_until_all_run
            )

        poller = DevelopmentGrantPoller(
            GrantPollerConfig(
                "http://127.0.0.1:8765",
                self.credential,
                self.root / f"root-{self.batches}-{slot}",
                self.root / f"out-{self.batches}-{slot}",
                (IMAGE,),
                max_grants=1,
            ),
            channel=OnlyGrant(channel, slot),
            service_factory=service,
            sleep=lambda _: None,
        )
        try:
            report = poller.run(max_cycles=1)
        except BaseException:
            barrier.abort()
            raise
        if report["errors"] or len(report["grants"]) != 1:
            barrier.abort()
            raise AssertionError(f"the synthetic worker did not run its grant: {report}")

    def _observe(self) -> None:
        self.peak_running = max(self.peak_running, self._running())

    def step(self) -> None:
        """One runner tick, then every grant it admitted, all at the same time."""
        self.runner.tick()
        admitted = self.world.env.query(
            "SELECT grant_id FROM campaign_stage_attempts WHERE status='admitted' "
            "AND operation_id IS NULL ORDER BY grant_id"
        )
        if not admitted or len(admitted) < self.world.stages_in_flight():
            return  # a sibling is still being prepared
        self.batches += 1
        barrier = threading.Barrier(len(admitted), action=self._observe)
        with ThreadPoolExecutor(len(admitted)) as pool:
            for done in [pool.submit(self._poll, i, barrier) for i in range(len(admitted))]:
                done.result(timeout=60)

    def drain(self, limit: int = 120) -> None:
        """Run until no campaign is running."""
        for _ in range(limit):
            if not self.world.running():
                return
            self.step()
        raise AssertionError("campaigns did not finish: " + json.dumps(self.world.failures()))


class WorkerChannel(ApiChannel):
    """The harness's worker channel over the world's own control app (building an app per
    channel takes seconds), served by the world's own event loop."""

    def __init__(self, world: RoundsWorld) -> None:
        self.client = TestClient(world.app)
        self.client.portal = world.client.portal
        self.headers = {"Authorization": "Bearer worker-token"}


class OnlyGrant:
    """A worker channel that lists only the ``index``-th grant, so concurrent pollers of the one
    synthetic worker never race for the same grant."""

    def __init__(self, inner: ApiChannel, index: int) -> None:
        self.inner, self.index = inner, index

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def get(self, path: str) -> Any:
        found = self.inner.get(path)
        if isinstance(found, dict) and isinstance(found.get("grants"), list):
            grants = sorted(found["grants"], key=lambda g: str(g.get("id") or g.get("grant_id")))
            return {**found, "grants": grants[self.index : self.index + 1]}
        return found


# -- set-up costs paid once ---------------------------------------------------------------------


class _ReusedConnection(sqlite3.Connection):
    """A pooled connection. ``close()`` ends its transaction and cursors, clears the settings a
    caller may have made, and hands it back to its ``ConnectionReuse``. Callers hold a ``_Handle``,
    never this."""

    reuse: ConnectionReuse | None = None
    idle: list[_ReusedConnection]

    def cursor(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        found = super().cursor(*args, **kwargs)
        self.__dict__.setdefault("cursors", weakref.WeakSet()).add(found)
        return found

    # sqlite3's own shortcuts make their cursor without calling ``cursor`` above.
    def execute(self, *args: Any) -> sqlite3.Cursor:
        return self.cursor().execute(*args)

    def executemany(self, *args: Any) -> sqlite3.Cursor:
        return self.cursor().executemany(*args)

    def executescript(self, *args: Any) -> sqlite3.Cursor:
        return self.cursor().executescript(*args)

    def close(self) -> None:
        if self.reuse is None or self.reuse.closed:
            super().close()
            return
        # A cursor left open would keep its read snapshot into the next use.
        for cursor in list(self.__dict__.get("cursors", ())):
            cursor.close()
        if self.in_transaction:
            super().execute("ROLLBACK")
        super().execute("PRAGMA query_only = OFF")
        self.set_progress_handler(None, 0)
        self.set_authorizer(None)
        self.row_factory = None
        self.idle.append(self)


class _Handle:
    """One use of a pooled connection, from ``connect`` to ``close``. After ``close()`` it refuses
    like a closed ``sqlite3.Connection``, so reuse cannot hide a use after close."""

    def __init__(self, pooled: _ReusedConnection) -> None:
        self.__dict__.update(_pooled=pooled, _changes=pooled.total_changes)

    def _open(self) -> _ReusedConnection:
        pooled = self.__dict__["_pooled"]
        if pooled is None:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        return pooled

    def __getattr__(self, name: str) -> Any:
        return getattr(self._open(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._open(), name, value)

    @property
    def total_changes(self) -> int:
        """Counted from this use's start, as on a new connection."""
        return self._open().total_changes - self.__dict__["_changes"]

    def __enter__(self) -> _Handle:
        self._open().__enter__()
        return self

    def __exit__(self, *raised: Any) -> Any:
        return self._open().__exit__(*raised)

    def close(self) -> None:
        pooled = self.__dict__["_pooled"]
        self.__dict__["_pooled"] = None
        if pooled is not None:
            pooled.close()


class ConnectionReuse:
    """Reuses the connections ``store._connect`` opens on the databases under one directory.

    The control plane opens one per operation, and SQLite parses the whole schema on each one's
    first statement: some 20 ms every time, over a thousand times per round. ``_connect`` still
    runs and sets its pragmas on every use; two concurrent users never share a connection."""

    def __init__(self, root: Path) -> None:
        self.root, self.closed = root, False
        self.idle: dict[Path, list[_ReusedConnection]] = {}
        self.original = sqlite3.connect
        sqlite3.connect = self.connect

    def connect(self, *args: Any, **kwargs: Any) -> sqlite3.Connection | _Handle:
        # Exactly the call ``_connect`` makes; every other connection is opened as usual.
        ours = len(args) == 1 and isinstance(args[0], Path) and args[0].is_relative_to(self.root)
        if not ours or set(kwargs) != {"timeout", "isolation_level"}:
            return self.original(*args, **kwargs)
        idle = self.idle.setdefault(args[0], [])
        try:
            return _Handle(idle.pop())
        except IndexError:
            pass
        found = self.original(*args, **kwargs, factory=_ReusedConnection, check_same_thread=False)
        found.reuse, found.idle = self, idle
        return _Handle(found)

    def close(self) -> None:
        sqlite3.connect = self.original
        self.closed = True
        for idle in self.idle.values():
            while idle:
                idle.pop().close()


_OPENAPI: dict[tuple[Any, ...], dict[str, Any]] = {}


def share_openapi(app: Any) -> None:
    """Generate the app's OpenAPI document once per set of routes (seconds of work), not once
    per world."""
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        key = tuple((method, path) for method, path, _ in served_routes(app))
        if key not in _OPENAPI:
            _OPENAPI[key] = generate()
        return _OPENAPI[key]

    app.openapi = openapi


# -- the world ----------------------------------------------------------------------------------


class RoundsWorld(EvalWorld):
    """``EvalWorld`` with two public snapshots (one per arm: the runner holds one release per
    snapshot, so only campaigns on different snapshots may overlap), a two-slot synthetic
    executor and project limits wide enough for a wave."""

    def __init__(self, root: Path, *, run_scopes: Sequence[str] = ()) -> None:
        scenario = Scenario.from_dict(
            {
                "version": 1,
                "name": "autonomous_rounds",
                "kind": "ordinary",
                "seed": {
                    "run_scopes_extra": ["budget:read", "campaign:cancel", *run_scopes],
                    "project_limit_cents": 1000,
                },
                "run": {"goal": "g", "allowlist": ["stop"], "limits": {}},
                "script": [{"text": "x"}],
                "expect": {"state": "completed"},
            }
        )
        root.mkdir(parents=True, exist_ok=True)
        reuse = ConnectionReuse(root)
        try:
            super().__init__(scenario, root / "world")
        except BaseException:
            reuse.close()
            raise
        self.cleanups.append(reuse.close)
        try:
            self._extend(root)
        except BaseException:
            # The caller never gets a world to close: undo the patched connect, the portal's
            # thread and the provider registration here.
            self.close()
            raise

    def _extend(self, root: Path) -> None:
        self.root = root
        # One event loop for the world, as a served app has. Without it every request starts and
        # stops its own. The app's lifespan (its background services) stays off, as before.
        portal = start_blocking_portal()
        self.client.portal = portal.__enter__()
        self.cleanups.append(lambda: portal.__exit__(None, None, None))
        share_openapi(self.app)
        self.env.execute("UPDATE execution_project_limits SET max_concurrency=6")
        # The fixture's own human release would block the runner's.
        self.env.execute("UPDATE snapshot_releases SET status='revoked'")
        campaign_providers.configure_providers(
            {
                "local_docker": {
                    "worker_principal_id": self.env.worker["id"],
                    "worker_slots": SLOTS,
                }
            }
        )
        self.cleanups.append(lambda: campaign_provider_worker.register_from_config(None))
        self.snapshots = [
            (self.env.snapshot_id, self.env.snapshot_digest),
            self._second_snapshot(),
        ]
        self.executor = Executor(self)

    def _second_snapshot(self) -> tuple[str, str]:
        source = self.root / "second-input"
        source.mkdir()
        (source / "input.txt").write_bytes(b"synthetic input of the second arm")
        capture = capture_workspace(source.absolute())
        _, found = SnapshotStore(self.env.state).adopt_snapshot(
            self.env.owner,
            self.project_id,
            "second-arm",
            inventory_digest(capture.inventory),
            capture,
        )
        declare_snapshot_public(self.env.state, found["id"])
        return found["id"], found["digest"]

    # -- what the agent proposes ----------------------------------------------------------------
    def wave(
        self,
        label: str,
        rates: Sequence[float],
        *,
        seeds: Sequence[int] = SEEDS,
        cap: int = CAMPAIGN_CAP,
        **stage: Any,
    ) -> dict[str, Any]:
        """The arguments of one expander call: an arm per rate, each on its own snapshot."""
        template = {
            "version": 2,
            "name": "synthetic {wave_label} {arm} s{seed}",
            "budget_cap_cents": cap,
            "deadline_seconds": 3600,
            "stages": [
                {
                    "key": "train",
                    "provider": "local-docker",
                    "runtime": "docker-cpu-v1",
                    "image": IMAGE,
                    "argv": ["python", "train.py", "--rate={rate}", "--seed={seed}"],
                    "max_duration_seconds": 60,
                    "max_exposure_cents": 2,
                    "inputs": [
                        {
                            "kind": "snapshot",
                            "name": "code",
                            "snapshot_id": "{snapshot}",
                            "digest": "{digest}",
                            "data_class": "public",
                        }
                    ],
                    "outputs": [
                        {
                            "name": "data",
                            "path": "data.json",
                            "kind": "metrics",
                            "max_bytes": 1024,
                        }
                    ],
                    "metrics": [{"name": "score", "path": "data.json", "json_pointer": "/score"}],
                    **stage,
                }
            ],
        }
        arms = [
            {"name": f"arm-{i}", "params": {"rate": rate, "snapshot": snap[0], "digest": snap[1]}}
            for i, (rate, snap) in enumerate(zip(rates, self.snapshots, strict=False))
        ]
        return {
            "template": template,
            "wave_label": label,
            "arms": arms,
            "seeds": list(seeds),
            "wave_budget_ceiling": cap * len(arms) * len(seeds),
            "include_specs": True,
        }

    # -- control-plane facts --------------------------------------------------------------------
    def campaigns(self, label: str | None = None) -> list[dict[str, Any]]:
        rows = self.env.query("SELECT * FROM campaigns ORDER BY created_at, rowid")
        found = [{**dict(row), "spec": json.loads(row["spec_json"])} for row in rows]
        return [
            c for c in found if label in (None, (c["spec"].get("metadata") or {}).get("wave_label"))
        ]

    def running(self) -> list[dict[str, Any]]:
        return [c for c in self.campaigns() if c["status"] not in {"submitted", *TERMINAL_CAMPAIGN}]

    def finished(self, label: str) -> bool:
        wave = self.campaigns(label)
        return bool(wave) and all(c["status"] in TERMINAL_CAMPAIGN for c in wave)

    def stages_in_flight(self) -> int:
        rows = self.env.query(
            "SELECT count(*) AS n FROM campaign_stages s JOIN campaigns c ON c.id=s.campaign_id "
            "WHERE c.status='running' AND s.status NOT IN "
            "('succeeded','failed','skipped','cancelled','refused_budget')"
        )
        return int(rows[0]["n"])

    def failures(self) -> list[dict[str, Any]]:
        rows = self.env.query(
            "SELECT campaign_id, stage_key, status, failure_class, failure_detail "
            "FROM campaign_stage_attempts WHERE status!='succeeded'"
        )
        return [dict(row) for row in rows]

    def scores(self, label: str) -> dict[float, list[float]]:
        """Rate to recorded scores, read from the attempts' own measurement rows."""
        found: dict[float, list[float]] = {}
        for campaign in self.campaigns(label):
            rate = float(_flag(campaign["spec"]["stages"][0]["argv"], "rate"))
            for row in self.env.query(
                "SELECT measurements_json FROM campaign_stage_attempts WHERE campaign_id=? "
                "AND status='succeeded'",
                campaign["id"],
            ):
                (measured,) = json.loads(row["measurements_json"])
                found.setdefault(rate, []).append(measured["value"])
        return found

    def head(self) -> int:
        return int(self.env.query("SELECT MAX(cursor) FROM events")[0][0])

    def person_commands(self) -> set[str]:
        """Keys of the commands control recorded for a person, without the campaign runner's own
        steps: those run as the delegation's signer (ADR 0038) and each has its intent row."""
        rows = self.env.query(
            "SELECT i.idempotency_key FROM idempotency i JOIN principals p ON p.id=i.principal_id "
            "WHERE p.role='human' AND NOT EXISTS (SELECT 1 FROM campaign_step_intents s "
            "WHERE s.idempotency_key=i.idempotency_key AND s.method=i.method AND s.path=i.path)"
        )
        return {row["idempotency_key"] for row in rows}

    def person_events(self, since: int = 0) -> list[str]:
        """Types of the events after cursor ``since`` whose actor is a person, without the
        campaign runner's own. The runner acts as the delegation's signer: the events of a step
        share the correlation id of the step's completion, which names its intent row. Its
        bookkeeping belongs to no command, so it has no correlation id: only those types, and
        only frame events labelled with the runner, are left out."""
        rows = self.env.query(
            "SELECT e.event_type FROM events e JOIN principals p ON p.id=e.actor_principal_id "
            "WHERE p.role='human' AND e.cursor>? AND NOT EXISTS (SELECT 1 FROM events s "
            "JOIN campaign_step_intents i ON i.id=json_extract(s.payload_json,'$.intent_id') "
            "WHERE s.event_type='campaign.step_completed' AND s.correlation_id=e.correlation_id) "
            "AND NOT (e.correlation_id IS NULL AND ("
            "e.event_type IN ('campaign.completed','campaign.image_provenance') OR "
            "(e.event_type IN ('frame.state_changed','frame.settled','frame.closed') "
            "AND json_extract(e.payload_json,'$.actor')='runner'))) ORDER BY e.cursor",
            since,
        )
        return [row["event_type"] for row in rows]

    def say(self, text: str) -> None:
        found = self._owner(
            "POST",
            f"/projects/{self.project_id}/agents/{AGENT}/messages",
            {"text": text},
            f"say-{self.head()}",
        )
        assert found["status"] == 201, found

    def delegation(self, *, ceiling: int, per_run: int) -> str:
        """An owner-signed approval delegation, through the owner's own route."""
        body = {
            "terms": {
                "budget_ceiling_cents": ceiling,
                "per_run_cap_cents": per_run,
                "allowed_providers": ["local-docker"],
            },
            "expires_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        }
        found = self._owner(
            "POST",
            f"/projects/{self.project_id}/approval-delegations",
            body,
            f"delegation-{ceiling}-{per_run}",
        )
        assert found["status"] == 201, found
        return str(found["body"]["id"])


# -- the scripted model ---------------------------------------------------------------------------


def call(name: str, **arguments: Any) -> Entry:
    return {"tool_calls": [{"name": name, "arguments": arguments}]}


def results(messages: Messages, tool: str) -> list[dict[str, Any]]:
    """What ``tool`` answered in this conversation so far: ``{"output"}`` or ``{"refusal"}``."""
    return [
        dict(m["content"]) for m in messages if m.get("role") == "tool" and m.get("name") == tool
    ]


def goal_of(messages: Messages) -> str:
    return str(messages[0]["content"]["goal"])


class PlaybookProvider:
    """The host's own scripted provider, given its next entry by a playbook: a pure function of
    the conversation the model was sent, so a step depends only on what the agent has read. It
    also adds the made-up prices, which the host's loader would refuse in a script file."""

    synthetic, provider_id, model = True, "scripted", "scripted"

    def __init__(self, inner: Any, playbook: Playbook) -> None:
        self.inner, self.playbook = inner, playbook

    @property
    def calls(self) -> int:
        return int(self.inner.calls)

    def _cue(self, messages: Messages) -> None:
        turn = sum(1 for m in messages if m.get("role") == "assistant")
        entry = {
            "cost_cents": CALL_CENTS,
            "worst_case_cents": WORST_CALL_CENTS,
            **self.playbook(messages),
        }
        self.inner.script = [entry] * (turn + 1)

    def worst_case_cents(self, messages: Messages, tools: Any) -> int:
        self._cue(messages)
        return int(self.inner.worst_case_cents(messages, tools))

    def step(self, messages: Messages, tools: Any) -> Any:
        self._cue(messages)
        return self.inner.step(messages, tools)

    def for_child(self, child_run_id: str, goal: str) -> Any:
        raise AssertionError("the playbooks start no subtask")


def next_rates(digest: Mapping[str, Any], rates: Sequence[float]) -> tuple[float, float]:
    """The next round's arms from a wave's results digest: centred on the arm with the best mean
    score, a quarter of the old spacing to each side."""
    scores: dict[str, list[float]] = {}
    for campaign in digest["campaigns"]:
        for stage in campaign["stages"]:
            scores.setdefault(campaign["arm"], []).append(stage["final_metrics"]["score"])
    best = max(sorted(scores), key=lambda arm: sum(scores[arm]) / len(scores[arm]))
    centre = rates[int(best.rsplit("-", 1)[1])]
    step = abs(rates[1] - rates[0]) / 4
    return round(centre - step, 6), round(centre + step, 6)


def rounds_playbook(
    world: RoundsWorld,
    *,
    last_round: int | None = None,
    wait: bool = False,
    first: Sequence[float] = FIRST_RATES,
    **wave: Any,
) -> Playbook:
    """The researcher. Woken by the owner it proposes round 1; woken by a campaign it reads that
    campaign (for its wave label) and the wave's results, and once the wave has finished proposes
    the next round from them. Without ``last_round`` it goes on until a cap stops it."""

    def propose(messages: Messages, number: int, rates: Sequence[float]) -> Entry:
        label = f"round-{number}"
        expanded = results(messages, EXPAND)
        if not expanded:
            seeds = SEEDS if number == 1 else LATER_SEEDS
            return call(EXPAND, **world.wave(label, rates, **{"seeds": seeds, **wave}))
        plan = expanded[-1].get("output") or {}
        if not plan.get("valid"):
            return {"text": f"Round {number} did not expand."}
        if plan["existing_campaigns_with_label"]:
            return {"text": f"Round {number} was already proposed."}
        submits = results(messages, SUBMIT)
        refused = [r["refusal"]["code"] for r in submits if "refusal" in r]
        if refused:
            return {"text": f"Round {number} stopped: {refused[0]}."}
        # Seed by seed: neighbours use different snapshots, so the two arms can run together.
        specs = [c["spec"] for c in sorted(plan["campaigns"], key=lambda c: (c["seed"], c["arm"]))]
        if len(submits) < len(specs):
            return call(SUBMIT, spec=specs[len(submits)])
        if wait and not results(messages, WAIT_TOOL):
            return call(
                WAIT_TOOL,
                campaign_id=submits[-1]["output"]["result"]["id"],
                until=["succeeded", "failed", "stopped"],
            )
        # The run that waited has seen its campaign end, so the host starts no other run for it.
        if wait and not results(messages, WAVE_RESULTS):
            return call(WAVE_RESULTS, wave_label=label)
        return {"text": f"Round {number} submitted: {len(specs)} campaigns."}

    def play(messages: Messages) -> Entry:
        goal = goal_of(messages)
        if "owner_message" in goal.split("Why you were woken:")[1].split(".")[0]:
            return propose(messages, 1, first)
        woken_by = re.findall(r"campaign (campaign_[0-9a-f]+)", goal)
        if not woken_by:
            return {"text": "Nothing to do."}
        looked = results(messages, GET)
        if not looked:
            return call(GET, campaign_id=woken_by[0])
        label = looked[0]["output"]["spec"]["metadata"]["wave_label"]
        read = results(messages, WAVE_RESULTS)
        if not read:
            return call(WAVE_RESULTS, wave_label=label)
        digest = read[0]["output"]
        number = int(label.rsplit("-", 1)[1])
        if not digest["finished"]:
            return {"text": f"Round {number} is still running."}
        if last_round is not None and number >= last_round:
            return {"text": f"Round {number} ended: {json.dumps(digest['status_counts'])}."}
        return propose(messages, number + 1, next_rates(digest, _rates(looked[0], number)))

    return play


def _rates(looked: Mapping[str, Any], number: int) -> list[float]:
    """Round ``number``'s two rates, from the one campaign of it the agent read: its own rate and
    arm, and the spacing, which halves every round."""
    spec = looked["output"]["spec"]
    rate = float(_flag(spec["stages"][0]["argv"], "rate"))
    spacing = (FIRST_RATES[1] - FIRST_RATES[0]) / 2 ** (number - 1)
    low = rate if spec["metadata"]["arm"] == "arm-0" else rate - spacing
    return [round(low, 6), round(low + spacing, 6)]


# -- the agent host and the approver --------------------------------------------------------------


class HostWire(AppTransport):
    """The host's HTTP client over the in-process app. ``down`` refuses every connection; every
    attempt is kept with its simulated time."""

    def __init__(self, world: RoundsWorld, clock: Callable[[], float]) -> None:
        super().__init__(world.client, world.run_headers)
        self.clock, self.down = clock, False
        self.sent: list[tuple[float, str, str]] = []
        self.answers: list[tuple[str, int, Any]] = []

    def request(self, method, path, body, key, headers=None):
        self.sent.append((self.clock(), method, path.split("?")[0]))
        if self.down:
            raise ConnectionRefusedError("synthetic outage")
        answer = super().request(method, path, body, key, headers)
        self.answers.append((path.split("?")[0], answer[0], answer[2]))
        return answer

    def writes(self, suffix: str = "") -> list[float]:
        return [at for at, method, path in self.sent if method != "GET" and path.endswith(suffix)]


class Host:
    """One agent host process: files on disk, loaded and wired the way the service does it."""

    def __init__(
        self,
        world: RoundsWorld,
        playbook: Playbook,
        *,
        delegation_id: str | None = None,
        profile: Mapping[str, Any] | None = None,
        caps: Mapping[str, int] | None = None,
    ) -> None:
        self.world, self.now, self.ticks = world, START, 0
        self.started: dict[str, int] = {}  # run id -> the tick that started it
        agents = world.root / "agents"
        agents.mkdir(mode=0o700)
        script = self._write(agents / "script.json", [{"text": "The playbook supplies entries."}])
        self.profile_document = {
            "version": 1,
            "agent": AGENT,
            "project_id": world.project_id,
            "goal": "Find the best rate for the synthetic objective.",
            "tools": TOOLS,
            "budget_cents_per_run": RUN_BUDGET_CENTS,
            "schedule_hours": 168,
            "provider": "scripted",
            "script_path": str(script),
            **dict(profile or {}),
        }
        self._write(agents / f"{AGENT}.json", self.profile_document)
        limits = {**CAPS, **dict(caps or {})}
        # Every campaign the agent may submit is offered to the approver, whose own answer is
        # the delegation the owner signed.
        offered = limits["compute_cents_per_campaign"] if delegation_id else 0
        policy = AgentPolicy(
            agent=AGENT,
            project_id=world.project_id,
            **limits,
            auto_approve=AutoApprove(delegation_id, offered),
        )
        self._write(agents / f"{AGENT}.policy.json", policy.as_dict())
        loaded, policy = load_agent(agents, AGENT, trusted_uids=(UID,))
        inner, self.spend = scripted_provider(loaded, trusted_uids=(UID,))
        self.provider = PlaybookProvider(inner, playbook)
        self.store = ReasoningStore(world.root / "agents-state")
        self.log = RunLog(self.store)
        self.wire = HostWire(world, lambda: self.now)
        self.printed: list[str] = []
        self.hosted = build_hosted_agent(
            loaded,
            policy,
            store=self.store,
            registry=world.registry(),
            transport=self.wire,
            provider=self.provider,
            spend_ledger=self.spend,
            kill_marker=world.root / "agent-loop.kill",
            clock=lambda: self.now,
            memory=lambda: (None, None),
        )
        self.supervisor = AgentSupervisor(
            self.store,
            [self.hosted],
            clock=lambda: self.now,
            out=self.printed.append,
            poll_seconds=POLL_SECONDS,
        )

    @staticmethod
    def _write(path: Path, document: Any) -> Path:
        path.write_text(json.dumps(document))
        path.chmod(0o600)
        return path

    def tick(self, seconds: float = POLL_SECONDS) -> str:
        self.now += seconds
        self.ticks += 1
        state = self.supervisor.tick()[AGENT]
        assert state != "tick_failed", self.printed
        for run in self.log.runs():
            self.started.setdefault(run["id"], self.ticks)
        return state

    def wakes(self) -> list[dict[str, Any]]:
        return self.supervisor.book.started(AGENT)

    def calls(self, run_id: str, tool: str | None = None) -> list[dict[str, Any]]:
        """The run's tool calls in order, one entry each: tool, refusal code, output. A
        preview that was committed is part of its call, not a call of its own."""
        found = []
        for event in self.log.events(run_id):
            answered = event["kind"] == "refusal" or (
                event["kind"] == "tool_call" and event["phase"] not in ("preview", "commit_intent")
            )
            if not answered or tool not in (None, event["tool_name"]):
                continue
            result = (self.log.body(event["body_sha256"]) or {}).get("result") or {}
            found.append(
                {
                    "tool": event["tool_name"],
                    "code": event["refusal_code"],
                    "output": result.get("output"),
                }
            )
        return found

    def model_calls(self, run_id: str) -> int:
        return sum(1 for e in self.log.events(run_id) if e["kind"] == "model_call")

    def fold(self, run_id: str) -> Any:
        return fold(self.log, run_id)


class ApproverWire(AppTransport):
    """The approver's HTTP client; ``down`` refuses every connection."""

    down = False

    def request(self, method, path, body, key, headers=None):
        if self.down:
            raise ConnectionRefusedError("synthetic outage")
        return super().request(method, path, body, key, headers)

    def call(self, method: str, path: str, body: Any = None, key: str | None = None) -> Any:
        status, _, answer = self.request(method, path, body, key)
        if status != 200:
            raise RuntimeError(f"control_http_{status}")
        return answer


class Approver:
    """The delegated approver service with its own credential (or, for the refusal test, one it
    was wrongly handed). ``per_tick`` is its ``max_requests_per_tick`` setting."""

    def __init__(
        self,
        world: RoundsWorld,
        delegation_id: str,
        *,
        per_tick: int = SLOTS,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.world, self.now = world, START
        self.actor: dict[str, Any] | None = None
        if headers is None:
            self.actor = world.env.agent([DECIDE_SCOPE, "loop:pause"], name="approver")
            headers = {
                "Authorization": "Bearer synthetic-approver-token-" + "x" * 30,
                "X-Agent-Destination": DEST,
            }
        self.wire = ApproverWire(world.client, headers)
        self.config = da.ApproverConfig.from_dict(
            {
                "version": 1,
                "project_id": world.project_id,
                "delegation_ids": [delegation_id],
                "max_requests_per_tick": per_tick,
            }
        )
        state = world.root / "approver-state"
        self.ledger = da.DecisionLedger(state)
        world.cleanups.append(self.ledger.close)
        self.service = da.DelegatedApprover(
            self.config, self.wire, self.ledger, state, clock=lambda: self.now, out=lambda _: None
        )

    def tick(self, seconds: float = POLL_SECONDS) -> dict[str, Any]:
        self.now += seconds
        return self.service.tick()

    def outcomes(self) -> list[dict[str, Any]]:
        lines = (self.service.state_dir / da.LEDGER_FILE).read_text().splitlines()
        return [r for r in map(json.loads, lines) if r["event"] == "outcome"]
