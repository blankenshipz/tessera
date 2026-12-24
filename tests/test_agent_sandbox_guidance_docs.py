"""The guidance catalog, the Sandbox sources and the troubleshooting page must agree."""

import ast
import re
from pathlib import Path

from tessera_control import agent_sandbox_guidance as guidance

ROOT = Path(__file__).parents[1]
CONTROL = ROOT / "src/tessera_control"
PAGE = "agent-sandbox-troubleshooting.md"
DOC = (ROOT / "docs" / PAGE).read_text(encoding="utf-8")


STATUSES = {
    "StoreError": 400,
    "Forbidden": 403,
    "NotFound": 404,
    "Conflict": 409,
    "LeaseFenced": 409,
}
# Functions outside agent_sandbox.py that a Sandbox route reaches and that refuse requests.
REACHABLE = {
    "api.py": {"idempotency_key"},
    "egress_journal.py": {"check_summary_totals", "frozen_egress", "record_egress_journal"},
    "execution.py": {
        "_active_worker_grant",
        "_fence_recovered_operation",
        "_grant",
        "_require_grant_worker",
        "_require_human",
    },
    "runtime_packages.py": {"_package", "_record_operation_intent", "execution_package"},
    "store.py": {"_mutate", "_project"},
    "workers.py": {"require_ready_worker"},
}
# Reachable refusals left out of the catalog on purpose: their own text is the guidance, or they
# belong to another profile. The page says that such texts exist.
UNLISTED = {
    (400, "Egress journal totals must equal the sums over its destinations."),
    (400, "Invalid package request."),
    (403, "Execution grant issuer is no longer eligible."),
    (403, "Skill release no longer covers this grant."),
    (403, "Snapshot release no longer covers this grant."),
    (403, "Worker is not registered for this project."),
    (404, "Execution grant was not found."),
    (409, "Approved egress policy is invalid."),
    (409, "Approved execution plan checksum is invalid."),
    (409, "Approved execution plan is invalid."),
    (409, "Approved execution plan is missing."),
    (409, "Egress is supported only for local-cpu and agent-sandbox (ADR 0034)."),
    (409, "Egress journals are accepted only for local-cpu and Sandbox operations."),
    (409, "Execution grant currency no longer matches project limits."),
    (409, "Execution grant expiry is invalid."),
    (409, "Execution grant skill basis is invalid."),
    (409, "Execution grant skill release basis is incomplete."),
    (409, "Execution grant skill release basis is invalid."),
    (409, "Execution grant task basis is no longer current."),
    (409, "Execution lease expiry is invalid."),
    (409, "Execution package changed since admission."),
    (409, "Execution package record conflicts with immutable operation identity."),
    (409, "Execution package record is no longer current."),
    (409, "Execution plan exceeds the supported package capabilities."),
    (409, "Execution profile is not supported by the package contract."),
    (409, "External operation identity or package digest conflicts."),
    (409, "Kubernetes execution authority expiry is invalid."),
    (409, "Kubernetes execution authority has no runnable duration."),
    (409, "Kubernetes workload exceeds the fixed adapter allowlist."),
    (409, "Package request admitted attempt does not match the grant binding."),
    (409, "Package request names an attempt not bound to this execution grant."),
    (409, "Persistent output storage byte capacity is below declared outputs."),
    (409, "Persistent output storage capability is required."),
    (409, "Persistent output storage capability requires persistent output collection."),
    (409, "Project execution concurrency is exceeded pending reconciliation."),
    (409, "Project execution limit is exceeded pending reconciliation."),
    (409, "Replayed response no longer matches its recorded digest."),
    (409, "Snapshot release expiry is invalid."),
    (409, "The journal does not match the recorded journal digest."),
    (409, "This command keeps no replayable response; read state."),
    (409, "Worker is disconnected and cannot receive lease authority."),
    (409, "Worker is not ready for new lease authority."),
    (409, "Worker liveness metadata is invalid."),
}
# Catalog texts that no function above raises: (status, text) -> source module.
RAISED_ELSEWHERE = {
    # A constant response, and a refusal whose exception carries the status itself.
    (409, guidance.EVIDENCE_UNRESOLVED): "api.py",
    (
        403,
        "This route is for the owner: only the root owner credential or an enrolled person's "
        "session may use it.",
    ): "api.py",
    # Met by the worker around a Sandbox operation: on heartbeat and when a grant is issued.
    (403, "Worker is retired."): "workers.py",
    (403, "Worker is not authorized for this project."): "execution.py",
}


def raised(tree, names):
    """(name, text) of every ``raise name(...)``; a computed text fails, as nothing matches it."""
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
            continue
        call = node.exc
        if isinstance(call.func, ast.Name) and call.func.id in names:
            assert call.args and isinstance(call.args[0], ast.Constant), f"line {node.lineno}"
            found.add((call.func.id, call.args[0].value))
    return found


def parsed(module):
    return ast.parse((CONTROL / module).read_text(encoding="utf-8"))


def sandbox_refusals():
    """(status, text) of every refusal in agent_sandbox.py and the reachable functions."""
    found = raised(parsed("agent_sandbox.py"), STATUSES)
    assert len(found) > 25
    for module, names in REACHABLE.items():
        functions = [
            node
            for node in ast.walk(parsed(module))
            if isinstance(node, ast.FunctionDef) and node.name in names
        ]
        assert {node.name for node in functions} == names, module
        for function in functions:
            refusals = raised(function, STATUSES)
            assert refusals, f"{module}: {function.name}"
            found |= refusals
    return {(STATUSES[name], text) for name, text in found}


def catalog_details():
    return {(s, d) for entry in guidance.CATALOG for s in entry.statuses for d in entry.details}


def test_every_sandbox_refusal_is_listed_or_left_out_on_purpose():
    # Exact, so a stale exception fails as well as a missing entry or a wrong status.
    assert sandbox_refusals() - catalog_details() == UNLISTED


def test_every_catalog_detail_is_still_a_sandbox_refusal():
    assert catalog_details() - sandbox_refusals() == set(RAISED_ELSEWHERE)
    for (_, text), module in RAISED_ELSEWHERE.items():
        constants = {n.value for n in ast.walk(parsed(module)) if isinstance(n, ast.Constant)}
        assert text in constants, text


def test_every_configuration_message_has_an_entry():
    source = (CONTROL / "agent_sandbox_configuration.py").read_text(encoding="utf-8")
    messages = {text for _, text in raised(ast.parse(source), {"ValueError"})}
    private = set(guidance.BY_CODE["SBX-CLI-004"].messages)
    known = {
        text
        for entry in guidance.CATALOG
        for text in entry.config
        if not text.startswith("stage:") and text != guidance.REJECTED_CONFIGURATION
    }
    assert messages - private == known
    assert private <= messages


def test_every_loading_stage_has_an_entry():
    source = (CONTROL / "agent_sandbox_configuration.py").read_text(encoding="utf-8")
    stages = set(re.findall(r'stage = "([a-z-]+)"', source))
    assert stages == {"inputs", "config", "schema", "token", "witness", "client"}
    known = {text for entry in guidance.CATALOG for text in entry.config}
    assert {f"stage:{stage}" for stage in stages - {"inputs"}} <= known


def test_page_and_catalog_have_the_same_codes():
    assert set(re.findall(r"SBX-[A-Z]+-\d+", DOC)) == set(guidance.BY_CODE)


def test_page_shows_each_entry_exactly():
    for entry in guidance.CATALOG:
        row = f"| `{entry.code}` | {entry.where} | {entry.meaning} | {entry.next_step} |"
        assert row in DOC, entry.code


def test_page_lists_each_api_body():
    for entry in guidance.CATALOG:
        for status in entry.statuses:
            for detail in entry.details:
                assert f"| {status} | `{detail}` | `{entry.code}` |" in DOC, detail
            if not entry.details:
                assert re.search(rf"^\| {status} \| `[^`]+` \| `{entry.code}` \|$", DOC, re.M)


def test_page_quotes_the_current_output():
    assert guidance.render(guidance.BY_CODE["SBX-CLI-015"]) in DOC
    cli = (CONTROL / "agent_sandbox_cli.py").read_text(encoding="utf-8")
    generic = "Sandbox command unavailable or rejected; inspect retained operation state."
    assert generic in cli and generic in DOC
    assert guidance.REJECTED_CONFIGURATION in DOC and guidance.GUIDANCE_SCHEMA in DOC


def test_page_is_public_safe():
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", DOC)
    assert not re.search(r"/(?:home|Users|workspace|root|var|etc|tmp)/", DOC)
    assert "://" not in DOC


def test_sandbox_guide_links_to_the_page():
    guide = (ROOT / "docs/agent-sandbox.md").read_text(encoding="utf-8")
    assert f"]({PAGE})" in guide
