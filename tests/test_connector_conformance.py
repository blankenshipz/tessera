"""One contract for every connector: provenance, limits, row lengths, dry run and replay.

Parametrised over the installed connector entry points of both groups (research and Trading)
together with the ones this repository's packages declare, because a source checkout does not
install them. ``local.files`` (``connector_fixture``) is the built-in reference connector.
A new entry point in ``packages/`` needs a case here. Networks are mocked; data is synthetic.
"""

from __future__ import annotations

import importlib.metadata
import json
import re
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_research_data_api as api
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
for _src in sorted((ROOT / "packages").glob("*/src")):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

import secmaster_fixture  # noqa: E402
import test_connector_edgar as edgar  # noqa: E402
import test_connector_edgar_filings as edgar_filings  # noqa: E402
import test_connector_fred as fred  # noqa: E402
import test_connector_tiingo as tiingo  # noqa: E402
import test_trading_historicaldata as historicaldata  # noqa: E402

from tessera_control import research_data_commands, research_modules  # noqa: E402
from tessera_control.connector_fixture import LocalFileConnector  # noqa: E402
from tessera_control.connector_kit import (  # noqa: E402
    CONNECTOR_ENTRY_POINT_GROUP,
    Connector,
    RawCustody,
    ingest,
    provenance_of,
    replay_ingest,
    validate_ingest,
)
from tessera_control.dated_rows import (  # noqa: E402
    MAX_ATTRIBUTE_NAME,
    MAX_ATTRIBUTE_TEXT,
    MAX_ATTRIBUTES,
    MAX_KEY_TEXT,
    MAX_VALUE_TEXT,
    DatedRowLog,
)
from tessera_control.research_data_config import write_private  # noqa: E402
from tessera_control.trading_plugins import CONNECTORS_GROUP  # noqa: E402

GROUPS = (CONNECTOR_ENTRY_POINT_GROUP, CONNECTORS_GROUP)


def _declared() -> dict[str, importlib.metadata.EntryPoint]:
    found = {}
    for project in sorted((ROOT / "packages").glob("*/pyproject.toml")):
        groups = tomllib.loads(project.read_text(encoding="utf-8"))["project"].get(
            "entry-points", {}
        )
        for group in GROUPS:
            for name, value in groups.get(group, {}).items():
                found[name] = importlib.metadata.EntryPoint(name, value, group)
    return found


def _installed() -> dict[str, importlib.metadata.EntryPoint]:
    return {
        entry.name: entry
        for group in GROUPS
        for entry in importlib.metadata.entry_points(group=group)
    }


DECLARED = _declared()
CLASSES: dict[str, type[Connector]] = {
    "local_files": LocalFileConnector,
    **{name: entry.load() for name, entry in sorted({**_installed(), **DECLARED}.items())},
}


@dataclass
class Case:
    """How to build one connector over a mocked source, and a request that yields rows."""

    build: Callable[[Path], tuple[Connector, list]]  # the connector, and its HTTP requests
    request: dict[str, Any]
    window: dict[str, str]
    secrets: dict[str, str] = field(default_factory=dict)

    @property
    def body(self) -> dict[str, Any]:
        return {**self.request, "window": self.window}


def _served(built, served) -> tuple[Connector, list]:
    return built[0], served.requests


def _local(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    (root / "day.csv").write_text(
        "entity,field,event_time,value\ns1,close,2026-01-02T21:00:00Z,10.5\n"
    )
    return LocalFileConnector(root), []


def _edgar_facts(_root: Path):
    connector, recorder, _sleeps = edgar._connector(edgar._facts([edgar.ORIGINAL]))
    return connector, recorder.requests


def _edgar_filings(_root: Path):
    connector, server = edgar_filings._connector(edgar_filings._bodies())
    return connector, server.requests


def _fred(_root: Path):
    pages = fred.Pages(fred.VINTAGES)
    return _served(fred._connector(pages), pages)


def _tiingo_news(_root: Path):
    feed = tiingo.Feed([tiingo._article(1)])
    return _served(tiingo._news(feed), feed)


def _tiingo_eod(_root: Path):
    prices = tiingo.Prices([tiingo._bar("2024-03-01")])
    return _served(tiingo._eod(prices), prices)


def _hd_http(_root: Path):
    delivery = historicaldata.Delivery(historicaldata.DELIVERY)
    return _served(historicaldata._http(delivery), delivery)


def _hd_archive(root: Path):
    return historicaldata._archive(root), []


def _secmaster_vendor(root: Path):
    from tessera_trading_securitymaster import VendorLifecycleConnector

    return VendorLifecycleConnector(local_root=secmaster_fixture.write_library(root)), []


def _secmaster_edgar(_root: Path):
    from tessera_trading_securitymaster import EdgarFilingsConnector

    seen: list[str] = []
    client = httpx.Client(transport=secmaster_fixture.edgar_transport(seen))
    connector = EdgarFilingsConnector(
        user_agent=secmaster_fixture.USER_AGENT,
        client=client,
        sleep=lambda _: None,
        monotonic=lambda: 0.0,
    )
    return connector, seen


QUARTER = {"start": "2024-01-01", "end": "2024-03-31"}
CASES: dict[str, Case] = {
    "local_files": Case(
        _local, {"paths": ["day.csv"]}, {"start": "2026-01-02", "end": "2026-01-02"}
    ),
    "edgar_companyfacts": Case(_edgar_facts, {"ciks": [1234567]}, QUARTER),
    "edgar_submissions": Case(_edgar_filings, {"ciks": [100]}, QUARTER),
    "fred_alfred": Case(_fred, {"series_ids": ["SYNTH01"]}, fred.WINDOW, {"api_key": fred.KEY}),
    "tiingo_news": Case(
        _tiingo_news, {"tickers": ["SYNA"]}, tiingo.NEWS_WINDOW, {"api_key": tiingo.KEY}
    ),
    "tiingo_eod": Case(
        _tiingo_eod, {"tickers": ["SYNA"]}, tiingo.EOD_WINDOW, {"api_key": tiingo.KEY}
    ),
    "historicaldata_archive": Case(
        _hd_archive,
        {"paths": ["day_by_symbol/KO_day.csv"]},
        {"start": "2022-09-01", "end": "2022-09-30"},
    ),
    "historicaldata_http": Case(
        _hd_http,
        {"collection": "day_by_date", "include_symbols_csv": True},
        historicaldata.WINDOW,
        {
            "download_link": historicaldata.LINK,
            "api_key": "synthetic-hd-key-0123456789",  # gitleaks:allow
        },
    ),
    "secmaster_vendor": Case(_secmaster_vendor, {}, QUARTER),
    "secmaster_edgar": Case(_secmaster_edgar, {"ciks": [min(secmaster_fixture.FILERS)]}, QUARTER),
}
every_connector = pytest.mark.parametrize("name", sorted(CLASSES))
every_case = pytest.mark.parametrize("name", sorted(CASES))


@pytest.fixture(autouse=True)
def _trading(monkeypatch):
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))


def _first_row(monkeypatch, cls: type[Connector], change) -> None:
    """Make the installed connector version emit a changed first row (a simulated bug)."""
    real = cls.normalize
    done: list[bool] = []

    def normalize(self, payload):
        for obs in real(self, payload):
            if not done:
                done.append(True)
                obs = change(obs)
            yield obs

    monkeypatch.setattr(cls, "normalize", normalize)


# -- what a connector declares -------------------------------------------------------------


def test_every_declared_entry_point_has_a_case():
    assert set(DECLARED) <= set(CASES)
    assert {"edgar_companyfacts", "fred_alfred", "tiingo_eod", "historicaldata_http"} <= set(
        DECLARED
    )
    ids = [cls.connector_id for cls in CLASSES.values()]
    assert len(set(ids)) == len(ids)


@every_connector
def test_a_connector_declares_its_identity_limits_and_request_schema(name):
    cls = CLASSES[name]
    assert issubclass(cls, Connector) and cls.runnable()
    assert re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*", cls.connector_id)
    assert str(cls.connector_version)
    assert cls.known_at_basis in ("retrieved", "source")
    assert re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", cls.licence_label)
    limits = cls.limits
    assert limits.max_runs_per_day >= 1 and limits.max_window_days >= 1
    assert limits.cost_cents_per_run >= 0
    schema = cls.request_model.model_json_schema()
    assert schema["additionalProperties"] is False
    # A vendor key is an operator secret, so no request names one.
    assert not set(cls.secret_names) & set(schema.get("properties", {}))


@every_case
def test_a_request_is_checked_against_the_model(name):
    model, case = CLASSES[name].request_model, CASES[name]
    assert model.model_validate(case.request)
    with pytest.raises(ValidationError):
        model.model_validate({**case.request, "not_a_field": 1})


@every_case
def test_provenance_is_complete_and_holds_no_secret(name, tmp_path):
    case = CASES[name]
    connector, _requests = case.build(tmp_path / "source")
    provenance = provenance_of(connector)
    assert isinstance(connector, CLASSES[name])
    assert provenance.connector_id == connector.connector_id
    assert provenance == provenance_of(connector)
    log, custody = DatedRowLog(tmp_path / "l.jsonl"), RawCustody(tmp_path / "raw")
    hidden = tuple(case.secrets.values())
    report = ingest(connector, case.body, log=log, custody=custody, redact=hidden)
    assert report.status == "appended", report.error
    assert report.connector == provenance
    assert {row.source for row in log.rows()} == {connector.connector_id}
    kept = {entry["sha256"] for entry in custody.index()}
    assert {row.payload_sha256 for row in log.rows()} <= kept
    text = json.dumps([provenance.to_json(), report.to_json()]) + repr(connector)
    assert not [value for value in hidden if value in text]


# -- row lengths ---------------------------------------------------------------------------


def _attribute_name(length):
    return lambda obs: replace(obs, attributes=(("n" * length, "x"),))


def _attribute_text(length):
    return lambda obs: replace(obs, attributes=(("name", "x" * length),))


def _attribute_count(count):
    return lambda obs: replace(obs, attributes=tuple((f"a{i:02d}", "x") for i in range(count)))


def _text(part):
    return lambda length: lambda obs: replace(obs, **{part: "x" * length})


BOUNDS = {
    "entity": (_text("entity"), MAX_KEY_TEXT),
    "field": (_text("field"), MAX_KEY_TEXT),
    "dimension": (_text("dimension"), MAX_KEY_TEXT),
    "value": (_text("value"), MAX_VALUE_TEXT),
    "attribute_name": (_attribute_name, MAX_ATTRIBUTE_NAME),
    "attribute_text": (_attribute_text, MAX_ATTRIBUTE_TEXT),
    "attribute_count": (_attribute_count, MAX_ATTRIBUTES),
}


@every_case
@pytest.mark.parametrize("bound", sorted(BOUNDS))
def test_a_row_at_the_limit_passes_and_one_over_halts_naming_it(name, bound, tmp_path, monkeypatch):
    case, cls = CASES[name], CLASSES[name]
    change, limit = BOUNDS[bound]
    connector, _requests = case.build(tmp_path / "source")
    with monkeypatch.context() as patch:
        _first_row(patch, cls, change(limit))
        report = validate_ingest(connector, case.body)
        assert report.status == "validated", report.error
    with monkeypatch.context() as patch:
        _first_row(patch, cls, change(limit + 1))
        report = validate_ingest(connector, case.body)
    assert report.status == "halted"
    assert re.search(r"\brow 1\b.*1-based; entity=.*field=.*event_time=", report.error)
    assert str(limit + 1) in report.error and str(limit) in report.error


def test_an_over_long_edgar_concept_or_unit_names_both_lengths(tmp_path):
    def validate(concept, unit="USD"):
        facts = {"us-gaap": {concept: {"units": {unit: [edgar.ORIGINAL]}}}}
        connector, _, _ = edgar._connector({"cik": 1234567, "facts": facts})
        return validate_ingest(connector, {"ciks": [1234567]})

    longest = "C" * edgar.MAX_CONCEPT_CHARS
    unit = "u" * (MAX_KEY_TEXT - len(f"us-gaap/{longest}/"))
    assert validate(longest, unit).status == "validated"
    over = validate(longest + "C")
    assert over.status == "halted" and "221 characters, at most 220 allowed" in over.error
    over = validate(longest, unit + "u")
    assert (
        over.status == "halted" and "longer than 256 characters with its unit (257)" in over.error
    )


def test_the_longest_fred_series_id_fits_a_row_key(tmp_path):
    from tessera_connector_fred import MAX_SERIES_CHARS

    connector, _requests = _fred(tmp_path)
    body = CASES["fred_alfred"].body
    report = validate_ingest(connector, {**body, "series_ids": ["S" * MAX_SERIES_CHARS]})
    assert report.status == "validated", report.error
    report = validate_ingest(connector, {**body, "series_ids": ["S" * (MAX_SERIES_CHARS + 1)]})
    assert report.status == "halted"


def test_an_over_long_tiingo_title_is_cut_to_the_value_limit(tmp_path):
    feed = tiingo.Feed([tiingo._article(1, title="t" * (MAX_VALUE_TEXT + 1))])
    connector, _sleeps = tiingo._news(feed)
    log = DatedRowLog(tmp_path / "l.jsonl")
    report = ingest(
        connector, CASES["tiingo_news"].body, log=log, custody=RawCustody(tmp_path / "raw")
    )
    assert report.status == "appended", report.error
    (title,) = [row.value for row in log.rows() if row.field == "news.title"]
    assert title == "t" * MAX_VALUE_TEXT


def test_an_over_long_historicaldata_name_names_its_line_and_lengths():
    from tessera_trading_historicaldata.hdnet import SYMBOLS_COLUMNS, symbols_observations

    from tessera_control.connector_kit import ConnectorError

    def rows(length):
        record = ["KO", "", "n" * length, "CS", "XNYS", "active", "", "0000021344", ""]
        content = historicaldata._csv(SYMBOLS_COLUMNS, [record])
        return list(symbols_observations(content, historicaldata.NOW))

    assert rows(MAX_VALUE_TEXT)
    with pytest.raises(ConnectorError, match="name has 4097 characters, at most 4096 allowed"):
        rows(MAX_VALUE_TEXT + 1)


# -- dry run, then replay from custody -----------------------------------------------------


@every_case
def test_validate_then_a_fix_then_replay_needs_no_second_download(name, tmp_path, monkeypatch):
    case, cls = CASES[name], CLASSES[name]
    connector, requests = case.build(tmp_path / "source")
    path = tmp_path / "log" / "rows.jsonl"
    custody = RawCustody(tmp_path / "raw")
    with monkeypatch.context() as patch:
        _first_row(patch, cls, _text("field")(MAX_KEY_TEXT + 1))
        halted = validate_ingest(connector, case.body, log=DatedRowLog(path), custody=custody)
    assert halted.status == "halted" and halted.appended == 0 and "row 1" in halted.error
    assert not path.exists() and custody.ingests() == []
    sent = len(requests)

    def no_fetch(*_args, **_kwargs):
        raise AssertionError("a replay must not fetch")

    with monkeypatch.context() as patch:
        patch.setattr(cls, "fetch", no_fetch)
        log = DatedRowLog(path)
        done = replay_ingest(connector, log=log, custody=custody)
        again = replay_ingest(connector, log=log, custody=custody)
    assert done.status == "appended", done.error
    assert done.appended == len(DatedRowLog(path)) > 0
    assert done.replayed_from == halted.ingest_id
    assert again.status == "unchanged"
    assert len(requests) == sent
    # The rows are as old as the download, not as the replay.
    downloaded = max(payload["retrieved_at"] for payload in halted.payloads)
    assert all(row.known_at <= downloaded for row in log.rows())


@every_case
def test_the_data_api_validates_without_a_slot_and_replays_the_fix(name, tmp_path, monkeypatch):
    case, cls = CASES[name], CLASSES[name]
    connector, requests = case.build(tmp_path / "source")
    monkeypatch.setattr(cls, "from_operator", classmethod(lambda *_args: connector))
    monkeypatch.setitem(research_data_commands.BUILTIN_CONNECTORS, cls.connector_id, cls)
    monkeypatch.setattr(research_data_commands, "discover_connectors", lambda: ())
    (tmp_path / "home").mkdir()
    env, client, owner = api._world(tmp_path / "home")
    assert set(case.secrets) == set(cls.secret_names)
    operator: dict[str, Any] = {"max_runs_per_day": 1}
    operator["secrets"] = {key: "credential-ref:" + key.replace("_", "-") for key in case.secrets}
    config = {
        "data_root": str(tmp_path / "home" / "data"),
        "daily_cost_cents_max": 100,
        "connectors": {cls.connector_id: operator},
    }
    write_private(env.state / "research-data.json", json.dumps(config))
    for key, value in case.secrets.items():
        write_private(env.state / "research-data-secrets" / key.replace("_", "-"), value)
    base = f"/data/connectors/{cls.connector_id}"
    body = {"request": case.request, "window": case.window}
    with monkeypatch.context() as patch:
        _first_row(patch, cls, _text("field")(MAX_KEY_TEXT + 1))
        checked = api._post(client, base + "/validate", body, owner, "v1")
    assert checked.status_code == 200, checked.text
    assert checked.json()["status"] == "halted"
    assert "257 characters, at most 256" in checked.json()["report"]["error"]
    assert client.get("/data/requests", headers=owner).json()["requests"] == []
    verified = client.get(f"/data/logs/{cls.connector_id}/verify", headers=owner).json()
    assert verified["ok"] and verified["entries"] == 0
    sent = len(requests)
    ingest_id = checked.json()["ingest_id"]
    replayed = api._post(client, base + "/replay", {"ingest_id": ingest_id}, owner, "y1")
    assert replayed.status_code == 200, replayed.text
    row = replayed.json()
    assert row["status"] == "succeeded", row["result"]
    assert row["result"]["appended"] > 0 and row["request"]["replay_of"] == ingest_id
    assert len(requests) == sent
    # Neither call spent the one run of the day.
    proposed = api._ingest(client, owner, "p1", connector_id=cls.connector_id, **body).json()
    ran = api._decide(client, f"/data/ingests/{proposed['id']}/run", proposed, owner, "r1")
    assert ran.status_code == 200, ran.text
    text = checked.text + replayed.text + ran.text
    assert not [value for value in case.secrets.values() if value in text]
