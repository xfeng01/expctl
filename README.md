# expctl

`expctl` hands off experiments through Git, for teams in which the person who writes
an experiment is not the one who runs it. Requests and results travel through the
repository, so the two never have to be online at the same time.

```text
author publishes a request -> runner runs `expctl run` -> results are pushed back -> author concludes
```

A request pins the commit, the script, and the question it answers, which keeps a
record of what ran and why. Jobs run on SLURM or directly on a Linux machine. expctl
needs no server and does not replace a scheduler or an experiment tracker.

[中文指南](docs/usage.zh.md) · [Reference](docs/reference.md) · [Changelog](CHANGELOG.md)

## Install

Author and runner both need Git and Python 3.11 or newer. Jobs run on Linux.

```bash
uv tool install git+https://github.com/xfeng01/expctl
```

Upgrade with `uv tool upgrade expctl`. Authors can also work in VS Code: the
[extension](vscode/README.md) is listed as `expctl` in the Marketplace.

## For authors

Set up each repository once. Review the settings in the new `expctl.toml`, then commit
and push it together with `expctl/`:

```bash
expctl init
```

For each experiment:

1. **Create a request.** It pins the current commit, so commit and push the code first.

   ```bash
   expctl new lr-sweep --title "Learning-rate sweep"     # from the template; fill in the file
   expctl new lr-high --from lr-sweep --set env.LR=3e-3  # from an earlier request
   ```

   For requests written by an AI agent, see the [example skill](examples/skill/SKILL.md).

2. **Validate and push it.**

   ```bash
   expctl validate lr-sweep
   git add expctl/requests && git commit -m "Request lr-sweep" && git push
   ```

3. **Notify the runner.** Send the command `expctl run lr-sweep`. Naming the experiment
   leaves all other waiting requests untouched.

4. **Review and conclude.** Run `git pull` to get the results. `expctl` without a command
   shows the state of every experiment and its next step.

   ```bash
   expctl report lr-sweep --conclusion "3e-3 converges faster and is adopted."
   git add expctl/results && git commit -m "Conclude lr-sweep" && git push
   ```

## For runners

Clone the repository, set up the project's environment, and make sure that `git push`
works without a password. Then run this in a persistent terminal, such as `tmux`:

```bash
expctl run             # all requests that this machine can run
expctl run lr-sweep    # only this one
```

expctl pulls, lists the requests, and asks for confirmation before submitting:

```text
TO SUBMIT (2)

1. 20261222-warmup-10k  Warm up for 10k steps
  scripts/train.slurm (slurm), up to 1 node, code main @ dd7dc66c53
  instructions: One GPU, about 3 hours.

2. 20261222-warmup-5k  Warm up for 5k steps
  scripts/train.slurm (slurm), up to 1 node, code main @ dd7dc66c53
  instructions: One GPU, about 3 hours.

Submit all 2 experiments? [y/N, or numbers to pick some] 2
```

No further action is needed. The logs and metrics of each job are pushed as soon as it
ends, whether it succeeded or failed.

- **Worktrees:** each job runs in its own directory next to the repository. It is
  removed after a success, unless it holds files that exist nowhere else. Failed jobs
  keep theirs until `expctl clean <id>`.
- **Interruptions:** submitted jobs continue, and another `expctl run` resumes the work.
- **Without SLURM:** add `--backend local` to run the jobs on the machine itself.
- **Sensitive logs:** logs are pushed without review. Add `--no-push` if they may contain
  secrets.

## Documentation

- `expctl --help` lists all commands, and `expctl COMMAND --help` their options.
- The [reference](docs/reference.md) covers request fields, settings, execution backends,
  single steps, safety rules, and troubleshooting.

## Development

```bash
uv run pytest -q
```

## License

MIT, see [LICENSE](LICENSE).
