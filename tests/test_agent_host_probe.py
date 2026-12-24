"""The agent host probe, over a synthetic cgroup tree and synthetic systemd output."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("agent_host_probe", ROOT / "dev/agent_host_probe.py")
probe = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = probe  # dataclasses look their module up
SPEC.loader.exec_module(probe)

MIB = 1024 * 1024
UNSET = str(2**64 - 1)
MEMINFO = (
    "MemTotal:       4194304 kB\nMemAvailable:   1048576 kB\n"
    "SwapTotal:      2097152 kB\nSwapFree:       1572864 kB\nHugePages_Total:       0\n"
)
SWAPS = (
    "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
    "/swapfile                               file\t\t1048576\t\t2048\t\t-2\n"
    "/dev/zram0                              partition\t1024\t\t0\t\t100\n"
)


def show(**values):
    base = {"LoadState": "loaded", "ActiveState": "active", "SubState": "running"}
    return "".join(f"{k}={v}\n" for k, v in (base | values).items())


class Host:
    """A host in a temporary directory, recording every read."""

    def __init__(self, root):
        self.cgroup, self.proc = root / "cgroup", root / "proc"
        self.cgroup.mkdir()
        self.proc.mkdir()
        (self.cgroup / "cgroup.controllers").write_text("cpu memory\n")
        (self.proc / "meminfo").write_text(MEMINFO)
        self.shown, self.asked = {}, []

    def unit(self, name, files, pids=(), **shown):
        directory = self.cgroup / "system.slice" / f"{name}.service"
        directory.mkdir(parents=True)
        for filename, value in files.items():
            (directory / filename).write_text(f"{value}\n")
        (directory / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in pids))
        self.shown[f"{name}.service"] = show(ControlGroup=f"/system.slice/{name}.service", **shown)
        return directory

    def process(self, pid, rss, peak):
        (self.proc / str(pid)).mkdir()
        (self.proc / str(pid) / "status").write_text(
            f"Name:\tpython\nVmHWM:\t  {peak * 1024} kB\nVmRSS:\t  {rss * 1024} kB\nThreads:\t1\n"
        )

    @property
    def readers(self):
        def shown(unit):
            self.asked.append(unit)
            return self.shown.get(unit)

        return probe.Readers(show=shown, cgroup_root=self.cgroup, proc_root=self.proc)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def files(current=300, peak=400, high=512, maximum=768, swap=0, swap_max=128):
    def text(value):
        return value if isinstance(value, str) else value * MIB

    return {
        "memory.current": text(current),
        "memory.peak": text(peak),
        "memory.high": text(high),
        "memory.max": text(maximum),
        "memory.swap.current": text(swap),
        "memory.swap.max": text(swap_max),
    }


def one(host, unit="tessera-agents"):
    return probe.probe(host.readers, [unit])["units"][0]


# -- parsing -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("max\n", "max"),
        ("infinity", "max"),
        ("1048576\n", MIB),
        ("0", 0),
        ("[not set]", None),
        (UNSET, None),
        ("", None),
        (None, None),
        ("-1", None),
        ("12 MB", None),
    ],
)
def test_amounts(text, expected):
    assert probe.parse_amount(text) == expected


def test_show_output_keeps_values_with_equals_signs_and_tolerates_nothing():
    assert probe.parse_show("A=1\nB=x=y\nC=\nnoise\n") == {"A": "1", "B": "x=y", "C": ""}
    assert probe.parse_show(None) == {}


def test_cgroup_v2_files_are_read(host):
    host.unit("tessera-agents", files(swap=16), pids=(11, 12))
    host.process(11, 100, 150)
    host.process(12, 50, 60)
    row = one(host)
    assert row["memory"] == {
        "current_bytes": 300 * MIB,
        "peak_bytes": 400 * MIB,
        "high_bytes": 512 * MIB,
        "max_bytes": 768 * MIB,
        "swap_current_bytes": 16 * MIB,
        "swap_max_bytes": 128 * MIB,
        "rss_bytes": 150 * MIB,
        "rss_peak_bytes": 210 * MIB,
    }
    assert row["sources"] == ["cgroup"] and row["notes"] == []
    assert row["state"] == {"load": "loaded", "active": "active", "sub": "running"}


def test_unlimited_units_are_reported_as_such(host):
    host.unit("tessera-agents", files(high="max", maximum="max", swap_max="max"))
    row = one(host)
    assert row["memory"]["max_bytes"] == row["memory"]["high_bytes"] == "max"
    assert row["notes"] == ["MemoryHigh is not set", "MemoryMax is not set"]


def test_unbounded_swap_under_a_limit_is_noted(host):
    host.unit("tessera-agents", files(swap_max="max"))
    assert [n for n in one(host)["notes"] if "MemorySwapMax is not set" in n]


def test_a_missing_peak_file_falls_back_to_systemctl_then_current(host):
    values = files()
    del values["memory.peak"]
    host.unit("tessera-agents", values, MemoryPeak=str(350 * MIB))
    row = one(host)
    assert row["memory"]["peak_bytes"] == 350 * MIB and row["sources"] == ["cgroup", "systemctl"]
    host.shown["tessera-agents.service"] = show(
        ControlGroup="/system.slice/tessera-agents.service", MemoryPeak="[not set]"
    )
    row = one(host)
    assert row["memory"]["peak_bytes"] is None
    assert row["recommendation"]["basis"] == "memory.current"


def test_an_inactive_unit_still_shows_its_configured_limits(host):
    host.shown["tessera-reasoning.service"] = show(
        ActiveState="inactive",
        SubState="dead",
        MainPID="0",
        ControlGroup="",
        MemoryHigh=str(384 * MIB),
        MemoryMax=str(512 * MIB),
        MemorySwapMax=str(128 * MIB),
        MemoryCurrent="[not set]",
        MemoryPeak=UNSET,
    )
    row = one(host, "tessera-reasoning")
    assert row["memory"]["max_bytes"] == 512 * MIB and row["memory"]["current_bytes"] is None
    assert row["sources"] == ["systemctl"]
    assert row["notes"] == ["not running: no current use to measure"]
    assert row["recommendation"]["basis"] == "floor"


def test_a_unit_that_is_not_installed_has_no_limits(host):
    host.shown["tessera-a2a-peer.service"] = show(
        LoadState="not-found", ActiveState="inactive", SubState="dead", MemoryMax="infinity"
    )
    row = one(host, "tessera-a2a-peer")
    assert row["notes"] == ["not installed"] and row["sources"] == []
    assert set(row["memory"].values()) == {None}


def test_without_systemd_the_default_cgroup_place_is_tried(host):
    host.unit("tessera-agents", files())
    host.shown.clear()
    row = one(host)
    assert row["memory"]["current_bytes"] == 300 * MIB
    assert row["notes"] == ["systemd did not answer"]


def test_without_systemd_or_cgroup_v2_everything_is_unknown(tmp_path):
    readers = probe.Readers(
        show=lambda unit: None, cgroup_root=tmp_path / "none", proc_root=tmp_path / "none"
    )
    report = probe.probe(readers)
    assert report["cgroup_v2"] is False and len(report["notes"]) == 1
    assert set(report["host"].values()) == {None}
    for row in report["units"]:
        assert set(row["memory"].values()) == {None}
        assert row["recommendation"]["basis"] == "floor"
    assert "unknown" in probe.render_table(report)


def test_a_control_group_cannot_lead_outside_the_tree(host, tmp_path):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "cgroup.procs").write_text("1\n")
    (tmp_path / "outside" / "memory.current").write_text("5\n")
    host.shown["tessera-agents.service"] = show(ControlGroup="/../outside")
    assert one(host)["memory"]["current_bytes"] is None


# -- host swap -----------------------------------------------------------------------------------


def test_host_memory_and_swap(host):
    assert probe.host_memory(host.readers) == {
        "memory_total_bytes": 4096 * MIB,
        "memory_available_bytes": 1024 * MIB,
        "swap_total_bytes": 2048 * MIB,
        "swap_used_bytes": 512 * MIB,
        "swap_source": "meminfo",
    }


def test_swap_falls_back_to_proc_swaps(host):
    (host.proc / "meminfo").write_text("MemTotal: 1024 kB\n")
    (host.proc / "swaps").write_text(SWAPS)
    found = probe.host_memory(host.readers)
    assert (found["swap_total_bytes"], found["swap_used_bytes"]) == (1025 * MIB, 2 * MIB)
    assert found["swap_source"] == "swaps"
    assert probe.parse_swaps(SWAPS.splitlines()[0]) == (0, 0)
    assert probe.parse_swaps(None) is None


# -- suggestions ---------------------------------------------------------------------------------


def memory(**values):
    keys = [*probe.CGROUP_FILES, "rss", "rss_peak"]
    return {f"{k}_bytes": None for k in keys} | {f"{k}_bytes": v for k, v in values.items()}


def test_a_small_peak_gets_the_floor():
    advice = probe.recommend("tessera-agents", memory(current=80 * MIB, peak=90 * MIB))
    assert (advice["memory_high_bytes"], advice["memory_max_bytes"]) == (512 * MIB, 768 * MIB)
    assert advice["basis"] == "memory.peak" and "floor" in advice["rationale"]


def test_a_large_peak_gets_headroom_rounded_up():
    advice = probe.recommend("tessera-agents", memory(current=500 * MIB, peak=1001 * MIB))
    # 1001 * 1.5 = 1501.5 -> 1504; 1504 * 1.25 = 1880 -> 1888 (steps of 32)
    assert (advice["memory_high_bytes"], advice["memory_max_bytes"]) == (1504 * MIB, 1888 * MIB)


def test_swapped_memory_counts_as_demand():
    plain = probe.recommend("tessera-agents", memory(peak=600 * MIB))
    swapped = probe.recommend("tessera-agents", memory(peak=600 * MIB, swap_current=200 * MIB))
    assert swapped["memory_high_bytes"] == 1216 * MIB > plain["memory_high_bytes"]
    assert "200M in swap" in swapped["rationale"]


def test_a_peak_at_the_limit_is_called_out():
    at_limit = memory(peak=512 * MIB, high=512 * MIB, max=768 * MIB)
    assert "may be higher" in probe.recommend("tessera-agents", at_limit)["rationale"]
    below = memory(peak=300 * MIB, high=512 * MIB, max="max")
    assert "may be higher" not in probe.recommend("tessera-agents", below)["rationale"]


def test_rss_is_only_the_last_resort():
    assert probe.recommend("x", memory(rss=1, rss_peak=2))["basis"] == "rss_peak"
    assert probe.recommend("x", memory(current=1, peak=2, rss_peak=3))["basis"] == "memory.peak"


@pytest.mark.parametrize(
    ("current", "rss_peak", "basis", "observed"),
    [
        (300, 900, "rss_peak", 900),
        (900, 300, "memory.current", 900),
        (300, None, "memory.current", 300),
        (None, 900, "rss_peak", 900),
    ],
)
def test_without_a_peak_the_larger_of_current_and_rss_peak_counts(
    current, rss_peak, basis, observed
):
    values = {"current": current, "rss_peak": rss_peak}
    measured = memory(**{k: v * MIB for k, v in values.items() if v is not None})
    advice = probe.recommend("tessera-agents", measured)
    assert (advice["basis"], advice["observed_bytes"]) == (basis, observed * MIB)


@pytest.mark.parametrize("peak", [None, 0, 1, 33 * MIB, 700 * MIB, 9000 * MIB])
@pytest.mark.parametrize("unit", [*probe.DEFAULT_UNITS, "some-other-unit"])
def test_high_is_always_below_max(unit, peak):
    advice = probe.recommend(unit, memory(peak=peak))
    assert (peak or 0) < advice["memory_high_bytes"] < advice["memory_max_bytes"]


def test_the_floors_are_the_shipped_drop_in_values():
    deploy = ROOT / "deploy/remote-agent-platform"
    shipped = {}
    for path in deploy.glob("tessera-*.service.d/20-memory.conf"):
        values = dict(re.findall(r"^(MemoryHigh|MemoryMax)=(\d+)M$", path.read_text(), re.M))
        name = path.parent.name.removesuffix(".service.d")
        shipped[name] = (int(values["MemoryHigh"]), int(values["MemoryMax"]))
    assert len(shipped) == 4
    assert shipped == {k: v for k, v in probe.FLOORS_MIB.items() if k != "tessera-control"}


def test_suggestions_beyond_the_hosts_ram_are_noted(host):
    host.unit("tessera-agents", files(peak=3000))
    assert (
        "of this host's 4096M of RAM" in probe.probe(host.readers, ["tessera-agents"])["notes"][0]
    )
    # A unit that is not installed does not count.
    host.shown["tessera-agents.service"] = show(LoadState="not-found")
    assert probe.probe(host.readers, ["tessera-agents"])["notes"] == []


# -- output --------------------------------------------------------------------------------------


def test_json_shape_and_default_units(host, capsys):
    host.unit("tessera-agents", files())
    assert probe.main(["--json"], readers=host.readers) == 0
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {"schema", "read_only", "cgroup_v2", "host", "units", "notes"}
    assert report["schema"] == "tessera-agent-host-probe/1" and report["read_only"] is True
    assert [row["unit"] for row in report["units"]] == [f"{u}.service" for u in probe.DEFAULT_UNITS]
    for row in report["units"]:
        assert set(row) == {"unit", "state", "sources", "memory", "recommendation", "notes"}
        assert set(row["memory"]) == set(memory())
        assert set(row["recommendation"]) == {
            "memory_high_bytes",
            "memory_max_bytes",
            "basis",
            "observed_bytes",
            "rationale",
        }


def test_table(host, capsys):
    host.unit("tessera-agents", files(maximum="max"))
    host.shown["tessera-control.service"] = show(LoadState="not-found")
    units = ["--unit", "tessera-agents.service", "--unit", "tessera-control"]
    assert probe.main(units, readers=host.readers) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split()[:4] == ["UNIT", "STATE", "CURRENT", "PEAK"]
    agents = "tessera-agents active 300M 400M - - 0M 512M none 128M 608M 768M"
    assert lines[1].split() == agents.split()
    assert lines[2].split()[:3] == ["tessera-control", "not-found", "-"]
    assert "Host: RAM 4096M, available 1024M; swap 2048M, used 512M" in lines
    assert any(line.startswith("tessera-agents: MemoryMax is not set") for line in lines)


def test_both_formats(host, capsys):
    assert probe.main(["--format", "both"], readers=host.readers) == 0
    table, _, document = capsys.readouterr().out.partition("\n{")
    assert table.startswith("UNIT") and json.loads("{" + document)["units"]


@pytest.mark.parametrize("bad", ["--now", "a b", "../x", "a/b", "", "x;reboot"])
def test_unit_names_are_checked_before_anything_runs(host, bad, capsys):
    with pytest.raises(SystemExit) as stopped:
        probe.main([f"--unit={bad}"], readers=host.readers)
    assert stopped.value.code == 2 and host.asked == []


# -- read-only -----------------------------------------------------------------------------------


def test_the_only_command_is_systemctl_show(monkeypatch):
    calls = []

    class Done:
        returncode, stdout = 0, "LoadState=loaded\n"

    def run(command, **options):
        calls.append(command)
        assert "shell" not in options and options["timeout"] <= 10
        return Done

    monkeypatch.setattr(probe.subprocess, "run", run)
    assert probe.systemctl_show("tessera-agents.service") == "LoadState=loaded\n"
    (command,) = calls
    assert command[:2] == ["systemctl", "show"] and command[-2:] == ["--", "tessera-agents.service"]


def test_a_missing_or_failing_systemctl_is_no_answer(monkeypatch):
    def missing(*args, **options):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(probe.subprocess, "run", missing)
    assert probe.systemctl_show("x.service") is None


def test_the_host_is_unchanged(host, tmp_path, capsys):
    host.unit("tessera-agents", files(), pids=(11,))
    host.process(11, 1, 2)

    def snapshot():
        return {
            path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in tmp_path.rglob("*")
        }

    before = snapshot()
    assert probe.main(["--format", "both"], readers=host.readers) == 0
    assert snapshot() == before


def test_the_source_has_no_way_to_write():
    source = (ROOT / "dev/agent_host_probe.py").read_text()
    assert source.count("subprocess.run(") == 1 and source.count(".open(") == 1
    assert '.open("r"' in source
    for word in ("write_text", "write_bytes", "unlink", "mkdir", "os.kill", "Popen", "os.system"):
        assert word not in source
