# Changelog

## 0.18.0 — 2026-12-22

- `expctl run` removes the worktree of a job that succeeded, once its results are
  pushed. Failed jobs keep theirs, so that somebody can look at them.
- `clean` refuses only when files would be lost: changes, and files that are nowhere
  else. Collected logs and `__pycache__` no longer keep a worktree. Files in a shared
  directory that the main checkout does not have now do; they were deleted before.
- `clean` leaves the receipt as it is, so that there is nothing to commit afterwards.
- The README and the Chinese guide are short now: what the author does, what the
  runner does, and common questions. Everything else moved to a reference in
  [English](docs/reference.md) and [Chinese](docs/reference.zh.md). The HTML version
  of the guide is gone.
- The icon of the VS Code extension in the activity bar is called *expctl* instead of
  *Experiments*, so that it can be found by the name of the extension.

## 0.17.0 — 2026-12-22

- Added `expctl run`, the one command that somebody needs who runs experiments for
  others. It pulls, shows the requests that this host can run and asks which of them
  to submit, pushes the receipts at once, waits, and collects and pushes the
  results of each job as soon as it ends, also of failed ones. Requests wait for
  busy GPUs and nodes, failed pushes are tried again, and after an interruption
  another `expctl run` continues. It pushes whatever `git.push_results` says;
  `--no-push` keeps the results in the checkout. Without a terminal it needs
  `--yes`.
- Collecting records when the job started and ended. `status`, `collect`, and the
  report show how long it ran, and the JSON of the overview has `started_at` and
  `finished_at`.
- When `run` cannot collect the results of a job that ended, the receipt says why,
  and the author sees it in the overview, in its JSON as `problem`.
- The overview suggests `expctl run` instead of `submit --all` and `collect --all`;
  its JSON has `["expctl run"]` in `batch` for that. `expctl --help` starts with the
  commands of the handoff: `new`, `run`, and `report`.
- VS Code extension 0.3.0 copies `expctl run` for the runner, who needs this version,
  instead of a list of commands. It shows how long a job ran, and tells when one
  ended without results that could be collected.
- The VS Code extension is in the
  [Marketplace](https://marketplace.visualstudio.com/items?itemName=pride7.expctl) as
  `pride7.expctl`. VS Code takes it for another extension than `xfeng01.expctl`,
  so uninstall that one.

## 0.16.0 — 2026-12-22

- `expctl new` takes `--set NAME=VALUE` and `--unset NAME`, so a variation of an
  earlier request is one command: `expctl new lr-high --from lr-sweep --title
  "Higher learning rate" --set env.LR=3e-3`. Names are the ones in the file,
  without the backend's table: `title`, `question`, `script`, `env.NAME`, `args`,
  `metrics`, `log_glob`, `notes.NAME`. A list is a TOML array or words as in a
  shell.
- Added `expctl set <id> NAME=VALUE...`, which changes a request that was not
  submitted yet and shows the old and new values. Everything else in the file
  keeps its bytes, and a change that would make the request malformed is
  refused.
- `new` no longer counts uncommitted requests and results as changes that the
  pinned commit lacks, so several requests can be written one after the other.
  `pin` ignores uncommitted results as well, not only requests.
- `expctl show --template` prints the template of new requests as JSON, and
  `expctl show <id> --no-validate` prints a request that is not valid yet.
- `expctl report <id> --conclusion TEXT` writes a finished report in one command
  instead of sections to fill in.
- The overview reads receipts that are on the upstream branch but not pulled. Its
  `next` tells results from a job that was only submitted, and its JSON has the
  same facts as after a pull. `push_results` in the JSON says whether the
  repository pushes results by itself.
- VS Code extension 0.2.0, which needs these commands, follows the handoff:
  - The view has three groups instead of one for every stage: *Your Turn*, *In
    Progress*, and *Done*. The state of each experiment is told in words, and long
    groups show their newest experiments first and the rest on request.
  - Selecting an experiment opens a page that says how far it is, with one button
    for the next step. A request that was not pushed is shown in full, to check
    what an agent wrote.
  - Pushing an experiment asks nothing more, unless other commits go along. The
    *Push* row at the top of the view covers every request, report, closed
    experiment, and other result. When the remote has moved on, it offers to pull
    and push again.
  - After a push, it copies the commands that the runner needs, from submitting the
    jobs to sending back the results.
  - When results arrive on the remote, one click on the notification pulls and
    shows them, next to the decision rule and the metrics of other experiments.
    The page takes the conclusion, which one click saves and pushes.
  - A form creates a request from an earlier one or changes one that was not
    submitted, and commits and pushes it with the same click. It suggests
    scripts, the variables that the script reads, and its log files, and marks
    what differs from the earlier request.
  - Several experiments can be selected and pinned, closed, or pushed at once,
    and requests and reports have buttons above their first line.

## 0.15.0 — 2026-12-22

- The JSON of the bare `expctl` overview says more about each experiment, as
  far as it is on record: `requested_at`, `job_id`, `submitted_by`,
  `submitted_at`, `host`, `collected_at`, and `execution`, the final state of
  the job. `root` is the directory that holds requests and results.
- Added a VS Code extension in `vscode/`. It shows the overview in the side bar,
  notifies about submitted jobs, results, and news on the remote, commits and
  pushes requests, and marks what `validate` finds in a request.

## 0.14.0 — 2026-12-22

- Added `expctl close <id>... --reason TEXT` for experiments that will not go
  any further: never submitted, superseded, or lost with their machine. It
  writes `results/<id>/closed.json` with the reason, who, and when, and leaves
  the request, receipt, and evidence alone. A closed experiment is `closed` in
  `list`, is left out of the bare `expctl` overview, `submit --all`, and
  `collect --all`, and is not checked by `validate --all` even when its request
  is invalid. A job known to be queued or running must be cancelled first; one
  that cannot be checked from this host only adds a warning, and once closed
  it no longer blocks its worktree path. `close --undo` reopens. It also works
  on Windows.
- Added `expctl pin <id>...`, which moves requests that were not submitted yet
  to the current `HEAD` by rewriting only `code.commit` and `code.branch`. It
  refuses uncommitted changes outside the requests directory unless
  `--allow-dirty` is given, and never touches a submitted request.
- `submit`, `collect`, `status`, `validate`, `pin`, and `close` take several
  IDs and quoted patterns such as `'e86-*'`, matched against the short name or
  the whole ID. A pattern selects only the requests the command can act on and
  names the ones it skipped on stderr. Several IDs or a pattern give the output
  of `--all`; `status` shows one row per request, refreshes all SLURM jobs with
  one scheduler query, and `--watch` waits for every job.
- A request with a `report.md` but no receipt, which was run without expctl, is
  now `reviewed` instead of `requested`. `submit` refuses it and `submit --all`
  skips it; it used to be offered for submission and would have run again.
  `rerun` accepts it.
- Added `report.required` to `expctl.toml` (default `true`). With `false`, the
  bare `expctl` overview counts a collected experiment as finished, for
  repositories that record conclusions elsewhere.
- Added `git.push_results` to `expctl.toml` (default `false`). With `true`,
  `submit`, `cancel`, and `collect` commit the receipt, logs, and metrics they
  recorded and push them to the upstream of the checked-out branch, so the
  author sees a job as soon as it is submitted. Nothing else is pushed, no file
  in the checkout changes, and a receipt for another submission of the same
  request is never replaced. A failed push only warns and is tried again by the
  next of these commands. `--no-push` skips it once, and `doctor` shows where
  results would go. Without the setting, expctl still never commits or pushes.
- On a machine that cannot run a request, the bare `expctl` overview no longer
  tells you to submit it. It says that the request still has to be committed or
  pushed, or how long it has been waiting to be submitted (new stages `share`
  and `waiting`). A job that only another machine can check now shows who
  submitted it, its job ID, and how long ago, instead of a `status` command for
  that machine. When the upstream branch has a newer receipt, the overview says
  `git pull` (new stage `pull`), and it counts the commits this checkout lacks
  (`upstream` and `behind` in its JSON).
- The JSON of the bare `expctl` overview gained `closed` and `collected`
  counts, and that of `validate --all` a `closed` array.

## 0.13.2 — 2026-11-08

- `list` and `validate --all` no longer check a request that already has a
  receipt against the current policy. Such a request can never be submitted
  again, so a later change to `scheduler.required_script_lines` (for example a
  narrower partition list) no longer turns every finished request `invalid`;
  `list` shows its recorded state, and `validate --all` reports it as
  `submitted` (`ALREADY SUBMITTED` in the summary line, a `submitted` array in
  JSON) without counting it as invalid. Requests without a receipt, and
  `submit` itself, are checked against the current policy as before.

## 0.13.1 — 2026-10-14

- The bare `expctl` overview has a new `elsewhere` stage for jobs this host
  cannot check: a local job that runs on another host, and a SLURM job seen
  from a host without `squeue` or `sacct`. Their next step names where to
  run it, such as `On gpu-server: expctl status decoder` or
  `On the cluster: expctl status sweep`, instead of an `expctl status` that
  fails here. Submissions without a job ID stay under `attention`.
- The README and the Chinese guide now say to commit and push the receipt
  right after `submit` when several machines run requests from one
  repository, since a machine without the receipt would submit the request
  again.

## 0.13.0 — 2026-10-14

- Every command that takes the ID of an existing request now accepts a
  shortened reference: the short name after the date, or any part of the ID
  that matches exactly one request. `@` names the newest request in `list`
  order. An ambiguous reference is refused with the candidates, and the
  expansion is echoed on stderr.
- `expctl new` prefixes a bare short name with today's date, so
  `expctl new lr-sweep` creates `<YYYYMMDD>-lr-sweep`, and `--title` fills in
  the request title. `expctl rerun --as` accepts a bare short name the same
  way.
- Added `expctl new <id> --from <existing-id>`, which copies every setting of
  an existing request but pins the current `HEAD`: only the ID, branch,
  commit, and worktree name are replaced, and `rerun_of`/`rerun_reason` are
  dropped. It is the counterpart of `rerun` for repeating an experiment on
  newer code.
- `logs`, `collect`, and `clean` now use the worktree recorded in the
  receipt instead of recomputing it from `worktree.root`, so a
  `--worktree-root` given to `submit` no longer has to be repeated (it used
  to fail with "pass the same --worktree-root used for submit"). The
  recorded path must still end in the request's `code.worktree` and lie
  outside the repository; an explicit `--worktree-root` must match it.
- The `EXPCTL_WORKTREE_ROOT` environment variable overrides `worktree.root`
  on one machine without editing the shared `expctl.toml`; `doctor` reports
  when it is in effect.
- Added `expctl validate --all`, which validates every request file, oldest
  ID first, with the same batched Git queries as `list`, lists each invalid
  request with its reason, and exits non-zero if any is invalid, so it can
  gate CI or a pre-commit hook. `validate` also gained `--json`.
- `expctl show` now prints a readable summary in a terminal: title,
  question, decision rule, recorded status and job, pinned code, backend
  settings, outputs, notes, and the next step. Redirected output is
  unchanged JSON, and `--json` forces it in a terminal.
- Added `expctl list --long` (`-l`), which adds the backend, job ID,
  submission time, and execution host recorded in each receipt. The table
  shows local times and drops detail columns that are empty in every row;
  TSV and JSON carry every column. Default `list` output is unchanged.
- `expctl` with no command now lists every experiment that is not reviewed
  yet, ordered by lifecycle stage, with the exact command each one needs
  next (`submit`, `status --watch`, `collect`, `report`, or what to inspect),
  plus `submit --all`/`collect --all` when several requests share a stage.
  States are refreshed as in `list`, and redirected output is JSON. It used
  to fail with "the following arguments are required: command".
- `expctl --help` groups the commands by workflow stage instead of one flat
  list, and each `expctl <command> --help` now starts with a description of
  the command.
- Local jobs now claim GPUs on their host and see only those through
  `CUDA_VISIBLE_DEVICES`, so several jobs can share a multi-GPU machine. A
  `[local]` request claims the new optional `local.gpus` (every GPU when it
  is left out); a `[slurm]` request run with `--backend local` claims what its
  `#SBATCH --gpus-per-node`, `--gres=gpu`, `--gpus`, or `--gpus-per-task`
  lines ask for, and none otherwise. The host's GPUs are the submitting
  shell's `CUDA_VISIBLE_DEVICES`, or else every GPU `nvidia-smi` lists. A claim
  is an `flock` the job's supervisor holds, so it spans every repository and
  user on the host and ends with the job. When too few GPUs are free, `submit`
  refuses and names who holds them; `submit --all` submits what fits. The
  receipt, `status`, the report, and `doctor` show the GPUs. `local.env` can no
  longer set `CUDA_VISIBLE_DEVICES`.
- Local execution is refused on a SLURM login node (a host with `sbatch` but
  no `slurmd`, when expctl is not itself running in an `srun` step or batch
  script), so a job cannot land on the login node by mistake.
  `submit --allow-login-node` overrides the check, and
  `doctor --backend local` reports it as `Execution host`.

## 0.12.0 — 2026-09-19

- Added `expctl submit --backend local`, which runs a `[slurm]` request's
  pinned script on the current host instead of calling `sbatch`. The same
  request file now works both ways: the request, worktree, receipt, and
  collected evidence are unchanged, so a colleague can submit it to the
  cluster while you run it on one machine. The `#SBATCH` preamble stays a
  block of comments and is read to reproduce what the scheduler would have
  done: the script runs under `bash` in a detached process group with
  `SLURM_SUBMIT_DIR`, `SLURM_JOB_ID`, `SLURM_JOB_NAME`, the resource
  variables derived from `#SBATCH`, and `[slurm.env]` exported; `--array`
  tasks run one at a time in index order with the `SLURM_ARRAY_*` variables
  set; and `--output`/`--error` are expanded like SLURM expands them. `status`
  reads the recorded process and its exit status instead of `squeue` and
  `sacct`, `cancel` signals the process group instead of calling `scancel`,
  and `collect` records the same per-task `job_id`, `state`, and `exit_code`
  rows `sacct` would have produced. `submit` warns about what one host cannot
  reproduce — a multi-node envelope, or `#SBATCH --output` names that
  `outputs.log_glob` does not match. `--backend slurm` refuses a `[local]`
  request, `--backend local` is a no-op for one, and `doctor --backend local`
  now also checks for `bash`.

- Added `expctl collect --all`, which collects every submitted request
  that is not collected yet, oldest ID first. Each request is collected
  on its own: a job that is still queued or running is reported as not
  finished and skipped, so the command can be repeated until every job
  is in, while any other failure is reported without blocking the rest
  and makes the command exit non-zero.

## 0.11.2 — 2026-09-01

- Receipt updates, staged metrics, and local status files are now written
  with the umask-derived mode instead of the owner-only mode `mkstemp` gives
  temporary files. Previously every receipt rewritten after creation (job
  confirmed, collected, cancelled) ended up `-rw-------`, so collaborators
  sharing a repository saw those requests as `invalid` in `list`.
- `list` now titles a receipt it cannot load briefly, such as
  `unreadable receipt: permission denied` or `unreadable receipt: not valid
  JSON`, instead of the full path and raw error that the table truncated
  before the reason was visible.

## 0.11.1 — 2026-08-31

- The starter request template now includes a commented-out `[local]` /
  `[local.env]` block next to the active `[slurm]` tables, so switching a
  request to local execution is an uncomment-and-delete edit instead of
  writing the tables from scratch.

## 0.11.0 — 2026-08-30

- `list` now orders same-day requests by the commit time that first added
  each request file instead of alphabetically, so listings follow creation
  order; an uncommitted request file counts as the newest of its day. The
  extra `git log` query only runs when a listing contains same-day IDs.
- `slurm.max_concurrent_nodes` is now optional. Omitting it leaves a request's
  node envelope unlimited, and the pinned script no longer needs a parseable
  `#SBATCH --nodes` unless `scheduler.max_total_nodes` is enabled, in which
  case the derived count must fit the budget and is reserved against it.
  Receipts, `--dry-run`, and `validate` report an omitted cap as `unlimited`.
- Added `expctl submit --all`, which submits every request without a receipt,
  oldest ID first. Each request is validated and submitted independently, so
  one failure is reported without blocking the others; the command exits
  non-zero when any request failed. `--dry-run` previews the whole batch.

## 0.10.2 — 2026-08-30

- `list` now verifies pinned commits and scripts with two batched
  `git cat-file` queries per scan instead of two Git processes per request,
  so listings stay fast when every request pins its own commit.

## 0.10.1 — 2026-08-30

- Limited `list` calls now avoid validating and refreshing requests that cannot
  appear in the output. Status-filtered calls scan in bounded batches and stop
  after enough matches; `--all` retains a complete scan.

## 0.10.0 — 2026-08-30

- Added repository-level `display.list_limit` for the default `expctl list`
  row count. `--limit N` overrides it for one command and `--all` bypasses it.

## 0.9.0 — 2026-08-29

- Added a `local` backend for asynchronous execution on an already allocated
  Linux compute node, including PID-safe status checks, process-group
  cancellation, log capture, collection, and reporting. Requests must select
  exactly one of `slurm` or `local`.
- `doctor --backend local|slurm` can now enforce readiness for the selected
  execution backend; `--cluster` remains an alias for SLURM.

## 0.8.0 — 2026-08-29

- Added `expctl report <id>`: scaffolds `results/<id>/report.md` from the
  request, receipt, and `metrics.json` (facts, question, decision rule, a
  per-log metrics table, missing metrics, and empty Observations/Conclusion
  sections). `list` and `status` show a collected request whose report exists
  as `reviewed`; `collect` and `status` now point at `report` as the next step.
- `validate` rejects requests that still carry starter-template placeholder
  values, and on a terminal prints a summary of what was pinned (commit,
  script, verified nodes, env, log glob, metrics, requirements).
- Friendlier Git failures: a commit missing from the clone says which ref to
  fetch, a script missing at the pinned commit says to commit and push it, and
  running outside a repository says so instead of echoing `git rev-parse`.
- `doctor` exits 0 when the repository checks pass; the SLURM checks are
  informational unless `--cluster` is given, so authors' machines and CI no
  longer fail for lacking `sbatch`.

## 0.7.1 — 2026-08-29

- Worktree reuse and cleanup now fail safely when any receipt cannot be read
  or lacks a resolvable absolute worktree, instead of ignoring potentially
  active ownership evidence.
- `logs --follow` now tracks a stable file identity and byte cursor from one
  open-file snapshot, preventing concurrent appends from being skipped or
  emitted twice and safely restarting when truncation is observed.
- Request validation now enforces the documented `outputs.metrics` name
  grammar used by metric extraction.

## 0.7.0 — 2026-08-29

- Added audited `cancel`, live or collected `logs`, and guarded `clean`
  commands. Cleanup requires collected results, verifies the detached
  worktree, and blocks worktrees still claimed by an uncollected rerun.
- `status --watch [SECONDS]` now refreshes until a terminal state. One-shot
  status and watch both fall back from unavailable `squeue` queries to
  `sacct`; redirected watch output is newline-delimited JSON.
- Cancellation, collection, and cleanup serialize receipt lifecycle writes;
  `doctor` now checks `scancel` with the other required SLURM commands.

## 0.6.0 — 2026-08-29

- `expctl new` now refuses uncommitted changes that are absent from the pinned
  `HEAD`; `--allow-dirty` provides an explicit, visible override.
- `expctl list` now supports repeatable `--status` filters, newest/oldest
  sorting, and `--limit`. It defaults to newest first and caches Git validation
  for requests sharing a commit and script.
- Added `expctl doctor [--json]` to report repository readiness, worktree-root
  safety and writability, POSIX locking, and required SLURM commands.

## 0.5.0 — 2026-08-29

- Added `expctl new <id>` to create a request from the repository template and
  fill in its ID, current commit, branch label, and generated worktree name.
- `new`, `submit`, `status`, `collect`, and `rerun` now show concise summaries
  and next-step hints on terminals. Redirected output remains JSON, and
  `--json` forces machine-readable output interactively.
- `init` now honors an existing `paths.root`, and unsupported
  `outputs.log_glob` placeholders produce a validation error instead of a
  Python traceback.

## 0.4.4 — 2026-08-29

- `collect` now serializes result publication, stages logs and metrics, and
  refuses to overwrite a completed or partial collection.
- `collect` recomputes the expected worktree instead of trusting the receipt;
  `--worktree-root` must match a submit-time override.
- `paths.root` now resolves symlinks and rejects targets outside the repository.

## 0.4.3 — 2026-08-29

- `expctl list` now batches all submitted job IDs into one `squeue` query and
  one `sacct` query for jobs no longer queued, avoiding per-experiment
  scheduler round trips.
- Failed, unavailable, or incomplete live refreshes emit one warning on
  stderr while affected rows retain `submitted`; TSV and JSON stdout remain
  machine-readable and receipts remain unchanged.
- Reorganized the README into a concise English command reference and added a
  compact `list` output example.

## 0.4.2 — 2026-08-29

- `expctl list` now refreshes confirmed `submitted` receipts from SLURM:
  active jobs show their `squeue` state and finished jobs show their `sacct`
  verdict. Mixed array-task states are reported as `MIXED`.
- Listing remains portable and read-only. If `squeue` or `sacct` is absent or
  unavailable, the stored `submitted` state is shown instead, and receipts are
  never modified by a status refresh.

## 0.4.1 — 2026-08-28

- `expctl list` now renders an aligned, width-aware table on interactive
  terminals, including correct CJK column widths, safe truncation, and optional
  status colors. Redirected output remains stable TSV.
- Added `expctl list --table`, `--tsv`, `--json`, and `--no-color`.
- List cells are restricted to one safe terminal line, and output degrades
  cleanly when the terminal encoding cannot represent Unicode table rules.

## 0.4.0 — 2026-08-28

- Submission now claims a `preparing` receipt exclusively before `sbatch`,
  uses atomic JSON updates, and preserves `submission_unknown` when no job ID
  can be confirmed. Concurrent callers can no longer submit the same request.
- Existing worktrees must belong to the same repository, match the pinned
  commit, and be clean outside configured runtime directories. Active or
  uncertain runs block reuse of the same worktree.
- Validation derives the worst-case node envelope from explicit numeric
  `#SBATCH --nodes` and `--array` directives. Ambient `SBATCH_*` options are
  removed, required scheduler options are reapplied on the `sbatch` command
  line, and expctl serializes its local node-budget check/submit window.
- `collect` refuses queued jobs and colliding log basenames, copies files and
  updates state atomically, and records missing expected metrics.
- Receipt parsing now reports user-facing errors instead of JSON tracebacks;
  plain-name validation rejects `.` and `..`.

## 0.3.2 — 2026-08-28

- `expctl rerun <id> [--as NEW_ID] [--reason TEXT]`: copy a submitted request
  to `<id>-r2` (then `-r3`, ...) with top-level `rerun_of` and `rerun_reason`
  keys, so the runner can rerun unchanged code without waiting for the author
  and without touching the failed run's receipt. Commit and worktree stay the
  same; `submit` reuses a worktree that sits at the pinned commit.
- `submit` on a request that already has a receipt now says how that
  submission ended (job ID, submitter, `sacct` verdict) and points at `rerun`,
  instead of inviting a manual receipt deletion.
- Requests accept optional top-level `rerun_of` (an experiment ID) and
  `rerun_reason` (a string).

## 0.3.1 — 2026-08-27

- `submit` no longer fails when the checkout itself materialises an output
  directory listed in `runtime.create_missing` (e.g. tracked files under
  `logs/`): the directory is kept and the job writes into the worktree copy,
  which is where `collect` reads. Input directories in that state are still an
  error. The receipt records the decision per directory under `runtime_dirs`.

## 0.3.0 — 2026-08-26

- `expctl --version`.
- MIT license.
- Generic agent skill template in `examples/skill/SKILL.md`.
- CI runs the test suite on every push (Python 3.11 and 3.13).
- Docs: `submit`, `status`, and `collect` require a POSIX host with SLURM;
  the other commands run anywhere.

## 0.2.0 — 2026-08-26

- **Breaking:** the data directory defaults to `expctl/` (was `experiments/`).
  Existing projects either rename the directory or set
  `[paths] root = "experiments"` in `expctl.toml`.
- New `[paths] root` config key; the directory must stay inside the repository.

## 0.1.0 — 2026-08-26

- Extracted from the cDLM project as a standalone, stdlib-only tool.
- Repository policy (required scheduler lines, node ceiling, shared runtime
  directories, worktree root) moved from code into `expctl.toml`.
- `expctl init` creates the config and directory skeleton.
