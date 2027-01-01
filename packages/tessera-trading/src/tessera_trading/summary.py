"""The Trading module summary: packages, vendor data freshness, paper posture and kill switch.

Read-only. Vendor data is described without being read: the custody tier comes from the
connector's declared licence label, and freshness comes from the modification times of the
archive's manifest files. No manifest or data file is opened, and no path is returned.

Something this process cannot see is reported as such. In particular the kill switch is
``not_configured`` unless the caller supplies the operator config that names one, because no
instance-level setting does.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import stat
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_control.store import Conflict
from tessera_control.trading_plugins import (
    locked_plan_extension,
    trading_connectors,
    trading_plugin_report,
)
from tessera_trading.safety import (
    CustodyTier,
    LiveExecutionOut,
    Mode,
    custody_problem,
    custody_tier,
)

# The published Trading distributions. A package that is not installed cannot report itself, so
# the catalog is data shipped with this one; nothing here imports or depends on a listed package.
CATALOG = Path(__file__).with_name("distributions.json")
MANIFEST_NAMES = ("manifest.json", "last-21-days_manifest.json")
MAX_FOLDERS = 1000  # folders looked at under one archive root
_CONNECTOR_PREFIX = "trading."


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PackageOut(_Out):
    name: str
    # ``source_only``: importable, but not an installed distribution, so it has no version.
    state: Literal["installed", "source_only", "not_installed"]
    version: str | None


class PluginOut(_Out):
    group: str
    name: str
    error: str | None


class FreshnessOut(_Out):
    state: Literal[
        "ok",
        "not_configured",
        "no_local_archive",
        "refused",
        "missing",
        "unreadable",
        "manifest_missing",
    ]
    basis: Literal["manifest_modified_time"] = "manifest_modified_time"
    manifests: int = 0
    newest_manifest_at: str | None = None
    age_days: float | None = None
    truncated: bool = False


class VendorSourceOut(_Out):
    connector_id: str
    available: bool
    configured: bool
    licence_label: str | None
    custody_tier: CustodyTier
    handled_as_licensed: bool
    problem: str | None
    freshness: FreshnessOut


class VendorDataOut(_Out):
    config: Literal["configured", "not_configured", "invalid"]
    contents_read: Literal[False] = False
    sources: list[VendorSourceOut]


class PostureOut(_Out):
    execution: Literal["paper_only"] = "paper_only"
    module_enabled: Literal[True] = True
    plan: Literal["locked", "none", "no_trading_extension", "unreadable"]


class KillSwitchOut(_Out):
    state: Literal["engaged", "disengaged", "not_configured", "unknown"]
    source: Literal["operator_config"] | None
    detail: str


class IssueOut(_Out):
    severity: Literal["info", "warning"]
    code: str
    subject: str


class TradingSummaryOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    health: Literal["ok", "attention"]
    issues: list[IssueOut]
    packages: list[PackageOut]
    plugins: list[PluginOut]
    vendor_data: VendorDataOut
    posture: PostureOut
    kill_switch: KillSwitchOut


def _utc(instant: datetime) -> str:
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- packages ------------------------------------------------------------------------------


def trading_distributions() -> tuple[str, ...] | None:
    """The names in the packaged catalog, or None when it cannot be read. Read at use, because
    other surfaces import this module and need no catalog."""
    try:
        listed = json.loads(CATALOG.read_text(encoding="utf-8"))["distributions"]
        names = tuple(item["name"] for item in listed)
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        return None
    return names if all(isinstance(name, str) for name in names) else None


def package_states(names: tuple[str, ...]) -> list[PackageOut]:
    """Each named distribution and its installed version, without importing any."""
    found = []
    for name in names:
        try:
            version = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            present = importlib.util.find_spec(name.replace("-", "_")) is not None
            state = "source_only" if present else "not_installed"
            found.append(PackageOut(name=name, state=state, version=None))
        else:
            found.append(PackageOut(name=name, state="installed", version=version))
    return found


# -- vendor data ---------------------------------------------------------------------------


def _manifest_times(root: Path) -> tuple[list[float], bool]:
    """Modification times of the manifests at ``root`` and one level down. Symlinks are not
    followed and nothing is opened."""
    folders, truncated = [root], False
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if len(folders) > MAX_FOLDERS:
                    truncated = True
                    break
                folders.append(Path(entry.path))
    times = []
    for folder in folders:
        for name in MANIFEST_NAMES:
            try:
                info = os.lstat(folder / name)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                times.append(info.st_mtime)
    return times, truncated


def _freshness(settings: Mapping[str, Any], now: datetime) -> FreshnessOut:
    root = settings.get("local_root")
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        return FreshnessOut(state="no_local_archive")
    try:
        times, truncated = _manifest_times(Path(root))
    except (FileNotFoundError, NotADirectoryError):
        return FreshnessOut(state="missing")
    except (OSError, ValueError):
        return FreshnessOut(state="unreadable")
    if not times:
        return FreshnessOut(state="manifest_missing", truncated=truncated)
    newest = datetime.fromtimestamp(max(times), UTC)
    return FreshnessOut(
        state="ok",
        manifests=len(times),
        newest_manifest_at=_utc(newest),
        age_days=round((now - newest).total_seconds() / 86400, 2),
        truncated=truncated,
    )


def vendor_data(store: Any, now: datetime) -> VendorDataOut:
    """Each Trading connector's custody tier and, for a local archive, manifest freshness."""
    config_state, configured = "configured", {}
    try:
        configured = dict(store.data_config().connectors)
    except Conflict as error:
        missing = str(error).startswith("data_not_configured")
        config_state = "not_configured" if missing else "invalid"
    classes = {cid: cls for cid, cls, _error in trading_connectors()}
    names = set(classes) | {cid for cid in configured if cid.startswith(_CONNECTOR_PREFIX)}
    sources = []
    for connector_id in sorted(names):
        connector, entry = classes.get(connector_id), configured.get(connector_id)
        label = getattr(connector, "licence_label", None)
        label = label if isinstance(label, str) else None
        tier = custody_tier(label)
        settings = {} if entry is None else entry.settings
        problem = custody_problem(tier, settings)
        if entry is None:
            freshness = FreshnessOut(state="not_configured")
        elif problem is not None:  # the tier is settled before the archive is looked at
            freshness = FreshnessOut(state="refused")
        else:
            freshness = _freshness(settings, now)
        sources.append(
            VendorSourceOut(
                connector_id=connector_id,
                available=connector is not None,
                configured=entry is not None,
                licence_label=label,
                custody_tier=tier,
                handled_as_licensed=tier != "public",
                problem=problem,
                freshness=freshness,
            )
        )
    return VendorDataOut(config=config_state, sources=sources)


# -- posture and kill switch ---------------------------------------------------------------


def posture(database_path: Any) -> PostureOut:
    try:
        extension = locked_plan_extension(database_path)
    except Conflict:
        return PostureOut(plan="unreadable")
    if extension is None:
        return PostureOut(plan="none")
    return PostureOut(plan="locked" if extension else "no_trading_extension")


def kill_switch(operator_config: Path | None = None) -> KillSwitchOut:
    """The operator's kill switch, as the paper action boundary itself would judge it.

    ``operator_config`` is the operator's own file and comes only from the local command."""
    if operator_config is None:
        return KillSwitchOut(
            state="not_configured",
            source=None,
            detail="No instance setting names a kill switch, so its state is not known here. "
            "The operator can check one with `tessera trading summary --operator-config PATH`.",
        )
    try:
        from tessera_trading_tournament.capital_boundary import ActionBoundary, OperatorConfig
        from tessera_trading_tournament.records import TournamentRefused
    except ImportError:
        return KillSwitchOut(
            state="unknown",
            source="operator_config",
            detail="tessera-trading-tournament is not installed, so the switch cannot be checked.",
        )
    try:
        boundary = ActionBoundary(OperatorConfig.load(operator_config), verifier=None)
    except TournamentRefused:
        return KillSwitchOut(
            state="unknown", source="operator_config", detail="The operator config is not valid."
        )
    try:
        # The boundary checks its switch first and then refuses a request without a mode, so this
        # request can never be authorized. Only the reason for the refusal matters.
        boundary.authorize({})
    except TournamentRefused as refusal:
        if refusal.code == "kill_switch_engaged":
            return KillSwitchOut(
                state="engaged",
                source="operator_config",
                detail="The switch file exists or cannot be checked; paper actions are refused.",
            )
        if refusal.code == "mode_invalid":
            return KillSwitchOut(
                state="disengaged",
                source="operator_config",
                detail="The switch file is absent from its directory.",
            )
    return KillSwitchOut(
        state="unknown", source="operator_config", detail="The switch could not be evaluated."
    )


# -- the summary ---------------------------------------------------------------------------


def _issues(
    plugins: list[PluginOut], vendor: VendorDataOut, plan: PostureOut, switch: KillSwitchOut
) -> list[IssueOut]:
    found: list[tuple[str, str, str]] = [
        ("warning", "plugin_failed", f"{p.group}:{p.name}") for p in plugins if p.error
    ]
    if vendor.config != "configured":
        severity = "warning" if vendor.config == "invalid" else "info"
        found.append((severity, f"data_{vendor.config}", "vendor_data"))
    for source in vendor.sources:
        if source.problem is not None:
            found.append(("warning", source.problem, source.connector_id))
        if source.configured and not source.available:
            found.append(("warning", "connector_unavailable", source.connector_id))
        if source.freshness.state in {"missing", "unreadable", "manifest_missing"}:
            code = f"archive_{source.freshness.state}"
            found.append(("warning", code, source.connector_id))
    if plan.plan != "locked":
        severity = "warning" if plan.plan == "unreadable" else "info"
        found.append((severity, f"plan_{plan.plan}", "posture"))
    if switch.state != "disengaged":
        severity = "info" if switch.state == "not_configured" else "warning"
        found.append((severity, f"kill_switch_{switch.state}", "kill_switch"))
    return [IssueOut(severity=s, code=c, subject=subject) for s, c, subject in found]


def trading_summary(
    store: Any,
    *,
    mode: Mode = "paper",
    operator_config: Path | None = None,
    now: datetime | None = None,
) -> TradingSummaryOut:
    """The whole summary. ``store`` is the instance's research data store."""
    now = now or datetime.now(UTC)
    plugins = [PluginOut(**row) for row in trading_plugin_report()]
    vendor = vendor_data(store, now)
    plan = posture(store.database_path)
    switch = kill_switch(operator_config)
    issues = _issues(plugins, vendor, plan, switch)
    names = trading_distributions()
    if names is None:
        issues.append(
            IssueOut(severity="warning", code="package_catalog_unreadable", subject="packages")
        )
    return TradingSummaryOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now),
        health="attention" if any(i.severity == "warning" for i in issues) else "ok",
        issues=issues,
        packages=package_states(names or ()),
        plugins=plugins,
        vendor_data=vendor,
        posture=plan,
        kill_switch=switch,
    )
