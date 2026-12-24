"""Report memory limits, use and suggested bounds of the Tessera units on an agent host.

Read-only: it runs ``systemctl show`` and reads files under ``/sys/fs/cgroup`` and ``/proc``. It
starts, stops and restarts nothing, writes no file and needs no root (a value it may not read is
reported as unknown). It imports only the standard library, so it can be copied to a host.

    python3 dev/agent_host_probe.py                     # table
    python3 dev/agent_host_probe.py --json              # JSON
    python3 dev/agent_host_probe.py --unit tessera-agents --format both

The suggestions are arithmetic on what was observed since each unit started. Run it after the
units have done representative work; an idle unit's peak says little.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA = "tessera-agent-host-probe/1"
MIB = 1024 * 1024
UNLIMITED = "max"
DEFAULT_UNITS = (
    "tessera-control",
    "tessera-agents",
    "tessera-approver",
    "tessera-reasoning",
    "tessera-a2a-peer",
)
# Lowest (MemoryHigh, MemoryMax) ever suggested, in MiB. For the four units with a shipped
# 20-memory.conf these are its values, so a short observation never argues below them.
FLOORS_MIB = {
    "tessera-control": (768, 1024),
    "tessera-agents": (512, 768),
    "tessera-approver": (192, 256),
    "tessera-reasoning": (384, 512),
    "tessera-a2a-peer": (256, 384),
}
DEFAULT_FLOOR_MIB = (256, 384)
HIGH_HEADROOM = 1.5  # MemoryHigh over the observed peak
MAX_HEADROOM = 1.25  # MemoryMax over MemoryHigh
STEP_MIB = 32
NEAR_LIMIT = 0.95  # a peak this close to a limit was probably held down by it
HOST_SHARE = 0.8  # suggested MemoryMax values together should stay under this share of RAM

PROPERTIES = (
    "LoadState",
    "ActiveState",
    "SubState",
    "MainPID",
    "ControlGroup",
    "MemoryHigh",
    "MemoryMax",
    "MemorySwapMax",
    "MemoryCurrent",
    "MemoryPeak",
    "MemorySwapCurrent",
)
CGROUP_FILES = {
    "current": "memory.current",
    "peak": "memory.peak",
    "high": "memory.high",
    "max": "memory.max",
    "swap_current": "memory.swap.current",
    "swap_max": "memory.swap.max",
}
SYSTEMD_NAMES = {
    "current": "MemoryCurrent",
    "peak": "MemoryPeak",
    "high": "MemoryHigh",
    "max": "MemoryMax",
    "swap_current": "MemorySwapCurrent",
    "swap_max": "MemorySwapMax",
}
_UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@-]{0,200}\Z")
_UINT64_UNSET = 2**64 - 1

Amount = int | str | None  # bytes, "max" (unlimited) or None (unknown)


def read_text(path: Path) -> str | None:
    """A small file's text, or None when it is absent or unreadable."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(MIB)
    except OSError:
        return None


def systemctl_show(unit: str) -> str | None:
    """``systemctl show`` output for one unit, or None when systemd cannot answer."""
    command = ["systemctl", "show", "--no-pager", "--property=" + ",".join(PROPERTIES), "--", unit]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


@dataclass(frozen=True)
class Readers:
    """Every contact with the host, replaceable in tests."""

    show: Callable[[str], str | None] = systemctl_show
    read: Callable[[Path], str | None] = read_text
    cgroup_root: Path = Path("/sys/fs/cgroup")
    proc_root: Path = Path("/proc")


def unit_name(value: str) -> str:
    """The unit name without ``.service``; refuses anything that is not a plain unit name."""
    name = value.removesuffix(".service")
    if _UNIT.match(name) is None:
        raise ValueError("not a unit name")
    return name


def parse_show(text: str | None) -> dict[str, str]:
    return dict(line.split("=", 1) for line in (text or "").splitlines() if "=" in line)


def parse_amount(text: str | None) -> Amount:
    """A cgroup or systemd amount: bytes, ``"max"`` for unlimited, None for unknown."""
    value = (text or "").strip()
    if value in {"max", "infinity"}:
        return UNLIMITED
    if not (value.isascii() and value.isdigit()):
        return None  # "", "[not set]"
    return None if int(value) == _UINT64_UNSET else int(value)


def parse_kib_fields(text: str | None) -> dict[str, int]:
    """``Name:  123 kB`` lines (``/proc/meminfo``, ``/proc/PID/status``) in bytes."""
    found = re.findall(r"^(\w+):\s+(\d+) kB\s*$", text or "", re.MULTILINE)
    return {name: int(value) * 1024 for name, value in found}


def parse_swaps(text: str | None) -> tuple[int, int] | None:
    """(total, used) bytes from ``/proc/swaps``; None when it was not readable."""
    if text is None:
        return None
    rows = [line.split() for line in text.splitlines()[1:]]
    sizes = [row[-3:-1] for row in rows if len(row) >= 5]
    sizes = [row for row in sizes if all(value.isdigit() for value in row)]
    return sum(int(s[0]) for s in sizes) * 1024, sum(int(s[1]) for s in sizes) * 1024


def host_memory(readers: Readers) -> dict[str, Any]:
    info = parse_kib_fields(readers.read(readers.proc_root / "meminfo"))
    total, free = info.get("SwapTotal"), info.get("SwapFree")
    source = "meminfo"
    if total is None or free is None:
        swaps = parse_swaps(readers.read(readers.proc_root / "swaps"))
        source = None if swaps is None else "swaps"
        total, used = swaps or (None, None)
    else:
        used = total - free
    return {
        "memory_total_bytes": info.get("MemTotal"),
        "memory_available_bytes": info.get("MemAvailable"),
        "swap_total_bytes": total,
        "swap_used_bytes": used,
        "swap_source": source,
    }


def cgroup_directory(readers: Readers, unit: str, control_group: str | None) -> Path | None:
    """The unit's cgroup v2 directory. systemd names it; without systemd, try its default place."""
    if readers.read(readers.cgroup_root / "cgroup.controllers") is None:
        return None  # not cgroup v2, or not readable
    relative = PurePosixPath((control_group or f"/system.slice/{unit}.service").lstrip("/"))
    if not relative.parts or ".." in relative.parts:
        return None
    path = readers.cgroup_root / relative
    return None if readers.read(path / "cgroup.procs") is None else path


def resident_memory(readers: Readers, directory: Path | None, main_pid: str | None):
    """Summed (VmRSS, VmHWM) of the unit's processes; (None, None) when none is readable."""
    pids: set[str] = set()
    if directory is not None:
        pids.update((readers.read(directory / "cgroup.procs") or "").split())
    if not pids and main_pid not in (None, "", "0"):
        pids.add(main_pid)
    current, peak = [], []
    for pid in sorted(pids):
        if not pid.isdigit():
            continue
        status = parse_kib_fields(readers.read(readers.proc_root / pid / "status"))
        if "VmRSS" in status:
            current.append(status["VmRSS"])
            peak.append(status.get("VmHWM", status["VmRSS"]))
    return (sum(current), sum(peak)) if current else (None, None)


def _round_up(value: float) -> int:
    step = STEP_MIB * MIB
    return math.ceil(value / step) * step


def recommend(unit: str, memory: dict[str, Any]) -> dict[str, Any]:
    """Suggested MemoryHigh and MemoryMax: headroom over the observed peak, never below a floor."""
    floor_high, floor_max = (x * MIB for x in FLOORS_MIB.get(unit, DEFAULT_FLOOR_MIB))
    current, rss_peak = memory["current_bytes"], memory["rss_peak_bytes"]
    basis, observed = "memory.peak", memory["peak_bytes"]
    if observed is None or (current or 0) > observed:
        # The cgroup counts shared pages once, so summed RSS only stands in for a missing peak
        # (kernels before 5.19), where current use alone would hide an earlier high.
        use_rss = observed is None and rss_peak is not None and rss_peak > (current or 0)
        basis, observed = ("rss_peak", rss_peak) if use_rss else ("memory.current", current)
    if observed is None:
        return {
            "memory_high_bytes": floor_high,
            "memory_max_bytes": floor_max,
            "basis": "floor",
            "observed_bytes": None,
            "rationale": "Nothing was measured, so this is the floor. Run again under load.",
        }
    swapped = memory["swap_current_bytes"] or 0
    demand = observed + swapped
    high = max(floor_high, _round_up(demand * HIGH_HEADROOM))
    maximum = max(floor_max, _round_up(high * MAX_HEADROOM))
    parts = [f"{basis} {_size(observed)}"]
    if swapped:
        parts.append(f"plus {_size(swapped)} in swap")
    if high == floor_high:
        parts.append("the floor covers it with headroom")
    else:
        parts.append(f"times {HIGH_HEADROOM} for high, times {MAX_HEADROOM} again for max")
    limits = [x for x in (memory["high_bytes"], memory["max_bytes"]) if isinstance(x, int)]
    if limits and observed >= NEAR_LIMIT * min(limits):
        parts.append("the peak is at the current limit, so the real need may be higher")
    return {
        "memory_high_bytes": high,
        "memory_max_bytes": maximum,
        "basis": basis,
        "observed_bytes": observed,
        "rationale": "; ".join(parts) + ".",
    }


def _unit_notes(state: dict[str, Any], memory: dict[str, Any]) -> list[str]:
    if state["load"] == "not-found":
        return ["not installed"]
    notes = []
    if state["active"] is None:
        notes.append("systemd did not answer")
    elif state["active"] != "active":
        notes.append("not running: no current use to measure")
    high, maximum = memory["high_bytes"], memory["max_bytes"]
    for label, value in (("MemoryHigh", high), ("MemoryMax", maximum)):
        if value == UNLIMITED:
            notes.append(f"{label} is not set")
    if isinstance(high, int) and isinstance(maximum, int) and high >= maximum:
        notes.append("MemoryHigh is not below MemoryMax")
    if isinstance(maximum, int) and memory["swap_max_bytes"] == UNLIMITED:
        notes.append("MemorySwapMax is not set: memory over MemoryMax can move to swap")
    return notes


def probe_unit(readers: Readers, unit: str) -> dict[str, Any]:
    shown = parse_show(readers.show(unit + ".service"))
    state = {
        "load": shown.get("LoadState") or None,
        "active": shown.get("ActiveState") or None,
        "sub": shown.get("SubState") or None,
    }
    directory = cgroup_directory(readers, unit, shown.get("ControlGroup"))
    memory: dict[str, Any] = {}
    from_cgroup = from_systemd = False
    for key, filename in CGROUP_FILES.items():
        value = None if directory is None else parse_amount(readers.read(directory / filename))
        if value is not None:
            from_cgroup = True
        else:
            # A stopped unit has no cgroup, but systemd still knows its configured limits.
            value = parse_amount(shown.get(SYSTEMD_NAMES[key]))
            from_systemd = from_systemd or value is not None
        memory[key + "_bytes"] = value
    if state["load"] == "not-found":
        # systemd answers with defaults for a unit that does not exist; they are not its limits.
        memory = dict.fromkeys(memory)
        from_systemd = False
    rss, rss_peak = resident_memory(readers, directory, shown.get("MainPID"))
    memory |= {"rss_bytes": rss, "rss_peak_bytes": rss_peak}
    sources = [("cgroup", from_cgroup), ("systemctl", from_systemd)]
    return {
        "unit": unit + ".service",
        "state": state,
        "sources": [name for name, used in sources if used],
        "memory": memory,
        "recommendation": recommend(unit, memory),
        "notes": _unit_notes(state, memory),
    }


def probe(readers: Readers, units: tuple[str, ...] | list[str] = DEFAULT_UNITS) -> dict[str, Any]:
    names = list(dict.fromkeys(unit_name(unit) for unit in units))
    host = host_memory(readers)
    rows = [probe_unit(readers, name) for name in names]
    notes = []
    if readers.read(readers.cgroup_root / "cgroup.controllers") is None:
        notes.append("cgroup v2 is not readable here; unit figures come from systemctl only")
    # Only installed units count against this host's RAM.
    installed = [row for row in rows if row["state"]["load"] != "not-found"]
    wanted = sum(row["recommendation"]["memory_max_bytes"] for row in installed)
    total = host["memory_total_bytes"]
    if total is not None and wanted > HOST_SHARE * total:
        notes.append(
            f"the suggested MemoryMax values add up to {_size(wanted)}, over "
            f"{HOST_SHARE:.0%} of this host's {_size(total)} of RAM"
        )
    return {
        "schema": SCHEMA,
        "read_only": True,
        "cgroup_v2": readers.read(readers.cgroup_root / "cgroup.controllers") is not None,
        "host": host,
        "units": rows,
        "notes": notes,
    }


def _size(value: Amount) -> str:
    if value is None:
        return "-"
    return "none" if value == UNLIMITED else f"{value / MIB:.0f}M"


def render_table(report: dict[str, Any]) -> str:
    """Sizes in MiB; ``none`` is no limit and ``-`` is unknown."""
    header = "UNIT STATE CURRENT PEAK RSS RSS-PEAK SWAP HIGH MAX SWAP-MAX SUGGEST-HIGH SUGGEST-MAX"
    keys = "current peak rss rss_peak swap_current high max swap_max".split()
    rows = [header.split()]
    for row in report["units"]:
        state = row["state"]
        shown = state["load"] if state["load"] == "not-found" else state["active"]
        advice = row["recommendation"]
        rows.append(
            [row["unit"].removesuffix(".service"), shown or "unknown"]
            + [_size(row["memory"][key + "_bytes"]) for key in keys]
            + [_size(advice["memory_high_bytes"]), _size(advice["memory_max_bytes"])]
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = [
        "  ".join(
            cell.ljust(width) if i < 2 else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(row, widths, strict=True))
        ).rstrip()
        for row in rows
    ]
    host = report["host"]
    lines += [
        "",
        f"Host: RAM {_size(host['memory_total_bytes'])}, "
        f"available {_size(host['memory_available_bytes'])}; "
        f"swap {_size(host['swap_total_bytes'])}, used {_size(host['swap_used_bytes'])}",
        "",
    ]
    for row in report["units"]:
        notes = [*row["notes"], row["recommendation"]["rationale"]]
        lines.append(f"{row['unit'].removesuffix('.service')}: " + " | ".join(notes))
    lines += [f"note: {note}" for note in report["notes"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, *, readers: Readers | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument(
        "--unit",
        action="append",
        metavar="NAME",
        help="unit to report, repeatable (default: the five Tessera units)",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--format", choices=("table", "json", "both"), default="table")
    output.add_argument("--json", action="store_const", const="json", dest="format")
    args = parser.parse_args(argv)
    try:
        units = [unit_name(unit) for unit in args.unit or DEFAULT_UNITS]
    except ValueError:
        parser.error("--unit takes a plain service name")
    report = probe(readers or Readers(), units)
    if args.format in {"table", "both"}:
        sys.stdout.write(render_table(report))
    if args.format == "both":
        sys.stdout.write("\n")
    if args.format in {"json", "both"}:
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
