"""Every Trading read route is served, whatever way the Trading packages were installed.

An editable install runs its checkout's current code but keeps the entry points recorded when it
was installed. These tests put real ``dist-info`` directories on ``sys.path`` and patch no seam:
``stale`` is an editable ``tessera-trading`` installed before it declared any router, ``current``
is an ordinary up-to-date install. The app is the one ``tessera serve`` runs, and the module is
enabled through the owner's own routes. The expected routes are the web proxy's allowlist.
"""

from __future__ import annotations

import argparse
import json
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from secmaster_fixture import write_library
from tessera_trading_securitymaster import DEFAULT_POLICY, VENDOR_CONNECTOR_ID
from test_trading_tournament_commitments import Season

from tessera_control import research_modules, trading_plugins
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_data_config import write_private

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = json.loads((ROOT / "web/proxy-allowlist.json").read_text(encoding="utf-8"))
READS = sorted(
    route["path"]
    for route in ALLOWLIST["routes"]
    if route["method"] == "GET" and route["path"].startswith("/trading/")
)
LATE = [p for p in READS if not p.startswith("/trading/data/")]  # declared by tessera-trading
SECMASTER = "/trading/data/secmaster"
MODULE = "tessera.trading"
BASE, MASTER, VENDOR = (
    "tessera-trading",
    "tessera-trading-securitymaster",
    "tessera-trading-historicaldata",
)
FIRST_RELEASE = {"tessera.research_modules": {"trading": "tessera_trading"}}


def _project(name: str) -> dict:
    text = (ROOT / "packages" / name / "pyproject.toml").read_text(encoding="utf-8")
    return tomllib.loads(text)["project"]


def _install(site: Path, name: str, entry_points: dict | None = None, checkout=None) -> None:
    """Write the ``dist-info`` an install leaves; ``checkout`` makes it an editable one."""
    info = site / f"{name.replace('-', '_')}-0.1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.1.0\n")
    lines = []
    for group, entries in (entry_points or _project(name)["entry-points"]).items():
        lines += [f"[{group}]", *(f"{key} = {value}" for key, value in entries.items())]
    (info / "entry_points.txt").write_text("\n".join(lines) + "\n")
    if checkout is not None:
        url = {"url": Path(checkout).as_uri(), "dir_info": {"editable": True}}
        (info / "direct_url.json").write_text(json.dumps(url))


def _site(tmp_path: Path, kind: str) -> Path:
    site = tmp_path / f"site-{kind}"
    for name in (MASTER, VENDOR):
        _install(site, name)
    if kind == "stale":
        _install(site, BASE, FIRST_RELEASE, ROOT / "packages" / BASE)
    else:
        _install(site, BASE)
    return site


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(trading_plugins.DISABLE_ENV, raising=False)

    def reset():
        research_modules.reset_modules()
        reset_metric_categories()
        research_modules._DISCOVERY.clear()
        trading_plugins._checkout_declarations.cache_clear()

    reset()
    yield
    reset()


class World:
    """One instance with a vendor library, served by a fresh app."""

    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.data = tmp_path / "data"
        settings = {"settings": {"local_root": str(write_library(tmp_path / "lib"))}}
        connectors = {"trading.historicaldata.archive": settings, VENDOR_CONNECTOR_ID: settings}
        config = {"data_root": str(self.data), "connectors": connectors}
        write_private(self.env.state / "research-data.json", json.dumps(config))
        name, value = (self.env.state / "owner.header").read_text().strip().split(": ", 1)
        self.owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
        self.keys = 0
        self.serve()

    def serve(self):
        self.app = create_app(self.env.state)
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def agent(self, *scopes, name):
        self.env.agent(list(scopes), name=name)
        return {
            "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
            "X-Agent-Destination": "planner.local",
        }

    def post(self, path, body):
        self.keys += 1
        headers = self.owner | {"Idempotency-Key": f"k{self.keys}"}
        answer = self.client.post(path, headers=headers, json=body)
        assert answer.status_code in (200, 201), answer.text
        return answer.json()

    def enable(self):
        row = self.post(f"/modules/{MODULE}/enable", {"config": {"mode": "data_only"}})
        body = {"expected_proposal_digest": row["proposal_digest"], "accept_impact": True}
        self.post(f"/modules/proposals/{row['id']}/approve", body)

    def seed(self) -> dict[str, tuple[str, dict]]:
        """Build a security master and a paper season; returns each route's valid request."""
        build = self.post(f"{SECMASTER}/builds", {"vendor": {}})
        self.post(f"{SECMASTER}/builds/{build['id']}/run", {"expected_digest": build["digest"]})
        Season(self.data).ledger.close()
        day = {"on": "2010-01-04"}
        found = self.client.get(f"{SECMASTER}/universe", headers=self.owner, params=day).json()
        ids = {
            "{trading_proposal_id}": build["id"],
            "{security_id}": found["securities"][0]["security_id"],
            "{season_id}": "s1",
        }
        query = {
            f"{SECMASTER}/universe": day,
            f"{SECMASTER}/resolve": {"ticker": "CASHT", **day},
            f"{SECMASTER}/securities/{{security_id}}/final-return": {
                "policy_ref": DEFAULT_POLICY.ref
            },
        }
        requests = {}
        for route in READS:
            path = route
            for name, value in ids.items():
                path = path.replace(name, value)
            requests[route] = (path, query.get(route, {}))
        return requests


def _placeholder(route: str) -> str:
    return (
        route.replace("{trading_proposal_id}", "smp_" + "0" * 32)
        .replace("{security_id}", "sm_" + "0" * 16)
        .replace("{season_id}", "s1")
    )


def _query(route: str) -> dict:
    needed = {f"{SECMASTER}/universe": {"on": "2010-01-04"}}
    needed[f"{SECMASTER}/resolve"] = {"on": "2010-01-04", "ticker": "CASHT"}
    return needed.get(route, {})


def _trading_operations(app) -> set[tuple[str, str]]:
    return {
        (method.upper(), path)
        for path, item in app.openapi()["paths"].items()
        if path.startswith("/trading/")
        for method in item
    }


def test_the_allowlist_names_the_31_reads():
    assert len(READS) == 31 and len(LATE) == 20


@pytest.mark.parametrize("kind", ["stale", "current"])
def test_every_read_is_mounted_and_refuses_while_the_module_is_disabled(
    tmp_path, monkeypatch, kind
):
    monkeypatch.syspath_prepend(_site(tmp_path, kind))
    world = World(tmp_path)
    reader = world.agent("data:read", name="reader")
    stranger = world.agent("data:propose", name="stranger")
    for route in READS:
        path, query = _placeholder(route), _query(route)
        assert world.client.get(path, params=query).status_code == 401, route
        # The security master checks the module before the scope; every other route after it.
        denied = world.client.get(path, params=query, headers=stranger)
        assert denied.status_code == (409 if route.startswith(SECMASTER) else 403), route
        for headers in (reader, world.owner):
            refused = world.client.get(path, params=query, headers=headers)
            assert refused.status_code == 409, (route, refused.text)
            assert refused.json()["code"] == "trading_module_disabled", route


def test_a_stale_editable_install_answers_every_read_like_a_current_one(tmp_path, monkeypatch):
    answers, operations = {}, {}
    site = {kind: _site(tmp_path, kind) for kind in ("stale", "current")}
    with monkeypatch.context() as patch:
        patch.syspath_prepend(site["stale"])
        world = World(tmp_path)
        world.enable()  # no restart: the routes are mounted already
        reader = world.agent("data:read", name="reader")
        stranger = world.agent("data:propose", name="stranger")
        requests = world.seed()
        changes = "/trading/diagnostics/policy-history"
        [change] = world.client.get(changes, headers=world.owner).json()["history"]["changes"]
        assert (change["kind"], change["status"]) == ("module_enable", "approved")  # ``enable``
        assert (change["configured_mode"], change["actor"]) == ("data_only", "human")
        for route, (path, query) in requests.items():
            assert world.client.get(path, params=query).status_code == 401, route
            denied = world.client.get(path, params=query, headers=stranger)
            assert denied.status_code == 403, route

        def read_all():
            found = {}
            for route, (path, query) in requests.items():
                answer = world.client.get(path, params=query, headers=reader)
                assert answer.status_code == 200, (route, answer.text)
                found[route] = answer.json()
            ready = found["/trading/diagnostics/promotion-readiness"]
            assert ready["posture"]["state"] == "data_only"  # as ``enable`` configured it
            assert ready["promotion"]["state"] == "blocked"
            season = found["/trading/diagnostics/paper-activity"]["latest_paper_season"]
            assert (season["state"], season["season_id"]) == ("ok", "s1")
            limits = found["/trading/diagnostics/risk-limits"]
            assert limits["posture"]["state"] == "data_only"
            assert limits["policy"]["state"] == "not_configured"
            changes = found["/trading/diagnostics/policy-history"]
            assert changes["module"]["state"] == "restricted"  # a data:read agent
            assert changes["history"]["changes"] == []
            season = found["/trading/diagnostics/exposure"]["latest_paper_season"]
            assert (season["state"], season["season_id"]) == ("ok", "s1")
            assert [book["state"] for book in season["books"]] == ["no_paper_days"]
            season = found["/trading/diagnostics/order-health"]["latest_paper_season"]
            assert (season["state"], season["season_id"]) == ("ok", "s1")
            assert [row["state"] for row in season["contestants"]] == ["no_paper_days"]
            season = found["/trading/diagnostics/performance"]["latest_paper_season"]
            assert (season["state"], season["season_id"]) == ("ok", "s1")
            assert [row["state"] for row in season["contestants"]] == ["no_paper_days"]
            season = found["/trading/diagnostics/contestants"]["latest_paper_season"]
            assert (season["state"], season["season_id"]) == ("ok", "s1")
            assert [row["state"] for row in season["contestants"]] == ["waiting_on_paper_day"]
            assert found["/trading/diagnostics/contestants"]["promotion"]["state"] == "blocked"
            for route in (
                "/trading/summary",
                "/trading/diagnostics/risk-regime",
                "/trading/diagnostics/promotion-readiness",
                "/trading/diagnostics/paper-activity",
                "/trading/diagnostics/risk-limits",
                "/trading/diagnostics/policy-history",
                "/trading/diagnostics/exposure",
                "/trading/diagnostics/order-health",
                "/trading/diagnostics/performance",
                "/trading/diagnostics/contestants",
            ):
                del found[route]["generated_at"]  # the time of the read
            return found

        answers["stale"], operations["stale"] = read_all(), _trading_operations(world.app)
        for route in LATE:
            path, _query = requests[route]
            live = world.client.get(path, params={"mode": "live"}, headers=reader)
            assert live.status_code == 409, route
            assert live.json()["code"] == "live_execution_refused", route
            assert world.client.post(path, headers=world.owner, json={}).status_code == 405, route
    with monkeypatch.context() as patch:
        patch.syspath_prepend(site["current"])
        world.serve()
        answers["current"], operations["current"] = read_all(), _trading_operations(world.app)
    assert answers["stale"] == answers["current"]
    # The same operations exactly: the checkout adds no write route.
    assert operations["stale"] == operations["current"]
    assert {("GET", path) for path in LATE} <= operations["stale"]
    assert not [path for method, path in operations["stale"] if method != "GET" and path in LATE]


def test_tools_and_commands_of_a_stale_install_come_from_the_checkout_once(tmp_path, monkeypatch):
    def plugins():
        return {
            group: sorted((e.name, e.value) for e in trading_plugins._entry_points(group))
            for group in trading_plugins.GROUPS
        }

    with monkeypatch.context() as patch:
        patch.syspath_prepend(_site(tmp_path, "stale"))
        stale = plugins()
        root = argparse.ArgumentParser()
        trading_plugins.add_trading_cli(root.add_subparsers(dest="command"))
        assert root.parse_args(["trading", "summary"]).trading_area == "summary"
    with monkeypatch.context() as patch:
        patch.syspath_prepend(_site(tmp_path, "current"))
        assert plugins() == stale
    # An editable install that is up to date lists each plugin once, too.
    site = tmp_path / "site-editable"
    for name in (BASE, MASTER, VENDOR):
        _install(site, name, checkout=ROOT / "packages" / name)
    monkeypatch.syspath_prepend(site)
    assert plugins() == stale


def test_the_off_switch_still_wins_over_the_checkout(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(_site(tmp_path, "stale"))
    monkeypatch.setenv(trading_plugins.DISABLE_ENV, "off")
    assert _trading_operations(World(tmp_path).app) == set()


def _names(site, monkeypatch) -> list[str]:
    with monkeypatch.context() as patch:
        patch.syspath_prepend(site)
        found = trading_plugins._entry_points(trading_plugins.ROUTERS_GROUP)
        assert all(isinstance(entry, EntryPoint) for entry in found)
        return sorted(entry.name for entry in found)


def test_only_an_editable_trading_install_is_read_from_its_checkout(tmp_path, monkeypatch):
    """The checkout alone, an ordinary install and another project's checkout add nothing, and
    an unreadable checkout falls back to the installed metadata."""
    empty = tmp_path / "empty"
    empty.mkdir()
    before = _names(empty, monkeypatch)
    if before:
        pytest.skip("this environment has Trading packages installed")
    old = {trading_plugins.ROUTERS_GROUP: {"old": "tessera_trading.summary_surfaces:build_router"}}
    other = tmp_path / "other"
    other.mkdir()
    (other / "pyproject.toml").write_text(
        f'[project]\nname = "other"\n[project.entry-points."{trading_plugins.ROUTERS_GROUP}"]\n'
        'planted = "other:router"\n'
    )
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pyproject.toml").write_text("not toml [")
    cases = {"ordinary": None, "other": other, "broken": broken, "gone": tmp_path / "gone"}
    for case, checkout in cases.items():
        site = tmp_path / f"case-{case}"
        _install(site, BASE, old, checkout)
        assert _names(site, monkeypatch) == ["old"], case
    unrelated = tmp_path / "case-unrelated"
    _install(unrelated, "other", {"console_scripts": {"x": "other:x"}}, other)
    assert _names(unrelated, monkeypatch) == []


def test_a_source_tree_with_its_own_stale_egg_info_is_read_from_its_project(tmp_path, monkeypatch):
    source = tmp_path / "project" / "src"
    info = source / "tessera_trading.egg-info"
    info.mkdir(parents=True)
    (info / "PKG-INFO").write_text("Metadata-Version: 2.1\nName: tessera-trading\nVersion: 0.1.0\n")
    text = (ROOT / "packages" / BASE / "pyproject.toml").read_text(encoding="utf-8")
    (source.parent / "pyproject.toml").write_text(text)
    assert _names(source, monkeypatch) == [
        "contestants",
        "exposure",
        "inspection",
        "order_health",
        "paper_activity",
        "performance",
        "policy_history",
        "preview",
        "promotion_readiness",
        "risk_limits",
        "risk_regime",
        "summary",
    ]
