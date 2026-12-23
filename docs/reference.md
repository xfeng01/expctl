# expctl reference

The [README](../README.md) is enough for everyday use. This is what it leaves out.
`expctl --help` lists all commands, and `expctl COMMAND --help` their options.

- [Requirements](#requirements)
- [Naming requests](#naming-requests)
- [Running requests](#running-requests)
- [Writing and changing requests](#writing-and-changing-requests)
- [Overview and lists](#overview-and-lists)
- [Settings](#settings)
- [Execution backends](#execution-backends)
- [Files and states](#files-and-states)
- [Safety rules](#safety-rules)
- [When something goes wrong](#when-something-goes-wrong)

## Requirements

Git and Python 3.11 or newer. Jobs run on a Linux host with `/proc`. SLURM needs
`sbatch`, `squeue`, `sacct`, and `scancel`, and `scontrol` for the node budget; running
a SLURM script on the host itself needs `bash`.

Where nothing can be installed, copy `src/expctl/core.py` and run `python core.py
<command>`. It uses only the Python standard library.

## Naming requests

An ID that names an existing request can be shortened. The short name
after the date (`cross-probe` for `20260829-cross-probe`) or any part of the ID
that matches exactly one request is enough, and `@` names the newest request in
`list` order. An ambiguous reference is refused with the matching IDs, and the
expansion is echoed on stderr, for example `expctl: cross-probe ->
20260829-cross-probe`. PowerShell needs the quoted form `'@'`.

`run`, `validate`, `submit`, `status`, `collect`, `pin`, and `close` accept several
IDs and patterns with `*`, `?`, or `[...]`.
A pattern is matched against the short name and the whole ID, so `'e86-*'` and `'202611*'` both work; quote it so that the shell leaves
it alone. It selects, oldest first, only the requests the command can act on
and names the others on stderr: `collect 'e86-*'` takes the ones submitted and
not collected yet, so it can be repeated until every job is in. An ID you name
yourself is never skipped; if the command cannot handle it, that is an error.
Several IDs or a pattern produce the same output as `--all`, with the requests
handled one by one in the order given and a non-zero exit if any failed.

## Running requests

`run`, `submit`, `status`, `logs --follow`, `cancel`, `collect`, and `clean` run
on the Linux execution host. The other commands also work on Windows; non-following
`logs` works wherever its log path is available.

What `expctl run` does in detail:

- It takes every request that is waiting and can run on this host, or only the
  ones named, as in `expctl run 'lr-*'`. Nothing is submitted before you agree,
  to all of them or to some by their numbers; a script or a scheduled job has to
  pass `--yes`. Requests that arrive later need another `expctl run`.
- `git push` has to work without a password, because nobody may be there when a
  job ends. This is checked before anything is submitted. A push that fails
  later is tried again.
- Failed jobs are collected and pushed like the others, so that the author sees
  the error soon. If a job leaves nothing to collect, the receipt says why.
- The worktree of a job that is `COMPLETED` is removed once its results are
  pushed. When the job failed, or when it left files that are nowhere else, such
  as a checkpoint, the worktree stays and `run` says so. It also stays with
  `--no-push`, and when somebody else submitted the job.
- When GPUs or the node budget are taken, the request waits for them.
- A job that SLURM may put back into the queue, for example a preempted one, is
  only collected once it has stayed away for ten minutes.
- It also collects jobs that you submitted before, from this checkout. Those of
  other users are left to them unless you name them.
- Results are pushed whatever `git.push_results` says, and nobody reads the logs
  before that. If jobs may print secrets, use `--no-push`: `run` then works the
  same, but receipts and results stay in the checkout.
- The exit status is 0 when every result was collected and pushed, also of
  failed jobs, 1 when you did not agree, and 2 when something needs a look.

### Single steps

```bash
git pull --ff-only
expctl submit lr-sweep --dry-run   # preview the backend, commit, worktree, and command
expctl submit lr-sweep
git add expctl/results && git commit -m "Submit lr-sweep" && git push
expctl status lr-sweep --watch     # refresh until the job finishes
expctl logs lr-sweep --follow      # optional: stream the log
expctl collect lr-sweep            # copy logs, extract metrics, record the verdict
git add expctl/results && git commit -m "Results for lr-sweep" && git push
```

Push the receipt as soon as `submit` returns. A request counts as submitted only
once its `results/<id>/receipt.json` exists, so a machine that has not pulled it
would submit the request a second time. With [`push_results`](#pushing-results),
`submit`, `cancel`, and `collect` push by themselves. A job is checked, cancelled,
and collected on the machine that runs it; anywhere else, `expctl` says who
submitted it and where to go.

For SLURM jobs, `collect` also records when a job started and ended, as told by
`sacct`; local jobs record it themselves. `status`, `collect`, and the report show
how long the job ran.

`submit --all` submits every request that is still waiting, and `collect --all`
collects every job that has finished and skips the others. Each request is handled on
its own: a failure is reported, the rest continue, and the exit status is non-zero.

`collect` checks that the request file is the one that was submitted, copies the logs
to `results/<id>/logs/`, and extracts the metrics. It never waits for a job and never
overwrites results. A missing metric is recorded, but is no error.

`logs` reads the submitted worktree while a job is active and the collected
result directory afterward. `clean` only removes a verified worktree after
collection and refuses one still claimed by an uncollected rerun. It also
refuses when something would be lost, that is, changed files and files that are
nowhere else; links to shared directories, collected logs, and `__pycache__` do
not count. Save or delete those files first.

`--skip-node-check` applies only to SLURM submissions. It bypasses the
cross-job node-budget check and requires explicit operator authorization.
`--allow-login-node` lets a local job start on a host that looks like a SLURM
login node; see [GPUs and login nodes](#gpus-and-login-nodes).

## Writing and changing requests

A request has exactly one backend table, `[slurm]` or `[local]`.

| Field | Meaning |
| --- | --- |
| `id` | Like `20260901-lr-sweep`, the same as the file name |
| `title`, `question`, `decision_rule` | What it is called, what it should find out, and which result changes the next decision |
| `code.commit` | The full commit hash that runs |
| `code.branch` | Only a label for the reader |
| `code.worktree` | Name of the directory in which it runs |
| `slurm.script` | Job script in the pinned commit |
| `slurm.max_concurrent_nodes` | Optional upper bound for nodes in use at once |
| `slurm.env` | Environment variables; strings without commas or line breaks |
| `local.script` | Script in the pinned commit, executable in Git |
| `local.args` | Optional list of arguments, not expanded by a shell |
| `local.gpus` | Optional number of GPUs; all of the host's if left out |
| `local.env` | Environment variables; strings |
| `outputs.log_glob` | Where the logs are in the worktree, with `{job_id}`; a pattern is allowed for SLURM only |
| `outputs.metrics` | Names to find in the logs, on lines such as `loss: 1.2`, `loss = 1.2`, or `loss  1.2`; the last one counts |
| `notes.requirements` | Optional paths that have to exist in the worktree before the job is submitted |
| `notes.instructions` | Optional text for the runner |
| `rerun_of`, `rerun_reason` | Written by `expctl rerun` |

`expctl new <id>` starts from `expctl/templates/request.toml` with the current
commit, branch, ID, and worktree name filled in; `expctl new lr-sweep --title
"Learning-rate sweep"` creates `<today>-lr-sweep` with its title. `new
lr-sweep-v2 --from lr-sweep` copies that request's question, backend,
environment, and outputs, replaces only the ID, branch, commit, and worktree
name, and drops any `rerun_of`. (`rerun` is for the same code; `new --from`
pins the current `HEAD`.)

`new --set` and `set` change settings without opening the file. Name them as in
the file: `title`, `question`, `decision_rule`, `script`, `env.NAME`, `log_glob`,
`metrics`, `notes.NAME`, and `max_concurrent_nodes` for SLURM or `args` and `gpus`
for local execution. A list is a TOML array or words separated as in a shell:
`metrics='loss accuracy'`. Comments, order, and line endings stay as they are, and
a request that was submitted is never changed.

`pin` is for requests whose code changed before they were submitted: it sets
`code.commit` and `code.branch` to the current `HEAD` and leaves every other
byte of the file alone. Like `new`, it refuses uncommitted changes unless
`--allow-dirty` is given.
A request with a receipt is never changed.

`new` refuses a dirty working tree because uncommitted changes are not part of
the pinned `HEAD`; `--allow-dirty` is an explicit override. Requests and results do
not count, because no job reads them from the pinned commit. `validate` rejects
a request that still carries starter-template placeholder values (title,
question, decision rule, script, log glob, metrics, requirements).
`validate --all` checks every request file in one pass, with the same batched
Git queries as `list`, and lists each invalid one with its reason. Requests
that already have a receipt are reported as submitted and are not held to the
current policy again, so tightening `scheduler.required_script_lines` affects
only requests not yet submitted; `list` likewise shows their recorded state.

`rerun` copies a submitted request to a new ID for the same code, by default
`<id>-r2`, and notes which one it repeats. With changed code, use `new --from`.

`close` ends an experiment that will not go any further: one that was never
submitted, was superseded, or ran on a machine that is gone. It writes the
reason to `results/<id>/closed.json` and changes nothing else. A closed
experiment is no longer submitted, collected, validated, or listed as open,
and `--undo` reopens it. A job known to be queued or running has to be
cancelled first. When the job cannot be checked from this host, `close` warns
and takes your word that it is over, and the job stops blocking its worktree
path for later submissions. To close everything `list` calls invalid:

```bash
expctl list --all --status invalid --tsv | cut -f1 |
  xargs expctl close --reason "never submitted"
```

Commit `closed.json` like a receipt. Another machine knows that the experiment
is closed only once it has the file and expctl 0.14.0 or newer.

## Overview and lists

The bare `expctl` overview refreshes states exactly as `list` does and orders
open experiments by stage:

| Stage | Meaning |
| --- | --- |
| `share` | the request is not committed or not pushed, and this machine cannot run it |
| `pull` | the upstream branch already has a newer receipt or the results: `git pull` |
| `submit` | ready to be submitted here |
| `running` | queued or running |
| `collect` | finished, results not collected |
| `waiting` | waiting to be submitted on another machine, and for how long |
| `elsewhere` | submitted; only another machine can check it |
| `report` | collected, no report yet |
| `attention` | an invalid request, an unreadable receipt, or a submission without a confirmed job ID |

A `[slurm]` request needs a machine with `sbatch`, a `[local]` one any Linux
host. What others can see is judged by the last `git fetch`; `expctl` does not
contact the remote for it, and says when the upstream branch has commits this
checkout lacks. Commands name each request by its short name when no other
request shares it. Redirected output is a JSON object whose `experiments` rows
carry `stage` and `next`. The rows of `status` for several requests carry the
same fields, with the stage `done` for a finished experiment.
Outside an initialized repository, `expctl` prints the grouped help and the
reason.

In a terminal, `list` renders an aligned table. Redirected output defaults to
TSV. For example:

```text
EXPERIMENT ID                 STATUS     TITLE
----------------------------  ---------  ---------------------------
20260829-stagger-control      FAILED     Iso-cost stagger control
20260829-decoder-metric       PENDING    Decoder-induced metric
20260829-decoder-cross-probe  RUNNING    Decoder block-RoPE probe
```

SLURM array tasks with mixed states show `MIXED`. If SLURM is unavailable or
returns no state, `list` warns once on stderr and keeps affected SLURM rows as
`submitted`. Local rows are refreshed from the recorded process and status
file. Receipts are never modified by a refresh.

`list --long` (or `-l`) adds the backend, job ID, submission time, and
execution host recorded in each receipt; a `[slurm]` request run with
`--backend local` shows as `local (slurm)`. The table shows submission times
in local time and leaves out detail columns that are empty in every row;
TSV and JSON always carry all of them, with the recorded ISO timestamps.

`list` sorts newest requests first by default: rows are ordered by the ID's
date, and same-day requests by the commit time that first added their file
(an uncommitted request file counts as the newest of its day). `--sort
oldest` reverses the order. `--status` is case-insensitive, may
contain comma-separated values, and may be repeated. Filtering uses refreshed
execution states. Each listing verifies pinned commits and scripts with a
couple of batched `git cat-file` queries rather than one Git process per
request. The configured or command-line limit is applied after filtering and
sorting. Without a status filter, a limited listing validates and refreshes
only those N request paths. Status-filtered listings scan in bounded batches
and stop once N matches are found; `--all` performs a complete scan.

For SLURM, `status` falls back to `sacct` when `squeue` is unavailable. For
local runs, it checks the recorded process identity and exit-status file. With
`--watch`, it stops at a terminal state; redirected or `--json` watch output
is newline-delimited JSON.

Human-oriented lifecycle commands show aligned detail and next-step tables in
a terminal. Redirected output stays JSON unless the command emits raw logs;
use `--json` to force JSON where supported.

## Settings

`expctl.toml` applies to everybody who works with the repository, so commit it.

| Setting | Meaning |
| --- | --- |
| `paths.root` | Directory for requests, results, and templates |
| `display.list_limit` | How many rows `list` shows; all if left out. `--limit N` and `--all` override it |
| `scheduler.required_script_lines` | Lines that every SLURM script must have, such as the partition. Their `#SBATCH` options are also passed on the command line |
| `scheduler.max_total_nodes` | How many nodes your jobs may use [together](#node-budget); `0` turns the check off |
| `runtime.shared_dirs` | Directories that jobs need but Git does not have. They are linked from the checkout into each worktree |
| `runtime.create_missing` | Those of them that are created when they are missing |
| `worktree.root` | Where the worktrees of the jobs are created |
| `report.required` | Whether an experiment stays open until it has a `report.md`. Set it to `false` if conclusions are recorded elsewhere |
| `git.push_results` | Whether `submit`, `cancel`, and `collect` [push what they record](#pushing-results) |

Where worktrees fit often depends on the machine.
Set `EXPCTL_WORKTREE_ROOT` (for example, to a scratch filesystem on the
cluster) to override `worktree.root` on one machine; `~` is expanded and a
relative path is resolved against the repository root. `submit
--worktree-root DIR` still overrides both for one submission, and `doctor`
reports which root is in effect.

`expctl doctor` checks the repository and both backends. It exits non-zero when a
repository check fails, and with `--backend slurm` or `--backend local` also when that
backend is not ready.

### Pushing results

`expctl run` always pushes receipts and results, because they only reach the
author that way. Let the single steps do the same:

```toml
[git]
push_results = true
```

`submit`, `cancel`, and `collect` then commit and push what they recorded: the
receipt, logs, metrics, and a local job's exit status, to the upstream of the
checked-out branch. Reports, `closed.json`, and requests are still yours to
push. `expctl collect --all` skips unfinished jobs, so the runner can run it on
a schedule.

- Only those files are pushed. Staged changes, edits, and other unpushed
  commits stay as they are, and no file in the checkout changes, even when the
  upstream branch has moved on. In that case the results arrive as a merge.
- A push that fails only prints a warning, because the job runs either way. The
  next `submit`, `cancel`, or `collect` tries it again.
- A receipt that is already upstream for another submission of the same request
  is never replaced; expctl reports who submitted it.
- Nobody reads the logs before they are pushed, so do not turn this on if jobs
  may print secrets. Files that `.gitignore` excludes are not pushed.
- `--no-push` skips it once. `expctl doctor` shows where results would go.
- The runner needs push access and expctl 0.14.0 or newer;
  older ones ignore it and push nothing.

### Node budget

With `scheduler.max_total_nodes`, `submit` counts the nodes of all your running jobs
and those that your pending jobs ask for, adds those of the request, and refuses when
that is too much. Array tasks are counted one by one, so the check errs on the safe
side. It cannot see jobs that are submitted elsewhere at the same moment; only a SLURM
QOS or account limit is strict.

## Execution backends

```toml
[slurm]
script = "scripts/train.slurm"
max_concurrent_nodes = 1

[slurm.env]
CONFIG = "configs/run.toml"
```

SLURM submissions use `sbatch`; status, cancellation, and final accounting use
`squeue`, `scancel`, and `sacct`.

`slurm.max_concurrent_nodes` is optional. When set, the pinned script must
declare a numeric `#SBATCH --nodes` (array ranges and `%N` throttles included)
whose worst case stays within it. Omit it to leave the request's node envelope
unlimited; a non-zero `scheduler.max_total_nodes` still requires a derivable
count, which is then reserved against the budget.

```toml
[local]
script = "scripts/train.py"
args = ["--config", "configs/run.toml"]
gpus = 1

[local.env]
MODE = "evaluation"
```

The local backend runs the pinned script asynchronously in its detached
worktree, captures stdout and stderr in the requested log, and records the
supervisor PID, Linux `/proc` start identity, and exit status. The script must
be executable in Git (for example,
`git update-index --chmod=+x scripts/train.py`), and
`outputs.log_glob` must be one exact path containing `{job_id}`, not a wildcard.
The receipt also pins the execution hostname: local status, cancellation, and
collection must run on that same host. Cancellation sends `SIGTERM` to the
recorded process group.

Local mode is intended for a machine where compute resources are already
allocated. Apart from the GPU claims below, it provides no queue, resource
isolation, or restart after the host reboots.

### GPUs and login nodes

Every local job, from a `[local]` request or from `--backend local`, claims
GPUs on its host and sees only those, through `CUDA_VISIBLE_DEVICES`:

- A `[local]` request claims `local.gpus` GPUs, or every GPU when `gpus` is
  left out. A `[slurm]` request run with `--backend local` claims what its
  `#SBATCH --gpus-per-node`, `--gres=gpu`, `--gpus`, or `--gpus-per-task`
  lines ask for, and none when it asks for none, as under SLURM; it also gets
  `SLURM_GPUS_ON_NODE` and `SLURM_JOB_GPUS`.
- The host's GPUs are the `CUDA_VISIBLE_DEVICES` that `expctl submit` itself
  runs with, or else every GPU `nvidia-smi` lists. Inside a SLURM allocation
  that is the allocation's GPUs; on a workstation,
  `CUDA_VISIBLE_DEVICES=2,3 expctl submit <id>` keeps GPUs 0 and 1 out of
  expctl's hands. GPUs are numbered the way `nvidia-smi` numbers them
  (`CUDA_DEVICE_ORDER=PCI_BUS_ID` unless it is already set).
- A claim is an `flock` in `/tmp/expctl-gpu-locks` that the job's supervisor
  holds, so it covers every repository and user on the host and ends when the
  job ends, however it ends. When too few GPUs are free, `submit` refuses and
  names the jobs holding them; it does not queue. `submit --all` submits the
  requests that fit and reports the rest, which keep no receipt and are picked
  up by the next `submit --all`.
- `local.env` cannot set `CUDA_VISIBLE_DEVICES`. When `nvidia-smi` is missing
  and `CUDA_VISIBLE_DEVICES` is unset, a job that needs a number of GPUs is
  refused, and a `[local]` request without `gpus` keeps the environment it was
  started with.

The receipt, `status`, and the report record the claimed GPUs, and `doctor`
lists the host's GPUs and which of them are in use.

A host with `sbatch` but no `slurmd` is a SLURM login node, and local
execution there is refused: submit the request to the cluster, or run expctl
inside an allocation (`srun --pty bash`), where `SLURMD_NODENAME` is set.
`--allow-login-node` overrides the check on a host that really is meant to run
jobs. `doctor --backend local` reports it as `Execution host`.

### Running a SLURM request locally

```bash
expctl submit <id> --backend local
```

`--backend local` runs a `[slurm]` request's pinned script on the current host
instead of calling `sbatch`. Nothing else about the request changes: the same
file, worktree, receipt, and collected evidence work whether a colleague sends
it to the cluster or you run it on one machine.

The `#SBATCH` preamble stays a block of comments in the script. expctl reads it
to reproduce what the scheduler would have done with it:

- the script runs under `bash` in its detached worktree, supervised by a
  detached process group, with `SLURM_SUBMIT_DIR`, `SLURM_SUBMIT_HOST`,
  `SLURM_JOB_ID`, `SLURM_JOB_NAME`, `SLURM_JOB_USER`, the single-node
  variables, and `[slurm.env]` exported to every task;
- `#SBATCH --partition`, `--account`, `--cpus-per-task`, `--ntasks`, and
  `--gpus-per-node` are re-exported as `SLURM_JOB_PARTITION`,
  `SLURM_JOB_ACCOUNT`, `SLURM_CPUS_PER_TASK`, `SLURM_NTASKS`/`SLURM_NPROCS`,
  and `SLURM_GPUS_PER_NODE`;
- `#SBATCH --array` runs its tasks one at a time, in index order, each with
  `SLURM_ARRAY_JOB_ID`, `SLURM_ARRAY_TASK_ID`, `SLURM_ARRAY_TASK_COUNT`,
  `SLURM_ARRAY_TASK_MIN`, and `SLURM_ARRAY_TASK_MAX`. A `%N` throttle is
  recorded but not honoured: one host has no queue to spread tasks over;
- `#SBATCH --output` and `--error` are expanded the way SLURM expands them
  (`%j`, `%A`, `%a`, `%x`, `%N`, `%u`, `%%`, and widths such as `%4a`), and
  default to `slurm-%j.out`, or `slurm-%A_%a.out` for an array. Every log is
  created before anything runs, so a submission fails outright instead of
  part-way through an array.

The job ID is an eight-digit number drawn on this host; an array task's
`SLURM_JOB_ID` is `<job id>_<task id>`. The receipt records `backend = "local"`
with `emulated_backend = "slurm"`, and `collect` writes the same per-task
`job_id`, `state`, and `exit_code` rows `sacct` would have produced, so reports
and metrics come out in the cluster's format. `status` reads the recorded
process and exit-status file instead of `squeue` and `sacct`; `cancel` sends
`SIGTERM` to the process group instead of calling `scancel`, which stops the
running task and every array task after it.

`submit` warns when a single host cannot reproduce the submission: a script
that could occupy several nodes under SLURM, or `#SBATCH --output` names that
`outputs.log_glob` does not match. Apart from GPUs, nothing enforces the
`#SBATCH` resource request — there is no partition, node isolation, or time
limit.

`--backend local` on a request that already declares `[local]` changes nothing,
so `submit --all --backend local` stays usable in a mixed repository.
`--backend slurm` refuses a `[local]` request, and `--skip-node-check` is
refused with `--backend local`.

## Files and states

Initialization creates:

```text
expctl.toml
expctl/
|-- requests/<id>.toml          immutable experiment request
|-- results/<id>/receipt.json   submission identity and lifecycle state
|-- results/<id>/logs/          collected execution output
|-- results/<id>/metrics.json   extracted metrics
|-- results/<id>/report.md      human conclusion
|-- results/<id>/closed.json    why the experiment was closed, if it was
|-- templates/request.toml      request template
```

The lifecycle is:

```text
requested -> preparing/submitting -> submitted -> [cancel_requested] -> collected -> reviewed
```

`reviewed` means `results/<id>/report.md` exists: `expctl report` scaffolds it
from the request, receipt, and metrics, and `list`/`status` show the state,
but no receipt field is written for it. A report without a receipt also counts
as `reviewed`: that experiment was run without expctl, and `submit` refuses to
run it again. `closed` can end the lifecycle at any point. For SLURM, `submission_unknown` means
`sbatch` may have accepted the job but no job ID was safely recorded; reconcile
it with SLURM manually.

## Safety rules

- A request pins a full commit, backend script and settings, expected logs,
  and decision rule. Do not edit it after a receipt exists.
- `submit` uses a clean detached worktree at the pinned commit. SLURM requests
  verify resource policy and record a scheduler job ID; local runs record a
  process identity and exit-status file. A `[slurm]` request run with
  `--backend local` still verifies its node envelope, but no node budget is
  reserved: this host is not the cluster.
- Each request gets at most one submission attempt. Never delete a receipt to
  resubmit; use `rerun` to create a new ID.
- An unreadable or structurally invalid receipt blocks worktree reuse and
  cleanup until its ownership evidence is restored; expctl never assumes a
  corrupt receipt is unrelated.
- `collect` verifies the submitted worktree and publishes results once.
  `collect --all` does this for every uncollected receipt and skips jobs
  that have not finished.
- `logs`, `collect`, and `clean` use the worktree recorded in the receipt,
  provided it still ends in the request's `code.worktree` and lies outside
  the repository, so a `--worktree-root` given to `submit` need not be
  repeated. Passing `--worktree-root` to them asserts that location instead.
- `cancel` records the operator, time, and optional reason after the backend
  accepts the request. `clean` never removes an uncollected worktree.
- `expctl.toml` defines repository policy and should be committed.
- `expctl` commits and pushes only in `expctl run`, or when `git.push_results` is
  `true`, and then only the files that `submit`, `cancel`, and `collect` record.
  It never forces a push. `run` is also the only command that updates the
  checkout, and only by a fast-forward.
- `run` submits nothing without a confirmation or `--yes`, and never submits a
  failed job again.

## When something goes wrong

- **The request was changed after the job was submitted:** restore the file exactly as
  it was, or `collect` refuses it.
- **The receipt is damaged:** restore it from Git. Until then, expctl neither reuses
  nor removes the worktree.
- **The receipt says `submission_unknown`:** look for the job in SLURM by time and name
  before doing anything else. Do not delete the receipt or submit again.
- **There are not enough nodes:** wait. `expctl run` does that by itself.
- **A job failed, timed out, or was preempted:** keep its receipt and logs. Use
  `expctl rerun` for the same code, or a new request for changed code.
- **No log was found:** check that `outputs.log_glob` matches where the script writes,
  with `{job_id}` in the right place, and that this is inside the worktree.
- **An AI agent runs experiments:** it needs a person's consent before it submits, also
  with `expctl run --yes`. See the [example skill](../examples/skill/SKILL.md).
