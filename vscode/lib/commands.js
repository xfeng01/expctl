'use strict';

const vscode = require('vscode');
const { CommandError, configuredPath } = require('./cli');
const { requestMessage, shortName } = require('./model');
const { mainFile } = require('./tree');

const { t } = vscode.l10n;

/**
 * @typedef {import('./repository').Repository} Repository
 * @typedef {import('./tree').ExperimentNode} ExperimentNode
 * @typedef {import('./tree').GroupNode} GroupNode
 */

/**
 * The Git extension hides what Git said behind "Failed to execute git".
 * @param {any} error
 */
function describeError(error) {
  if (error?.gitErrorCode === 'PushRejected') {
    return t('The remote has commits that this branch lacks. Pull, then push again.');
  }
  return String(error?.stderr || error?.message || error).trim();
}

/** @param {vscode.Uri} uri */
const open = (uri) => vscode.commands.executeCommand('vscode.open', uri);

/**
 * Run a command in a visible terminal, where its output and prompts belong.
 * @param {Repository} repository
 * @param {string} command starting with `expctl`
 * @param {{ execute?: boolean }} [options] false leaves it for the user to confirm
 */
function runInTerminal(repository, command, { execute = true } = {}) {
  const name = `expctl: ${repository.folder.name}`;
  const terminal =
    vscode.window.terminals.find((item) => item.name === name && !item.exitStatus) ??
    vscode.window.createTerminal({ name, cwd: repository.folder.uri });
  terminal.show();
  terminal.sendText(command.replace(/^expctl\b/, () => configuredPath()), execute);
}

/** @param {Repository} repository @param {string} title @param {() => Promise<unknown>} task */
async function withProgress(repository, title, task) {
  try {
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Notification, title },
      task,
    );
  } finally {
    void repository.refresh();
  }
}

/**
 * Run an expctl command that refuses uncommitted changes, and offer to accept
 * them, because the pinned commit then lacks them.
 * @param {Repository} repository @param {string[]} args
 */
async function allowingDirty(repository, args) {
  try {
    return await repository.json(...args);
  } catch (error) {
    if (!(error instanceof CommandError) || !error.message.includes('--allow-dirty')) {
      throw error;
    }
    const proceed = t('Continue Without Them');
    const answer = await vscode.window.showWarningMessage(
      t('There are uncommitted changes, which the pinned commit would not contain.'),
      { modal: true, detail: error.message },
      proceed,
    );
    return answer === proceed ? repository.json(...args, '--allow-dirty') : undefined;
  }
}

/** @param {Repository} repository @param {string} [source] */
async function newRequest(repository, source) {
  const name = await vscode.window.showInputBox({
    title: source ? t('New Request from {0}', shortName(source)) : t('New Request'),
    prompt: t('A short name, such as lr-sweep. Today\'s date is added in front.'),
    validateInput: (value) =>
      /^[a-z0-9][a-z0-9-]*$/.test(value)
        ? undefined
        : t('Use lowercase letters, digits, and hyphens.'),
  });
  if (!name) {
    return;
  }
  const title = await vscode.window.showInputBox({
    title: t('Title of {0}', name),
    prompt: t('What the experiment is about, in one line. You can also fill it in later.'),
  });
  if (title === undefined) {
    return;
  }
  const args = ['new', name];
  if (title.trim()) {
    args.push('--title', title.trim());
  }
  if (source) {
    args.push('--from', source);
  }
  const created = await allowingDirty(repository, args);
  if (created) {
    await open(vscode.Uri.joinPath(repository.folder.uri, created.path));
  }
}

/** @param {Repository} repository @param {string} id */
async function rerun(repository, id) {
  const reason = await vscode.window.showInputBox({
    title: t('Run {0} Again', shortName(id)),
    prompt: t('Why? The reason is recorded in the new request, which keeps the same code.'),
  });
  if (reason === undefined) {
    return;
  }
  const args = ['rerun', id, ...(reason.trim() ? ['--reason', reason.trim()] : [])];
  const created = await repository.json(...args);
  await open(vscode.Uri.joinPath(repository.folder.uri, created.path));
}

/** @param {Repository} repository @param {string} id */
async function close(repository, id) {
  const reason = await vscode.window.showInputBox({
    title: t('Close {0}', shortName(id)),
    prompt: t('Why will it not go any further? The request and results are kept.'),
    validateInput: (value) => (value.trim() ? undefined : t('A reason is needed.')),
  });
  if (!reason) {
    return;
  }
  const result = await repository.json('close', id, '--reason', reason.trim());
  const warnings = result.closed.flatMap((/** @type {{ warning?: string }} */ item) => item.warning ?? []);
  if (warnings.length) {
    void vscode.window.showWarningMessage(warnings.join('\n'));
  }
}

/**
 * Commit these requests, and only them, and push the branch. Pushing takes
 * every other unpushed commit along, so the question names those.
 * @param {Repository} repository @param {string[]} ids
 */
async function share(repository, ids) {
  for (const id of ids) {
    await repository.expctl('validate', id);
  }
  const files = ids.map((id) => repository.requestUri(id).fsPath);
  const upstream = repository.overview?.upstream;
  if (!upstream) {
    throw new CommandError(t('This branch follows no remote branch. Publish it first.'));
  }
  const changed = await repository.git('status', '--porcelain', '--', ...files);
  const others = await repository.git('log', '--format=%h %s', '@{upstream}..HEAD');
  const details = [ids.join('\n')];
  if (others) {
    details.push(t('These commits are pushed as well:') + `\n${others}`);
  }
  for (const id of ids) {
    const { code } = await repository.json('show', id, '--json');
    if (!(await isReachable(repository, code.commit))) {
      details.push(
        t(
          'Commit {0}, which {1} is pinned to, is on no remote branch, so the runner cannot fetch it.',
          code.commit.slice(0, 7),
          shortName(id),
        ),
      );
    }
  }
  const proceed = changed ? t('Commit and Push') : t('Push');
  const answer = await vscode.window.showInformationMessage(
    ids.length === 1
      ? t('Push 1 request to {0}?', upstream)
      : t('Push {0} requests to {1}?', ids.length, upstream),
    { modal: true, detail: details.join('\n\n') },
    proceed,
  );
  if (answer !== proceed) {
    return;
  }
  await withProgress(repository, t('Pushing to {0}…', upstream), async () => {
    if (changed) {
      await repository.git('add', '--', ...files);
      // Naming the files keeps whatever else is staged out of the commit.
      await repository.git('commit', '-m', requestMessage(ids), '--', ...files);
    }
    await (await repository.gitRepository()).push();
  });
}

/**
 * Whether a commit gets to the remote with this push or is already there.
 * @param {Repository} repository @param {string} commit
 */
async function isReachable(repository, commit) {
  try {
    await repository.git('merge-base', '--is-ancestor', commit, 'HEAD');
    return true;
  } catch {
    return (await repository.git('branch', '--remotes', '--contains', commit)) !== '';
  }
}

/** @param {Repository} repository */
async function pull(repository) {
  await withProgress(repository, t('Pulling…'), async () =>
    (await repository.gitRepository()).pull(),
  );
}

/** Look for news on the remote, then ask expctl. @param {Repository} repository */
async function fetchAndRefresh(repository) {
  try {
    await (await repository.gitRepository()).fetch();
  } catch (error) {
    // Without a network the local state is still worth showing.
    repository.log.warn(`fetch: ${describeError(error)}`);
  }
  await repository.refresh();
}

/**
 * @param {() => Repository[]} repositories
 * @param {vscode.LogOutputChannel} log
 */
function registerCommands(repositories, log) {
  /** @type {vscode.Disposable[]} */
  const registered = [];

  /** @param {string} name @param {(...args: any[]) => unknown} action */
  const register = (name, action) => {
    registered.push(
      vscode.commands.registerCommand(`expctl.${name}`, async (...args) => {
        try {
          await action(...args);
        } catch (error) {
          const message = describeError(error);
          log.error(`${name}: ${message}`);
          const show = t('Show Output');
          void vscode.window.showErrorMessage(message, show).then((answer) => {
            if (answer) {
              log.show();
            }
          });
        }
      }),
    );
  };

  /** Commands from the palette or a title bar have no node to act on. */
  const choose = async () => {
    const known = repositories();
    if (known.length < 2) {
      return known[0];
    }
    const picked = await vscode.window.showQuickPick(
      known.map((repository) => ({ label: repository.folder.name, repository })),
    );
    return picked?.repository;
  };

  /** @param {string} name @param {(repository: Repository) => unknown} action */
  const onRepository = (name, action) =>
    register(name, async (node) => {
      const repository = node?.repository ?? (await choose());
      if (repository) {
        await action(repository);
      }
    });

  /** @param {string} name @param {(repository: Repository, id: string, node: ExperimentNode) => unknown} action */
  const onExperiment = (name, action) =>
    register(name, (/** @type {ExperimentNode} */ node) => action(node.repository, node.row.id, node));

  /** @param {(repository: Repository, id: string) => Promise<unknown>} action */
  const thenRefresh = (action) => async (/** @type {Repository} */ repository, /** @type {string} */ id) => {
    await action(repository, id);
    await repository.refresh();
  };

  register('showOutput', () => log.show());
  register('refresh', () => Promise.all(repositories().map(fetchAndRefresh)));
  onRepository('new', newRequest);
  onRepository('pull', pull);

  onExperiment('open', async (repository, id) => open(await mainFile(repository, id)));
  onExperiment('openRequest', (repository, id) => open(repository.requestUri(id)));
  onExperiment('copyId', (_, id) => vscode.env.clipboard.writeText(id));
  onExperiment('newFrom', newRequest);
  onExperiment('rerun', rerun);
  onExperiment('close', thenRefresh(close));
  onExperiment('reopen', thenRefresh((repository, id) => repository.json('close', id, '--undo')));
  onExperiment('pin', thenRefresh((repository, id) => allowingDirty(repository, ['pin', id])));
  onExperiment('share', (repository, id) => share(repository, [id]));
  register('shareAll', (/** @type {GroupNode} */ { repository, stage }) => {
    const rows = repository.overview?.experiments ?? [];
    return share(repository, rows.filter((row) => row.stage === stage).map((row) => row.id));
  });
  onExperiment('report', async (repository, id) => {
    const { path } = await repository.json('report', id);
    await open(vscode.Uri.joinPath(repository.folder.uri, path));
  });

  // Submitting takes compute, so the user presses Enter.
  onExperiment('submit', (repository, id) =>
    runInTerminal(repository, `expctl submit ${id}`, { execute: false }),
  );
  onExperiment('collect', (repository, id) => runInTerminal(repository, `expctl collect ${id}`));
  onExperiment('followLogs', (repository, id) =>
    runInTerminal(repository, `expctl logs ${id} --follow`),
  );
  onExperiment('next', (repository, id, { row }) =>
    row.next.startsWith('expctl ')
      ? runInTerminal(repository, row.next)
      : open(repository.uri('results', id, 'receipt.json')),
  );
  return vscode.Disposable.from(...registered);
}

module.exports = { registerCommands };
