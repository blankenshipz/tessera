"""Governed HTTP commands for the attempt ledger and scoring harness (ADR 0341).

Reads and enrollment or score proposals may come from a human of the instance, or
from an agent with ``experiments:read`` / ``experiments:propose``. Creating a
program, approving an enrollment, spending a reserved test, and recording a
non-budget ledger entry are the instance owner's only. This slice does not add
a delegation rule or a decide-delegated scope.

The control API lives at ``/attempt-programs`` so it stays off ``/experiments``,
which names experiment definitions (types such as plan and gate; a later
unification also uses ``?type=``).
"""

from __future__ import annotations

import json
from typing import Any

from .approval_trust import AUTOMATION_KEY, DESKTOP_OWNER_LABEL, require_decision_actor
from .attempt_ledger import (
    RECEIPT_MISSING,
    AttemptLedgerRefused,
    AttemptProgram,
    _family_exclusions,
    budget_as_dict,
    create_program,
    decide_enrollment,
    enroll_experiment,
    enrolled_experiment_ids,
    entry_as_dict,
    exclude_attempt,
    family_program_ids,
    get_enrollment_proposal,
    get_entry,
    get_program,
    get_score,
    latest_prerequisite_diagnostic,
    list_enrollment_proposals,
    list_entries,
    list_programs,
    list_score_computes,
    list_scores,
    n_trials,
    program_as_dict,
    program_budget,
    propose_enrollment,
    record_attempt,
    record_score,
    record_score_compute,
    score_result_as_dict,
    spend_test,
)
from .campaign_holdout import SCORE_SOURCE_IS_HOLDOUT, plan_sealed_holdout_output
from .campaign_models import parse_spec_json
from .campaign_receipt_read import load_verified_receipt
from .external_agents import ExternalAgentStore
from .research_module_commands import _audit, _owner_rooted
from .score_terms import (
    CAMPAIGN_NOT_IN_PROGRAM,
    CAMPAIGN_REQUIRED,
    SCORE_EVIDENCE_UNPLANNED,
    SCORE_INPUT_INVALID,
    SCORE_PLAN_UNSCORED,
    ScoreTermsRefused,
    _criterion_dict,
    bound_anywhere,
    check_declarations,
    check_evidence_series,
    check_pinned_inputs_all,
    check_receipt_plan,
    check_scored_output,
    check_scored_stage,
    check_scored_stage_folds,
    check_series,
    diagnostic_source,
    feeding_stage_keys,
    gate_stage_keys,
    periods_digest,
    plan_pinned_inputs,
    plan_scoring_terms,
    plan_unscored,
    planned_diagnostic_terms,
    prerequisite_refusal,
    producing_attempt,
    receipt_binds_unscored_plan,
    resolve_terms,
)
from .scoring_harness import SERIES_KINDS, CostModel, ScoringRefused, score_period_returns
from .store import (
    LOCAL_ORG_ID,
    Conflict,
    Forbidden,
    NotFound,
    StoreError,
    _connect,
    canonical_digest,
    utc_now,
)

READ_SCOPE = "experiments:read"
PROPOSE_SCOPE = "experiments:propose"
RECORD_ATTEMPT_KINDS = frozenset({"diagnostic", "attempt", "receipt_note"})


# a record whose recomputed score differs from the computed one it names.
SCORE_RESULT_CHANGED = "score_result_changed"
_DIGESTED = (
    "program_id",
    "evidence_class",
    "role",
    "campaign_id",
    "receipt_digest",
    "n_trials",
    "input_digest",
    "result",
    "binding",
)


def _campaign_spec(spec_json: str) -> Any | None:
    """The campaign's stored spec, parsed once per score; ``None`` when it cannot be parsed."""
    try:
        return parse_spec_json(spec_json)
    except (TypeError, ValueError):
        return None


def _campaign_gate_stage_keys(spec: Any | None) -> frozenset[str]:
    """The parsed spec's gate stage keys; an unparseable spec has none, so nothing is
    gate-scored."""
    return frozenset() if spec is None else gate_stage_keys(spec)


def _family_counted_campaign(
    connection, program_id: str, campaign_id: str, receipt_digest: str
) -> bool:
    """Whether a program in ``program_id``'s family holds the ``attempt`` entry
    ``record_campaign_run_attempts`` wrote for this ``(campaign_id, receipt_digest)``.

    An entry the owner excluded does not count: ``n_trials`` drops it, so a run it
    names cannot be gate-scored at the lower *N* (the same family exclusions apply)."""
    programs = family_program_ids(connection, program_id)
    marks = ",".join("?" for _ in programs)
    rows = connection.execute(
        f"""SELECT id FROM research_attempt_entries WHERE kind='attempt' AND campaign_id=?
        AND receipt_digest=? AND program_id IN ({marks})""",  # noqa: S608 - placeholders
        (campaign_id, receipt_digest, *programs),
    ).fetchall()
    if not rows:
        return False
    excluded_entries, _ = _family_exclusions(connection, programs)
    return any(row[0] not in excluded_entries for row in rows)


def _refuse_holdout_source(connection, org_id: str, periods: Any, campaign_id: str | None) -> None:
    """``score_source_is_holdout`` when ``periods`` are the output of a plan-sealed holdout
    stage (``campaign_holdout.plan_sealed_holdout_output``; the reason names only the
    request's ``campaign_id``). Periods that do not encode are left to the scoring harness,
    which refuses them."""
    try:
        digest = periods_digest(periods)
    except (TypeError, ValueError, KeyError):
        return
    reason = plan_sealed_holdout_output(connection, org_id, digest, campaign_id)
    if reason is not None:
        raise AttemptLedgerRefused(SCORE_SOURCE_IS_HOLDOUT, reason)


def _with_result_digest(score: dict[str, Any]) -> dict[str, Any]:
    """A score with ``result_digest``: the digest a compute of the same inputs names."""
    return {
        **score,
        "result_digest": canonical_digest({name: score[name] for name in _DIGESTED}),
    }


def _refusal_code(error: StoreError) -> str:
    """The code a refused gate compute records: the refusal's own, else its HTTP default."""
    from .research_api_errors import refusal_code

    if isinstance(error, Conflict):
        status = 409
    elif isinstance(error, Forbidden):
        status = 403
    elif isinstance(error, NotFound):
        status = 404
    else:
        status = 400
    return refusal_code(error, status)[:200]


class AttemptLedgerStore(ExternalAgentStore):
    # -- who may do what ---------------------------------------------------------------------

    @staticmethod
    def _instance_org(live) -> None:
        if live["org_id"] != LOCAL_ORG_ID:
            raise Forbidden("Attempt programs belong to the instance organization.")

    def _require_reader(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot read attempt programs.")
        self._instance_org(live)
        if live["role"] == "agent":
            self._scope(connection, live, READ_SCOPE)
        elif live["role"] != "human":
            raise Forbidden("A human or an experiments:read agent is required.")

    def _require_proposer(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot propose on attempt programs.")
        self._instance_org(live)
        if live["role"] == "agent":
            self._scope(connection, live, PROPOSE_SCOPE)
        elif live["role"] != "human":
            raise Forbidden("A human or an experiments:propose agent is required.")

    def _require_owner(self, connection, live) -> None:
        if live.get("kind") == "worker" or live["role"] != "human":
            raise Forbidden(
                "Only the instance owner creates a program, enrolls an experiment, "
                "spends a reserved test, or excludes an attempt."
            )
        self._instance_org(live)
        require_decision_actor(live, forbidden=Forbidden)
        if live.get("kind") == "local_owner":
            if live.get("parent_id") is not None or live.get(AUTOMATION_KEY) != (
                DESKTOP_OWNER_LABEL
            ):
                raise Forbidden(
                    "An attempt-ledger decision by the root owner credential must come "
                    "from the desktop (automation label desktop-owner) or a human_session."
                )
        elif live.get("kind") != "human_session":
            raise Forbidden("A human_session of the instance owner is required.")
        if not _owner_rooted(connection, live["credential_id"]):
            raise Forbidden("Only the instance owner may take this attempt-ledger action.")

    def _connect(self):
        return _connect(self.database_path)

    def _program(self, connection, program_id: str) -> AttemptProgram:
        program = get_program(connection, program_id)
        if program.org_id != LOCAL_ORG_ID:
            raise NotFound("Research attempt program not found.")
        return program

    def _program_view(self, connection, program: AttemptProgram) -> dict[str, Any]:
        budget = program_budget(connection, program.id)
        return {
            **program_as_dict(program),
            "enrolled_experiment_ids": enrolled_experiment_ids(connection, program.id),
            "family_program_ids": family_program_ids(connection, program.id),
            "budget": budget_as_dict(budget, trials=n_trials(connection, program.id)),
        }

    # -- reads -------------------------------------------------------------------------------

    def list_programs(self, principal) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            programs = [
                self._program_view(connection, program)
                for program in list_programs(connection, LOCAL_ORG_ID)
            ]
        finally:
            connection.close()
        return {"programs": programs}

    def get_program(self, principal, program_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            return self._program_view(connection, self._program(connection, program_id))
        finally:
            connection.close()

    def get_budget(self, principal, program_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            program = self._program(connection, program_id)
            budget = program_budget(connection, program.id)
            return budget_as_dict(budget, trials=n_trials(connection, program.id))
        finally:
            connection.close()

    def list_attempts(self, principal, program_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            self._program(connection, program_id)
            attempts = [entry_as_dict(entry) for entry in list_entries(connection, program_id)]
        finally:
            connection.close()
        return {"attempts": attempts}

    def get_attempt(self, principal, program_id: str, entry_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            self._program(connection, program_id)
            return entry_as_dict(get_entry(connection, program_id, entry_id))
        finally:
            connection.close()

    def list_enrollment_proposals(
        self, principal, program_id: str, *, status: str | None = None
    ) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            self._program(connection, program_id)
            proposals = list_enrollment_proposals(connection, program_id, status=status)
        finally:
            connection.close()
        return {"proposals": proposals}

    def get_enrollment_proposal(
        self, principal, program_id: str, proposal_id: str
    ) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            self._program(connection, program_id)
            return get_enrollment_proposal(connection, program_id, proposal_id)
        finally:
            connection.close()

    def list_scores(self, principal, program_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            self._program(connection, program_id)
            scores = [_with_result_digest(score) for score in list_scores(connection, program_id)]
        finally:
            connection.close()
        return {"scores": scores}

    def get_score(self, principal, program_id: str, score_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            self._program(connection, program_id)
            return _with_result_digest(get_score(connection, program_id, score_id))
        finally:
            connection.close()

    def list_score_computes(self, principal, program_id: str) -> dict[str, Any]:
        """The program's recorded gate computes (ADR 0344), oldest first, with the note that
        computes before the record existed were never recorded."""
        from .attempt_ledger import SCORE_COMPUTES_NOTE

        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            self._program(connection, program_id)
            computes = list_score_computes(connection, program_id)
        finally:
            connection.close()
        return {"computes": computes, "note": SCORE_COMPUTES_NOTE}

    # -- writes ------------------------------------------------------------------------------

    def create_program(self, principal, key, payload: dict[str, Any]):
        body = dict(payload)

        def command(connection, live):
            self._require_owner(connection, live)
            program = create_program(
                connection,
                live,
                name=body["name"],
                module_id=body.get("module_id"),
                family=body.get("family"),
            )
            _audit(
                connection,
                "research_attempt_program.created",
                "allowed",
                live["id"],
                {"program_id": program.id, "name": program.name},
                utc_now(),
            )
            return 201, self._program_view(connection, program)

        return self._mutate(
            principal, key, "POST", "/attempt-programs", canonical_digest(body), command
        )

    def enroll_experiment(self, principal, key, program_id: str, payload: dict[str, Any]):
        body = dict(payload)

        def command(connection, live):
            self._require_owner(connection, live)
            self._program(connection, program_id)
            entry = enroll_experiment(
                connection,
                program_id,
                body["experiment_id"],
                actor=live,
            )
            return 201, entry_as_dict(entry)

        return self._mutate(
            principal,
            key,
            "POST",
            f"/attempt-programs/{program_id}/experiments",
            canonical_digest(body),
            command,
        )

    def propose_enrollment(self, principal, key, program_id: str, payload: dict[str, Any]):
        body = dict(payload)

        def command(connection, live):
            self._require_proposer(connection, live)
            self._program(connection, program_id)
            proposal = propose_enrollment(
                connection,
                program_id,
                body["experiment_id"],
                actor=live,
                reason=body.get("reason"),
            )
            return 201, proposal

        return self._mutate(
            principal,
            key,
            "POST",
            f"/attempt-programs/{program_id}/enrollment-proposals",
            canonical_digest(body),
            command,
        )

    def decide_enrollment(
        self, principal, key, program_id: str, proposal_id: str, payload: dict[str, Any]
    ):
        body = dict(payload)
        decision = body.get("decision")
        if decision not in {"approved", "rejected"}:
            raise StoreError("decision must be approved or rejected")

        def command(connection, live):
            self._require_owner(connection, live)
            self._program(connection, program_id)
            resolved = decide_enrollment(
                connection,
                program_id,
                proposal_id,
                decision,
                actor=live,
            )
            return 200, resolved

        return self._mutate(
            principal,
            key,
            "POST",
            f"/attempt-programs/{program_id}/enrollment-proposals/{proposal_id}/decide",
            canonical_digest(body),
            command,
        )

    def spend_test(self, principal, key, program_id: str, payload: dict[str, Any]):
        body = dict(payload)

        def command(connection, live):
            self._require_owner(connection, live)
            self._program(connection, program_id)
            entry = spend_test(
                connection,
                program_id,
                actor=live,
                experiment_id=body.get("experiment_id"),
                campaign_id=body.get("campaign_id"),
                reason=body.get("reason"),
            )
            return 201, entry_as_dict(entry)

        return self._mutate(
            principal,
            key,
            "POST",
            f"/attempt-programs/{program_id}/spend",
            canonical_digest(body),
            command,
        )

    def record_attempt(self, principal, key, program_id: str, payload: dict[str, Any]):
        body = dict(payload)
        kind = body.get("kind")
        if kind not in RECORD_ATTEMPT_KINDS:
            raise StoreError("kind must be diagnostic, attempt or receipt_note")

        def command(connection, live):
            self._require_owner(connection, live)
            self._program(connection, program_id)
            entry = record_attempt(
                connection,
                program_id,
                kind=kind,
                actor=live,
                experiment_id=body.get("experiment_id"),
                campaign_id=body.get("campaign_id"),
                reason=body.get("reason"),
                payload=body.get("payload"),
            )
            return 201, entry_as_dict(entry)

        return self._mutate(
            principal,
            key,
            "POST",
            f"/attempt-programs/{program_id}/attempts",
            canonical_digest(body),
            command,
        )

    def exclude_attempt(self, principal, key, program_id: str, payload: dict[str, Any]):
        body = dict(payload)

        def command(connection, live):
            self._require_owner(connection, live)
            self._program(connection, program_id)
            entry = exclude_attempt(
                connection,
                program_id,
                actor=live,
                reason=body["reason"],
                entry_id=body.get("entry_id"),
                version_id=body.get("version_id"),
            )
            return 201, entry_as_dict(entry)

        return self._mutate(
            principal,
            key,
            "POST",
            f"/attempt-programs/{program_id}/exclusions",
            canonical_digest(body),
            command,
        )

    def _prerequisite_bindings(
        self, connection, org_id: str, campaign_id: str, receipt_digest: str, plan
    ) -> list[dict[str, Any]]:
        """One binding item per plan prerequisite (ADR 0344): the latest stored planned,
        source-bound diagnostic of this campaign and receipt from the prerequisite's stage and
        output. Refused (``ScoreTermsRefused``) as ``score_prerequisite_missing`` when none is
        stored and ``score_prerequisite_failed`` when it fails the pass condition."""
        items: list[dict[str, Any]] = []
        for prerequisite in plan.prerequisites:
            latest = latest_prerequisite_diagnostic(
                connection,
                org_id=org_id,
                campaign_id=campaign_id,
                receipt_digest=receipt_digest,
                label=prerequisite.label,
                stage=prerequisite.stage,
                output=prerequisite.output,
            )
            refusal = prerequisite_refusal(prerequisite, latest)
            if refusal is not None:
                raise refusal
            assert latest is not None  # noqa: S101 - prerequisite_refusal refused None
            items.append(
                {
                    "label": prerequisite.label,
                    "score_id": latest["id"],
                    "result_digest": _with_result_digest(latest)["result_digest"],
                    "stage_key": prerequisite.stage,
                    "output": prerequisite.output,
                }
            )
        return items

    def _compute_score(
        self,
        connection,
        program_id: str,
        body: dict[str, Any],
        resolved: dict[str, Any] | None = None,
    ):
        """Score ``body`` against the program's current N; records nothing.

        ``resolved`` (when given) receives ``plan_digest`` as soon as a gate score's locked
        plan is read, so a caller can record a refusal raised after that point (ADR 0344).

        A ``gate`` score is bound to the locked plan and a verified receipt: it needs a
        ``campaign_id`` whose receipt verifies, takes cost, kill threshold, evidence class and
        annualisation from the plan's scoring terms (a different requested value is refused), and
        its returns must be an output of that campaign. The bootstrap's ``n_resamples`` and ``seed``
        are plan terms too, so a caller cannot search seeds. A ``diagnostic`` score may choose its
        own terms and is never gate evidence, except that a label the campaign's locked plan
        declares takes the planned diagnostic's terms (a different requested value is refused).
        Nothing scores under an unscored plan (``scoring.unscored``): a run whose receipt binds
        one, any run of a module whose current plan is one, and a campaign-less diagnostic in
        such a module's program are all ``score_plan_unscored``, for compute and record alike.
        Nothing scores the returns a plan-sealed holdout stage wrote, in any campaign of the
        program's organisation, with or without ``campaign_id``: ``score_source_is_holdout``
        (ADR 0343), for compute and record and any role."""
        program = self._program(connection, program_id)
        role = body.get("role") or "gate"
        campaign_id = body.get("campaign_id")
        receipt_digest = None
        plan_digest = None
        binding = None
        label = body.get("label")
        requested_series = body.get("series")
        if role == "gate" and (label is not None or requested_series is not None):
            # A gate score's series is the plan's, and a label marks a diagnostic only.
            raise AttemptLedgerRefused(
                SCORE_INPUT_INVALID, "a gate score carries no label and no series"
            )
        if label == "gate":
            raise AttemptLedgerRefused(SCORE_INPUT_INVALID, "a diagnostic label may not be 'gate'")
        if requested_series is not None and requested_series not in SERIES_KINDS:
            raise AttemptLedgerRefused(
                SCORE_INPUT_INVALID, f"series must be one of {', '.join(SERIES_KINDS)}"
            )
        # A gate score scores the plan's series; a diagnostic scores the one it asks for.
        series = "absolute" if requested_series is None else requested_series
        diagnostic = None
        # ``(criterion, values)`` for each plan criterion; empty when the plan declares none.
        criteria: list[tuple[Any, list[float]]] = []
        evidence_series = body.get("evidence_series")
        if role != "gate" and evidence_series is not None:
            # A diagnostic has no plan criteria to apply: refuse rather than ignore the series.
            raise AttemptLedgerRefused(
                SCORE_EVIDENCE_UNPLANNED, "only a gate score applies plan criteria to a series"
            )
        submitted_declarations = body.get("declarations")
        # ``[{name, stage_key, digest, ...}]`` per plan declaration and gate stage.
        declarations: list[dict[str, Any]] = []
        if role != "gate" and submitted_declarations is not None:
            # A diagnostic binds no plan declarations: refuse rather than ignore them.
            raise AttemptLedgerRefused(
                SCORE_INPUT_INVALID, "only a gate score binds the plan's stage declarations"
            )
        terms = {
            "bps_per_turn": body.get("bps_per_turn"),
            "kill_threshold": body.get("kill_threshold"),
            "evidence_class": body.get("evidence_class"),
            "periods_per_year": body.get("periods_per_year"),
            "n_resamples": body.get("n_resamples"),
            "seed": body.get("seed"),
        }
        # ADR 0343: before the campaign checks, so a campaign-less diagnostic is covered too.
        _refuse_holdout_source(connection, program.org_id, body.get("periods"), campaign_id)
        if role == "gate" and campaign_id is None:
            raise AttemptLedgerRefused(
                CAMPAIGN_REQUIRED, "a gate score names the campaign whose output it scores"
            )
        if campaign_id is not None:
            row = connection.execute(
                "SELECT org_id, spec_json FROM campaigns WHERE id=?", (campaign_id,)
            ).fetchone()
            if row is None or row["org_id"] != program.org_id:
                raise AttemptLedgerRefused(RECEIPT_MISSING, f"campaign {campaign_id} was not found")
            try:
                spec = json.loads(row["spec_json"])
            except (TypeError, ValueError):
                spec = {}
            module_id = spec.get("module_id") if isinstance(spec, dict) else None
            if program.module_id is not None and module_id != program.module_id:
                raise AttemptLedgerRefused(
                    CAMPAIGN_NOT_IN_PROGRAM,
                    f"campaign {campaign_id} is not pinned to the program's module",
                )
            if role == "gate" and (program.module_id is None or not module_id):
                # A module-less program has its own family, so its N would restart (R-3).
                raise AttemptLedgerRefused(
                    CAMPAIGN_NOT_IN_PROGRAM,
                    "a gate score needs a program and a campaign pinned to the same module",
                )
            verified = load_verified_receipt(connection, campaign_id)
            if verified is None:
                raise AttemptLedgerRefused(
                    RECEIPT_MISSING,
                    f"campaign {campaign_id} has no verified receipt",
                )
            receipt_digest = verified.digest
            # Before the gate/diagnostic split: an unscored plan takes no score of any role.
            if receipt_binds_unscored_plan(connection, verified.receipt):
                raise AttemptLedgerRefused(
                    SCORE_PLAN_UNSCORED,
                    f"campaign {campaign_id} ran under an unscored plan (scoring.unscored); it "
                    "takes no gate or diagnostic score",
                )
            if module_id and plan_unscored(connection, module_id):
                raise AttemptLedgerRefused(
                    SCORE_PLAN_UNSCORED,
                    f"module {module_id}'s locked plan is unscored (scoring.unscored); campaign "
                    f"{campaign_id} takes no gate or diagnostic score",
                )
            if role == "gate" and not _family_counted_campaign(
                connection, program_id, campaign_id, receipt_digest
            ):
                # N must include the run being scored (GB-B1).
                raise AttemptLedgerRefused(
                    CAMPAIGN_NOT_IN_PROGRAM,
                    f"campaign {campaign_id}'s run is not counted as an attempt in the "
                    "program's family",
                )
            if role == "gate":
                try:
                    plan = plan_scoring_terms(connection, module_id)
                    if resolved is not None:
                        resolved["plan_digest"] = plan.plan_digest
                    if plan.unscored:
                        raise ScoreTermsRefused(
                            SCORE_PLAN_UNSCORED,
                            f"module {module_id}'s locked plan is unscored (scoring.unscored)",
                        )
                    terms = resolve_terms(terms, plan)
                    check_series(body["periods"], plan)
                    check_receipt_plan(connection, module_id, verified.receipt, plan)
                    parsed_spec = _campaign_spec(row["spec_json"])
                    gate_keys = _campaign_gate_stage_keys(parsed_spec)
                    scored_stage, producer = producing_attempt(
                        verified.receipt, periods_digest(body["periods"]), gate_keys
                    )
                    check_scored_stage(scored_stage, plan)
                    check_scored_output(
                        scored_stage, producer, periods_digest(body["periods"]), plan
                    )
                    # The stage must cover every declared fold; a lock-set stage returns its
                    # locks for the binding.
                    split_locks = check_scored_stage_folds(
                        connection, module_id, parsed_spec, scored_stage
                    )
                    evidence = check_evidence_series(
                        plan, body["periods"], evidence_series, producer
                    )
                    pinned = plan_pinned_inputs(connection, module_id)
                    # C4 and C5 also bind every stage feeding a gate stage (review F2-M2).
                    fed_keys = feeding_stage_keys(parsed_spec, gate_keys)
                    check_pinned_inputs_all(
                        verified.receipt, fed_keys, pinned, producer_exempt_outside=gate_keys
                    )
                    declarations = check_declarations(
                        plan, verified.receipt, fed_keys, submitted_declarations, pinned
                    )
                    # Planned diagnostics first, gate number second (ADR 0344).
                    prerequisites = self._prerequisite_bindings(
                        connection, program.org_id, campaign_id, receipt_digest, plan
                    )
                except ScoreTermsRefused as error:
                    raise AttemptLedgerRefused(error.code, str(error)) from None
                plan_digest = plan.plan_digest
                series = plan.series
                binding = {"plan_digest": plan.plan_digest, "experiment_id": plan.experiment_id}
                # ``binding`` is inside ``result_digest``, so keys are added only when the plan
                # names its stage or the stage is a lock set; existing bindings do not move.
                if plan.gate_stage is not None or split_locks is not None:
                    binding["stage_key"] = scored_stage
                if split_locks is not None:
                    binding["split_locks"] = split_locks
                if plan.criteria:
                    binding["evidence"] = evidence
                    criteria = [
                        (
                            criterion,
                            [float(row["value"]) for row in evidence_series[criterion.name]],
                        )
                        for criterion in plan.criteria
                    ]
                if plan.declarations:
                    binding["declarations"] = declarations
                # Present only when the plan declares prerequisites, so other bindings (and
                # their result digests) do not move.
                if plan.prerequisites:
                    binding["prerequisites"] = prerequisites
            else:
                planned = False
                prerequisites_planned = ()
                if label is not None and module_id:
                    # A label the locked plan declares takes its terms from the plan (D2).
                    try:
                        plan = plan_scoring_terms(connection, module_id)
                        prerequisites_planned = plan.prerequisites
                        declared = {item.label: item for item in plan.diagnostics}.get(label)
                        if declared is not None:
                            # Only a run under the current plan takes its terms (review m-a).
                            check_receipt_plan(connection, module_id, verified.receipt, plan)
                            terms, series = planned_diagnostic_terms(
                                terms, requested_series, plan, declared
                            )
                            planned = True
                    except ScoreTermsRefused as error:
                        raise AttemptLedgerRefused(error.code, str(error)) from None
                # Information, not a gate: are these returns any final output of the run?
                diagnostic = {
                    "label": label,
                    "planned": planned,
                    "source_bound": bound_anywhere(
                        verified.receipt, periods_digest(body["periods"])
                    ),
                }
                if prerequisites_planned:
                    # Where the returns came from, recorded only when the plan declares
                    # prerequisites, so other diagnostics keep their digests (ADR 0344).
                    source_stage, source_output = diagnostic_source(
                        verified.receipt,
                        periods_digest(body["periods"]),
                        next((p for p in prerequisites_planned if p.label == label), None),
                    )
                    diagnostic["source_stage"] = source_stage
                    diagnostic["source_output"] = source_output
        elif program.module_id and plan_unscored(connection, program.module_id):
            # A campaign-less diagnostic in an unscored module's program.
            raise AttemptLedgerRefused(
                SCORE_PLAN_UNSCORED,
                f"program {program_id}'s module runs an unscored plan (scoring.unscored); it "
                "takes no diagnostic score",
            )
        if role != "gate":
            if diagnostic is None and label is not None:
                diagnostic = {"label": label, "planned": False, "source_bound": False}
            if terms["bps_per_turn"] is None:
                # Only a label the campaign's plan declares supplies the cost.
                refused = StoreError(
                    "score_input_invalid: a diagnostic score names its bps_per_turn unless its "
                    "label is one the campaign's locked plan declares"
                )
                refused.code = SCORE_INPUT_INVALID
                raise refused
            terms["evidence_class"] = terms["evidence_class"] or "replay"
            terms["kill_threshold"] = (
                0.0 if terms["kill_threshold"] is None else terms["kill_threshold"]
            )
            terms["periods_per_year"] = terms["periods_per_year"] or 252
            terms["n_resamples"] = terms["n_resamples"] or 1000
            terms["seed"] = terms["seed"] or 0
        if role == "gate":
            from .scoring_harness import HONESTY_FAILED, honesty_check

            problems = honesty_check(
                terms["bps_per_turn"], terms["kill_threshold"], terms["periods_per_year"]
            )
            if problems:
                raise AttemptLedgerRefused(
                    HONESTY_FAILED,
                    "the scoring harness fails its own checks: " + "; ".join(problems),
                )
        counted = n_trials(connection, program_id)
        n = max(counted, 1) if role == "gate" else (counted or None)
        try:
            scored = score_period_returns(
                body["periods"],
                cost_model=CostModel(bps_per_turn=terms["bps_per_turn"]),
                evidence_class=terms["evidence_class"],
                n_trials=n,
                role=role,
                n_resamples=terms["n_resamples"],
                seed=terms["seed"],
                kill_threshold=terms["kill_threshold"],
                periods_per_year=terms["periods_per_year"],
                series=series,
                criteria=criteria,
            )
        except (ScoringRefused, ValueError) as error:
            code = getattr(error, "code", None)
            refused = StoreError(str(error))
            # keep the harness's stable code for the route's ``code`` field.
            refused.code = code if isinstance(code, str) else "score_input_invalid"
            raise refused from (error if code is None else None)
        input_digest = canonical_digest(
            {
                "periods": body["periods"],
                "bps_per_turn": terms["bps_per_turn"],
                "evidence_class": terms["evidence_class"],
                "periods_per_year": terms["periods_per_year"],
                "role": role,
                "n_resamples": terms["n_resamples"],
                "seed": terms["seed"],
                "kill_threshold": terms["kill_threshold"],
                **({} if plan_digest is None else {"plan_digest": plan_digest}),
                # Absent for an absolute series, so existing input digests do not move.
                **({} if series == "absolute" else {"series": series}),
                # Present only when the plan declares criteria, for the same reason.
                **(
                    {}
                    if not criteria
                    else {
                        "evidence_series": {
                            item.name: evidence_series[item.name] for item, _ in criteria
                        },
                        "criteria": [_criterion_dict(item) for item, _ in criteria],
                    }
                ),
                # Present only when the plan declares stage declarations.
                **({} if not declarations else {"declarations": declarations}),
            }
        )
        computed = {  # the fields of ``_DIGESTED``, in a stored score's shape
            "program_id": program_id,
            "evidence_class": scored.evidence_class,
            "role": scored.role,
            "campaign_id": campaign_id,
            "receipt_digest": receipt_digest,
            "n_trials": (
                int(scored.deflated.n_trials) if scored.deflated is not None else max(counted, 1)
            ),
            "input_digest": input_digest,
            "result": score_result_as_dict(scored, diagnostic=diagnostic),
            "binding": binding,
        }
        return scored, _with_result_digest(computed), diagnostic

    def compute_score(self, principal, program_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Deterministic: the score a record would store now, with ``result_digest``. It
        changes no research state, but it is not retry-neutral (ADR 0344).

        A diagnostic compute writes nothing; its ``compute_id`` and ``plan_compute_ordinal``
        are ``None``. A gate compute runs in its own ``BEGIN IMMEDIATE`` write transaction
        under the restore hold and the smoke-credential route check (a hold refuses it, since
        it could not be recorded) and appends one ``research_attempt_score_computes`` row:
        computed, with its result digest and ordinal under the plan, or, when refused after its
        plan resolved (409 or 400), refused with the code, committed before the refusal is
        re-raised. A refusal before the plan resolved records nothing."""
        body = dict(payload)
        connection = self._connect()
        try:
            if (body.get("role") or "gate") != "gate":
                live = self._actor(connection, principal)
                self._require_reader(connection, live)
                computed = self._compute_score(connection, program_id, body)[1]
                return {**computed, "compute_id": None, "plan_compute_ordinal": None}
            connection.execute("BEGIN IMMEDIATE")
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            self._require_recordable(connection, live, program_id)
            resolved: dict[str, Any] = {}
            # The refused row is committed in this transaction, so whatever the refused
            # computation might have written is rolled back first: the commit persists the
            # refusal row and nothing else.
            connection.execute("SAVEPOINT gate_compute")
            try:
                computed = self._compute_score(connection, program_id, body, resolved)[1]
            except StoreError as error:
                plan_digest = resolved.get("plan_digest")
                if plan_digest is None:
                    raise
                connection.execute("ROLLBACK TO SAVEPOINT gate_compute")
                connection.execute("RELEASE SAVEPOINT gate_compute")
                # Record the refusal, commit it, then answer with the original refusal.
                record_score_compute(
                    connection,
                    program_id,
                    actor=live,
                    campaign_id=body["campaign_id"],
                    plan_digest=plan_digest,
                    input_digest=canonical_digest(payload),
                    n_trials=n_trials(connection, program_id),
                    refusal_code=_refusal_code(error),
                )
                connection.execute("COMMIT")
                raise
            connection.execute("RELEASE SAVEPOINT gate_compute")
            row = record_score_compute(
                connection,
                program_id,
                actor=live,
                campaign_id=computed["campaign_id"],
                plan_digest=computed["binding"]["plan_digest"],
                input_digest=computed["input_digest"],
                n_trials=computed["n_trials"],
                result_digest=computed["result_digest"],
            )
            connection.execute("COMMIT")
            return {
                **computed,
                "compute_id": row["id"],
                "plan_compute_ordinal": row["plan_compute_ordinal"],
            }
        finally:
            # An uncommitted transaction (any other failure) rolls back on close.
            connection.close()

    def _require_recordable(self, connection, live, program_id: str) -> None:
        """What ``_mutate`` checks before a write, for the gate-compute record: a smoke
        approver's route limit, the program (404), and the restore hold."""
        if live.get("kind") == "human_session":
            from .smoke_credentials import check_route

            check_route(connection, live, "POST", f"/attempt-programs/{program_id}/scores/compute")
        self._program(connection, program_id)
        recovery = connection.execute(
            "SELECT state FROM control_recovery WHERE singleton=1"
        ).fetchone()
        if recovery is None or recovery["state"] != "active":
            raise Forbidden(
                "Control state is held after restore; a gate compute cannot be recorded."
            )

    def propose_score(self, principal, key, program_id: str, payload: dict[str, Any]):
        """Record a score. It is recomputed here; ``expected_result_digest`` (from a compute)
        pins it: a different result (e.g. N moved) is refused with ``score_result_changed``."""
        body = dict(payload)
        expected = body.pop("expected_result_digest", None)

        def command(connection, live):
            self._require_proposer(connection, live)
            scored, computed, diagnostic = self._compute_score(connection, program_id, body)
            if expected is not None and expected != computed["result_digest"]:
                raise AttemptLedgerRefused(
                    SCORE_RESULT_CHANGED,
                    "the score differs from the computed one (now "
                    f"{computed['result_digest']}); compute again",
                )
            recorded = record_score(
                connection,
                program_id,
                scored,
                actor=live,
                input_digest=computed["input_digest"],
                campaign_id=body.get("campaign_id"),
                binding=computed["binding"],
                diagnostic=diagnostic,
            )
            stored = _with_result_digest(recorded)
            if stored["result_digest"] != computed["result_digest"]:  # pragma: no cover
                raise StoreError("the recorded score does not match its computation")
            return 201, stored

        return self._mutate(
            principal,
            key,
            "POST",
            f"/attempt-programs/{program_id}/scores",
            canonical_digest(payload),
            command,
        )

    # -- completion refusals (platform patch 3): owner repair or acknowledgement ------------

    def list_completion_refusals(self, principal) -> dict[str, Any]:
        from .attempt_ledger_alerts import LIST_LIMIT, refusal_states

        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_owner(connection, live)
            items = refusal_states(connection, live["org_id"])[:LIST_LIMIT]
        finally:
            connection.close()
        return {"refusals": items}

    def repair_completion_refusal(self, principal, key, campaign_id: str):
        from .attempt_ledger_alerts import repair

        def command(connection, live):
            self._require_owner(connection, live)
            return 200, repair(connection, live, campaign_id)

        return self._mutate(
            principal,
            key,
            "POST",
            f"/operator/attempt-ledger-refusals/{campaign_id}/repair",
            canonical_digest({"campaign_id": campaign_id}),
            command,
        )

    def acknowledge_completion_refusal(self, principal, key, campaign_id: str, note: str):
        from .attempt_ledger_alerts import acknowledge

        def command(connection, live):
            self._require_owner(connection, live)
            return 200, acknowledge(connection, live, campaign_id, note)

        return self._mutate(
            principal,
            key,
            "POST",
            f"/operator/attempt-ledger-refusals/{campaign_id}/acknowledge",
            canonical_digest({"campaign_id": campaign_id, "note": note}),
            command,
        )


__all__ = ["PROPOSE_SCOPE", "READ_SCOPE", "AttemptLedgerStore"]
