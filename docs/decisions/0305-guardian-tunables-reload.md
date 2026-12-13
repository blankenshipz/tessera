# ADR 0305: The guardian re-reads its first-call deadline without a restart

## Status

Accepted. One optional guardian configuration key (`tunables_file`); one additive key in the
guardian health file and in the read-only capacity answer (`tunables`), both present only when
the key is set. No schema change, no migration, no digest change, no control or executor
change. Extends ADR 0299.

## Context

ADR 0299 added the first-call deadline (`first_call_deadline_seconds`). Its value lives in the
guardian configuration and is read only at startup, so switching it on, or choosing its value,
needs a guardian restart, and a guardian restart stops every live route. The guardian already
reads the deadline from a plain attribute on every tick, so it can be changed in place.

## Decision

1. **The key.** `tunables_file` (path, optional, JSON null allowed) names a private JSON file
   (mode 0600, owner, no symlinked parent, at most 4096 bytes; the rules of the config file
   itself). Absent or null: no file is read, nothing is hot, and the guardian, its health file,
   its capacity answer and `--check-config` are exactly as before.
2. **A closed set.** The file is a JSON object whose keys come from `GUARDIAN_TUNABLES`, at
   first only `first_call_deadline_seconds` (integer 300..3600 or null for off). Only a setting
   that adds an earlier stop may join this set; never a cap, a frame count, a width or a
   credential. Any other key refuses the file. A key the file leaves out falls back to the
   config's value.
3. **One validator.** `validate_guardian_tunables` (which uses `validate_service_parameters`)
   checks the file at startup and on every reload. At startup and under `--check-config` an
   unusable file refuses the config (`tunables_file_refused: <closed reason>`), and the file's
   value replaces the config's from the first pass. `--check-config` then also prints the value
   in `guardian.first_call_deadline_seconds`.
4. **Reload.** Each serve pass stats the file. When its size, modification time or inode
   changed, it is re-read through the same validator. A valid file is applied; a change is one
   closed journal line (`tunables_applied`).
5. **Invalid file.** A missing, unsafe, unparsable or refused file keeps the last good value.
   The closed reason (a key or check, never a value) is written at once to the health file
   (`tunables.file_finding`) and as one journal line (`tunables_refused`). A later valid file
   clears it.
6. **Later, never earlier.** `SaladGuardian.set_first_call_seconds` records the instant the value
   changed. A frame assigned before that instant counts from it, so switching the deadline on,
   or lowering it, never stops a frame at once. The same value never moves the clock. Raising it
   or switching it off only stops later.
7. **What is shown.** The health file and the capacity answer carry `tunables`:
   `first_call_deadline_seconds` (the value in force), `first_call_deadline_source` (`config`
   or `tunables_file`), `file_finding` and `loaded_at`.

## Fail-closed and money

The only hot setting can add an earlier stop and never extends a run or lifts a cap, so a wrong
value cannot spend more than the route's own limits. Caps, frame counts, widths and credentials
still need a restart. A file the guardian cannot use leaves the last good value in force and
says so. No settlement basis or classification changes.

## Deploy

Guardian only. One guardian restart ships this; after that the deadline can be changed by
writing the file (write a temporary file, then rename it into place). Without the key nothing
changes, so the restart may be done before the file exists.

## Limits

The switch-on instant is held in memory. After a guardian restart, a resumed frame counts from
its stored first-assigned instant, as under ADR 0299. The reload is checked once per serve pass,
so a change takes effect within one pass.
