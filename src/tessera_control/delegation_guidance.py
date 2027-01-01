"""What a delegation reason code means, who acts on it and what to do next (ADR 0122).

Advice computed from the code alone: it is stored nowhere, decides nothing and is not evidence
that anything was approved, run or recorded. Each meaning restates the condition under which
``delegation_rules``, ``delegated_decisions``, ``self_approval`` or the approver service
(``tessera_agent.delegated_approver``) gives the code. A leaf module: standard library only. Text
that is not a well-formed code is never echoed. The texts are plain: no markup.
"""

from __future__ import annotations

import re
from typing import Any

CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
WHO = ("owner", "operator", "caller", "wait")
MAX_EXPLAINED = 20
UNREADABLE = "unreadable_reason"

_UNKNOWN = (
    "owner",
    "No specific guidance is recorded for this code.",
    "Read the request and its reasons. The owner can make this decision directly, or leave it "
    "undecided.",
)

# code -> (who acts, meaning, next step)
_ENTRIES: dict[str, tuple[str, str, str]] = {
    # The delegation itself.
    "delegation_revoked": (
        "owner",
        "The delegation is no longer active.",
        "Sign a new delegation, or decide this yourself.",
    ),
    "delegation_expired": (
        "owner",
        "The delegation's expiry has passed, or its stored expiry cannot be read.",
        "Sign a new delegation (at most 30 days), or decide this yourself.",
    ),
    "delegation_terms_invalid": (
        "owner",
        "The delegation's stored terms do not parse or do not match their recorded digest.",
        "Revoke this delegation and sign a new one; its stored terms cannot be used.",
    ),
    # The server's domain modules.
    "module_disabled_on_server": (
        "owner",
        "The campaign's domain module is installed but not enabled on this server.",
        "The owner can enable the module on the Modules page, then ask again.",
    ),
    # The person who signed it.
    "creator_not_live": (
        "owner",
        "The signer's account or credential is no longer accepted by the control service.",
        "The signer's account or session is no longer live; a current owner must sign a new "
        "delegation.",
    ),
    "creator_not_human": (
        "owner",
        "The principal that signed the delegation is not a person.",
        "Only a person can sign; sign a new delegation as a person.",
    ),
    "creator_credential_changed": (
        "owner",
        "The signer's current credential is not the one the delegation was signed with.",
        "The signer's credential changed after signing; sign the delegation again.",
    ),
    "creator_not_project_member": (
        "owner",
        "The signer can no longer access the delegation's project.",
        "The signer left the project; a current member must sign a new delegation.",
    ),
    # What it covers.
    "wrong_project": (
        "caller",
        "The campaign and the delegation belong to different projects.",
        "Name a delegation of the campaign's own project.",
    ),
    "wrong_org": (
        "caller",
        "The campaign and the delegation belong to different organizations.",
        "Name a delegation of the campaign's own project.",
    ),
    "campaign_not_submitted": (
        "caller",
        "The campaign is not in the submitted state, so it is not waiting for a first approval.",
        "Nothing to do: it was already decided or changed. Read the campaign again.",
    ),
    "per_run_cap_exceeded": (
        "owner",
        "The campaign's budget cap is above the delegation's per-run cap.",
        "Approve it yourself, or have it resubmitted with a budget cap within the per-run cap.",
    ),
    "ceiling_exceeded": (
        "owner",
        "What the delegation has already committed plus this campaign's budget cap is above the "
        "delegation's budget ceiling.",
        "Approve it yourself, or sign a delegation with a higher ceiling. "
        "The delegations show command gives what is committed.",
    ),
    "max_approvals_reached": (
        "owner",
        "The delegation has already been used for as many approvals as its terms allow.",
        "Approve it yourself, or sign a new delegation.",
    ),
    "provider_not_allowed": (
        "owner",
        "The campaign can run on a provider that the delegation does not list.",
        "Approve it yourself, or sign a delegation that lists this provider.",
    ),
    "spec_needs_human": (
        "owner",
        "The campaign can use a paid provider whose stages need review, and the delegation has "
        "no review rule that applies to them.",
        "Approve it yourself, or sign a delegation with a review rule that covers its stages.",
    ),
    # How closely the owner chose to be involved.
    "involvement_hands_on": (
        "owner",
        "The involvement level of the project, campaign or agent leaves every decision to the "
        "owner.",
        "Decide this yourself, or raise the involvement level that is set to hands_on.",
    ),
    "involvement_amendment_needs_owner": (
        "owner",
        "At the escalation level a delegation covers only an experiment's first lock.",
        "Decide this amendment yourself, or set the involvement level to autonomous.",
    ),
    "involvement_unknown": (
        "owner",
        "The involvement level or the delegation behind it cannot be read, so the owner decides.",
        "Decide this yourself, then set the involvement level again.",
    ),
    "no_valid_delegation": (
        "owner",
        "The involvement level needs a delegation in force, and this one is not.",
        "Decide this yourself, or renew the delegation.",
    ),
    "delegation_budget_reached": (
        "owner",
        "The delegation has used up its budget ceiling, its approval count or its launch plan.",
        "Decide this yourself, or sign a new delegation.",
    ),
    # The program budget and the signed launch plan.
    "program_budget_unavailable": (
        "operator",
        "The control service's program budget configuration could not be used.",
        "Restore the program budget configuration, then ask again.",
    ),
    "program_not_covering": (
        "owner",
        "The program named in the delegation is not configured, or does not include this project.",
        "The delegation's program does not cover this project; correct the program or the "
        "delegation.",
    ),
    "launch_plan_digest_not_listed": (
        "owner",
        "The delegation has a launch plan, and this campaign's exact spec is not in it.",
        "This spec is not in the signed launch plan; approve it yourself or sign a plan that "
        "lists it.",
    ),
    "launch_plan_count_reached": (
        "owner",
        "This exact spec was already approved under the delegation as often as its launch plan "
        "allows.",
        "The plan's launches for this spec are used up; approve it yourself or sign a new plan.",
    ),
    # A deferred start.
    "not_before_after_approval_expiry": (
        "caller",
        "The campaign may not start until its approval, which lasts as long as its deadline, "
        "would have lapsed.",
        "Resubmit with an earlier start time or a longer deadline; an owner's own approval has "
        "the same limit.",
    ),
    "not_before_after_delegation_expiry": (
        "owner",
        "The campaign may not start until the delegation has expired.",
        "The campaign would start after the delegation ends; sign a longer delegation or approve "
        "it yourself.",
    ),
    # The stored spec and the evaluation.
    "spec_invalid": (
        "caller",
        "The campaign's stored spec does not parse or does not match its recorded digest.",
        "The stored spec is not valid; fix and resubmit.",
    ),
    "spec_references_invalid": (
        "caller",
        "A trust, data-class or reference check of the campaign's spec failed.",
        "A reference in the spec is not valid; fix and resubmit.",
    ),
    "evaluation_error": (
        "operator",
        "The rule could not be evaluated because of an unexpected error, so it was refused.",
        "The cause is not recorded. Check the control service and ask again; the owner can "
        "decide directly meanwhile.",
    ),
    "no_decision": (
        "owner",
        "The gate rule produced no decision and gave no other reason.",
        "The gate rule produced no decision; record the gate decision yourself.",
    ),
    # A gate decision.
    "campaign_not_finished": (
        "caller",
        "A gate decision was asked for, and the campaign is not in the succeeded, stopped or "
        "failed state.",
        "Ask again when the campaign has finished.",
    ),
    "rule_unknown": (
        "caller",
        "The delegation has no gate rule with the name in the request.",
        "Name a gate rule that the delegation lists; its owner can see the rules with the "
        "delegations show command.",
    ),
    "exposure_unresolved": (
        "operator",
        "The campaign still holds budget, or the outcome of one of its stage attempts is unknown.",
        "Find out what happened to the open attempt and settle it, then ask for the gate "
        "decision again.",
    ),
    "already_vetoed": (
        "owner",
        "The campaign's latest gate decision is a no-go, and this gate rule could record "
        "something other than a no-go.",
        "Leave the no-go in place, or record a new gate decision yourself.",
    ),
    "outcome_pass_unmapped": (
        "owner",
        "The gate rule's outcome is a pass, and the rule leaves a pass to the owner.",
        "Record the gate decision yourself.",
    ),
    "outcome_fail_unmapped": (
        "owner",
        "The gate rule's outcome is a fail, and the rule leaves a fail to the owner.",
        "Record the gate decision yourself.",
    ),
    "outcome_pass_not_allowed": (
        "owner",
        "The gate rule's outcome is a pass, which is not one of the rule's allowed outcomes.",
        "Record the gate decision yourself.",
    ),
    "outcome_fail_not_allowed": (
        "owner",
        "The gate rule's outcome is a fail, which is not one of the rule's allowed outcomes.",
        "Record the gate decision yourself.",
    ),
    # Trading data builds.
    "no_trading_data_rule": (
        "owner",
        "The delegation has no trading data rule, so it decides no trading data proposal.",
        "Decide the proposal yourself.",
    ),
    "trading_data_kind_owner_only": (
        "owner",
        "Policy approvals and review resolutions always stay with the owner.",
        "Decide the proposal yourself.",
    ),
    "trading_data_kind_unknown": (
        "caller",
        "The platform does not know this kind of trading proposal and refuses it.",
        "Withdraw the proposal.",
    ),
    "trading_data_kind_not_allowed": (
        "owner",
        "The trading data rule does not name this kind of proposal.",
        "Decide the proposal yourself.",
    ),
    "trading_data_connector_not_allowed": (
        "owner",
        "The build uses a connector the trading data rule does not name.",
        "Decide the proposal yourself.",
    ),
    "trading_data_bytes_undeclared": (
        "owner",
        "The proposal declares no max_bytes, so its size cannot be checked.",
        "Decide the proposal yourself, or ask for a new proposal with max_bytes.",
    ),
    "trading_data_bytes_exceeded": (
        "owner",
        "The proposal declares more bytes than the trading data rule allows.",
        "Decide the proposal yourself.",
    ),
    "trading_data_cost_exceeded": (
        "owner",
        "The build costs more than the trading data rule allows.",
        "Decide the proposal yourself.",
    ),
    "trading_data_policy_not_allowed": (
        "owner",
        "The final-return policy in force is not one the trading data rule names.",
        "Decide the proposal yourself.",
    ),
    # Who is asking.
    "self_approval": (
        "owner",
        "The asker submitted this campaign, or belongs to the agent-run tree that submitted it.",
        "A person or a separate approver credential must decide.",
    ),
    "self_approval_undeterminable": (
        "owner",
        "The platform cannot tell whether the asker is the one that submitted the campaign.",
        "The platform cannot tell the asker from the submitter; a person must decide.",
    ),
    # The approver service: its configuration file.
    "config_version_invalid": (
        "operator",
        "The configuration is not a JSON object with version 1.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_unknown_field": (
        "operator",
        "The configuration has a field that the service does not know.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_name_invalid": (
        "operator",
        "The configured approver name is not a valid agent name.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_project_invalid": (
        "operator",
        "The configured project_id is missing or not a well-formed id.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_delegations_invalid": (
        "operator",
        "delegation_ids is not a list of 1 to 16 distinct, well-formed delegation ids.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_approve_reruns_invalid": (
        "operator",
        "approve_reruns is not true or false.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_approve_unrouted_invalid": (
        "operator",
        "approve_unrouted is not true or false.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_heartbeat_seconds_invalid": (
        "operator",
        "heartbeat_seconds is not a whole number between 10 and 300.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_max_requests_per_tick_invalid": (
        "operator",
        "max_requests_per_tick is not a whole number between 1 and 200.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_not_json": (
        "operator",
        "The configuration file is not valid JSON.",
        "Correct the approver configuration file, then run check.",
    ),
    "config_unreadable_or_untrusted": (
        "operator",
        "The configuration cannot be read, is a link or too large, or it or its directory has an "
        "untrusted owner or is writable by group or others.",
        "Make it a regular file that the service can read. Root must own the file and its "
        "directory, and group and others must not be able to write to either.",
    ),
    # The approver service: its state directory and local record.
    "state_dir_unusable": (
        "operator",
        "The state directory does not exist and cannot be created, or cannot be inspected.",
        "Give the service user a private state directory (mode 0700).",
    ),
    "state_dir_not_private": (
        "operator",
        "The state path is not a directory, belongs to another user, or is open to group or "
        "others.",
        "Give the service user a private state directory (mode 0700).",
    ),
    "state_dir_in_use": (
        "operator",
        "Another process holds the lock on the state directory.",
        "Another approver holds the state directory; stop it, or stop the service before recheck.",
    ),
    "ledger_unusable": (
        "operator",
        "The lock file or the decision ledger could not be opened, read or repaired.",
        "Check the disk and the file permissions. Do not edit the ledger; keep a copy before you "
        "restore or replace it.",
    ),
    "ledger_corrupt": (
        "operator",
        "A complete line of the decision ledger cannot be read, so the service does not guess "
        "what it said.",
        "Do not edit the ledger. Keep a copy, restore from backup or start with an empty state "
        "directory.",
    ),
    # The approver service: its environment and arguments.
    "credential_in_environment": (
        "operator",
        "An environment variable has a name that marks it as a Tessera secret.",
        "Remove the secret from the environment; supply the token as a service credential file.",
    ),
    "api_key_environment_present": (
        "operator",
        "An environment variable with a model provider's API key or token name is set.",
        "Remove the variable from the service's environment; the approver needs no model "
        "credential.",
    ),
    "missing_manager_credential_directory": (
        "operator",
        "CREDENTIALS_DIRECTORY is not set to an absolute path, and no token file was given.",
        "Start the approver through its service unit, which supplies the credential directory, "
        "or give an absolute token file path.",
    ),
    "invalid_manager_credential_directory": (
        "operator",
        "The credential directory is not a directory, or its owner, group or permissions are "
        "not trusted.",
        "Let the service manager create the credential directory; do not point it at a "
        "directory of your own.",
    ),
    "absolute_paths_required": (
        "operator",
        "The state directory, configuration or token file was given as a relative path.",
        "Correct the command-line arguments.",
    ),
    "poll_seconds_invalid": (
        "operator",
        "The poll interval is not between 1 and 3600 seconds.",
        "Correct the command-line arguments.",
    ),
    "control_url_invalid": (
        "operator",
        "The control URL was not accepted as an address to connect to.",
        "Correct the command-line arguments.",
    ),
    # The approver service: its credential.
    "approver_credential_missing_or_invalid": (
        "operator",
        "The approver's token file is missing, not private, or does not hold a usable token.",
        "Enroll the approver credential and install it as the approver-token credential.",
    ),
    "approver_scope_missing": (
        "operator",
        "The credential lacks a scope the approver needs, or the control service refused its "
        "status read.",
        "Enroll a credential with campaign:decide_delegated and loop:pause.",
    ),
    "approver_credential_can_submit": (
        "operator",
        "The credential can submit campaigns, so it is not separate from the agents it would "
        "approve for.",
        "Enroll a separate credential without a submit scope; never reuse the agent host's.",
    ),
    "approver_credential_wrong_project": (
        "operator",
        "The credential belongs to another project than the configured one.",
        "Use a credential of the project named in the configuration.",
    ),
    "credential_refused": (
        "operator",
        "The control service answered a request with 401 or 403.",
        "The credential was refused; check it is not revoked or expired, then re-enroll.",
    ),
    # The approver service: what the control service answered.
    "control_unreachable": (
        "wait",
        "The control service did not answer, or its answer could not be used.",
        "The service retries. If it goes on, check the control service and the URL.",
    ),
    "transport_failed": (
        "wait",
        "An approval request got no clear answer, so it may or may not have been handled.",
        "The service asks again with the same idempotency key, so nothing is approved twice. If "
        "it goes on, check the control service.",
    ),
    "unexpected_answer": (
        "operator",
        "The control service answered in an unexpected shape.",
        "Check that the approver and the control service run the same release.",
    ),
    "not_found": (
        "operator",
        "The control service does not know the delegation, or this credential may not see it.",
        "The delegation id is unknown to this credential's project; correct delegation_ids.",
    ),
    "delegation_not_active": (
        "owner",
        "The control service does not report the delegation as active.",
        "The delegation was revoked or has expired; sign a new one and name it in the "
        "configuration.",
    ),
    # The approver service: its state and health.
    "flags_unread": (
        "wait",
        "A dry run could not read the pause and kill flags; it asks for nothing, so it listed "
        "anyway.",
        "Pause and kill flags are readable after the first report; on a first dry run there is "
        "nothing to do.",
    ),
    "paused": (
        "owner",
        "The approver is paused, so it asks for nothing.",
        "Resume the approver when it should run.",
    ),
    "killed": (
        "owner",
        "The project kill flag is set, or the local kill file exists or cannot be ruled out.",
        "Clear the kill flag or remove the kill file when the approver should run.",
    ),
    "starting": (
        "wait",
        "The approver has started and has not completed a tick.",
        "Wait one tick, then read the status again.",
    ),
    "stopped": (
        "wait",
        "The approver was stopped and asks for nothing.",
        "Start the service when it should run.",
    ),
    "unchecked": (
        "wait",
        "The last tick recorded no result for this delegation.",
        "Wait one tick, then read the status again.",
    ),
    "health_missing": (
        "operator",
        "The state directory has no health file, or the file cannot be read or is not valid.",
        "Check the state directory and its permissions. If the service has not completed a tick "
        "yet, start it or wait one tick.",
    ),
    "health_stale": (
        "operator",
        "The last completed tick is too old.",
        "The service is stopped or stuck. Check the service and its journal.",
    ),
}


def known_codes() -> tuple[str, ...]:
    return tuple(sorted(_ENTRIES))


def explain(code: Any) -> dict[str, Any]:
    """Guidance for one code; anything that is not a well-formed code is not repeated."""
    if not isinstance(code, str) or not CODE.match(code):
        code = UNREADABLE
    who, meaning, next_step = _ENTRIES.get(code, _UNKNOWN)
    return {
        "code": code,
        "known": code in _ENTRIES,
        "who": who,
        "meaning": meaning,
        "next_step": next_step,
    }


def explain_reasons(reasons: Any) -> list[dict[str, Any]]:
    """Guidance per distinct code in first-seen order, at most ``MAX_EXPLAINED`` entries."""
    if not isinstance(reasons, (list, tuple)):
        return []
    found: dict[str, dict[str, Any]] = {}
    for reason in reasons:
        if len(found) == MAX_EXPLAINED:
            break
        entry = explain(reason)
        found.setdefault(entry["code"], entry)
    return list(found.values())


def with_guidance(item: dict[str, Any]) -> dict[str, Any]:
    return {**item, "guidance": explain_reasons(item.get("reasons"))}
