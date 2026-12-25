# Components

A reference for each part of 10x Data Engineer that exists today: what it
does, how to run it, and example output from real runs. For the product as a
whole, see the [README](../README.md).

## Commands

```
make install     # installs the package, DuckDB and dbt
make demo-data   # writes three source systems to demo/data
make profile     # writes one profile per source table to profiles/
make overlap     # writes a report of columns that share values to profiles/
make test
make engineer    # the cross-source agent, then the engineer builds the demo project; then the gate
make engineer-alone    # the same without the cross-source agent
make engineer-scouts   # the same as make engineer, with a scout for each raw table first
make engineer-graph    # the same as make engineer, as a graph that can be resumed
make engineer-architect  # the graph run on the brief goal, the Architect writing a spec first
make engineer-reviewer   # the graph run with the reviewer reading the project after a gate pass
make diagnose PROJECT=<folder>  # check an existing project on the demo data; diagnose it if it fails
make diagnose PROJECT=<folder> FIXES=1  # the same, then propose a fix checked by the gate
make equivalence       # the graph against the earlier runner with a stand-in for Claude Code
make parity      # the graph against the earlier runner with real agents, 64 pairs;
                 # needs PARITY_FLAGS=--approve-cost (estimated above US$5)
make compare     # runs the engineer with and without the other agents, 128 runs;
                 # needs COMPARE_FLAGS=--approve-cost (estimated above US$5)
make repairs     # repairs against no repairs, engineer alone, 32 runs;
                 # needs REPAIRS_FLAGS=--approve-cost (estimated above US$5)
make compare-architect  # the graph on the brief goal with and without the Architect, 64 runs;
                        # needs ARCHITECT_FLAGS=--approve-cost (estimated above US$5)
```

## Demo data

`demo/generate.py` writes a billing system, a CRM and a product event log for
the same set of companies. The three only agree on the customer's email
address and each stores it differently; for some companies the CRM holds
another mailbox at the same domain. Eleven kinds of defect are planted at
known rates (duplicate customers, test-mode rows, yen amounts, refunds, junk
user IDs and others), and an answer key is written to a separate folder.
Output is deterministic for a given seed, and every defect is present
whatever the seed. Details are in
[demo/README.md](../demo/README.md).

## Source profiler

`python -m tenx.profile <folder> --out <folder>` reads every CSV, JSON and
Parquet file under a folder and writes two files per table: a short text
profile and the same facts as JSON. The text profile is what an agent reads
instead of the data. For the demo data it is under 5% of the size of the
files it describes.

Every figure is exact and computed in DuckDB. Nothing is sampled. A profile
gives the row count, checked against a separate count of the records in the
file, and for each column the nulls, blanks, distinct values, most common
values and the type it safely converts to. It also reports:

- key candidates: columns with no nulls and no repeated values
- exact duplicate rows
- identifiers that would lose leading zeros if read as numbers
- dates that are not ISO formatted, and whether the day and month are
  ambiguous
- integers that look like Unix timestamps
- values that differ only by case or surrounding spaces
- placeholder values such as `null`, `anonymous` and `-1`

CSV files are read as text, so nothing is changed by type inference before
it is counted. A column that is unique in a small file can be unique by
coincidence, so key candidates are a starting point and not a decision.

```
table: crm.accounts
file: crm/accounts.csv (csv)
rows: 180
records in file: 180
key candidates: account_id, company_name, billing_email

columns:
  account_id     text  nulls 0  distinct 180  unique  length 18 to 18
  ...
  created_date   date  nulls 0  distinct 102  top: 04/04/2026 (5), 19/04/2026 (5), 10/04/2026 (4)

notes:
  - account_id: every value is digits, 180 with leading zeros; kept as text so the zeros are not lost
  - billing_email: 13 values with leading or trailing spaces
  - created_date: dates are written day/month/year
```

## Overlap report

`python -m tenx.overlap <folder> --out <folder>` compares every column with
every column of the other tables and reports which pairs hold the same
values. It is the starting point for working out how tables join, within one
source system and across systems, and it writes `overlap.txt` and
`overlap.json` beside the profiles. On the demo data:

```
billing.customers.email ~ crm.accounts.billing_email: 119 shared values
  billing.customers.email     119 of 150 values found (79.3%), 125 of 157 rows match (76 exactly), many rows per value, not found: billing@company0030.example, ...
  crm.accounts.billing_email  119 of 180 values found (66.1%), 119 of 180 rows match (73 exactly), one row per value, not found: accounts@company0030.example, ...
```

That pair is the billing system and the CRM sharing the customer's email.
Each side is reported separately, because the two directions differ: most
billing addresses are in the CRM, while a third of CRM accounts have no
billing address (most are prospects). An exact join would match 73 CRM rows;
comparing in lower case without surrounding spaces matches 119. The values
not found show why some of the rest do not match: `billing@company0030.example`
in billing and `accounts@company0030.example` in the CRM are the same
company with different mailboxes.

Rules:

- Values are compared as text, in lower case, with surrounding spaces
  removed. Nothing else is changed.
- Nulls, blanks and placeholder values such as `null`, `anonymous` and `-1`
  are left out before comparing, and the report counts them per column.
- A pair is listed when at least half of one column's distinct values are
  found in the other. Pairs that share fewer values are counted in the text
  and kept in the JSON.
- Up to three values that were not found are shown for each side, as they
  are written in the file, so the reason for unmatched rows can be seen.
- Columns of the same table are not compared with each other, and nested
  JSON columns (lists and objects) are skipped.
- Every figure is exact. Nothing is sampled.

The report gives facts, not joins. Two columns of currency codes, or two
timestamp columns, can share values without being related, and the distinct
counts are shown so that such pairs are easy to recognise. The engineer
agent is not given this report; the cross-source agent reads it.

## Gate

`python -m tenx.gate <project> --raw <folder> --checks <file>` builds a dbt
project into an empty DuckDB database and checks the result against the raw
files. A successful build is only the first check. There are six checks:

| Check | Fails when |
| --- | --- |
| `build` | `dbt build` does not succeed, or an expected model is missing from the build |
| `rows` | a model does not hold exactly the rows of its source, less the rows declared as excluded |
| `key` | a column of a model's declared key is missing, or the key is null or repeated in any row |
| `total` | a declared money column does not add up to exactly the raw total less the declared exclusions, overall or for each value of a column such as the currency |
| `expected` | a model's named columns do not hold exactly the rows that a declared query gives from the raw files |
| `repeat` | a second build of the project into another empty database does not give the same rows in every model |

Building a project runs its code, so on Linux each build runs in the same
bubblewrap sandbox as the agents: it sees the project and the raw files
read-only, can write only its own work folder, and cannot see the
declaration, the expected rows or (for the second build) the first build's
database. It is given only a short list of your environment variables
(`PATH`, `HOME`, locale and a few more), so a model cannot read a secret in
your environment through `env_var`. It has no network and sees none of the
system's sockets, on x86_64 and aarch64 cannot open a Unix socket (so a dbt
Python model cannot reach a socket file in a folder it is shown), and dbt
does not load a `.env` file for it (sandboxed or not). Its temporary folders, which are held in
memory, are size-limited (by bubblewrap where it allows it, otherwise by a look every half second), and every folder that only hides something is
read-only. The agents keep the network but not the system's sockets, except
those that answer name lookups, and on x86_64 and aarch64 they cannot
open a Unix socket at all. Where no sandbox can be
set up the command
refuses to build, with exit status 2; `--unisolated` builds without one, for a project you trust,
and prints a warning. See [Security](security.md).

Each build is stopped if it is still running after 20 minutes
(`--build-timeout SECONDS` changes this), together with every process it
started, and a stopped build fails the `build` check (`dbt build was
stopped by the gate before it finished`, followed by the reason); the other checks are
then skipped. A process a build starts and leaves running is stopped when
the build ends, and only the last 256 KiB of what a build prints is read
back. Graph runs use the 20-minute limit.

Each build, and every process it starts, can use at most half the
computer's memory as private memory, and never less than 4 GiB
(`--build-memory GIB` changes this); an allocation past that fails inside the build, so the model fails
and with it the `build` check. Every half second the gate also adds up
the memory all of a build's processes hold, each counted for its share of
pages it shares with others, shared memory included, and stops a build
whose processes hold more than the same limit together; the `build` check
fails with the reason. DuckDB's own memory limit is set to a quarter
of that in the profile the gate writes, so a large query writes part of its
work to disk rather than failing (its allocator is told to give back memory
it has finished with, which the limit would otherwise count), and what it
writes there is capped at the
build's memory limit and at a quarter of the free space on the work folder's
disk, half what the build may write (`max_temp_directory_size`); a query
that spills past it fails the build with DuckDB's own error naming the
model, as long as the rest of the build has written less than the other
half.
Graph runs use the default.

Each build may run at most 1,024 processes and threads at once, or eight
per processor on a computer with more than 128. In the sandbox, where
bubblewrap gives an ordinary user a namespace of its own, the build starts
with that limit (`RLIMIT_NPROC`, less four for bubblewrap itself), counted
only for the build's own processes, so a model's process past it fails
inside the build with "Resource temporarily unavailable" and the model
fails. Every half second the gate also counts the threads of all the
build's processes and stops a build past the limit; the `build` check
fails with the reason. That look is the only guard when the gate runs as
root (the kernel does not apply the limit to root) or with `--unisolated`;
unisolated on Linux, a build starts through a keeper that keeps every
process the build starts in the tree the gate counts, a process that left
the build's session included, and kills what is left when the build ends.
Graph runs use the default.

Each build may write at most half the free space on its work folder's disk
when it starts: no file it writes can grow past that (a write past it fails
with "File too large"), and the gate looks at the work folder every half
second and stops a build that has written more than that there in all, or
made more than 100,000 files (`the gate stopped the build: it wrote more
than ... to its work folder`). In the sandbox the gate also counts the
files in the build's home, `/tmp`, `/var/tmp` and `/dev/shm`, which are held
in memory, and stops a build that has made more than 100,000 there
together (`it made more than 100,000 files in its temporary folders in
memory`). Nothing in a build keeps a capability, even when the gate is run
as root, and nothing can make a namespace of its own (the seccomp filter on
x86_64 and aarch64, and `--disable-userns` where bubblewrap has it and the
gate is not run as root), so it cannot undo the sandbox's mounts or mount a
folder of its own past these limits.

What to expect is declared in a JSON file that is kept outside the dbt
project, so the checks cannot be edited by whoever writes the models:

```json
{
  "models": [
    {
      "name": "stg_billing__invoices",
      "key": ["invoice_id"],
      "source": "billing.invoices",
      "exclusions": [
        {"name": "test_mode", "where": "livemode = 'false'"}
      ],
      "totals": [
        {"column": "amount_minor", "by": "currency"}
      ]
    },
    {
      "name": "stg_events__events",
      "key": ["event_id"],
      "source": "events.events",
      "exclusions": [
        {"name": "repeat_deliveries", "duplicate_rows": true}
      ]
    }
  ]
}
```

Rows may only be left out on purpose. An exclusion is either a SQL condition
on the raw file or the removal of exact repeats of a row, and the report
counts what each one removed. A model that filters out anything else comes up
short and fails, and so does a model that keeps rows it was told to exclude.

```
gate: FAIL (22 passed, 2 failed, 0 not run)

PASS  build     project                            dbt build exited 0 after running 15 nodes
PASS  build     stg_billing__invoices              built as "build"."main"."stg_billing__invoices"
...
FAIL  rows      stg_billing__invoices              496 rows in billing.invoices, 20 excluded (test_mode 20), 476 expected, 458 in the model: 18 fewer than expected
PASS  key       stg_billing__invoices              invoice_id: unique and not null over 458 rows
FAIL  total     stg_billing__invoices              amount_minor by currency: 4 of 4 currency values do not tie with the raw data
      EUR: raw 987100, expected 987100, model 917500, 69600 short
      GBP: raw 1351900, expected 1351900, model 1329200, 22700 short
      JPY: raw 2537400, expected 2537400, model 2507700, 29700 short
      USD: raw 24152800, test_mode 19998000, expected 4154800, model 4070700, 84100 short
...
PASS  repeat    stg_billing__invoices              the same 458 rows in both builds
...
```

That report is from a model that quietly drops void invoices.

The gate runs dbt as a separate process with a connection profile of its own,
so the project does not choose the database it is built into, and nothing is
written to the project folder. The project reads the raw files from the folder
it is given in the dbt variable `raw_dir`. Exit status is 0 when every check
passes, 1 when any check fails and 2 when the gate could not run. Pass
`--workdir` to keep the built databases and dbt's artifacts and logs for
both builds; the second build is in the `repeat` folder.

A total is compared exactly, with no tolerance, separately for each value of
the `by` column. The gate adds up the raw column itself and reports what each
exclusion removed, so the figures can be followed by hand:

```
FAIL  total     stg_billing__invoices              amount_minor by currency: 1 of 4 currency values do not tie with the raw data
      JPY: raw 2537400, expected 2537400, model 253740000, 251202600 over
```

That report is from a model that treats yen as if it had cents.

The row check compares counts, so on its own it would not notice one row
swapped for another; the money no longer ties, and the total check fails.
Rules for totals:

- The model column must be in the same unit as the raw column. The gate does
  not convert between units, because a wrong conversion is one of the things
  it is there to catch.
- The model column must be an integer or DECIMAL. Money held as floating
  point fails, because it cannot be added up exactly.
- Raw amounts must be plain decimal numbers such as `-1250` or `12.50`. They
  are added at full precision, so nothing is rounded. A raw value that is not
  a number, such as `n/a` or `12,50`, fails the check unless an exclusion
  removes its row; the report gives how many rows and up to three of the
  values.
- A blank raw amount adds nothing, as it would in SQL's `sum`. The report
  counts blank amounts so that missing money is visible.
- Values of the `by` column are compared in capitals with surrounding spaces
  removed, so `usd` in the raw file and `USD` in the model are the same
  currency, and the report shows `USD`. Nothing else is changed: `US$` is
  not `USD`.
- If `source_column` or `source_by` is given, the raw file's column of that
  name is used; otherwise the raw column has the same name as the model's.

The `repeat` check builds the project a second time, from nothing, into a
separate database, and compares every model the first build produced, not
only the declared ones. A model that stamps the load time into its rows or
generates random keys gives different results on each build, and the
report names the columns whose values changed:

```
FAIL  repeat    stg_billing__invoices              the builds differ: 476 rows in the first and 476 in the second, of which 476 only in the first and 476 only in the second; values differ in loaded_at
```

Rules for the repeat build:

- Rows are compared as a whole, in any order, but every copy counts: a build
  that repeats a row does not match one that holds it once.
- Both builds must have the same columns, with the same types, in the same
  order.
- dbt runs with one thread for both builds, so differences come from the
  models and not from the order work was scheduled in.
- A view is stored as its query, so its two builds run the same query over
  the same files. The check still catches a view whose query gives a
  different answer each time it runs.
- The second build roughly doubles the time the gate takes.

Some models are right or wrong in a way no count or total shows. A model
that matches billing customers to CRM accounts on email can have one row per
customer, a unique key and nothing to add up, and still miss every match
where the two systems hold the email differently. For such a model the
declaration gives the right answer as a query on the raw files, and the
`expected` check compares the model with it:

```json
{
  "name": "int_customers_matched_to_accounts",
  "key": ["customer_id"],
  "source": "billing.customers",
  "exclusions": [{"name": "test_mode", "where": "livemode = 'false'"}],
  "expected": {
    "columns": ["customer_id", "account_id"],
    "query": "SELECT customers.id AS customer_id, accounts.account_id FROM billing.customers AS customers LEFT JOIN crm.accounts AS accounts ON split_part(lower(trim(customers.email)), '@', 2) = split_part(lower(trim(accounts.billing_email)), '@', 2) WHERE customers.livemode = 'true'"
  }
}
```

```
FAIL  expected  int_customers_matched_to_accounts  customer_id, account_id: 147 rows expected and 147 in the model, of which 13 not expected and 13 expected but missing
      not expected: (cus_000030A, null), (cus_000059A, null), (cus_000064A, null)
      missing: (cus_000030A, 001000000000000030), (cus_000059A, 001000000000000059), (cus_000064A, 001000000000000064)
```

That report is from a model that matches whole email addresses after lower
case and trimming. The declared query matches on the email's domain, since
every demo company has a domain of its own, so the 13 customers whose CRM
account holds another mailbox are left without the account they belong to.

Rules for expected rows:

- The query reads each raw file by its table name, such as
  `billing.customers`, with CSV columns as text. Only files at the top of
  the raw folder or one folder down can be named.
- The query runs before the project is built, and its rows are kept in the
  gate's own working folder, never in the project folder.
- Only the named columns are compared; the model may hold others. Values
  are compared as text, so the model's choice of types does not matter, but
  an identifier that lost its leading zeros does not match.
- Rows are compared in any order, every copy counts and nulls are equal.
- Up to three rows are shown each way: rows the model should not hold, and
  expected rows it lacks.

## Engineer agent

`python -m tenx.engineer --raw <folder> --goal <file> --checks <file> --out <folder>`
has the engineer agent build a dbt project from raw files and then runs the
gate on it. The run passes only if the gate passes. By default the
cross-source agent (below) runs first and gives the engineer notes on how
the tables join; with `--no-cross-source` (`make engineer-alone`) the
engineer works alone.

The goal is a short Markdown file in plain English. It names each model,
what one row of it means, its key and which source rows to leave out.
[demo/goal.md](../demo/goal.md) is the goal for the demo data: a staging model
for each source table, and a crosswalk that matches each billing customer to
its company's CRM account, for which the goal says only that the two systems
share the customer's email address.

[demo/brief.md](../demo/brief.md) is a brief goal for the same data, for
measuring whether writing a spec before the build helps. It names the same
models, their keys, the crosswalk's `account_id` and the money column,
because the gate's checks read those by name, and says the models are for
reporting on real customers, so they should hold real business records only,
each once. It does not say what one row means, which rows to leave out or
how to match the two systems. `make engineer-brief` runs the graph run on
it. On 2026-11-05 (Claude Code 2.1.318, cross-source agent on) it passed 1
of 8 runs on seeds 1, 7, 42 and 2026 with 200 and 1,000 companies. Seven
crosswalks matched whole email addresses, missing the customers whose
company's CRM account holds another mailbox, and one engineer also kept a
single billing customer per email address. For comparison, the current
runner with the cross-source agent passed the full goal in 31 of 32 runs on
2026-10-22, on another day and Claude Code version. These figures hold for
that day, version and data.

The runner prepares a folder for the agent with the goal, a profile of every
raw table and a dbt project with no models, set to read the raw files from
the `raw_dir` variable. The agent reads the goal and the profiles, writes the
sources, the staging models, any model that combines sources (under
`models/intermediate/`) and their key tests, and runs `dbt build`. It is
told to count rows with `dbt show` until every model reconciles with its
source before it stops, but only the gate's verdict counts. The gate's
declaration is never put in the agent's folder, so the agent cannot read the
checks or change them, and on Linux the sandbox (see [Security](security.md))
hides it from the agent whatever command the agent runs. In the sandbox the
agent's Claude Code uses an empty config folder of its own, deleted when it
ends, with only your sign-in file in it, so your settings, hooks, plugins and
other sessions are neither used nor visible.

The agent runs in Claude Code without anyone at the keyboard. It may write
files in its own folder and run `dbt`, and every other action is refused
rather than asked about. It is pinned to the Sonnet model and stops after 60
turns, US$0.75 of estimated usage or 30 minutes, whichever comes first (see
[Spending policy](#spending-policy)). It and everything it starts are held
to the same memory, process and disk limits as a gate build, except that
each of its processes may reserve 4 GiB of memory whatever its share, a
figure Claude Code has started under every time; an agent whose
processes pass one together, or whose folders grow past half the disk's
free space, is stopped, its run says why (for example
`stopped: it ran more than 1,024 processes and threads at once`) and its
usage row says `stopped`. An agent that ends on its own within 2 seconds
of being started, having written nothing, did not start: Claude Code ends
that way when it cannot start (for example under a memory limit its
runtime cannot work in), while one that starts and then fails, even for
want of a sign-in, writes its report first. The run says so, keeping the
line of Claude Code's error output that names the error rather than the
note or crash banner after it (for example `did not start: it ended after
0.22 s and wrote nothing (exit 1: error: Failed to start HTTP Client
thread: EAGAIN)`), its usage row says `did not start`, and a graph run's
summary names it before the gate's report and charges it nothing (see
[Spending policy](#spending-policy)). Every agent role is run this way.

An earlier run of the engineer alone, before the cross-source agent ran by
default:

```
agent: success after 20 turns (exit 0)
project: runs/demo/project

gate: FAIL (23 passed, 1 failed, 0 not run)

PASS  build     project                            dbt build exited 0 after running 15 nodes
...
PASS  key       int_customers_matched_to_accounts  customer_id: unique and not null over 147 rows
FAIL  expected  int_customers_matched_to_accounts  customer_id, account_id: 147 rows expected and 147 in the model, of which 13 not expected and 13 expected but missing
      not expected: (cus_000030A, null), (cus_000059A, null), (cus_000064A, null)
      missing: (cus_000030A, 001000000000000030), (cus_000059A, 001000000000000059), (cus_000064A, 001000000000000064)
...
PASS  repeat    int_customers_matched_to_accounts  the same 147 rows in both builds

usage by role (cost is Claude Code's own estimate, not a bill)

role      outcome    turns  refused    time  cost (US$)
engineer  success       20        0  60.4 s      0.1156
run       gate FAIL     20        0  60.4 s      0.1156

role      model              input  cache write  cache read  output
engineer  claude-haiku-5-5   1,177            0           0      18
engineer  claude-sonnet-5-5     20       16,056     121,958   3,900
```

In that run the agent built every staging model correctly and reported
success, but matched whole email addresses in the crosswalk, so the 13
customers whose CRM account holds another mailbox were left unmatched. The
gate caught it. In other runs the agent notices the mailboxes and matches on
the domain, and the gate passes. Working alone, it passed in 17 of 32 runs
in the comparison below; with the cross-source agent's notes, in 31 of 32.
That is why the cross-source agent runs by default.

Everything from the run is kept under the `--out` folder:

| Path | Contents |
| --- | --- |
| `project/` | The dbt project the agent wrote |
| `agent.json` | What Claude Code reported when the agent stopped |
| `usage.json` | The usage ledger: each role's figures and the gate verdict |
| `gate/` | The gate's databases, dbt artifacts and logs |
| `plugin/` | The copy of the add-on the agent was loaded from |
| `cross_source/`, `cross_source.json` | Unless `--no-cross-source` is given: the cross-source agent's folder, and what Claude Code reported when it stopped |
| `scouts/<table>/`, `scouts/<table>.json` | With `--scouts`: each scout's folder, and what Claude Code reported when it stopped |

Today the agent builds what the demo goal asks for: one staging model per
source table, with renames, type conversions and the exclusions the goal
asks for, and models that combine sources from the staging models, such as
the crosswalk, though not always correctly, as the example shows. It has not
been tried on other goals. It runs once; if the gate fails, nothing is
retried. Running it needs a clone
of this repository and Claude Code installed and signed in.

## Cross-source agent

Unless `--no-cross-source` is given, a second agent runs before the
engineer and works out how the tables the goal needs join. It reads the
goal, the profiles and the overlap report in a folder of its own, and
changes nothing: it may only read files, and it answers in a fixed JSON
shape that Claude Code checks.
For each join it gives the two columns, what to do to the values so that the
ones that belong together are equal, how many rows on one side match a row
on the other, which rows will find no match and why, and the figures it
relied on, with cautions for the engineer at the end.

The runner checks the answer again before using it. Every column it names
must exist in the profiles. A checked answer is written as `JOINS.md` in the
engineer's folder, and the engineer is told to read it before writing a
model that combines sources. An answer that fails the check is not passed
on, the engineer works without it, and the run says why. The agent is
pinned to the Sonnet model and stops after 20 turns or US$0.40 of estimated
usage.

```
cross-source: success after 9 turns (exit 0); JOINS.md: 2 joins, 8 cautions
agent: success after 19 turns (exit 0)
project: runs/demo/project
sandbox: bubblewrap: the agents and the gate's builds see only their own folder and the files their work needs

gate: PASS (24 passed, 0 failed, 0 not run)
...
role          outcome    turns  refused    time  cost (US$)
cross-source  success        9        0  27.3 s      0.0776
engineer      success       19        0  25.3 s      0.1088
run           gate PASS     28        0  52.6 s      0.1863
```

In that run the notes said that trimming and lower case leave some
customers unmatched, quoted `billing@company0030.example` in billing against
`accounts@company0030.example` in the CRM, and proposed matching on the part
after the `@`, with a caution to check that no two CRM accounts share a
domain. The engineer matched on the domain and the gate passed.

In the comparison below, the engineer with these notes passed the gate in
31 of 32 runs, against 17 of 32 for the engineer alone on the same data.
The notes can still be wrong. On two 20-company demo datasets, in earlier
runs, the agent advised matching whole addresses, the engineer followed it,
and the gate failed. On one, the three values not found on each side did not
show the other mailbox. On the other they did (`billing@company0009.example`
against `admin@company0009.example`), but the agent took the goal's sentence
that the two systems share only the email address to rule out the domain.
In the comparison the agent added US$0.06 of estimated usage to an average
run, and lowered the estimated cost per passing run.

## Scouts

With `--scouts`, a scout runs for each raw table before the engineer, four
at a time. A scout looks at one table: it reads the goal, the table's
profile and up to 20 of its rows in a folder of its own, and changes
nothing. It may only read files, and it answers in a fixed JSON shape that
Claude Code checks: what the engineer must handle in that table, with the
columns concerned, the figures and values that show it and what to do about
it, and questions the files cannot settle. It is told not to advise how its
table joins to others, since it sees only one.

The profile gives exact figures for the whole table, but not what the
values look like side by side; the rows are there for that, such as an
address written in capitals or a timestamp written two ways. They are
picked at random from the file, and the same file always gives the same
rows. Values are shown as they are written in the file: CSV values as text
(a blank one as `null`), and JSON lines exactly as they are.

The runner checks each answer before using it. Every column it names must
be a column of that table. The answers that pass are written together as
`TABLE_NOTES.md` in the engineer's folder, and the engineer is told to read
it before writing the staging models. An answer that fails its check is
left out, and the run says why. Scouts are pinned to the Haiku model and
each stops after 8 turns or US$0.10 of estimated usage. The scouts that
run at once share one agent's memory, process and disk limits equally (a
quarter each when four run), so together they can never use more than one
agent may; a scout that passes its share is stopped and the run says why.
The cross-source
agent still runs unless `--no-cross-source` is given; the scouts run first,
and neither sees the other's notes.

```
scout billing.customers: success after 5 turns (exit 0); 7 findings, 4 questions
scout billing.invoices: success after 5 turns (exit 0); 6 findings, 4 questions
scout crm.accounts: success after 5 turns (exit 0); 5 findings, 3 questions
scout events.events: success after 5 turns (exit 0); 6 findings, 4 questions
cross-source: success after 9 turns (exit 0); JOINS.md: 2 joins, 8 cautions
agent: success after 18 turns (exit 0)
project: runs/demo-scouts/project

gate: PASS (24 passed, 0 failed, 0 not run)
...
role                     outcome    turns  refused     time  cost (US$)
scout billing.customers  success        5        0   16.8 s      0.0035
scout billing.invoices   success        5        0   24.0 s      0.0044
scout crm.accounts       success        5        0   17.2 s      0.0037
scout events.events      success        5        0   20.4 s      0.0040
cross-source             success        9        0   26.0 s      0.0557
engineer                 success       18        0   33.4 s      0.1166
run                      gate PASS     47        0  137.7 s      0.1879
```

The scouts run at the same time, so the run took less than the `run` row's
time, which adds up each session's time.

In the comparison below, the engineer with scouts passed the gate in 8 of 32
runs, against 17 of 32 for the engineer alone on the same data: the notes
made it worse. Every failure was a crosswalk that matched whole addresses.
The CRM scout sees the email address but not the billing table, and in at
least 9 of those 32 runs it advised matching the whole address despite being
told to leave joins alone, often quoting the goal's sentence that the email
is the only field the two systems share. The scouts add 21 to 38 seconds to
each run, the time the slowest scout takes, and US$0.011 to 0.016 of
estimated usage.

With the cross-source agent as well, the engineer passed in 30 of 32 runs,
against 31 of 32 with the cross-source agent alone: the scouts added nothing
measurable there, and about US$0.04 of estimated usage per run. They remain
an option, off by default.

## Comparison

`python -m tenx.compare run` measures whether an agent helps. It runs the
engineer in four ways, called arms: alone, with scouts, with the
cross-source agent, and with both. Every arm runs the same number of times
on every dataset, and the gate decides each run. `make compare` does this
on eight demo datasets (seeds 1, 7, 42 and 2026, each with 200 and 1,000
companies), four times each: 128 runs, up to three at a time.

Runs that run at the same time share one build's limits on memory,
processes and disk, each figure divided by the number running
(`tenx.gate.share_limits`), so together they never use more than one run
may; inside a run, its scouts share the run's share. An agent's
processes still each reserve 4 GiB; what they hold together is divided.
By default as many run at once as leave every agent at least 1 GiB of
memory to hold, at most three.
An arm with scouts runs four of them on the demo's four tables, so where
half the computer's memory (the build's limit, at least 4 GiB) is under
8 GiB the comparison runs one run at a time, from 8 GiB two and from 12 GiB
three. `--parallel N` asks for N;
more than the computer allows is refused before anything is written:

```
error: 3 runs at a time would leave each agent 341 MiB of memory, under the 1024 MiB it needs; this computer allows at most 1
```

The runs are taken in blocks of one dataset and one trial number, and the
four arms of a block start in a random order, so a change in the service
during the run affects every arm alike. The order is saved in `plan.json`
before the first run. If the comparison stops part way, running the same
command again keeps every run that has a gate verdict and repeats the
others.

A run in which any agent [did not start](#engineer-agent) has no gate
verdict, whatever the gate made of the little it found: it says only that
the computer could not start an agent, not how well the arm works. It is
left out of every count, the report names it with the agents that did not
start, and the next start of the comparison runs it again. The paired,
repair and Architect comparisons treat such runs the same way:

```
runs with no gate verdict, not counted:
  s42-200/both/3 (did not start: scout crm.accounts, engineer)
```

A pass rate from 32 runs is uncertain, so the report gives each arm's rate
with a 95% interval, and the chance that its true rate is higher than the
engineer alone's. Both come from a Beta distribution over the rate, worked
out exactly from the counts, so the same runs always give the same report.
An arm is said to help when that chance is at least 0.98, and to hurt when
the chance that it is lower is at least 0.98; otherwise the report says the
difference is not shown. With three arms compared with one baseline, the
0.98 threshold keeps the chance of wrongly calling any of them helpful near
5%. Cost per pass is all the estimated cost of an arm's runs divided by its
passes.

Before any run starts, the comparison prices the runs it still has to do,
from the [spending policy](#spending-policy): typically (engineer US$0.20,
cross-source agent US$0.08 and each scout US$0.02 per call, measured on the
demo data and rounded up) and at most (every call at its cap). A
comparison estimated above US$5 stops there, writes nothing and runs
nothing, unless `--approve-cost` is given; `make compare` passes it with
`COMPARE_FLAGS=--approve-cost`. The default 128 runs are estimated at
US$35.84, at most US$147.20:

```
error: 128 runs to do, estimated at US$35.84, at most US$147.20 at each agent call's cap (Claude Code's own estimates); above US$5.00, so it needs approval: run it again with --approve-cost to go ahead
```

A resumed comparison is priced on the runs that still lack a verdict.

A comparison on the demo data, all 128 runs on one day with Claude Code
2.1.308:

```
comparison: 8 datasets, 4 trials each, 128 of 128 runs have a gate verdict
an arm helps (or hurts) when the chance that its pass rate is higher (or lower) than alone's is at least 0.98

arm           verdict   runs  passes  rate  95% interval  P(> alone)  US$ per run  US$ per pass
alone         baseline    32      17   53%    36% to 69%           -       0.1055        0.1985
scouts        hurts       32       8   25%    13% to 42%       0.011       0.1375        0.5499
cross-source  helps       32      31   97%    84% to 99%       1.000       0.1665        0.1719
both          helps       32      30   94%    80% to 98%       1.000       0.2074        0.2212

passes by dataset

dataset     alone  scouts  cross-source  both
s1-200        3/4     0/4           4/4   4/4
s1-1000       3/4     1/4           4/4   4/4
s7-200        3/4     2/4           4/4   4/4
s7-1000       2/4     0/4           3/4   3/4
s42-200       2/4     2/4           4/4   4/4
s42-1000      0/4     0/4           4/4   4/4
s2026-200     2/4     1/4           4/4   4/4
s2026-1000    2/4     2/4           4/4   3/4

cost is Claude Code's own estimate, not a bill
```

All 42 failures failed the gate on the crosswalk alone. These figures hold
for the demo goal and data, the Claude Code version and the day they were
measured; agent pass rates change from one day to the next, so a comparison
is only fair when every arm runs on the same day, as here. The report is
written to `comparison.txt` and `comparison.json`, and
`python -m tenx.compare report <folder>` prints it again.

Following this comparison, the cross-source agent runs by default. The
comparison's arms are unchanged: `alone` still runs the engineer without it.

## Usage ledger

Every run ends with its usage by role, printed and saved as `usage.json`.
Each role runs as its own Claude Code session, and the figures are read from
the report Claude Code prints when that session ends. The engineer is always
a role; with `--scouts` each scout has a row of its own, named after its
table, and unless `--no-cross-source` is given so does the cross-source
agent, in the order they ran.

| Column | Meaning |
| --- | --- |
| `outcome` | How the session ended, as Claude Code reports it: `success`, or an error such as `error_max_turns` or `error_max_budget_usd`. `timed out` or `stopped` when the runner ended it, `did not start` when it ended at once having written nothing, `no report` when it printed no report otherwise. The `run` row shows the gate verdict instead |
| `turns` | Turns the agent took |
| `refused` | Tool calls refused because the agent is not allowed to make them |
| `time` | How long the session ran; the gate's own time is not included |
| `cost (US$)` | Claude Code's own estimate of the session's cost. It is not a bill, and on a subscription it is not what you are charged. Shown as `unknown` when Claude Code does not know a model's price |
| `input`, `cache write`, `cache read`, `output` | Tokens per model, as Claude Code reports them |

The tokens are listed per model because a session can use more than one: in
the example above, Claude Code made a small request of its own on a second
model. A figure that was not reported is shown as `-`, and the `run` row is
only added up when every role reported.

## Spending policy

`tenx/policy.py` holds the limits on what agents may spend, in US$ of Claude
Code's own estimates (on a subscription these are not bills; the limit that
applies is your plan's usage):

| Limit | Default |
| --- | --- |
| A run, all its agent calls together | US$2.00 |
| One call of the engineer | US$0.75 |
| One call of the cross-source agent | US$0.40 |
| One call of a scout | US$0.10 |
| A comparison that may start without `--approve-cost` | US$5.00, estimated |

Each agent is started with its call cap as Claude Code's `--max-budget-usd`.
Claude Code checks that cap after each model response, so one call can pass
it by up to one response; checking a run's total before each call would
therefore not cap the run. Instead, a run's budget reserves a call's whole
cap before the call starts, and starts it only if what was spent, what is
still reserved and the new reservation fit the run's ceiling; otherwise the
call is not started and the run stops with `stopped: budget`. When the call
ends, the reservation is settled with the cost Claude Code reported, or with
the whole reservation when it reported none (a crash, a timeout) or did not
know a model's price. A call whose agent [did not start](#engineer-agent)
is charged nothing: Claude Code that cannot start ends before it sends any
request, so its reservation is freed for the next call. A call that passed
its cap is charged what it cost, and the report names it. An example with
made-up figures, from the tests:

```
budget (US$, Claude Code's own estimates): ceiling 2.00, spent 1.222, still reserved 0.10

call           cap  measured  charged  charged as
scout a       0.10     0.012    0.012  measured
cross-source  0.40         -     0.40  whole reservation
engineer      0.75      0.81     0.81  measured
scout c       0.10         -        0  did not start
engineer passed its cap by US$0.06: Claude Code checks the cap only after each model response
```

Amounts are kept as decimals, never binary floating point, so a call that
fits the ceiling exactly is not refused by a rounding error, and the budget
can be shared by agents running at the same time. A policy can be read from
a JSON file with the fields `run_usd`, `call_usd` and `typical_usd` (each an
object naming `engineer`, `cross-source` and `scout`) and
`approve_above_usd`; unknown fields, malformed amounts and a call cap above
the run's ceiling are refused. Today the per-call caps apply to every run
and the approval to every comparison; the run ceiling, the reservations and
the policy file come into use with the workflow being built, which will
reserve and settle every agent call.

## Run artefacts

`tenx/artefacts.py` holds what a stopped run needs in order to be resumed
safely. The workflow that resumes a run is not built yet; today these pieces
are used by the runner's own writes and by their tests.

- **Atomic writes.** Each file is written to a temporary file beside it,
  synced to disk, and renamed into place, then the folder is synced. A run
  stopped at any moment leaves the old file or the new one, never part of one.
  Agent reports, `JOINS.md`, `TABLE_NOTES.md`, samples, profiles, the overlap
  report, `usage.json` and the comparison's plan and report are written this
  way. A process killed outright can leave a temporary file, named
  `.<file>.<random>.tmp`; it is never read as a result.
- **Input hashes.** The SHA-256 of each input file, by label (a folder counts
  as every file in it), and one hash over those and named values such as the
  model.
- **Attempts.** Each attempt at a step gets its own folder,
  `<step>/attempt-<n>/`, with a `work` folder (a copy of the project to work
  on, so a failed attempt never changes the last good one) and a
  `manifest.json` recording its inputs, its action ID (a hash of the run,
  step, attempt number and input hash), how it ended and the hash of each
  output.
- **Reuse.** An earlier attempt is used again only if it completed, was made
  from the same inputs for the same run and step, and every output it
  recorded is still there unchanged; otherwise the step runs again in a new
  attempt. The manifest is outside the work folder an agent is given, and is
  trusted: the check guards against crashes, not against someone editing it.

## Capability interfaces

`tenx/ports.py` names what a run needs from a platform, by capability rather
than by tool, so that the workflow being built (checkpoints, resume and
approvals) can run on other platforms later without changing. The workflow
is not built yet; today the interfaces have their first implementations and
tests, and the runner works as before.

| Interface | Capabilities | First implementation |
| --- | --- | --- |
| `SourceProfiler` | profile sources; compare columns across tables | `DuckDBProfiler` (`tenx/adapters/duckdb.py`): the source profiler and the overlap report |
| `TransformEngine` | scaffold a project; build a project | `DbtDuckDB`: an empty dbt project that reads the raw files, built with `dbt build` into a new DuckDB file |
| `Validator` | validate a project | `DuckDBGate`: the gate, with its results and its report text unchanged |
| `AgentBackend` | run an agent; give a structured answer | `ClaudeCode` (`tenx/backends/claude_code.py`): `claude -p` with the runner's own command line, start and stop |
| `Sandbox` | (unchanged) | `Bubblewrap` and `Unisolated` in `tenx/sandbox.py` |

Each implementation lists what it can do with `capabilities()`. Asking one
for something it cannot do raises `UnsupportedCapability`, whose message is
a sentence such as "plain agents cannot give a structured answer", before
anything is started. Errors of the platform underneath (a folder with no
tables, a declaration that does not parse) are raised as `PlatformError`
with the same message, so the code calling an interface never needs to know
which platform it is talking to.

The implementations wrap the existing modules and are tested against them on
generated demo data: the same profile and overlap files byte for byte, the
same dbt project files, the same build results, and the same gate results
and report on a correct and a broken project. A test keeps `tenx/ports.py`,
the run records in `tenx/domain.py` and the workflow's package `tenx/graph/`
free of imports of DuckDB, dbt, the gate, the profiler, the overlap report,
the runner or the implementations themselves, whether written as an import
statement or as a module name given to `importlib`; a second test imports
them in a fresh interpreter and checks that none of those modules was
loaded, directly or through another module.

## Graph run

```
python -m tenx.run run --raw demo/data --goal demo/goal.md \
    --checks tests/fixtures/demo_gate.json --out runs/demo-graph
python -m tenx.run status --out runs/demo-graph
python -m tenx.run resume --out runs/demo-graph
```

`tenx.run` does what `python -m tenx.engineer` does (profile the raw files,
compare their columns, the cross-source agent, the engineer, then the gate)
as the steps of a [LangGraph](https://docs.langchain.com/oss/python/langgraph/overview)
graph. The graph's state is written to `<out>/checkpoints.sqlite` after each
step, before the next one starts. If the run stops part way, because the
process was killed, the machine was shut down or a step failed, `resume`
carries it on from the step it was in: finished steps do not run again.
`status` says whether a run passed, failed or stopped, and if it stopped
part way, which step a resume will run and what went wrong. `make engineer`
still uses the earlier runner; the two are being compared before the graph
replaces it.

`run` takes the same options as `tenx.engineer` (`--no-cross-source`,
`--unisolated`) and `--policy`, a JSON spending policy with a ceiling and
caps (see [Spending policy](#spending-policy)). Scouts are not part of the
graph run. `resume` and `status` read the request back from the checkpoint,
so a resumed run uses the same inputs, sandbox setting and policy it started
with. Exit status: 0 passed, 1 failed the gate, 2 refused or stopped by an
error (resume tries the step again), 3 stopped by the budget or by a
platform that cannot do a step.

Each step reaches sources, builds, checks and agents only through the
[capability interfaces](#capability-interfaces); `tenx.run` chooses the
DuckDB, dbt and Claude Code implementations and hands them to the graph.
Before anything runs, the plan step asks each implementation for every
capability the run's steps need, and stops the run with, for example,
"fake gate cannot validate a project" if one is missing.

Every agent call reserves its cap from the run's budget before it starts,
and the run stops with `stopped: budget` before a call that would pass the
ceiling (US$2.00 by default). After a resume, every call settled before the
stop counts against the ceiling again.

### Repairs

`run --repairs N` (0 to 3, default 2 since the comparison below; `--repairs 0`
turns it off) lets the engineer repair its project when the gate fails it. The repair is a new engineer attempt, in its own
folder, that starts from the project the gate just checked: its models and
project files, without the database, `target/` and logs of its own builds,
and with the same goal, profiles and `JOINS.md` as before. A link the
engineer made in its project is copied as a link and never followed, so the
copy, which runs outside the sandbox, cannot bring in a file the engineer
could not read. The attempt also gets `GATE_REPORT.md`, here for a crosswalk
that matched whole addresses after lower case and trimming, on the demo data
(seed 42, 200 companies):

```
# What the checks found

Your previous attempt was built from an empty database and checked after you
finished. 1 check failed, 23 passed.
The project in this folder is that attempt. Find the cause of each failure
and fix it in the models, for every row it affects, not only for the rows or
values named here, and run `dbt build` again before you stop.

## expected: int_customers_matched_to_accounts

customer_id, account_id: 147 rows expected and 147 in the model, of which 13 not expected and 13 expected but missing
(the rows themselves are not shown)
```

Each check says what the engineer may be told of it. The gate tells it what
its report says, except the rows an `expected` check lists: those come from
the declared reference query, which the engineer never sees, and a model
could pass by adding exactly those rows. The counts stay. A check that says
nothing is shown only by its name, model and status.

The gate checks every repair. Another repair follows only if the last one
failed fewer checks (failed or not run) than the attempt before it, and
only if the run ceiling can hold the engineer's cap again; otherwise the run
ends failed, with the reason (for example `the repairs allowed (2) were
made`). A repair that cannot be afforded does not stop the run part way:
the run already has a verdict. `usage.json` lists every round
(`engineer`, `engineer repair 1`, ...), so its totals include them;
`budget.json` lists every charge, as for any attempt. A resumed run repairs
from where it stopped, like any other step.

Agent calls and gate runs each get an attempt folder:

```
runs/demo-graph/
    checkpoints.sqlite
    plugin/                     the add-on as loaded for the run
    profile/  overlap/          the profiles and the overlap report
    cross-source/attempt-1/     manifest.json, agent.json, JOINS.md, work/
    engineer/attempt-1/         manifest.json, agent.json, work/ (the project)
    gate/attempt-1/             manifest.json, report.txt, work/ (the gate's databases)
    usage.json                  tokens, turns, time and cost by role
    budget.json                 each call's reservation, charge and overshoot
```

An agent sees only its attempt's `work/` folder (in the sandbox), never the
manifest beside it. When a resumed run comes to an agent step, it first
looks at the attempts already on disk. An attempt that completed from
exactly the same inputs (the goal, profiles, overlap report, `JOINS.md`,
the agent's instructions, its tools, turns and cap, the backend and the
sandbox) is used as it is, and no call is made. Any other attempt left by
the stop is charged to the budget: what its report says it cost, or its
whole reservation when it left no report, since nothing says it spent less.
The step then runs again in a new attempt with a fresh folder. Profile and
overlap are plain code and are run again from nothing.

A run killed during the engineer's call on the demo data, then resumed
(the project's path shortened, and the gate's checks and the usage table
left out):

```
$ python -m tenx.run status --out runs/graph-kill
run: graph-kill
status: stopped part way; next step: engineer
resume with: python -m tenx.run resume --out runs/graph-kill
attempts: cross-source 1
charged to the budget: US$0.0557 (Claude Code's estimates, not a bill)

$ python -m tenx.run resume --out runs/graph-kill
status: passed
project: runs/graph-kill/engineer/attempt-2/work

gate: PASS (24 passed, 0 failed, 0 not run)

$ python -m tenx.run status --out runs/graph-kill
run: graph-kill
status: passed
attempts: cross-source 1, engineer 2, gate 1
charged to the budget: US$0.8980 (Claude Code's estimates, not a bill)
```

The cross-source agent did not run again. The killed engineer call left no
report, so it was charged its whole US$0.75 reservation; the second call
cost US$0.0923. In the sandbox, killing the run also ends the agent it had
started (bubblewrap's `--die-with-parent`). On Linux a run started with
`--unisolated` starts each agent through a keeper that ends it, and
everything it started, within a moment of the run being killed (tested by
killing the run: no process it started is left). Elsewhere a killed
unisolated run leaves its agent running until the agent finishes, and that
agent's cost is not known to the run.

### Architect

```
make engineer-architect
python -m tenx.run run --raw demo/data --goal demo/brief.md \
    --checks tests/fixtures/demo_gate.json --out runs/demo-architect --architect
```

`run --architect` adds the architect agent after the cross-source agent and
before the engineer. It works in its own folder with the goal, the source
profiles, the overlap report and the cross-source agent's `JOINS.md`, with
read-only tools, and answers with a spec contract: for each model the goal
names, what one row is, its key, the raw table its rows come from, the rows
to leave out (each a SQL condition on the raw table's own columns, with no
other table, subquery or join, or exact copies of another row) with the reason, where each column comes from, and which money
column must add up to the raw data; then the assumptions it made and at
most three questions for the requester.

The run checks the contract against the profiles (every table and column it
names must exist, a staging model takes columns only from its own table,
and a rule may name no table; a money column written with its own table in
front is kept by its name),
then counts each rule on the raw files, in a separate process in the
sandbox with no network, with as much memory and spill space as a gate
build and with its in-memory folders read-only (see [security](security.md)); a rule that takes more fails the count. A checked and counted contract is
kept as `architect/attempt-<n>/contract.json`, with what each model keeps
of its source in `counts.json`, and written out as `SPEC.md`,
which every engineer attempt finds in its folder; the engineer is asked to
follow it where it says more than the goal and not to change it. If an
engineer attempt changes or removes its copy, the run records a finding
saying so. A contract that fails the check or the count, or no answer at
all, leaves the engineer without a spec, and the run records why, for
example `no spec for the engineer: the contract lists no models`.

The architect's spend is capped as a cross-source call (US$0.40), and it
has its own row in the usage ledger. A real run on the brief goal (seed
2026, 200 companies, Claude Code 2.1.318), the ledger and the start of its
`SPEC.md`:

```
role          outcome    turns  refused     time  cost (US$)
cross-source  success        9        0   29.7 s      0.0659
architect     success       10        0   41.1 s      0.0926
engineer      success       18        0   63.8 s      0.1426
run           gate PASS     37        0  134.6 s      0.3011
```

```
## `stg_billing__customers` (staging)

One row per real (live, non-test) billing customer.

- Source: `billing.customers`, 157 rows
- Key: `customer_id`
- Leave out:
  - `not_livemode`, 10 rows: Goal asks for real business records only; livemode false marks test-mode records (10 of 157 rows). Rule: `livemode = 'false'`
  - `internal_test_email`, 0 rows: Emails like test1@internal.example are test records (e.g. test1, test2, test10) with no CRM match; real records only. Rule: `lower(trim(email)) LIKE 'test%@internal.example'`
- Rows to keep: 147
```

The gate still checks the run against its own declaration, which the
architect never sees; the spec guides the engineer and is not the test.
Whether the architect raises the pass rate on the brief goal has not been
measured: in three runs on 2026-11-06 the spec reached the engineer each
time, and one of the three passed (two specs matched billing customers to
CRM accounts on the whole email address, which the gate fails).

### Spec review

```
python -m tenx.run run --raw demo/data --goal demo/brief.md \
    --checks tests/fixtures/demo_gate.json --out runs/demo-review --architect --review-spec
python -m tenx.run status --out runs/demo-review
python -m tenx.run approve --out runs/demo-review [--contract <file>]
python -m tenx.run reject --out runs/demo-review [--reason <text>]
```

With `--review-spec` (only with `--architect`) the run stops after the
architect and waits for a person, with exit status 4, before anything of
the engineer starts. It says what it is waiting on: the path of `SPEC.md`
and its SHA-256, and the `contract.json` it was written from; or, when the
architect gave no usable spec, why not and where its answer is. Nothing is
spent while it waits, and `status` and `resume` show the same thing until
someone decides:

- `approve` gives the engineer the spec as it was written. If `SPEC.md`
  was changed on disk since, the approval is refused and the run waits
  again; to change the spec, approve a contract instead.
- `approve --contract <file>` gives the engineer a contract of your own, in
  the architect's JSON shape. It is checked against the profiles and its
  rules are counted on the raw files in the sandbox, as the architect's are,
  and kept under `review/attempt-<n>/` (`contract.json`, `counts.json`,
  `SPEC.md`). A contract that fails either is refused with the reason, and
  the run waits again. With no usable spec from the architect, `approve`
  alone lets the engineer work from the goal.
- `reject` stops the run (exit status 3, `reason: spec rejected: ...`)
  before the engineer starts.

Each decision, refused answers included, is kept in the run's saved state
with the spec's hash. A real run on the brief goal (seed 42, 200 companies,
Claude Code 2.1.319, in bubblewrap; paths shortened):

```
$ python -m tenx.run run ... --out runs/demo-review2 --architect --review-spec
status: waiting for approval of the spec
spec: runs/demo-review2/architect/attempt-1/SPEC.md
sha256: c3c7a97bcccffeb78fbee5ed239aa439ffa3a7bb50fe2c74f2e6e693a4331b38
the contract it was written from: runs/demo-review2/architect/attempt-1/contract.json
approve with: python -m tenx.run approve --out runs/demo-review2
or approve your own contract: python -m tenx.run approve --out runs/demo-review2 --contract <file>
reject with: python -m tenx.run reject --out runs/demo-review2 --reason <text>
```

Its spec matched billing customers to CRM accounts on the exact email
address, "no domain fallback". After a line was added to `SPEC.md` by hand,
`approve` was refused (`last answer refused: .../SPEC.md was changed after
it was written; to use a changed spec, approve an edited contract`). The
contract was then edited to match on the email's domain, since a company's
CRM account may hold another mailbox there, and approved with
`--contract`; the run counted it in the sandbox and the engineer, given the
new `SPEC.md`, passed the gate 24 of 24 (US$0.2345 for the three agents).
One run shows the step working, not that a review raises the pass rate. In
an earlier run the architect's answer failed its check (a money total
named its column with the table in front), and the run said why; a
corrected contract was approved, but the engineer kept
one billing customer per email address despite the spec's 147 rows to keep,
and the gate failed it: the spec guides the engineer, the gate decides.

### Architect comparison

```
make compare-architect ARCHITECT_FLAGS=--approve-cost
python -m tenx.compare architect --raw NAME=FOLDER [--raw NAME=FOLDER ...] \
    --goal demo/brief.md --checks tests/fixtures/demo_gate.json \
    --out runs/compare-architect [--trials 4] [--parallel N] [--approve-cost]
python -m tenx.compare report runs/compare-architect
```

`python -m tenx.compare architect` measures whether the Architect raises the
pass rate. It runs the graph twice per dataset and trial, with and without
`--architect`, both with the cross-source agent, in blocks of one dataset
and one trial number whose two runs start in an order drawn from a seed, as
the arm comparison does. The runs are judged as the arms are: each arm's
pass rate with a 95% Beta interval, and the Architect **helps** when the
chance that its pass rate is higher than the run without it is at least
0.98, **hurts** when the chance that it is lower is, and is **not shown**
otherwise. `make compare-architect` runs the brief goal on the eight
comparison datasets four times each: 64 runs, up to three at a time. It resumes
like the other comparisons.

When an Architect run finishes, its spec is scored against the gate's
declaration, which no agent sees, and the score is kept in the run's
`agreement.json`. For each declared model it says whether the spec has the
model, and whether the spec's key (as a set of columns), source table, rows
to keep and money totals agree. Rows to keep are compared as counts on the
same raw files, the count the engineer was told against the gate's own, so
two rules written differently that leave out the same rows agree. How two
sources are matched (the crosswalk's reference query) has no counterpart in
a spec, so it is left to the gate's `expected` check. The report lists each
Architect run's verdict beside its score, for example `4 of 5 models agree;
int_customers_matched_to_accounts: rows to keep 157 not 147`, or `no spec`
when the Architect's answer was not used. The score does not enter the
verdict.

The Architect is priced as the cross-source call its spend is capped as:

```
$ make compare-architect
error: 64 runs to do, estimated at US$20.48, at most US$86.40 at each agent call's cap (Claude Code's own estimates); above US$5.00, so it needs approval: run it again with --approve-cost to go ahead
```

In a simulation of the rule with 32 runs per arm and the run without the
Architect passing one run in eight, a rise to one in two is found about nine
times in ten, a rise to three in eight about six times in ten, and a
comparison of two equal arms says "helps" about once in a hundred.

Run live on 2026-11-11 (Claude Code 2.1.322, Sonnet; the report as the tool
printed it, first lines; costs are Claude Code's estimates, not a bill):

```
arm        verdict    runs  passes  rate  95% interval  P(> graph)  US$ per run  US$ per pass
graph      baseline     32       2    6%     2% to 20%           -       0.1674        2.6785
architect  not shown    32       5   16%     7% to 32%       0.871       0.2459        1.5739
```

19 of the 32 specs agreed with the declaration on every model; in the other
13 runs the engineer got no spec, because a rule for leaving rows out read a
second table (which the counting allows only from the model's own source,
9 runs) or a money total named its column with the table in front (4 runs).
So the Architect stays off by default. Since then, the Architect is told that
a rule is a condition on its own table's columns, the contract check refuses a
rule that names a table before anything is counted, and a money column written
with its own table is accepted; the comparison has not been run again.

### Equivalence with the earlier runner

```
make equivalence
python tests/equivalence.py --seeds 42 --sizes 200 --scenarios pass fail resumed
```

Before the graph replaces `tenx.engineer`, it must behave exactly like it.
`make equivalence` runs both on the same inputs with a stand-in for Claude
Code that answers the same way every time (no model calls, no cost), then
compares what each left behind, byte for byte (`tenx/equivalence.py`):

| Earlier runner | Graph run |
| --- | --- |
| `project/` | `engineer/attempt-<n>/work/` |
| `cross_source/` | `cross-source/attempt-<n>/work/` |
| `project/source_profiles/` | `profile/` |
| the overlap files in `cross_source/source_profiles/` | `overlap/` |
| `project/JOINS.md` | `cross-source/attempt-<n>/JOINS.md` |
| `agent.json`, `cross_source.json` | each attempt's `agent.json` |
| `plugin/`, `usage.json` | `plugin/`, `usage.json` |
| the gate's report, as printed | `gate/attempt-<n>/report.txt` |
| `gate/` (file names only) | `gate/attempt-<n>/work/` (file names only) |

`budget.json`, the checkpoints, the attempt manifests and, after a resume,
the earlier attempts belong to the graph alone. Any other file, in either
run, counts as a difference. The gate's working folders are compared by
name only, since their databases and dbt logs differ between any two
builds. The stand-in also writes into its report the command it was given,
a hash of every file in its folder when it started, the environment
variables the runner set, and which of a few paths it could see, so the two
reports differ if the command, the agent's starting folder or the sandbox
differ. Both runs use the same output folder in turn, so paths written into
the artefacts match too.

By default it runs the eight comparison datasets (seeds 1, 7, 42 and 2026
at 200 and 1,000 companies) with two behaviours of the stand-in: the
reference models (gate PASS) and models that keep test-mode invoices (gate
FAIL). The other behaviours are an answer from the cross-source agent that
fails its check, an engineer that leaves no report, the engineer alone, and
a graph run killed during the engineer's call and resumed, compared with an
earlier-runner run that was never stopped; the tests run all six on a small
dataset. The exit status is 1 if any pair differs. On 2026-10-31 (the
output below shortened):

```
$ make equivalence
seed 1, 200 companies, pass (gate PASS): identical: 51 files compared, 5 graph only
seed 1, 200 companies, fail (gate FAIL): identical: 51 files compared, 5 graph only
...
seed 2026, 1000 companies, fail (gate FAIL): identical: 51 files compared, 5 graph only
0 of 16 differ
```

It shows that the graph changed how a run is carried out, not what it
produces. Whether real agents do as well in the graph is measured
separately, with live runs (below).

### Paired comparison with the earlier runner

```
make parity PARITY_FLAGS=--approve-cost
python -m tenx.compare paired --raw NAME=FOLDER [--raw NAME=FOLDER ...] \
    --goal demo/goal.md --checks tests/fixtures/demo_gate.json --out runs/parity \
    [--trials 8] [--parallel N] [--approve-cost]
python -m tenx.compare report runs/parity
```

`python -m tenx.compare paired` runs the earlier runner (`tenx.engineer`)
and the graph run (`tenx.run`), each with the cross-source agent and real
Claude Code, on the same datasets. A pair is one dataset and one trial
number: its two runs are next to each other in the order, and which goes
first is drawn from a seed. `make parity` runs the eight comparison datasets
eight times each: 64 pairs, 128 runs, up to three at a time. It resumes like
`make compare`: a run without a gate verdict is run again from an empty
folder, and a pair counts only when both of its runs have a verdict.

Each pair is counted as both passing, only the earlier runner passing, only
the graph passing, or neither. The difference in pass rates, earlier runner
minus graph, gets Tango's score interval for paired proportions at 95%
(`tenx/parity.py`; it stays usable when few pairs, or none, disagree). The
margin is fixed in the code before any run, at 10 points:

| 95% interval of the difference | Pass-rate verdict |
| --- | --- |
| wholly below +10 points | non-inferior |
| wholly above +10 points | inferior |
| anything else, including a limit on +10 | inconclusive |

The cost per pass of each runner is all its estimated spend divided by its
passes, over the counted pairs. The graph's cost per pass over the earlier
runner's gets a 95% bootstrap interval from 2,000 resamples of whole pairs,
drawn from a fixed seed, so the same runs always give the same figures. The
graph's cost is within the limit when the whole interval is below 1.10, over
it when the whole interval is above 1.10, and inconclusive otherwise; it is
unknown if any counted run's cost was not reported. The overall verdict is
non-inferior only when the pass rate is non-inferior and the cost within
the limit, inferior when either is inferior or over, and inconclusive
otherwise. An inconclusive verdict is reported as such, never as equal.

`comparison.txt` and `comparison.json` hold the counts, both pass rates,
the difference and its interval, both verdicts, the cost figures, the
counts by dataset and the pairs left out. Even when the two runners are
equally good, 64 pairs give an inconclusive verdict in a sizeable share of
comparisons: in a simulation with both at a 97% pass rate, the pass-rate
verdict was non-inferior in about three comparisons of four. `--trials`
gives more pairs.

`make parity` is priced before anything starts, from what each agent call
usually costs, and refused without approval:

```
$ make parity
error: 128 runs to do, estimated at US$35.84, at most US$147.20 at each agent call's cap (Claude Code's own estimates); above US$5.00, so it needs approval: run it again with --approve-cost to go ahead
```

One live paired comparison has been run, on 2026-11-06, with Claude Code
2.1.319 and Sonnet on the demo goal, at the code of 2026-11-02 (before the
repair loop and the Architect were added, both off by default). Of 64
pairs, 57 both passed, 2 passed only with the earlier runner, 5 only with
the graph, and none failed both: the earlier runner passed 59 (92%), the
graph 62 (97%). The difference, -4.7 points, had a 95% interval of -14.5 to
+4.2, wholly below the margin: non-inferior. The cost per pass was US$0.1672
for the earlier runner and US$0.1604 for the graph, a ratio of 0.959 (95%
0.878 to 1.037), within the limit. Overall: non-inferior. Every failing run,
in both runners, failed only the `expected` check on the crosswalk. The
runs cost US$19.81 in all by Claude Code's estimate. The figures hold for
that day, Claude Code version, goal and data.

### Repair comparison

```
make repairs REPAIRS_FLAGS=--approve-cost
python -m tenx.compare repairs --raw NAME=FOLDER [--raw NAME=FOLDER ...] \
    --goal demo/goal.md --checks tests/fixtures/demo_gate.json --out runs/repairs \
    [--trials 4] [--repairs 2] [--no-cross-source] [--parallel N] [--approve-cost]
python -m tenx.compare report runs/repairs
```

`python -m tenx.compare repairs` measures whether repairs (above) raise the
pass rate. It runs the graph with `--repairs N` (1 to 3, default 2) on every
dataset, `--trials` times, and pairs each run with its own first round. The
first round is a run without repairs: nothing the engineer sees in its first
attempt depends on N, and a repair is made only after a round fails. So
each run gives both outcomes, at the cost of one run, and the only runs
whose two outcomes differ are those a repair rescued. Both are read from
the run's `usage.json`: the first round passed when the run passed with no
`engineer repair` row.

The difference in pass rates, with repairs minus the first round, gets
Tango's 95% interval, as in the paired comparison. Repairs are **better**
when the whole interval lies above 0, **worse** when it lies below 0, and
the result is **inconclusive** otherwise, including a limit exactly on 0.
The cost per pass is reported for both: the first round's spend (the
cross-source agent, if it ran, and the engineer's first attempt) over the
first rounds that passed, and the whole run's spend over the runs that
passed, with a bootstrap interval of their ratio. It says what a pass costs
with repairs; it does not decide the verdict.

`make repairs` runs the engineer alone (`--no-cross-source`), where a first
attempt fails often enough for a repair to show, on the eight comparison
datasets four times each: 32 runs, up to three at a time. With the cross-source
agent, which passes nearly every first attempt on the demo data, a gain
could hardly show. A run left without a verdict is not counted and runs
again on the next start; a start with another number of repairs, or with
the cross-source agent switched, in the same folder is refused.

Every call a run may make is priced, each repair as another engineer call,
so the estimate is above what a run usually spends:

```
$ make repairs
error: 32 runs to do, estimated at US$19.20, at most US$72.00 at each agent call's cap (Claude Code's own estimates); above US$5.00, so it needs approval: run it again with --approve-cost to go ahead
```

Run live on 2026-11-11 (Claude Code 2.1.322, Sonnet; costs are Claude
Code's estimates, not a bill):

```
runs               count
passed first time     11
repaired              21
failed                 0

pass rate: first round 34%, with repairs 100%
difference: +65.6 points, 95% interval (Tango) +47.9 to +79.6
verdict: better

US$ per pass: first round 0.2771, with repairs 0.1516
with repairs / first round: 95% interval (bootstrap over runs) 0.330 to 0.729
```

Every first round that failed was repaired by its first repair; none
needed a second. On this result the graph run's command line repairs up to
twice by default; the comparisons still run with the repairs they ask for.

## Review packet

`tenx/review.py` makes the folder the reviewer agent is given after the
gate passes a project (see [Reviewer](#reviewer)).

| In the packet | From |
| --- | --- |
| `GOAL.md` | The run's goal, not the engineer's copy |
| `SPEC.md` | The spec the engineer was given, when the run has one |
| `source_profiles/` | The profiles and overlap report the engineer was given |
| `project/` | The project's `dbt_project.yml`, and the `.sql`, `.py`, `.yml`, `.yaml`, `.md` and `.csv` files under `models/`, `macros/`, `tests/`, `seeds/`, `snapshots/` and `analyses/` |
| `PACKET.md` | What each part is, every check the gate ran with what an agent may be told of it, and what was left out of `project/` and why |
| `packet.json` | The SHA-256 of every file in the packet, and what was left out |

Not in the packet: the gate's declaration and working files (its expected
rows among them), the cross-source agent's notes, what the build left
(`target/`, logs, databases) and `profiles.yml`. Each check is listed with
what the gate lets an agent be told of it, the same text a repair is given:
an `expected` check gives its counts, never its rows.

The engineer's folder is written by code that ran in the sandbox, and the
packet is made outside it, so the copy follows no link (a link is left out
and named), opens nothing but regular files (a named pipe would otherwise
stop the run), and leaves out any file over 256 KiB and anything past 2 MiB
in all. As a second guard, a packet file with the same bytes as the
declaration or any of the gate's working files refuses the whole packet. A
project the gate failed is not packed.

The start of `PACKET.md` for the reference project on seed 11, 60
companies, with links to the declaration and the gate's files planted in
its models:

```
# Review packet

The project in `project/` was built from an empty database and passed every
check the validator ran (24 checks), listed below
with what may be said of each. The checks ran on every row.

## Files

- `GOAL.md`: the goal the project was built for.
- `source_profiles/`: a profile of each raw table, and the overlap report.
- `project/`: the project's settings and models, 9 files.

## Checks that passed

- build on project: dbt build exited 0 after running 15 nodes
```

Further down, the crosswalk's `expected` check, and the first of the links
left out:

```
- expected on int_customers_matched_to_accounts: customer_id, account_id: the 44 expected rows, and no other
```

```
- `models/declaration.yml`: a link, not followed.
```

On the eight comparison datasets the packet for the reference project is
about 41 KB, of which about 10 KB is the project and `PACKET.md` and the
rest the profiles.

## Reviewer

With `--reviewer` (`make engineer-reviewer`), the graph run gives a project
the gate passed to the reviewer agent (`agents/reviewer.md`). It works in
the sandbox like the cross-source agent: read-only, in a folder holding
only the [review packet](#review-packet), without the raw files. It looks
for what the checks cannot see: a column whose values no longer hold what
the raw column or the column's name says (information lost, read in the
wrong format or unit, taken from the wrong raw column, or replaced). It is
told not to report what the listed checks cover, and that ways of writing a
project that keep every value correct are not findings.

It answers with a verdict (`approve` or `request changes`), a summary and
its findings, each `blocking` or `advisory`, naming a model, a column, a
project file and a line, with the evidence. The answer is checked in code
before anyone reads it: each finding's file must be a project file in the
packet, its line one that file has, its model one the project defines and
its column one the file mentions; and the verdict must be `request changes`
exactly when a finding is blocking. An answer that fails is dropped, and
the run records why ("no review: ...").

The advice is saved as `REVIEW.md` beside the reviewer's report and shown
at the end of the run, and the reviewer has a row in the usage ledger. It
never changes the run's status, the gate row in `usage.json` or the exit
status. A failed project is not reviewed; after repairs, the project that
passed is. A packet that cannot be made, a reviewer that crashes and a
review the run's ceiling cannot hold each leave the run without a review,
and the run says why. The reviewer is capped and priced as a cross-source
call.

The end of a real run with `--reviewer` on seed 42, 200 companies (the run
folder shortened; Claude Code's estimates, not a bill):

```
# Review

Advice from the reviewer on a project that passed every check. It does not
change the checks' verdict.

Verdict: approve

I found no column in any of the five models that is wrong against its raw column or the goal. The conversions are correct: Unix seconds for `created`, day/month/year for the CRM `created_date`, and `amount_minor` kept as integer minor units. CRM `account_id` stays text because the CSVs are read as `all_varchar`, so its leading zeros are kept.

No findings.
(advice only; saved as <run>/reviewer/attempt-1/REVIEW.md)

usage by role (cost is Claude Code's own estimate, not a bill)

role          outcome    turns  refused    time  cost (US$)
cross-source  success        9        0  27.6 s      0.0770
engineer      success       18        2  27.4 s      0.1090
reviewer      success       17        1  16.4 s      0.0669
run           gate PASS     44        3  71.3 s      0.2529
```

### Measuring the reviewer

`make review-rates` (`python -m tenx.review_rates run`) reviews every
project of the test bed (`tests/review_bed.py`: twelve projects that all
pass the gate, six with one planted mistake in a column the gate does not
check and six correct but written differently) once on each of four demo
datasets (seeds 1, 7, 42 and 2026 at 200 companies), 48 reviews. Each
review is what a graph run does after a gate pass: the gate builds the
project in the sandbox, the review packet is made, and the reviewer reads
it in the sandbox, with the bed's `answers.json` hidden from both. Each
review is then scored against the answers: a planted mistake is caught
only when a blocking finding names its model and column; a correct project
is rejected when the verdict is `request changes`. A review with no checked
answer is listed and left out of both rates.

Each rate is given with its 95% interval, as the comparisons give pass
rates. The rule was set before the first run: the reviewer is **useful**
when the catch rate's lower limit is at least 60% and the false-rejection
rate's upper limit at most 25%, **harmful** when the false-rejection
rate's lower limit is above 25%, and otherwise **unclear**. The reviews
are priced before any starts (US$0.08 each, typical); above US$5 it stops
unless given `--approve-cost`. A second start carries on where the first
stopped; `python -m tenx.review_rates report runs/review-rates` prints the
report again. A review whose reviewer did not start is not scored: it is
reported as an error, left out of the report and done again on the next
start. The diagnosis and fix measurements below do the same with a run in
which any agent did not start.

The report of the run on 2026-11-12 (Claude Code's estimates, not a bill;
one line per review follows it):

```
Reviewer measurement: useful

Caught (blocking, right model and column): 24 of 24 (100%, 95% 86% to 100%)
Defect projects with any request for changes: 24 of 24
Good projects rejected: 0 of 24 (0%, 95% 0% to 14%)
Rule: useful when the catch rate's lower limit is at least 60% and the false-rejection rate's upper limit at most 25%; harmful when the false-rejection rate's lower limit is above 25%.
Cost: US$2.4431 for 48 reviews, US$0.0509 a review, US$0.1018 a catch (Claude Code's own estimates)
```

Every planted mistake in the bed is visible in one line of SQL, and the
mistakes are of only six kinds, so this result says how the reviewer does
on mistakes like these, not on the subtler ones an engineer agent might
make. Reviews of the same project on different datasets are not
independent, so the intervals are narrower than they should be.

## Diagnosis packet

`tenx/diagnosis.py` makes the folder the [Diagnostics agent](#diagnostics-agent)
is given when the gate fails a project, and `tenx/diagnostics.py` checks
its answer.

| In the packet | From |
| --- | --- |
| `GOAL.md`, `SPEC.md`, `source_profiles/`, `project/` | As in the [review packet](#review-packet) |
| `build/run_results.json` | dbt's results of the gate's first build: each node's status, message and rendered SQL |
| `build/dbt.log` | dbt's log of that build; over 256 KiB, its last 256 KiB from the start of a line |
| `PACKET.md` | What each part is; every check the gate ran, failed ones first, with what an agent may be told of it; and what was left out or cut, and why |
| `packet.json` | The SHA-256 of every file in the packet, and what was left out |

The build's files name the folders the build ran in: the project, the raw
files and the gate's work folder, where the expected rows sit beside the
database. Each is replaced by `<project>`, `<raw>` or `<build>`, so the
packet does not say where the run keeps its files. A build file is read
as the review packet reads project files (no link followed, regular files
only), and a packet file with the same bytes as the declaration or a gate
file refuses the packet. Each check is listed with the same text a repair
is given: an `expected` check gives its counts, never its rows. A project
the gate passed has nothing to diagnose and is not packed.

For the bed's projects (`tests/failing_bed.py`) on the demo data, the log
is about 55 KB and the run results about 15 KB.

The answer is JSON in a fixed shape: a summary; confirmed facts, each
quoting a file of the packet; causes, most likely first, each `probable`
or a `hypothesis`; and what is missing. Each cause gives its kind from a
fixed list (match rule, join type, row filter, deduplication, type, unit
or sign, nondeterminism, missing column, or `other`), the model, a project
file and line, and the checks it explains. The check refuses an answer
whose quote is not in the file it cites, whose model, file or line the
project does not have, which explains a check that passed or does not
exist, which ranks a probable cause after a hypothesis, or which names no
cause without saying what is missing. A cause need not sit in a model a
failing check names: a broken staging model can fail only the crosswalk
built from it. A checked answer is written as `DIAGNOSIS.md`.

In `PACKET.md` each check's name and subject are in backticks
(`` - `total` on `stg_billing__invoices`: amount_minor by currency: ... ``),
because a check's feedback can itself start with a name and a colon.

## Diagnostics agent

```
python -m tenx.run diagnose --project <folder> --raw demo/data --goal demo/goal.md \
    --checks tests/fixtures/demo_gate.json --out runs/diagnose
```

`diagnose` runs the operate workflow of the [graph run](#graph-run) on a
dbt project that already exists: copy the project into `<out>/project`,
profile the raw files and compare their columns, have the gate build and
check the copy, then diagnose. The copy leaves out what dbt writes when it
builds (`target/`, `logs/`, `dbt_packages/`, database files), copies a
link as a link without following it, and leaves out anything that is not
a file, folder or link, saying so in a finding. Every later step works on
the copy, so the project you name is read once and never written.

If the gate passes the project, there is nothing to diagnose and no agent
is called. If it fails, the run makes the [diagnosis packet](#diagnosis-packet)
and gives a copy to the Diagnostics agent (`agents/diagnostics.md`, Sonnet,
20 turns, capped as a cross-source call at US$0.40). It works in the
sandbox like the reviewer: Read, Glob and Grep only, in a folder holding
only the packet, without the raw files. It follows each failed check back
to the first model whose SQL does what the goal or the profiled raw data
says it should not, and answers in the shape the packet section describes.
The answer is checked in code; an answer that fails the check, a crash, a
packet that would hold a hidden file and a ceiling that cannot hold the
call each leave the run without a diagnosis and a finding that says why.
A checked diagnosis is printed after the gate's report and kept as
`<out>/diagnostics/attempt-1/DIAGNOSIS.md` (and, as data, `diagnosis.json`
beside it), with a `diagnostics` row in
`usage.json`. It is advice: the run's status and exit status are the
gate's (1 when the project fails). `resume` and `status` work as for a
build run.

On the reference-sized demo data (seed 42, 200 companies), for the bed
variant that keeps one billing customer per email:

```
# Diagnosis

Advice from the diagnostician on why the project failed the checks. It changes
no file and no verdict.

...

## Probable causes

1. `project/models/staging/stg_billing__customers.sql:9`, `stg_billing__customers`, deduplication: The qualify clause keeps only one customer per email. ...
```

In the first live runs (Claude Code 2.1.325, bubblewrap), on eight of the
bed's thirteen variants one run each, every answer that passed the check
named the bed's cause and model, at US$0.025 to 0.048 a call; one answer
was refused because it read part of a check's feedback as the check's
subject, which the backticks above now prevent. The measurement below
gives the rate.

### Fixing a diagnosed project

```
python -m tenx.run diagnose --project <folder> --raw demo/data --goal demo/goal.md \
    --checks tests/fixtures/demo_gate.json --out runs/diagnose --fixes 1
```

With `--fixes N` (0 to 3, default 0) a project the gate fails is fixed
after its diagnosis. The engineer agent (the same one a build run uses,
with the same tools and sandbox, and the raw files readable) starts from
the run's copy of the project, prepared so that its own `dbt build` runs
in its folder: the run writes its own `profiles.yml` (a DuckDB file in
the folder, under the project's profile name) and adds `raw_dir` to
`dbt_project.yml` when the file has no `vars` block. A `vars` block
without `raw_dir` is refused rather than rewritten, and the run then
ends with the diagnosis and no fix. The first fix is given
`GATE_REPORT.md`, which says the project was handed over failing its
checks and what each check lets an agent be told, and, when there is a
checked diagnosis, `DIAGNOSIS.md`, to check against the project before
acting on it. The gate then checks the fix. Further fixes follow the
build run's repair rule: each starts from the last fix with that fix's
report (not the diagnosis, which describes the project as handed over),
and is made only while the last one failed fewer checks than the one
before.

The project you named is never written. Each fix is
`<out>/engineer/attempt-<n>/work`, and its change from the project as
handed over is `FIX.diff` beside it, a unified diff that `git apply` or
`patch -p1` applies in the project's folder. The diff is written outside
the sandbox from files an agent wrote, so it never follows a link (a
link is named with its target) and opens only regular files; a file that
is not text or is over 256 KiB is named without its content; what dbt
leaves after a build and the files the run gives the agent are left out.
The run's status and exit status are then the last fix's (0 when it
passes), and the summary names your project as not changed, how many
checks it failed, the fix and `FIX.diff`. The diagnosis and each fix
have a row in `usage.json`.

On the demo data (seed 42, 200 companies) four failing-bed projects were
fixed this way on 2026-11-17, in bubblewrap, each passing the gate at the
first fix: yen amounts scaled by 100, refunds dropped, a misspelt column
(eleven checks failed or not run) and a crosswalk on whole email
addresses; US$0.08 to US$0.13 a run for the diagnosis and the fix
together. Whether the diagnosis raises the fix rate over the gate's
report alone is not measured yet; see "Measuring what the diagnosis adds
to a fix" below.

### Measuring the diagnosis

`make diagnosis-rates` (`python -m tenx.diagnosis_rates run`) diagnoses
every project of the failing bed (`tests/failing_bed.py`: thirteen
projects that each fail the gate for one known cause, two copied from
mistakes engineer agents made in live runs and eleven planted) once on
each of four demo datasets (seeds 1, 7, 42 and 2026 at 200 companies), 52
runs. Each run is `python -m tenx.run diagnose` on that project, in its own
folder, with the bed (and its `answers.json`) and the measurement's folder
hidden from the gate's builds and from the agent. Each diagnosis is then
scored against the answers: it is **right** only when its first cause
names both the bed's kind of cause and the bed's model. A run that ends
without a checked diagnosis counts against the agent, as it gives a person
nothing. Observed and planted variants are reported apart, and each
variant on its own line.

The accuracy is given with its 95% interval. The rule was set before the
first run: the diagnosis is **useful** when the accuracy's lower limit is
at least 60%, **weak** when its upper limit is below 60%, and otherwise
**unclear**. The runs are priced before any starts (US$0.08 each, typical);
above US$5 it stops unless given `--approve-cost`. A second start carries
on where the first stopped; `python -m tenx.diagnosis_rates report
runs/diagnosis-rates` prints the report again.

The report of the run on 2026-11-16 (Claude Code 2.1.325, Claude Code's
estimates, not a bill; the per-variant lines are shortened here):

```
Diagnosis measurement: useful

Right (first cause names the cause and the model): 50 of 52 (96%, 95% 87% to 99%)
  observed in live runs: 8 of 8 (100%, 95% 66% to 100%)
  planted: 42 of 44 (95%, 95% 85% to 99%)
Otherwise: model only 0, cause only 0, wrong 0, no cause 0, no diagnosis 2
The known cause anywhere in the diagnosis: 50 of 52
Variants right on every dataset: 12 of 13
Cost: US$2.0890 for 52 runs, US$0.0402 a run, US$0.0418 a right diagnosis (Claude Code's own estimates)

  crosswalk_inner_join          planted   2 of 4
  (each of the other twelve variants 4 of 4)
```

### Measuring what the diagnosis adds to a fix

`make fix-rates` (`python -m tenx.fix_rates run`) fixes every project of
the failing bed once on each of the same four demo datasets in two ways:
with `python -m tenx.run diagnose --fixes 1` as it is, where the engineer
is given `DIAGNOSIS.md` beside what the gate found, and with the
diagnostics step left out, where it is given what the gate found alone.
Everything else is the same, so the two runs of a project on a dataset
are a pair (52 pairs, 104 runs). A run is **fixed** when the gate passes
the engineer's one fix. The bed and the measurement's folder are hidden
from the gate's builds and from the agents, as in `make diagnosis-rates`.

The report counts the pairs fixed both ways, only with the diagnosis,
only without it and neither, and gives the difference in fix rates (with
minus without) with Tango's 95% interval for paired proportions. The rule
was set before the first run: the diagnosis **helps** when the interval
lies above 0, **hurts** when it lies below 0, brings **no gain** when its
upper limit is below 10 points, and is otherwise **unclear**. Beside it
are the cost per passing fix in each way (the diagnosis counted in the
runs that have it) and the ratio with its bootstrap interval, each
variant on its own line, and each pair with how its diagnosis scored.
The runs are priced before any starts (US$0.48 a pair at the typical
figures, about US$25 for the whole bed), so it stops unless given
`--approve-cost`; a second start carries on where the first stopped, and
`python -m tenx.fix_rates report runs/fix-rates` prints the report again.
It has not been run on the whole bed yet.

Both runs without a diagnosis were of one variant, and in both the first
cause the agent gave was the right one, but a fact quoted a check's line
with a figure changed, so the code check refused the whole answer. The
bed's causes are each a few lines of SQL in one model and the gate's
report points at the model in twelve of the thirteen variants, so this
says how the agent does on mistakes like these, not on larger projects
with packages or macros. Runs of one variant are not independent, so the
interval is narrower than it should be; by variant, twelve of thirteen
were right on all four datasets.

## Run records and graph state

The graph run (above) saves its state after every step, so that a
run stopped part way (a crash, a kill, a closed laptop) resumes where it
stopped. `tenx/domain.py` holds the records the steps pass to one another,
and `tenx/graph/` the state that carries them.

| Record | What it holds |
| --- | --- |
| `EngineeringRequest` | The run's raw folder, goal, hidden checks, output folder, which agents run, and whether it is sandboxed |
| `ExecutionPlan` | The workflow and its steps, each at most once, in a fixed order |
| `ArtefactRef` | A file or folder a step made, its SHA-256 (for a folder, of every file and its place) and the attempt that made it |
| `AgentFinding`, `Evidence` | One claim an agent made, whether it is a fact, an inference, a hypothesis or a recommendation, how sure it is, and what it rests on |
| `ValidationResult` | The validator's verdict, the number of checks, each check that did not pass, and where the full report is |
| `CostRecord` | One agent call's tokens by model, turns, time and estimated cost, with its reservation, what the run was charged and any overshoot |
| `ResourceBudget` | The spending policy the run works within |

The state holds only JSON values, and each record goes in as its JSON form
and is checked again by the step that reads it. Objects kept in the state
would be rebuilt on resume by importing and calling their class, which the
checkpoint library is moving to block; in its strict mode they come back as
plain dictionaries, so a step that worked on a fresh run would fail only
after a resume. Reading a record is strict: a count given as `true` or
`"5"`, a field the record does not have, a missing field or an unknown
choice is refused with the record and the field named. Money is decimal
text, never a float: amounts from the policy follow its rule (at most four
places), and measured costs keep every place Claude Code reported. A cost
record whose charge or overshoot does not follow from its cost and
reservation is refused.

When steps run at the same time, their writes are joined: findings,
verdicts and cost records are added to their lists; artefacts are joined by
name, and a name may be given a new file only by a later attempt of the
step that made it, so two steps disagreeing is an error rather than
whichever wrote last; attempt counts only rise. Checkpoints go to one
SQLite file per run and are read back allowing only the checkpoint
library's own list of safe built-in types, so that a resume does not
construct objects of any class a checkpoint file names.

## Repository layout

| Path | Contents |
| --- | --- |
| `.claude-plugin/` | Manifest that tells Claude Code what the add-on contains |
| `agents/` | The agents' instructions |
| `demo/` | Demo data generator, and the goal for the demo data |
| `tenx/` | Python package: the source profiler, the overlap report, the gate, the agents' runner and its sandbox, the row sample, the checks of the cross-source agent's and scouts' answers, the comparison and its paired verdicts, the run artefacts, the spending policy, the capability interfaces, the run records, the review packet and the check of the reviewer's answer, the diagnosis packet and the check of a diagnosis, the proposed fix as a diff, and the measurements of the reviewer and of the diagnosis |
| `tenx/adapters/`, `tenx/backends/` | The interfaces' implementations: DuckDB and dbt, and Claude Code |
| `tenx/graph/` | The graph run: its steps, its state and checkpoints |
| `tenx/run.py` | The graph run's command line: run, resume, status |
| `tests/` | Tests, the dbt project the gate is tested against, the equivalence check (`tests/equivalence.py`), the reviewer test bed (`tests/review_bed.py`) and the failing bed (`tests/failing_bed.py`) |

