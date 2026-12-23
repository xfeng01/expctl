'use strict';

const vscode = require('vscode');
const { CommandError, configuredPath, describeError } = require('./cli');
const { actionsFor, kindOf, shortName } = require('./model');
const { RequestForm } = require('./requestForm');
const { copyCommands, pull, share } = require('./share');

const { t } = vscode.l10n;

/**
 * @typedef {import('./repository').Repository} Repository
 * @typedef {import('./tree').ExperimentNode} ExperimentNode
 * @typedef {import('./tree').Node} Node
 */

/** @param {vscode.Uri} uri */
async function exists(uri) {
  try {
    await vscode.workspace.fs.stat(uri);
    return true;
  } catch {
    return false;
  }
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

/**
 * @param {Repository} repository
 * @param {string} id
 * @param {(repository: Repository, id: string) => Promise<unknown>} show
 */
async function rerun(repository, id, show) {
  const reason = await vscode.window.showInputBox({
    title: t('Run {0} Again', shortName(id)),
    prompt: t('Why? The reason is recorded in the new request, which keeps the same code.'),
  });
  if (reason === undefined) {
    return;
  }
  const args = ['rerun', id, ...(reason.trim() ? [`--reason=${reason.trim()}`] : [])];
  const created = await repository.json(...args);
  await repository.refresh();
  await show(repository, created.experiment_id);
}

/** @param {Repository} repository @param {string[]} ids */
async function close(repository, ids) {
  const reason = await vscode.window.showInputBox({
    title:
      ids.length === 1
        ? t('Close {0}', shortName(ids[0]))
        : t('Close {0} Experiments', ids.length),
    prompt: t('Why will it not go any further? The request and results are kept.'),
    validateInput: (value) => (value.trim() ? undefined : t('A reason is needed.')),
  });
  if (!reason) {
    return;
  }
  const result = await repository.json('close', ...ids, `--reason=${reason.trim()}`);
  const warnings = result.closed.flatMap((/** @type {{ warning?: string }} */ item) => item.warning ?? []);
  if (warnings.length) {
    void vscode.window.showWarningMessage([...new Set(warnings)].join('\n'));
  }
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
 * @param {import('./experimentPage').ExperimentPage} page
 * @param {import('./tree').ExperimentTree} tree
 * @param {vscode.Uri} extensionUri
 */
function registerCommands(repositories, log, page, tree, extensionUri) {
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

  /**
   * The experiments that a command is for: those in a group or a selection, or one.
   * @param {string} name @param {Node} node @param {Node[]} [selected]
   */
  const targets = (name, node, selected) => {
    const { repository } = node;
    if (node.kind === 'group' || node.kind === 'batch') {
      return node.rows.filter((row) => actionsFor(kindOf(row)).includes(name)).map((row) => row.id);
    }
    return (selected?.length ? selected : [node]).flatMap((item) =>
      item.kind === 'experiment' &&
      item.repository === repository &&
      (item === node || actionsFor(kindOf(item.row)).includes(name))
        ? [item.row.id]
        : [],
    );
  };

  /** @param {string} name @param {(repository: Repository, ids: string[]) => unknown} action */
  const onExperiments = (name, action) =>
    register(name, (/** @type {Node} */ node, /** @type {Node[] | undefined} */ selected) =>
      action(node.repository, targets(name, node, selected)),
    );

  /** @param {(repository: Repository, ids: string[]) => Promise<unknown>} action */
  const thenRefresh = (action) => async (/** @type {Repository} */ repository, /** @type {string[]} */ ids) => {
    await action(repository, ids);
    await repository.refresh();
  };

  /** @param {Repository} repository @param {string} id */
  const show = (repository, id) => page.show(repository, id);
  /** @param {Repository} repository @param {{ edit?: string, source?: string }} options */
  const openForm = (repository, options) =>
    RequestForm.open(extensionUri, repository, (id) => show(repository, id), options);

  register('showOutput', () => log.show());
  register('showAll', (/** @type {import('./tree').MoreNode} */ node) => tree.showAll(node));
  register('refresh', () => Promise.all(repositories().map(fetchAndRefresh)));
  onRepository('new', (repository) => openForm(repository, {}));
  register('share', async (/** @type {Node | undefined} */ node, /** @type {Node[] | undefined} */ selected) => {
    const repository = node?.repository ?? (await choose());
    if (repository) {
      const some = node?.kind === 'experiment';
      await share(repository, some ? { ids: targets('share', node, selected) } : {});
    }
  });

  register('pull', async (/** @type {Node | undefined} */ node) => {
    const repository = node?.repository ?? (await choose());
    if (repository) {
      await pull(repository);
      if (node?.kind === 'experiment') {
        await (repository.running ?? repository.refresh());
        await show(repository, node.row.id);
      }
    }
  });

  // Keep the focus in the tree, so that the arrow keys go on to the next one.
  onExperiment('open', (repository, id) => page.show(repository, id, true));
  onExperiment('openRequest', (repository, id) => open(repository.requestUri(id)));
  onExperiment('copyId', (_, id) => vscode.env.clipboard.writeText(id));
  onExperiment('newFrom', (repository, id) => openForm(repository, { source: id }));
  onExperiment('edit', (repository, id) => openForm(repository, { edit: id }));
  onExperiment('rerun', (repository, id) => rerun(repository, id, show));
  onExperiments('close', thenRefresh(close));
  onExperiments('reopen', thenRefresh((repository, ids) => repository.json('close', ...ids, '--undo')));
  onExperiments('pin', thenRefresh((repository, ids) => allowingDirty(repository, ['pin', ...ids, '--json'])));
  onExperiments('copyCommands', (_, ids) => copyCommands(ids));
  onExperiment('report', (repository, id) => page.write(repository, id));
  register('saveReport', async (/** @type {ExperimentNode} */ { repository, row }, /** @type {string} */ conclusion) => {
    // With `=`, because a text can start with a dash.
    await repository.json('report', row.id, `--conclusion=${conclusion}`);
    try {
      await share(repository, { ids: [row.id] });
    } finally {
      await (repository.running ?? repository.refresh());
    }
  });
  onExperiment('editReport', async (repository, id) => {
    const report = repository.uri('results', id, 'report.md');
    if (!(await exists(report))) {
      await repository.json('report', id);
    }
    await vscode.window.showTextDocument(report, {
      // Next to the page, which has the question and the metrics.
      viewColumn: page.panel?.active ? vscode.ViewColumn.Beside : vscode.ViewColumn.Active,
      preview: false,
    });
  });

  // Submitting takes compute, so the user presses Enter.
  onExperiments('submit', (repository, ids) =>
    runInTerminal(repository, `expctl submit ${ids.join(' ')}`, { execute: false }),
  );
  onExperiments('collect', (repository, ids) =>
    runInTerminal(repository, `expctl collect ${ids.join(' ')}`),
  );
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
