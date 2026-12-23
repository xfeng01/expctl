# expctl

`expctl` is a small Git-backed CLI for handing off asynchronous experiments.
An author publishes an immutable request; a runner reviews, submits, monitors,
and collects it. Git preserves the handoff and its audit trail.

It supports two execution backends: SLURM and direct execution on a Linux
compute node. A request pinned to SLURM can also be run on a single host with
`expctl submit --backend local`, which leaves the request, the receipt, and the
collected evidence identical. It is not a scheduler, workflow engine, or
experiment tracker.

[Changelog](CHANGELOG.md)

## Install

Every machine needs Git and Python 3.11 or newer. Direct execution requires a
Linux host with `/proc`, plus `bash` to run a SLURM script locally. The SLURM
backend also needs `sbatch`, `squeue`, `sacct`, and `scancel`; node-budget
checks use `scontrol`.

```bash
uv tool install git+https://github.com/xfeng01/expctl
```

Upgrade with `uv tool upgrade expctl`. For zero-install use, copy
`src/expctl/core.py` and run `python core.py <command>`; it uses only the
Python standard library.

Run all commands inside the target Git working tree.

## Quick start

A request is a TOML file that pins the code, the script to run, and the
question the run answers. Git carries it from the author to the runner and
the results back. The author writes and pushes requests; whoever has the
machine needs a single command, `expctl run`.

Once per repository:

```bash
expctl init                     # writes expctl.toml and expctl/; edit, then commit
expctl doctor --backend slurm   # on the execution host, or --backend local
```

Author a request. `new` pins the current `HEAD`, so commit the code the
experiment needs first:

```bash
expctl new lr-sweep --title "Learning-rate sweep"   # expctl/requests/<today>-lr-sweep.toml
# fill in the question, decision rule, outputs, and metrics, and keep exactly
# one backend table: [slurm] or [local]
expctl validate lr-sweep
git add expctl/requests && git commit -m "Request lr-sweep" && git push
```

Run it on the execution host, in a terminal that stays open, such as `tmux`:

```bash
expctl run
```

It pulls, shows the requests that this host can run, and asks before it submits
them. Then it pushes the receipts, waits for the jobs, and collects and pushes
the results of each one as soon as it ends, whether it worked or not:

```text
TO SUBMIT (2)

1. 20261222-warmup-10k  Warm up for 10k steps
  scripts/train.slurm (slurm), up to 1 node, code main @ dd7dc66c53
  instructions: One GPU, about 3 hours. The model has to be in the cache.

2. 20261222-warmup-5k  Warm up for 5k steps
  scripts/train.slurm (slurm), up to 1 node, code main @ dd7dc66c53
  instructions: One GPU, about 3 hours. The model has to be in the cache.

Receipts, logs, and metrics are pushed to origin/main as soon as they exist.
Nobody reads the logs before that; --no-push keeps them here.

Submit all 2 experiments? [y/N, or numbers to pick some] y

12-22 19:02  20261222-warmup-10k submitted as job 53115
12-22 19:02  20261222-warmup-5k submitted as job 53116
12-22 19:02  pushed to origin/main (d67db4e)
12-22 19:02  20261222-warmup-10k is RUNNING
12-22 19:02  20261222-warmup-5k is RUNNING
12-22 20:37  20261222-warmup-10k is FAILED after 1 h 35 min; results collected
12-22 20:37  pushed to origin/main (0e4606e)
```

To run only one of them, answer with its number, or name it: `expctl run
warmup-5k`. The others keep waiting. When `run` is interrupted, the jobs go on, and
another `expctl run` takes over.
[Running requests](#running-requests) has the details and the single steps.

Conclude:

```bash
expctl report lr-sweep             # scaffold results/<id>/report.md, then write the conclusion
git add expctl/results && git commit -m "Results for lr-sweep" && git push
```

Whenever you are unsure what comes next, run `expctl` with no command. It
lists every experiment that is not reviewed yet, each with the exact command
it needs next:

```text
OPEN EXPERIMENTS
EXPERIMENT ID      STATUS     NEXT
-----------------  ---------  -----------------------------
20261014-lr-sweep  requested  expctl submit lr-sweep
20261012-decoder   RUNNING    expctl status decoder --watch
20261011-stagger   COMPLETED  expctl collect stagger
20261009-metric    collected  expctl report metric

Submit, wait, collect, and push, all at once: expctl run
3 reviewed experiments not shown: expctl list --status reviewed
Every command, by workflow stage: expctl --help
```

On a machine that cannot run the requests, such as the author's laptop, the
same command shows how far the handoff is:

```text
20261015-warmup    requested  Commit and push it; others cannot see this version yet
20261014-lr-sweep  requested  Waiting to be submitted on the cluster, 14 h so far
20261012-decoder   submitted  george submitted job 53115 3 h ago; check it on the cluster
```

To repeat an experiment, `expctl rerun lr-sweep` copies it to a new ID for the
same code, while `expctl new lr-sweep-v2 --from lr-sweep` pins the current
`HEAD` instead. `expctl cancel` stops a job and records who stopped it and
why, and `expctl clean` removes a worktree once its results are collected.

Requests that belong together can be handled together:

```bash
expctl new lr-high --from lr-sweep --title "Higher LR" --set env.LR=3e-3
expctl set lr-high env.SEED=1      # change a request before it is submitted
expctl pin 'lr-*'                  # the code changed before the run: pin HEAD again
expctl run 'lr-*'                  # on the execution host
expctl close lr-old --reason "superseded by lr-sweep"   # will never be run
```

`expctl --help` lists every command grouped by workflow stage.

## Commands

Complete command reference:

```text
# Show every experiment that is not reviewed yet with the command it needs
# next.
expctl

# Initialize expctl in the current repository.
expctl init

# Check repository and backend readiness. --cluster is an alias for
# --backend slurm.
expctl doctor [--backend slurm|local] [--cluster] [--json]

# Create a request from the repository template and fill in Git metadata.
# A bare short name such as lr-sweep is prefixed with today's date. --from
# copies every setting of an existing request but pins the current HEAD, and
# --set and --unset change single settings, such as env.LR=3e-3.
expctl new <id> [--from ID] [--title TEXT] [--set NAME=VALUE]... [--unset NAME]... [--allow-dirty] [--json]

# Change settings of a request that was not submitted yet.
expctl set <id> NAME=VALUE... [--unset NAME]... [--json]

# Move requests that were not submitted yet to the current HEAD.
expctl pin <id>... [--allow-dirty] [--json]

# List, filter, sort, and limit experiment requests.
expctl list [--table | --tsv | --json] [-l | --long] [--status STATUS[,STATUS...]] [--sort newest|oldest] [--limit N | --all] [--no-color]

# Describe one validated request. A terminal gets a summary of its question,
# decision rule, code, backend, outputs, and recorded state with next steps;
# redirected output or --json prints the request as JSON.
# --no-validate prints a request that is not valid yet, and --template prints
# the template of new requests; both print JSON.
expctl show <id> [--json | --no-validate]
expctl show --template

# Validate the request, pinned commit, script, and resource policy; a terminal
# also gets a one-screen summary of what was pinned.
expctl validate <id>... [--json]

# Validate every request, oldest ID first, and exit non-zero if any is
# invalid; suitable for CI or a pre-commit hook.
expctl validate --all [--json]

# Pull, submit the requests that this host can run after asking, push the
# receipts, wait, and collect and push each result as soon as its job ends.
# Continues what an interrupted run or `submit` started.
expctl run [<id>...] [-y | --yes] [--backend slurm|local] [--allow-login-node] [--no-push] [--json]

# Preview or submit through the backend declared by the request.
# --backend local runs a [slurm] request's pinned script on this host.
expctl submit <id>... [--backend slurm|local] [--dry-run] [--worktree-root DIR] [--skip-node-check] [--allow-login-node] [--no-push] [--json]

# Submit every request still waiting for it, oldest ID first. Each request
# is validated and submitted on its own; failures are reported and the rest
# continue, and the exit status is non-zero if any failed.
expctl submit --all [--backend slurm|local] [--dry-run] [--worktree-root DIR] [--skip-node-check] [--allow-login-node] [--no-push] [--json]

# Show detailed state once, or refresh until the job finishes. Several IDs or
# a pattern give one row per request.
expctl status <id>... [--watch [SECONDS]] [--json]

# Show the last 100 log lines, or keep following new output.
expctl logs <id> [--tail N] [--follow] [--worktree-root DIR]

# Preview or request an audited cancellation.
expctl cancel <id> [--reason TEXT] [--dry-run] [--no-push] [--json]

# Copy logs, extract metrics, and record the execution verdict.
expctl collect <id>... [--worktree-root DIR] [--no-push] [--json]

# Collect every submitted request that is not collected yet, oldest ID
# first. Jobs still queued or running are reported and skipped; any other
# failure is reported, the rest continue, and the exit status is non-zero.
expctl collect --all [--worktree-root DIR] [--no-push] [--json]

# Mark experiments that will not go any further, or reopen them.
expctl close <id>... --reason TEXT [--json]
expctl close <id>... --undo [--json]

# Preview or remove the verified worktree after collection.
expctl clean <id> [--dry-run] [--worktree-root DIR] [--json]

# Scaffold results/<id>/report.md from the request, receipt, and metrics.
# With --conclusion, the report is finished in one command.
expctl report <id> [--conclusion <text>] [--json]

# Create a new request for the same pinned code. --as also accepts a bare
# short name, which is prefixed with today's date.
expctl rerun <id> [--as NEW_ID] [--reason TEXT] [--json]

# Show version or help.
expctl --version
expctl --help
expctl <command> --help
```

Every `<id>` that names an existing request can be shortened. The short name
after the date (`cross-probe` for `20260829-cross-probe`) or any part of the ID
that matches exactly one request is enough, and `@` names the newest request in
`list` order. An ambiguous reference is refused with the matching IDs, and the
expansion is echoed on stderr, for example `expctl: cross-probe ->
20260829-cross-probe`. PowerShell needs the quoted form `'@'`.

Where the reference shows `<id>...`, several IDs and patterns with `*`, `?`, or
`[...]` are accepted. A pattern is matched against the short name and the whole
ID, so `'e86-*'` and `'202611*'` both work; quote it so that the shell leaves
it alone. It selects, oldest first, only the requests the command can act on
and names the others on stderr: `collect 'e86-*'` takes the ones submitted and
not collected yet, so it can be repeated until every job is in. An ID you name
yourself is never skipped; if the command cannot handle it, that is an error.
Several IDs or a pattern produce the same output as `--all`, with the requests
handled one by one in the order given and a non-zero exit if any failed.

`run`, `submit`, `status`, `logs --follow`, `cancel`, `collect`, and `clean` run
on the Linux execution host. The other commands also work on Windows; non-following
`logs` works wherever its log path is available.

### Output

Human-oriented lifecycle commands show aligned detail and next-step tables in
a terminal. Redirected output stays JSON unless the command emits raw logs;
use `--json` to force JSON where supported.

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

### Running requests

`expctl run` is all that somebody who runs experiments for others needs:

- It takes every request that is waiting and can run on this host, or only the
  ones named, as in `expctl run 'lr-*'`. Nothing is submitted before you agree,
  to all of them or to some by their numbers; a script or a scheduled job has to
  pass `--yes`. Requests that arrive later need another `expctl run`.
- `git push` has to work without a password, because nobody may be there when a
  job ends. This is checked before anything is submitted. A push that fails
  later is tried again.
- Failed jobs are collected and pushed like the others, so that the author sees
  the error soon. If a job leaves nothing to collect, the receipt says why.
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

The same in single steps:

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

### Command notes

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
`doctor`
exits nonzero when a repository check fails; on the execution host add
`--backend local` or `--backend slurm` to require that backend's checks. The
legacy `--cluster` flag is an alias for `--backend slurm`.

`--skip-node-check` applies only to SLURM submissions. It bypasses the
cross-job node-budget check and requires explicit operator authorization.
`--allow-login-node` lets a local job start on a host that looks like a SLURM
login node; see [GPUs and login nodes](#gpus-and-login-nodes).

`logs` reads the submitted worktree while a job is active and the collected
result directory afterward. `clean` only removes a verified worktree after
collection and refuses one still claimed by an uncollected rerun.

### Settings

A collected experiment stays open until `results/<id>/report.md` exists. If
the repository records its conclusions elsewhere, turn that off in
`expctl.toml`, and the bare `expctl` counts a collected experiment as finished:

```toml
[report]
required = false
```

#### Pushing results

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

#### Rows shown by `list`

Set a repository-wide default row count in `expctl.toml`:

```toml
[display]
list_limit = 20
```

`expctl list --limit N` overrides it once, while `expctl list --all` shows all
matching requests. Existing configurations without `display.list_limit`
continue to show every request.

`expctl.toml` is shared, but where worktrees fit often depends on the machine.
Set `EXPCTL_WORKTREE_ROOT` (for example, to a scratch filesystem on the
cluster) to override `worktree.root` on one machine; `~` is expanded and a
relative path is resolved against the repository root. `submit
--worktree-root DIR` still overrides both for one submission, and `doctor`
reports which root is in effect.

## Execution backends

A request must contain exactly one backend table.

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

## Repository model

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

## VS Code

With the [VS Code extension](vscode/README.md), you check the requests that you or an
agent wrote, push them with one click, and copy the command for whoever runs them.
When the results come back, it tells you and shows them on a page where you write the
conclusion. Install it from the
[Marketplace](https://marketplace.visualstudio.com/items?itemName=pride7.expctl): search
for `expctl` in the Extensions view, or run

```bash
code --install-extension pride7.expctl
```

It lives in `vscode/` and has its own version.

## Further reading

The [detailed guide (Chinese)](docs/usage.zh.md) covers every request field,
configuration option, and recovery procedure. For an AI runner, adapt
[`examples/skill/SKILL.md`](examples/skill/SKILL.md) with project-specific
stopping conditions.

## Development

```bash
uv run pytest -q
```

## License

MIT — see [LICENSE](LICENSE).
