# ADR 0312: `tessera status` pages the campaign list; health alerts on a stale operator config

## Status

Accepted. Narrows ADR 0295 (`tessera status`) and ADR 0304 (stale operator config holds). Client
and health projection only: no route, schema, migration, spec, plan or contract digest change.
Widths, frames, caps, the first-call deadline and first-step requeue are unchanged. The health
alert needs a control restart; the status change is client only.

## Context

`tessera status` read one page of `GET /projects/{id}/campaigns` (`offset=0&limit=200`). The list
is ordered oldest first, so in a project with more than 200 campaigns a newer active campaign was
never read and the view could print "No active campaigns." A failed list read also printed that
line (with a separate note), which reads as a fact rather than a gap.

ADR 0304 holds every Salad launch while a provider, profile, trust or executor file that
`tessera serve` read has changed, and the only operator-facing signals were a one-time log line,
per-stage hold events and, after 30 minutes, a record-only stuck finding per campaign. Platform
health (`GET /operator/health`) said nothing, so an operator watching health saw a quiet system
that was in fact launching nothing.

## Decision

1. **Status pages through every campaign.** The route already supports `offset`/`limit` (at most
   200). `tessera status` reads pages of 200 from offset 0 until a short page, at most
   `LIST_MAX_PAGES = 50` pages (10,000 campaigns). No server change was needed. The view gains
   `campaign_list: {complete, pages, reason}` (additive; `schema` stays `tessera.status.v1`). A
   failed or malformed page (`read_failed`, `malformed`) or reaching the page bound
   (`page_limit`) makes the list incomplete: the campaigns already read are still shown, and the
   text says "Campaign list incomplete (...): active campaigns may be missing from this view."
   in place of "No active campaigns." That line is never printed from an incomplete list. A
   project with fewer than 200 campaigns reads exactly the one page it read before.
2. **Health raises `operator_config_stale` (warning).** `/operator/health` gains an
   `operator_config` section from `operator_config_freshness.health()`: `not_recorded` (this
   process recorded no operator files), `fresh`, or `stale` with `stale_files` (file names only,
   never paths or contents, the same names the hold events carry), `fix_first_files` and a
   `remedy`. `fix_first_files` names each stale file a restart would refuse: removed or
   unreadable, or refused by its own loader (the recorded validators, called directly while
   stale only, so the fresh path stays a digest compare; no log line, and no loader error
   text, which could quote contents). When any is named the remedy is "fix or restore the named
   file(s) first", and it says why per file:
   "a restart now would fail" for a trust, provider or profile file, because `tessera serve`
   loads those at start and exits 2 on one it cannot load, which would turn a launch hold into
   an outage; and "launches cannot proceed on it" for the executor config, which `tessera
   serve` does not load at start (the executor reads it, with the profiles file it names), so
   a restart is not at risk there but launches still cannot go on. `launch_only_files`
   (additive; a subset of `fix_first_files`, which keeps listing every such file for older
   status clients) names the executor config case. Only when every stale file loads is the
   remedy to restart control (`tessera serve`) to apply the change, or undo it. A readable
   file with no recorded validator counts as loadable.
   While stale, the alert
   `{"code": "operator_config_stale", "severity": "warning"}` is raised. It is computed on each
   health read from the same digests that decide the hold, so it clears as soon as the files
   match again or a restart records the fresh files. `tessera status` appends the file names and
   the same remedy and per-file reason (fix or restore the named files first, else restart) to its platform-health
   line.

**Severity.** Warning, by the health conventions: critical is kept for a failure or a risk to
recorded state (`backup_failed`, `credential_expired`, `runner_host_fault`,
`guardian_health_unavailable`). A stale config holds launches fail closed: nothing is sent,
reserved, consumed or failed, and stages resume by themselves, like the other "action needed,
nothing lost" alerts (`scheduled_backup_deferred`, `credential_expiring`).

## Consequences

- The alert means "every Salad launch would be held now", not "a stage is held now": it fires on a
  stale config even when no campaign is waiting to launch. Per-stage holds stay in
  `stage-status` and the stuck scan.
- An executor profiles file reached only through `--salad-executor-config` that becomes
  unreadable holds the profile's launches (ADR 0304) but is not in the recorded set, so it does
  not raise this alert. (Superseded by ADR 0313: that file is now recorded at start, kind
  `executor_profiles`, and is launch-only like the executor config.)
- A project past 10,000 campaigns gets an explicit incomplete line rather than a silent cut.
  Paging by offset can skip or repeat a row if campaigns are deleted between pages; campaigns are
  not deleted by any current route, and new ones sort last.
