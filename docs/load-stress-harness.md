# Load-stress harness

`dev/load_stress_trading_and_reads.py` runs a real control server and a real
[Remote Web](web-interface.md) server on this computer, fills them with synthetic data and reads from
them concurrently. It measures the Trading diagnostics and the core read routes, and checks that the
answers stay correct under load.

Everything is local, synthetic and paper-only. The servers listen on 127.0.0.1 with their own state
directory, home directory and environment. No runner, provider, MCP broker or connector starts. The
harness is not part of the default tests or of CI.

## Run it

It needs Linux, as it reads `/proc`, and about 2 GB of free memory. Stop other heavy work first: it
changes the timings.

```bash
.venv/bin/python dev/load_stress_trading_and_reads.py --quick
.venv/bin/python dev/load_stress_trading_and_reads.py --scenario both --out /tmp/results.json
```

| Option | Meaning |
| --- | --- |
| `--scenario A`, `B` or `both` | Which paper season to serve. The default is `both`, one after the other. |
| `--quick` | Short phases, to check that everything works. |
| `--concurrency` | Requests in flight, 12 by default. |
| `--duration`, `--requests` | The length of each warm group, in seconds or in requests. |
| `--mixed-duration` | The length of each core and mixed phase, in seconds. |
| `--cold-repeats` | New servers for each Trading route and path. At least 2, one for each role. |
| `--work-dir` | An empty or new directory. The default is a new one in the system's temporary directory. |
| `--out` | Writes the results as JSON, also when a check fails. |
| `--keep` | Keeps the work directory. It holds throwaway credentials. |

The exit status is 0 when every check passes, 1 when one fails and 2 when the harness could not finish.

## Scenarios

- **A** has 6 contestants with 40 paper days each: 240 day files.
- **B** has 10 contestants with 60 paper days each: 598 day files, 74.3 MiB together. One answer
  reads up to 58 MiB of them, because the files of a contestant with a missing day are not opened, and reading a
  contestant stops at a damaged file. The contestants route reads from the newest day back, so it leaves out the days
  before the damaged one. The performance route reads the newest day and then from the oldest day forward, so it leaves
  out the days between the damaged one and the newest. If the newest day itself is damaged, the performance route
  reads no other day of that contestant. This fits in
  [what one answer may read](trading-api-and-mcp.md#how-much-one-answer-reads), so no answer may leave out a day because of that limit. A test reads a whole season of 75 MiB. One contestant has a
  pending newest day, one has two abandoned days, one has two committed days without a file, and two have a damaged
  file. So there are 600 contestant days but 598 files.

The server does not keep the day files in memory. It keeps compact records of verified paper days, at most
4096 records and 32 MiB together. A compact record leaves out the forecasts, which are most of a day file
here, so the records of either scenario fit in the cache. The limit for one answer counts the full size of
each day file, also when its record comes from the cache. While nothing changes, the server also keeps what it read
from the season ledger and what the diagnostic routes made of the day files, and a warm request then opens neither
([records kept in memory](trading-api-and-mcp.md#records-kept-in-memory)). A result with a file that could not be
read is not kept.

Each scenario has its own state directory. The results list how many records of each kind were seeded,
and how. Most go through the API. Three kinds are written through the product's own storage classes,
because nothing on one computer can produce them without a broker or a worker: the MCP hub records, the
released artifact behind the withdrawn context files, and the paper season. The modules are made
discoverable with generated package metadata in the work directory, as an installation would leave it.

## Phases

1. **Cold**: the first Trading request of a new server process, one request at a time. The servers start
   in batches of two samples, each with its own port, which bounds the memory. If another program takes
   a port first, that sample starts again on other ports. The time includes the first import of some
   code. The operating system's file cache stays warm.
2. **Warm**: each Trading route by itself, for each role, directly and through Remote Web.
3. **Core**: agents, memory, shared context, inbox and MCP reads, with both roles at once. Some of these
   are refusals that must stay refusals: the audit of MCP calls answers only the root owner, so the
   enrolled person must get 403, directly and through Remote Web, and stays signed in there.
4. **Mixed**: all of these together, while a slow writer adds tasks to another project.

The two roles are the instance owner and one enrolled person. A direct owner sends the automation label
`desktop-owner`. Remote Web does not pass that label on for a read, so a proxied owner is compared with a
direct owner that sends no label. The label grants nothing: the instance owner sees the owner-only
Trading fields with or without it, directly and through Remote Web, and the results record whether a
proxied owner still gets the enrolled person's view.

## Read the results

`endpoints` has the count, latency quantiles, rate and statuses of each endpoint, phase, path and role.
`server_cost` has the processor time and the bytes read by the control server for each request. Many bytes
for each warm request mean that day files are read again because neither a result made of them nor their records
are in the cache.
`memory` has the resident memory before, during and after the load, sampled twice a second. `control` and
`web` are the two main servers, `cold_servers` is the sum of the additional servers of the cold phase, and
`total` is all of them and the load generator (`generator`). The 1.5 GiB check uses the peak of `total`.
Processes that share pages each count them. Seeding is not sampled.

`invariants` lists the checks: no 5xx answer, timeout or SQLite lock error; the expected status for each
role; no owner-only value in an enrolled person's answer; the same answer cold and warm, and direct and
proxied; paper days reported as their [contracts](trading-api-and-mcp.md) say, for both roles, and none
left out by the limit of one answer; and memory below 1.5 GiB.
`owner_against_enrolled_person` lists the fields that differ between the two roles.

Quantiles from a short run rest on few requests: look at `count` before you compare two runs.
