"""`tessera fidelity-cascade`: the multi-fidelity cascade routes of the control API.

One verb per route of ``fidelity_cascade_api``; see ``json_request_cli`` for the request, output and
exit codes. No option names a nonce, a rule or a limit after admission, because the routes refuse
them. Nothing here starts a stage, approves spending or checks a candidate.
"""

from __future__ import annotations

import argparse
from typing import Any

from .cli_ux import add_examples
from .json_request_cli import build_body, request_command, run_request
from .owner_ops_cli import Call, segment

# verb: (path below the admission or collection, request model, write)
_VERBS = {
    "validate": ("/validate", "ValidateCascade", False),
    "admit": ("", "AdmitCascade", True),
    "recomputation-sample": ("/recomputation-sample", "RequestSample", True),
    "promote": ("/promotions", "PromoteCandidates", True),
    "verify-promotion": ("/promotions/verify", "VerifyPromotion", False),
}
_CASCADE = (
    ("cascade", "the cascade: its levels and promotion rules"),
    ("candidates", "list of candidate_id, content_digest and optional groups"),
)
_CAMPAIGN = (("campaign_id", "the campaign whose stages run the levels"),)
_SETS = (
    ("server_sent_set", "the set the server built for the source level"),
    ("input_set", "the candidate set the source stage returned"),
    ("external_proposed_ids", "ordered ids, for an external_proposal rule"),
)
_RECOMPUTED = ("recomputed_set", "the sampled rows, evaluated again")
_LEVEL = ("to_level", "destination level of the rule")


def add_fidelity_cascade_commands(subcommands: argparse._SubParsersAction) -> None:
    group = subcommands.add_parser(
        "fidelity-cascade",
        help="admit a multi-fidelity cascade, promote candidates, verify records",
    )
    common = "--project-id PROJECT --owner-header STATE_DIR/owner.header"
    add_examples(
        group,
        f"tessera fidelity-cascade validate --request cascade.json {common}",
        f"tessera fidelity-cascade admit --request cascade.json {common}",
        f"tessera fidelity-cascade show ADMISSION {common}",
    )
    verbs = group.add_subparsers(dest="fidelity_cascade_action", required=True)
    request_command(
        verbs,
        "validate",
        "dry run of admit; also prints the first sent set, to pin in a campaign; stores nothing",
        files=_CASCADE,
        texts=(("campaign_id", "the campaign to check against; omit it before submitting one"),),
    )
    request_command(
        verbs,
        "admit",
        "store a cascade and the server's nonce commitments, before any of its stages starts",
        files=_CASCADE,
        texts=_CAMPAIGN,
        write=True,
    )
    show = request_command(
        verbs, "show", "the admitted cascade and the state of each rule", body=False
    )
    sample = request_command(
        verbs,
        "recomputation-sample",
        "fix a rule's one submission and list the candidates to evaluate again; not repeatable "
        "with other inputs",
        files=_SETS,
        texts=(
            _LEVEL,
            ("promoting_attempt_id", "attempt that made the input set"),
        ),
        write=True,
    )
    promote = request_command(
        verbs,
        "promote",
        "compare the recomputation and record the promotion; a contradiction is final",
        files=(*_SETS, _RECOMPUTED),
        texts=(
            _LEVEL,
            (
                "recomputation_attempt_id",
                "the separate attempt that made the recomputed set",
            ),
        ),
        write=True,
    )
    verify = request_command(
        verbs,
        "verify-promotion",
        "check a promotion record against what the server stored; stores nothing",
        files=(
            ("record", "the promotion record"),
            ("replay", "the three sets, to repeat the promotion as well"),
        ),
    )
    for command in (show, sample, promote, verify):
        command.add_argument("admission_id", help="as printed by `tessera fidelity-cascade admit`")


def fidelity_cascade_call(arguments: argparse.Namespace) -> Call:
    """The request of one parsed ``tessera fidelity-cascade`` command."""
    path = f"/projects/{segment(arguments.project_id)}/fidelity-cascades"
    admission = getattr(arguments, "admission_id", None)
    if admission is not None:
        path += f"/{segment(admission)}"
    if arguments.fidelity_cascade_action == "show":
        return Call("GET", path)
    suffix, _, write = _VERBS[arguments.fidelity_cascade_action]
    return Call("POST", path + suffix, build_body(arguments), write)


def run_fidelity_cascade(arguments: argparse.Namespace, transport_factory: Any = None) -> int:
    action = arguments.fidelity_cascade_action

    def model() -> Any:
        from . import fidelity_cascade_api

        return getattr(fidelity_cascade_api, _VERBS[action][1])

    return run_request(
        arguments,
        f"fidelity-cascade-{action}",
        fidelity_cascade_call,
        model=model if action in _VERBS else None,
        transport_factory=transport_factory,
    )
