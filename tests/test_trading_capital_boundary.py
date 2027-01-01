"""The action boundary (S22, item 11) and the package's import rules.

Most tests use records shaped like core's own and read by core's own receipt reader. The last
section reads a real control database.
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tessera_control.store import (
    DATABASE_NAME,
    Conflict,
    Forbidden,
    NotFound,
    StoreError,
    canonical_digest,
)
from tessera_control.trading_plugins import GateRecordReads

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-tournament" / "src"),
)

from tessera_trading_tournament.capital_boundary import (
    ActionBoundary,
    CoreRecords,
    GateVerifier,
    ModelVersion,
    OperatorConfig,
)
from tessera_trading_tournament.paper import OpenPrice
from tessera_trading_tournament.records import TournamentRefused
from test_trading_tournament_commitments import assert_labelled, refused

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-tournament" / "src"
MODEL, PLAN_DIGEST, PARTITION = "a" * 64, "b" * 64, "c" * 64
VERSION = ModelVersion(
    artifact_sha256=MODEL,
    project_id="project",
    gate_campaign_id="gate",
    program_id="program",
    score_id="score",
    holdout_campaign_id="holdout",
    claim_id="claim",
)
PLAN = {
    "plan_id": "plan-1",
    "decision_date": "2030-01-01",
    "target_weights": {"AAA": 0.5},
    "cost_model": {"bps_per_side": 10.0},
}


def _receipt(campaign_id: str, **changes) -> dict:
    receipt = {
        "version": 2,
        "campaign_id": campaign_id,
        "project_id": "project",
        "spec_digest": "d" * 64,
        "status": "succeeded",
        "budget": {"cap": 10, "held": 0, "settled": 1, "currency": "USD"},
        "stages": [],
        "experiments": [{"role": "plan", "experiment_id": "rexp", "content_digest": PLAN_DIGEST}],
    }
    return {**receipt, **changes}


class Records:
    """Core's three reads over records a test can change. ``seal`` recomputes the digests."""

    def __init__(self) -> None:
        claim = {
            "claim_id": "claim",
            "partition_digest": PARTITION,
            "stage_key": "final",
            "status": "scored",
            "scored_attempt": 1,
            "verdict": "pass",
        }
        model = {"direction": "input", "name": "model", "sha256": MODEL}
        attempt = {"attempt": 1, "status": "succeeded", "io": [model]}
        stage = {"stage_key": "final", "status": "succeeded", "input": {}, "attempts": [attempt]}
        self.live_claims = [dict(claim)]
        self.receipts = {
            "gate": _receipt("gate"),
            "holdout": _receipt("holdout", stages=[stage], holdout_claims=[claim]),
        }
        self.scores = {
            "score": {
                "role": "gate",
                "campaign_id": "gate",
                "result": {"kill": {"fired": False}, "detects_edge": True},
                "binding": {"plan_digest": PLAN_DIGEST},
                "plan_ordinal": 1,
            }
        }
        self.reads: list[str] = []
        self.seal()

    @property
    def claim(self) -> dict:
        return self.receipts["holdout"]["holdout_claims"][0]

    def set_claim(self, **changes) -> None:
        self.claim.update(changes)
        self.live_claims[0].update(changes)
        self.seal()

    def seal(self) -> None:
        self.digests = {name: canonical_digest(r) for name, r in self.receipts.items()}
        self.scores["score"]["receipt_digest"] = self.digests["gate"]

    def receipt(self, campaign_id):
        self.reads.append("receipt")
        if campaign_id not in self.receipts:
            raise NotFound("Campaign receipt was not found.")
        return {
            "campaign_id": campaign_id,
            "receipt": self.receipts[campaign_id],
            "receipt_digest": self.digests[campaign_id],
        }

    def score(self, program_id, score_id):
        self.reads.append("score")
        if (program_id, score_id) != ("program", "score") or score_id not in self.scores:
            raise NotFound("Research attempt score not found.")
        return self.scores[score_id]

    def claims(self, project_id, partition_digest):
        self.reads.append("claims")
        assert (project_id, partition_digest) == ("project", PARTITION)
        return self.live_claims


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.records, self.switch = Records(), tmp_path / "KILL"
        path = tmp_path / "operator.json"
        path.write_text(json.dumps({"capital_cap": 6_000, "kill_switch_file": str(self.switch)}))
        self.config = OperatorConfig.load(path)
        self.boundary = ActionBoundary(self.config, GateVerifier(self.records))

    def request(self, **changes) -> dict:
        return {"mode": "paper", "notional": 5_000.0, "model_version": VERSION, **changes}

    def authorize(self, plan=None, **changes) -> dict:
        return self.boundary.authorize(self.request(**changes), plan)

    def execute(self, plan=None, *, cash=10_000.0, **changes) -> dict:
        return self.boundary.execute_paper(
            self.request(**changes),
            plan or PLAN,
            positions={},
            cash=cash,
            opens={"AAA": OpenPrice(100.0, "2030-01-02", "synthetic")},
            decision_prices={"AAA": 100.0},
        )


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# -- paper succeeds when everything holds --------------------------------------------------------


def test_a_version_with_passed_gates_is_authorized_on_paper(world):
    result = world.authorize(PLAN)
    assert_labelled(result)
    assert result["allowed"] is True and result["mode"] == "paper"
    assert result["capital_cap"] == 6_000.0 and result["model_artifact_sha256"] == MODEL
    evidence = result["evidence"]
    assert evidence["gate_score"]["receipt_digest"] == world.records.digests["gate"]
    assert evidence["holdout_claim"]["receipt_digest"] == world.records.digests["holdout"]
    assert evidence["holdout_claim"]["verdict"] == "pass"


def test_an_authorized_plan_is_simulated(world):
    result = world.execute()
    assert_labelled(result)
    assert result["authorization"]["allowed"] is True
    assert result["execution"]["source"] == "paper_simulated"
    assert result["execution"]["reconciliation"]["reconciled"] is True


# -- the research gates --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "result",
    [
        {"kill": {"fired": True}, "detects_edge": True},
        {"kill": {"fired": False}, "detects_edge": False},
        {"kill": {"fired": False}, "detects_edge": True, "killed": True},
        {"kill": {"fired": False}},
        {"detects_edge": True},
        {},
        None,
    ],
)
def test_a_gate_score_that_did_not_pass_or_does_not_say_so_is_refused(world, result):
    world.records.scores["score"]["result"] = result
    with refused("research_gate_not_passed"):
        world.authorize()


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"role": "diagnostic"}, "score_not_a_gate"),
        ({"receipt_digest": "0" * 64}, "score_receipt_mismatch"),
        ({"campaign_id": "holdout"}, "score_receipt_mismatch"),
        ({"binding": None}, "score_unbound"),
        ({"binding": {"plan_digest": "e" * 64}}, "plan_mismatch"),
    ],
)
def test_a_gate_score_must_be_bound_to_its_receipt_and_the_claims_plan(world, changes, code):
    world.records.scores["score"].update(changes)
    with refused(code):
        world.authorize()


def test_a_missing_receipt_score_or_claim_is_refused(world):
    records = world.records
    del records.receipts["holdout"]["holdout_claims"]
    records.seal()
    with refused("claim_missing"):
        world.authorize()
    records.scores.clear()
    with refused("score_unavailable"):
        world.authorize()
    records.receipts.clear()
    with refused("receipt_unavailable"):
        world.authorize()


@pytest.mark.parametrize("read", ["receipt", "score", "claims"])
@pytest.mark.parametrize("error", [StoreError, NotFound, Conflict, Forbidden, KeyError])
def test_a_refused_read_is_a_refusal_that_names_cores_error(world, monkeypatch, read, error):
    raised = error("why")

    def refuse(*_):
        raise raised

    monkeypatch.setattr(world.records, read, refuse)
    with pytest.raises(TournamentRefused) as caught:
        world.authorize()
    code = {"claims": "claim"}.get(read, read) + "_unavailable"
    assert str(caught.value) == f"{code}: {error.__name__}: {raised}"
    assert caught.value.__cause__ is raised


@pytest.mark.parametrize("error", [RuntimeError, OSError, ValueError])
def test_a_fault_while_reading_is_raised_and_never_authorizes(world, monkeypatch, error):
    raised = error("fault")

    def fail(*_):
        raise raised

    monkeypatch.setattr(world.records, "score", fail)
    with pytest.raises(error) as caught:
        world.authorize()
    assert caught.value is raised


@pytest.mark.parametrize("campaign", ["gate", "holdout"])
def test_a_receipt_changed_after_its_digest_is_refused(world, campaign):
    world.records.receipts[campaign]["budget"]["settled"] = 2
    with refused("receipt_not_verified"):
        world.authorize()


def test_a_receipt_whose_digest_cannot_be_recomputed_is_refused(world):
    world.records.receipts["gate"]["view"] = "agent_redacted"
    world.records.seal()
    with refused("receipt_not_verified"):
        world.authorize()


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"status": "failed"}, "receipt_not_succeeded"),
        ({"project_id": "another"}, "receipt_mismatch"),
    ],
)
def test_a_receipt_must_be_a_success_in_the_versions_project(world, changes, code):
    world.records.receipts["gate"].update(changes)
    world.records.seal()
    with refused(code):
        world.authorize()


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"verdict": "fail"}, "research_gate_not_passed"),
        ({"verdict": "PASS "}, "research_gate_not_passed"),
        ({"verdict": None}, "claim_verdict_missing"),
        ({"status": "spent"}, "claim_not_scored"),
        ({"status": "opened"}, "claim_not_scored"),
        ({"status": "voided"}, "claim_not_scored"),
        ({"scored_attempt": 2}, "model_not_scored"),
        ({"stage_key": "other"}, "model_not_scored"),
    ],
)
def test_a_claim_must_be_scored_with_a_recorded_pass(world, changes, code):
    world.records.set_claim(**changes)
    with refused(code):
        world.authorize()


def test_a_claim_that_differs_from_its_receipt_is_refused(world):
    world.records.live_claims[0]["status"] = "voided"
    with refused("claim_mismatch"):
        world.authorize()
    world.records.live_claims.clear()
    with refused("claim_mismatch"):
        world.authorize()


def test_the_verdict_covers_only_the_model_file_that_was_scored(world):
    fields = {name: getattr(VERSION, name) for name in VERSION.__dataclass_fields__}
    other = ModelVersion(**{**fields, "artifact_sha256": "f" * 64})
    with refused("model_not_scored"):
        world.authorize(model_version=other)


# -- the capital cap -----------------------------------------------------------------------------


def test_the_operators_cap_is_the_limit(world):
    assert world.authorize(notional=6_000.0)["notional"] == 6_000.0
    with refused("capital_cap_exceeded"):
        world.authorize(notional=6_000.01)
    assert world.records.reads.count("score") == 1  # the second request read no evidence


@pytest.mark.parametrize(
    "name", ["capital_cap", "max_capital", "capital_limit", "cap_override", "Operator_Cap"]
)
def test_neither_a_request_nor_a_plan_can_name_a_cap(world, name):
    with refused("capital_cap_not_operator"):
        world.authorize(**{name: 1e9})
    plans = (
        {**PLAN, name: 1e9},
        {**PLAN, "limits": [{"nested": {name: 1e9}}]},
        SimpleNamespace(**PLAN, **{name: 1e9}),
    )
    for plan in plans:
        with refused("capital_cap_not_operator"):
            world.authorize(plan)


class Convention(StrEnum):
    HALF_SUM = "half_sum"


class Fallback(StrEnum):
    HOLD = "hold"


class Level(IntEnum):
    LOW = 1


class CapKey(Enum):
    LIMIT = "capital_cap"


class ReadOnlyDict(dict):
    """The book package's mapping type is a dict subclass too."""


@dataclass(frozen=True)
class Finding:
    limit: str
    value: float
    extra: Any = None


@dataclass(frozen=True)
class Override:
    cap_override: float


@dataclass(frozen=True)
class Constraints:
    findings: tuple[Finding, ...] = (Finding("position", 0.5),)
    cash: float = 0.5


@dataclass(frozen=True)
class Holding:
    symbol: str


@dataclass(frozen=True)
class Book:
    period: str | None = None
    holdings: tuple[Holding, ...] = (Holding("AAA"),)


@dataclass(frozen=True)
class CostModel:
    bps_per_side: float


@dataclass(frozen=True)
class BookPlan:
    """The shape of the book package's ``ApprovedPlan``: enums, nested dataclasses, frozen
    mappings, and the three names the boundary reads as properties."""

    period: str = "2030-01-01"
    as_of: str = "2030-01-01T21:00:00Z"
    target_weights: ReadOnlyDict = field(default_factory=lambda: ReadOnlyDict(AAA=0.5))
    previous_weights: ReadOnlyDict = field(default_factory=ReadOnlyDict)
    decisions: ReadOnlyDict = field(default_factory=lambda: ReadOnlyDict(AAA=("enter", "rank")))
    turnover: float = 0.25
    convention: Convention = Convention.HALF_SUM
    cost_bps_per_side: float = 10.0
    fallback: Fallback | None = Fallback.HOLD
    fallback_reason: str | None = None
    envelope_report: Any = None
    constraint_report: Constraints = Constraints()
    next_state: Book = Book()
    plan_digest: str = "e" * 64

    @property
    def plan_id(self) -> str:
        return self.plan_digest

    @property
    def decision_date(self) -> str:
        return self.period

    @property
    def cost_model(self) -> CostModel:
        return CostModel(self.cost_bps_per_side)


def test_a_book_plan_object_with_enums_and_nested_records_is_simulated(world):
    result = world.execute(BookPlan())
    assert_labelled(result)
    assert result["execution"]["plan_id"] == "e" * 64
    assert result["execution"]["reconciliation"]["reconciled"] is True


@pytest.mark.parametrize(
    "report",
    [
        Constraints(findings=(Finding("position", 0.5, {"capital_cap": 1e9}),)),
        Constraints(findings=(Finding("position", 0.5, SimpleNamespace(max_capital=1e9)),)),
        ReadOnlyDict(checks=[({"deep": {"Capital_Limit": None}},)]),
        {CapKey.LIMIT: 1e9},
        frozenset({Finding("position", 0.5, (Override(1),))}),
    ],
    ids=["mapping", "attribute", "sequence", "enum-key", "set"],
)
def test_a_cap_nested_inside_a_book_plan_object_is_refused(world, report):
    plan = replace(BookPlan(), envelope_report=report)
    with refused("capital_cap_not_operator"):
        world.authorize(plan)
    with refused("capital_cap_not_operator"):
        world.execute(plan)


def test_plain_values_in_a_plan_are_not_walked(world):
    values = [
        *(None, True, 1, 1.5, 1j, Decimal("1.5"), "capital_cap", b"capital_cap"),
        *(Convention.HALF_SUM, Level.LOW, CapKey.LIMIT, Path("/capital_cap")),
        *(date(2030, 1, 1), datetime(2030, 1, 1, tzinfo=UTC)),
    ]
    assert world.authorize({**PLAN, "values": values, "names": {"AAA"}})["allowed"] is True
    assert world.authorize(Convention.HALF_SUM)["allowed"] is True


def test_a_plan_that_refers_to_itself_is_walked_once_and_still_searched(world):
    plan = SimpleNamespace(**PLAN, loop=[], table={})
    plan.itself = plan
    plan.loop.append(plan.loop)
    plan.table["back"] = [plan, plan.table]
    assert world.authorize(plan)["allowed"] is True
    plan.table["last"] = {"operator_cap": 1e9}
    with refused("capital_cap_not_operator"):
        world.authorize(plan)


def test_a_deeply_nested_plan_is_searched_to_the_bottom(world):
    deep: Any = {"capital_cap": 1e9}
    for _ in range(5_000):
        deep = [deep]
    with refused("capital_cap_not_operator"):
        world.authorize({**PLAN, "deep": deep})


@pytest.mark.parametrize("notional", [0, -1.0, float("nan"), float("inf"), "5000", True])
def test_a_notional_must_be_a_positive_finite_number(world, notional):
    with refused("invalid_number"):
        world.authorize(notional=notional)


def test_the_cap_applies_to_what_the_plan_would_hold(world):
    with refused("capital_cap_exceeded"):
        world.execute(cash=20_000.0)
    with refused("notional_understated"):
        world.execute(notional=1_000.0)


@pytest.mark.parametrize(
    "content",
    [
        {},
        {"capital_cap": 1},
        {"capital_cap": 0, "kill_switch_file": "/x"},
        {"capital_cap": 1, "kill_switch_file": "relative"},
        {"capital_cap": 1, "kill_switch_file": ""},
        {"capital_cap": 1, "kill_switch_file": "/x", "mode": "live"},
        [],
    ],
)
def test_an_incomplete_operator_config_is_refused(tmp_path, content):
    path = tmp_path / "operator.json"
    path.write_text(json.dumps(content))
    with pytest.raises(ValueError, match="operator_config_invalid|invalid_number|invalid_field"):
        OperatorConfig.load(path)
    with refused("operator_config_invalid"):
        OperatorConfig.load(tmp_path / "absent.json")


# -- the kill switch -----------------------------------------------------------------------------


def test_the_kill_switch_file_blocks_every_action(world):
    world.switch.touch()
    for action in (world.authorize, world.execute, lambda: world.authorize(mode="live")):
        with refused("kill_switch_engaged"):
            action()
    assert world.records.reads == []
    world.switch.unlink()
    assert world.authorize()["allowed"] is True


def test_a_dangling_link_or_unreadable_path_counts_as_thrown(world, tmp_path):
    os.symlink(tmp_path / "nowhere", world.switch)
    with refused("kill_switch_engaged"):
        world.authorize()
    (tmp_path / "file").touch()
    config = OperatorConfig(6_000.0, tmp_path / "file" / "KILL")  # its parent is not a directory
    with refused("kill_switch_engaged"):
        ActionBoundary(config, GateVerifier(world.records)).authorize(world.request())


def test_a_switch_whose_directory_is_missing_counts_as_thrown(world, tmp_path):
    parent = tmp_path / "ops"
    config = OperatorConfig(6_000.0, parent / "KILL")
    boundary = ActionBoundary(config, GateVerifier(world.records))
    with refused("kill_switch_engaged"):
        boundary.authorize(world.request())
    assert world.records.reads == []
    parent.mkdir()
    assert boundary.authorize(world.request())["allowed"] is True


def test_a_switch_thrown_while_the_evidence_is_read_still_blocks(world, monkeypatch):
    read = world.records.claims

    def claims(*arguments):
        world.switch.touch()
        return read(*arguments)

    monkeypatch.setattr(world.records, "claims", claims)
    with refused("kill_switch_engaged"):
        world.authorize()


# -- live mode and malformed requests ------------------------------------------------------------


def test_live_mode_is_not_available_even_when_every_check_would_pass(world):
    world.authorize()
    with refused("live_mode_not_available"):
        world.authorize(mode="live")
    with refused("live_mode_not_available"):
        world.execute(mode="live")


@pytest.mark.parametrize("mode", [None, "", "LIVE", "Paper", "shadow"])
def test_any_mode_but_paper_is_refused(world, mode):
    with refused("mode_invalid"):
        world.authorize(mode=mode)


def test_a_request_has_exactly_its_three_fields(world):
    with refused("request_invalid"):
        world.authorize(gates_passed=True)
    with refused("request_invalid"):
        world.authorize(model_version={"artifact_sha256": MODEL})
    with refused("request_invalid"):
        world.boundary.authorize("paper")


# -- a real control database ---------------------------------------------------------------------


def test_core_records_are_read_from_a_real_control_database(tmp_path):
    """A real scored holdout campaign, read through ``CoreRecords``.

    Core records no verdict on a holdout claim yet, so the boundary refuses even a scored one."""
    from test_campaign_holdout import _claims, _labels, _spec
    from test_campaign_holdout import _world as campaign_world

    core = campaign_world(tmp_path)
    campaign = core.campaign(_spec(core.env, _labels(core)))
    core.tick_all(campaign["id"])
    assert core.status(campaign["id"]) == "succeeded"
    (claim,) = _claims(core)
    header = (core.env.state / "owner.header").read_text(encoding="utf-8").strip()
    records = CoreRecords(core.env.state, header.rsplit(" ", 1)[1])
    verifier, project = GateVerifier(records), core.env.project["id"]

    receipt = verifier.receipt(campaign["id"], project)
    assert receipt.digest_verified and receipt.succeeded
    (live,) = records.claims(project, claim["partition_digest"])
    assert live["claim_id"] == claim["id"] and live["status"] == "scored"

    version = ModelVersion(
        artifact_sha256=MODEL,
        project_id=project,
        gate_campaign_id=campaign["id"],
        program_id="rprog_absent",
        score_id="rscore_absent",
        holdout_campaign_id=campaign["id"],
        claim_id=claim["id"],
    )
    with refused("claim_verdict_missing"):
        verifier.verify_claim(version)
    with refused("score_unavailable"):
        verifier.verify(version)
    with refused("receipt_unavailable"):
        verifier.receipt("camp_absent", project)
    with refused("receipt_mismatch"):
        verifier.receipt(campaign["id"], "another")

    # The credential is checked when the records are opened, and again on every read.
    with pytest.raises(Forbidden):
        CoreRecords(core.env.state, "not-a-credential")
    with sqlite3.connect(core.env.state / DATABASE_NAME) as connection:
        connection.execute("UPDATE principals SET revoked_at='2020-01-01T00:00:00Z'")
    connection.close()
    for read in (
        lambda: records.receipt(campaign["id"]),
        lambda: records.score("rprog_absent", "rscore_absent"),
        lambda: records.claims(project, claim["partition_digest"]),
    ):
        with pytest.raises(Forbidden):
            read()


def test_cores_gate_record_reads_offer_three_reads_and_nothing_else():
    public = {name for name in dir(GateRecordReads) if not name.startswith("_")}
    assert public == {"receipt", "score", "claims"}


# -- what the package may import -----------------------------------------------------------------

MODULES = sorted((SRC / "tessera_trading_tournament").glob("*.py"))
# Standard library modules the package uses. None opens a connection or starts a process, so
# adding one that can (``socket``, ``http``, ``urllib``, ``subprocess``) fails here.
STDLIB = {
    "__future__",
    "argparse",
    "collections",
    "contextlib",
    "dataclasses",
    "datetime",
    "decimal",
    "enum",
    "fractions",
    "hashlib",
    "json",
    "math",
    "os",
    "pathlib",
    "re",
    "sqlite3",
    "statistics",
    "sys",
    "typing",
}


def _imports(tree: ast.AST) -> list[str]:
    """Every imported dotted name, ``from a import b`` as ``a.b``."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module
            found += [f"{node.module}.{alias.name}" for alias in node.names]
    return found


def test_the_static_checks_cover_all_fifteen_modules():
    assert len(MODULES) == 15


@pytest.mark.parametrize("path", MODULES, ids=lambda path: path.stem)
def test_no_module_imports_a_broker_a_network_client_or_core_internals(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = _imports(tree)
    allowed = STDLIB | {"tessera_stats", "tessera_trading_tournament", "tessera_control"}
    assert {name.split(".")[0] for name in names} <= allowed
    core = [name for name in names if name.split(".")[0] == "tessera_control"]
    assert [name for name in core if any(p.startswith("_") for p in name.split("."))] == []
    bound = {name.rsplit(".", 1)[-1] for name in core}
    private = [
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in bound
        and node.attr.startswith("_")
    ]
    assert private == []
    dynamic = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not dynamic & {"__import__", "eval", "exec", "importlib"}


def test_importing_every_module_loads_neither_core_nor_a_network_client():
    modules = [f"tessera_trading_tournament.{path.stem}" for path in MODULES]
    script = (
        "import importlib, sys\n"
        "before = set(sys.modules)\n"
        f"for name in {modules!r}: importlib.import_module(name)\n"
        "print(*sorted({name.split('.')[0] for name in set(sys.modules) - before}))"
    )
    core = SRC.parents[2] / "src"
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(SRC), str(core)])}
    done = subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    loaded = set(done.stdout.split())
    assert {"tessera_trading_tournament", "tessera_stats"} <= loaded
    others = {name for name in loaded if name not in sys.stdlib_module_names}
    assert others == {"tessera_trading_tournament", "tessera_stats"}
    assert not loaded & {"socket", "ssl", "http", "asyncio", "subprocess"}
