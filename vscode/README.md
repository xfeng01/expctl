# expctl for VS Code

Hand experiments to somebody else with [expctl](https://github.com/xfeng01/expctl)
without leaving the editor: check the requests that you or an agent wrote, push them
with one click, and read the results when they come back.

![The page of an experiment](media/screenshot.png)

The view opens for every folder with an `expctl.toml` in it.

## What it does

1. **Check and push.** Requests that nobody else has yet are listed under *Your Turn*.
   Select one to read its question, decision rule, and what will run, and press *Push*:
   the request is validated, committed on its own, and pushed. *Push* at the top of the
   view does it for all of them. It warns when a pinned commit is on no remote branch,
   names other commits that go along, and offers to pull when the remote has moved on.
2. **Tell the runner.** After the push, *Copy the Command for the Runner* has all that
   they need: `expctl run` shows them your requests, submits them, waits, and sends back
   the results of each job as soon as it ends.
3. **Wait.** Experiments that somebody else has to submit or run are under *In Progress*.
   You are notified when a job was submitted, and also when one ended without results
   that could be collected. News arrive with a fetch, so turn on `git.autofetch` or use
   the refresh button.
4. **Read the results.** When they arrive, press *View* in the notification to pull and
   see them, and how long the job ran. Compare the metrics with those of other
   experiments, write the conclusion below them, and *Save and Push*.

There is more when you need it:

- **New Experiment**, the plus sign, opens a form that starts with the settings of your
  newest request, or of any other. Change what is different, and *Create and Push*. The
  form suggests the scripts in the repository, the variables that a script reads with
  their defaults, and where it logs, and marks what differs from the earlier request.
  What rarely changes is under *More Settings*.

  ![The form for a new experiment](media/form.png)

- **Request files** are checked as you save them, and what `expctl validate` finds
  is marked. Requests and reports have buttons above their first line to push and
  edit them.
- **The context menu** edits, reruns, and closes experiments, and moves requests to the
  current code. Select several to do it for all of them.

In a window on the machine that runs the jobs (Remote - SSH), it also collects
results and follows logs in a terminal. *Submit* only types the command there; you
press Enter, because it takes compute.

## Requirements

- [expctl](https://github.com/xfeng01/expctl#install) on the machine that has the
  repository, 0.16.0 or newer. If VS Code does not find it, set `expctl.path`.
- expctl 0.17.0 or newer on the machine that runs the jobs, for `expctl run`.
- The built-in Git extension.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `expctl.path` | `expctl` | The command, or its full path |
| `expctl.notifications` | `true` | Notify about submitted and finished jobs, results, and news on the remote |

The extension follows the display language of VS Code and is translated into
Simplified Chinese.

## Development

There is nothing to build. `npm install`, then:

```bash
npm run check         # type-check the JavaScript
npm test              # logic that does not need VS Code
npm run test:vscode   # in a separate VS Code; set VSCODE_PATH and EXPCTL_PATH
npm run package       # write expctl-<version>.vsix
```

Everything shown comes from the JSON of the bare `expctl` command, so rules about
stages belong there and not here.
