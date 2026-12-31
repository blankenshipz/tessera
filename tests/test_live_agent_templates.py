"""The shipped live-agent templates (ADR 0256) load through the real loaders, are active (not
inert) within the documented limits, and the unit keeps the drain-window and credential rules."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from tessera_agent.agent_supervisor import load_agent

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy/remote-agent-platform"


def test_chem_researcher_templates_load_with_real_permissions_and_caps(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir(mode=0o700)
    for name in ("chem-researcher.json", "chem-researcher.policy.json"):
        shutil.copy(DEPLOY / "agents" / name, agents / name)
        os.chmod(agents / name, 0o600)
    profile, policy = load_agent(agents, "chem-researcher", trusted_uids=(os.getuid(),))
    assert profile.limits.max_steps == 24
    assert profile.limits.max_duration_seconds == 1800
    assert profile.schedule_seconds == 6 * 3600
    tools = set(profile.tools)
    assert {"tessera_submit_campaign", "ask_owner", "write_note", "write_memory"} <= tools
    assert {"spawn_subtask", "read_agent_budget"} <= tools
    # This control plane mounts no program-document routes; the template must not name them
    # or check_toolset refuses the start ("has no mounted handler").
    assert not any("program_document" in name for name in tools)
    assert not any("approve" in name for name in tools)
    # ADR 0281: the agent's operations on its own campaigns are in the allowlist; money, cap,
    # budget, delegation and approval tools stay out.
    assert {
        "tessera_pause_campaign",
        "tessera_resume_campaign",
        "tessera_cancel_campaign",
        "tessera_cancel_campaign_stage",
        "tessera_end_hung_live_check",
        "tessera_rerun_campaign",
        "tessera_limit_campaign_concurrency",
    } <= tools
    assert not any(
        word in name
        for name in tools - {"describe_capabilities"}  # it only describes the run
        for word in ("budget_reduction", "reduce", "delegat", "cap")
    )
    assert "tessera_reduce_campaign_budget" not in tools
    assert profile.model["model"]["providerID"] == "anthropic"
    assert profile.model["account_mode"] == "anthropic-api-key-ref"
    assert profile.model["limits"]["daily_cost_cap_cents"] == 500
    assert profile.model["limits"]["max_cost_cents_per_call"] == 50
    assert (
        policy.model_cents_per_day,
        policy.compute_cents_per_campaign,
        policy.compute_cents_per_day,
        policy.compute_cents_per_week,
        policy.max_live_campaigns,
    ) == (300, 100, 300, 1000, 1)
    assert policy.auto_approve.delegation_id is None  # owner approval by default


def test_agents_unit_has_install_documented_drain_only_and_old_unit_untouched():
    unit = (DEPLOY / "tessera-agents.service").read_text()
    assert "Type=simple" in unit and "Restart=on-failure" in unit
    assert "[Install]" in unit and "drain window" in unit
    assert "LoadCredential=anthropic-api-key:" in unit
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY"):
        assert f"Environment={name}" not in unit and f'Environment="{name}' not in unit
    assert "EnvironmentFile" not in unit
    old = (DEPLOY / "tessera-reasoning.service").read_text()
    lines = [line.strip() for line in old.splitlines() if not line.lstrip().startswith("#")]
    assert "[Install]" not in lines and not any(line.startswith("WantedBy") for line in lines)
