"""Execution guides: the code facts they state, and false sentences that must stay gone.

Whole paragraphs are not pinned; a guide may be reworded freely.
"""

import json
import re
import textwrap
from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError
from test_program_interactions import ProgramJourney

from tessera_control.execution_api import router as execution_router
from tessera_control.models import ExecutionSpec
from tessera_control.program_models import ProgramReview
from tessera_worker.cli import parser as worker_parser
from tessera_worker.daemon import ALLOWED_SUBCOMMANDS, DaemonError, validate_worker_args
from tessera_worker.ordinary_docker_worker import main as docker_worker_main

DOCS = Path(__file__).parents[1] / "docs"
PROFILES = ("local-cpu", "kubernetes-opencode", "ordinary-docker", "agent-sandbox")
EGRESS_PROFILES = {"local-cpu", "agent-sandbox"}
EGRESS_REFUSAL = "Egress is supported only for"

FALSE_SENTENCES = {
    "sandbox-egress.md": (
        'accepted only with `profile: "local-cpu"`. Every other profile',
        "Staged dataset snapshots are bounded to 16 MiB",
    ),
    "program-interactions.md": (
        "Plans now optionally declare `evaluation_protocol`",
        "include every catalog key",
    ),
    "execution-admission.md": (
        "The only supported profile is `local-cpu`",
        "Only an explicitly reviewed `public` classification is supported",
        "artifact collection are not connected",
    ),
    "worker-lifecycle.md": (
        "provider dispatch, result acceptance, and restore fencing remain unimplemented",
    ),
    "worker-deployment.md": ("no change when it is available",),
    "cpu-runtime.md": (
        "No unattended dispatch command is enabled",
        "There are no socket or credential mounts",
        "response deadline is five seconds",
    ),
    "ordinary-docker-worker-service.md": (
        "backend_http_binding_not_implemented",
        "explicit missing binding",
    ),
}


def guide(name: str) -> str:
    """The guide's text with line wrapping removed."""
    return " ".join((DOCS / name).read_text(encoding="utf-8").split())


@pytest.mark.parametrize(
    ("name", "sentence"), [(n, s) for n, found in FALSE_SENTENCES.items() for s in found]
)
def test_false_sentence_is_absent(name, sentence):
    assert sentence.lower() not in guide(name).lower()


# ---- execution profiles ------------------------------------------------------------------


def test_execution_profiles_are_documented():
    assert get_args(ExecutionSpec.model_fields["profile"].annotation) == PROFILES
    text = guide("execution-admission.md")
    assert all(f"| `{profile}` |" in text for profile in PROFILES)


@pytest.mark.parametrize("profile", PROFILES)
def test_which_profiles_accept_egress(profile):
    spec = {
        "argv": ["true"],
        "input_snapshot_digest": "a" * 64,
        "pinned_skill_digests": [],
        "output_paths": [],
        "profile": profile,
        "max_output_bytes": 1024,
        "egress": {
            "profile": "allowlist-proxy-v1",
            "destinations": [{"host": "example.org", "port": 443}],
            "max_egress_bytes": 1024,
        },
    }
    # Sandbox and Docker plans also need their own pins, so look for the egress refusal itself.
    try:
        ExecutionSpec.model_validate(spec)
        message = ""
    except ValidationError as error:
        message = str(error)
    assert (EGRESS_REFUSAL not in message) == (profile in EGRESS_PROFILES)


# ---- the documented research plan --------------------------------------------------------


def documented_plan() -> dict:
    text = (DOCS / "program-interactions.md").read_text(encoding="utf-8")
    blocks = re.findall(r"^ *```json\n(.*?)^ *```", text, re.MULTILINE | re.DOTALL)
    (plan,) = [
        value
        for value in (json.loads(textwrap.dedent(block)) for block in blocks)
        if value.get("type") == "research_program"
    ]
    return plan


def filled(value):
    """Replace every ``<...>`` placeholder with a value of the kind it names."""
    if isinstance(value, dict):
        return {key: filled(item) for key, item in value.items()}
    if isinstance(value, list):
        return [filled(item) for item in value]
    if isinstance(value, str) and value.startswith("<64-hex"):
        return "a" * 64
    if isinstance(value, str) and value.startswith("<"):
        return "placeholder-id"
    return value


def test_documented_plan_carries_a_valid_version_2_protocol():
    review = ProgramReview.model_validate(filled(documented_plan()))
    assert review.action == "plan"
    assert review.evaluation_protocol.version == 2
    assert "409" in guide("program-interactions.md")


def test_documented_plan_is_accepted_and_refused_without_its_protocol(tmp_path):
    journey = ProgramJourney(tmp_path)
    lock = journey.post(
        f"/projects/{journey.project['id']}/split-locks",
        {
            "name": "Synthetic fixture split",
            "partitions": {"train": {"keys": ["a", "b"]}, "test": {"keys": ["c"]}},
        },
    )
    plan = filled(documented_plan())
    plan["study_id"] = journey.study["id"]
    plan["basis_digest"] = journey.context()["basis_digest"]
    plan["brief"]["data_source_ids"] = [journey.source["id"]]
    for condition in plan["conditions"].values():
        condition["variant_ids"] = [journey.variant["id"]]
    for gate in plan["evaluation_protocol"]["gates"]:
        gate["variant_id"] = journey.variant["id"]
        gate["split_lock_id"] = lock["id"]
        gate["split_digest"] = lock["membership_digest"]
    without = {key: value for key, value in plan.items() if key != "evaluation_protocol"}
    refusal = journey.propose(without, strict=True, status=409)
    assert "version-2 evaluation protocol" in refusal["detail"]
    assert journey.propose(plan, strict=True)["status"] == "pending"


# ---- workers -----------------------------------------------------------------------------


def test_result_acceptance_routes_exist():
    path = "/result-checkpoints/{checkpoint_id}/acceptances"
    methods = {m for r in execution_router.routes if r.path == path for m in r.methods}
    assert {"GET", "POST"} <= methods


def test_daemon_allowlist_and_development_poll():
    assert ALLOWED_SUBCOMMANDS == {"development-run", "development-poll"}
    with pytest.raises(DaemonError) as refused:
        validate_worker_args(["anything-else"])
    assert refused.value.code == 64
    arguments = worker_parser().parse_args(["development-poll", "--config", "poller.json"])
    assert arguments.command == "development-poll"
    text = guide("worker-deployment.md")
    assert all(f"`{name}`" in text for name in ALLOWED_SUBCOMMANDS)


def test_ordinary_docker_run_refuses_a_bad_configuration_with_its_documented_reason(
    tmp_path, capsys
):
    flags = {
        "workspace": str(tmp_path / "workspace"),
        "worker-principal-id": "worker",
        "control-url": "https://control.example.invalid",
        "credential-file": str(tmp_path / "absent-credential"),
        "control-ca-file": str(tmp_path / "absent-ca"),
        "docker-endpoint": "tcp://plaintext.example.invalid:2375",  # refused before any effect
        "docker-daemon-id": "daemon",
        "image": "example.invalid/guard@sha256:" + "a" * 64,
    }
    argv = ["run", *(part for name, value in flags.items() for part in (f"--{name}", value))]
    assert docker_worker_main(argv) == 2
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "blocked" and printed["execution_started"] is False
    assert not (tmp_path / "workspace").exists()
    assert printed["reason"] in guide("ordinary-docker-worker-service.md")


def test_true_caveats_are_kept():
    assert "scientific_validity=not_assessed" in guide("worker-lifecycle.md")
    assert "development worker" in guide("cpu-runtime.md")
    assert "not permission to relaunch" in guide("ordinary-docker-worker-service.md")
