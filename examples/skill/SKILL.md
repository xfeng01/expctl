---
name: experiment-runner
description: Prepare, validate, submit, monitor, and collect expctl experiment requests for this repository. Use for work under the expctl/ directory; do not use for ordinary local tests or ad hoc development commands.
---

# Experiment runner (expctl)

Use `expctl/` as the handoff record and the `expctl` command as the execution
layer. Read `expctl.toml`, the repository's contributor guide (`AGENTS.md` or
equivalent), and the selected request before acting. Do not duplicate or
weaken the repository's own cluster and branch rules here.

## Choose the operation

- To prepare a handoff, create a new request from
  `expctl/templates/request.toml` with `expctl new <id>` (or copy an earlier
  request onto the current `HEAD` with `expctl new <id> --from <earlier-id>`),
  pin a full Git commit, and run `expctl validate <id>`. State the scientific question and decision rule
  before the run. Never reuse an ID for changed settings. Change single settings
  with `--set`, as in `expctl new <id> --from <earlier-id> --set env.SEED=1`, or
  with `expctl set <id> env.SEED=1` before the request is submitted; copying a
  request also copies its question and decision rule, so check that both still
  fit. If the code changes
  before the request is submitted, commit it and run `expctl pin <id>`
  instead of editing `code.commit` by hand.
- To handle related requests together, give `pin`, `validate`, `submit`,
  `status`, `collect`, or `close` several IDs or a quoted pattern such as
  `'lr-*'`, and report the requests it says it skipped.
- To inspect the queue, run `expctl list`, then `show` or `validate` the
  selected request. Report invalid or ambiguous requests instead of guessing.
  Bare `expctl` prints a JSON object whose `experiments` rows name each open
  request's `stage` and its `next` step, a command or a short explanation;
  treat `next` as a pointer, not as permission, so the rules below still apply
  to every submission.
- To submit, first identify the request's `slurm` or `local` backend and show
  the operator the pinned commit, script, runtime requirements, backend
  settings, and `--dry-run` output. An explicit request to consume compute
  resources is required before the real `expctl submit <id>`; never substitute
  an ad hoc `sbatch` or direct script invocation. Only pass `--backend local`
  when the operator asks for a `[slurm]` request to run on this host instead
  of the cluster, and report its warnings before starting.
- To do the runner's whole part, use `expctl run <id>...`: it pulls, submits,
  waits, and collects and pushes each result. It needs the same explicit
  request as `submit`, for the requests it names; show the operator what it
  lists, and pass `--yes` only after they agreed to exactly those. Name the
  requests instead of running all, start it in `tmux` or another session that
  outlives yours, and do not run `submit` or `collect` for them at the same time.
  It pushes logs that nobody has read; see the last rule below. Without
  permission to push, add `--no-push`.
- To check a submitted run, use `expctl status <id>` or `--watch`; use
  `expctl logs <id> --tail 100` for evidence and `--follow` only when ongoing
  monitoring is requested. Report execution state factually; do not collect
  while `in_queue` is true. For a `local` request, run status, cancellation,
  and collection on the execution hostname recorded in its receipt.
- To cancel, show `expctl cancel <id> --dry-run` and require explicit operator
  authorization before the real command. Record a concise `--reason`, wait
  for a terminal state, and still collect the available evidence.
- To retire an experiment that will not go any further, propose
  `expctl close <id> --reason "..."` and run it only when the operator agrees.
  Report its warnings: it cannot always tell whether a job is still running.
- To collect, run `expctl collect <id>`, or `expctl collect --all` to collect
  every finished job at once, then `expctl report <id>` to scaffold
  `expctl/results/<id>/report.md` from the request, receipt, and metrics.
  Read every copied log rather than only `metrics.json`, and fill in the
  Observations and Conclusion sections with factual run status, failures,
  qualitative observations, and the request's decision rule. Keep inference
  clearly separate from recorded output.

## Safety and stopping conditions

- If the `expctl` command is unavailable, stop and ask the operator to install
  it. Do not substitute ad hoc Git, scheduler, or direct execution commands,
  and do not vendor a copy into the repository.
- Never select a newer branch head in place of `code.commit`.
- Never edit a request or delete its receipt after the receipt exists. A
  rerun of unchanged code is `expctl rerun <id> --reason "..."` (a new
  request ID); a corrected checkpoint or changed code is a new request
  written by the author.
- Do not run `expctl clean <id>` unless the operator explicitly requests
  worktree cleanup after collection; preview it with `--dry-run` first.
  `expctl run` removes the worktrees of successful jobs by itself. Never delete
  files in a worktree to make `clean` accept it without asking the operator.
- If a receipt says `preparing`, `submitting`, or `submission_unknown`, stop and
  ask the operator to reconcile it with the configured backend. For SLURM,
  check the scheduler. Do not delete it, rerun it, or infer that no work exists
  merely because no job ID was recorded.
- Never add checkpoints, datasets, credentials, caches, or unreviewed
  sensitive output to Git.
- Do not use SLURM's `--skip-node-check` autonomously. If scheduler status is
  unavailable, stop before submission unless the operator supplies independent
  node-budget evidence and explicitly authorizes the override.
- Do not pass `--allow-login-node` autonomously. When `submit` refuses a SLURM
  login node, report it and offer the cluster submission or an allocation
  instead; only the operator can decide this host is meant to run jobs.
- When `submit` refuses because too few GPUs are free, report which jobs hold
  them. Do not poll and resubmit until they finish; if the operator wants the
  request to wait for them, that is what `expctl run <id>` does.
- Do not retry a failed or preempted job automatically. Collect the evidence
  and request a new ID or an explicit rerun decision.
- Preparing result files does not authorize committing, pushing, merging, or
  updating the scientific journal. Perform those actions only when requested.
  There are two exceptions, which push the receipt, logs, and metrics, and
  nothing else: an `expctl run` that the operator asked for, and, with
  `push_results = true` under `[git]` in `expctl.toml`, `submit`, `cancel`, and
  `collect`. Report a warning that a push failed, but do not submit
  the experiment again because of it. Pass `--no-push` when the operator does
  not want results pushed or a log may contain sensitive output.

## Adapting this template

Copy this file into your project as
`.claude/skills/experiment-runner/SKILL.md` (Claude Code) or
`.agents/skills/experiment-runner/SKILL.md` (other agents), then add the
project's own rules: where results are interpreted, which files are
main-branch-owned, and anything the runner must never touch.
