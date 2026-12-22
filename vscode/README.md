# expctl for VS Code

See how far each experiment is that you hand to somebody else with
[expctl](https://github.com/xfeng01/expctl): which requests still have to be
pushed, which wait to be submitted, which job runs since when, and which results
have arrived.

![The Experiments view](media/screenshot.png)

The view opens for every folder with an `expctl.toml` in it.

## What it does

- **Groups experiments by what happens next.** The number on the icon counts
  those waiting for you. Hover over one for its question and decision rule,
  select it for its report, metrics, or request, and expand it for all its files.
- **Tells you when something happened**: a job was submitted, results arrived, or
  the remote has news that you have not pulled, with a button to pull. News
  arrive with a fetch, so turn on `git.autofetch` or use the refresh button.
- **Pushes requests.** *Commit and Push* commits only the request files. Before it
  pushes, it validates them, lists the other commits that go along, and warns
  when a pinned commit is on no remote branch.
- **Checks requests as you save them.** What `expctl validate` finds is marked in
  the file, including values left over from the template.
- **Creates, pins, reruns, and closes** requests, and starts reports, from the
  context menu.

In a window on the machine that runs the jobs (Remote - SSH), it also collects
results and follows logs in a terminal. *Submit* only types the command there; you
press Enter, because it takes compute.

## Requirements

- [expctl](https://github.com/xfeng01/expctl#install) on the machine that has the
  repository, 0.14.0 or newer. If VS Code does not find it, set `expctl.path`.
  With 0.14.0 itself, the view does not say who submitted a job and when.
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
