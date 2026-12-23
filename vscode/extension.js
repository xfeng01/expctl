'use strict';

const vscode = require('vscode');
const { registerCommands } = require('./lib/commands');
const { ExperimentPage } = require('./lib/experimentPage');
const { provideLenses } = require('./lib/lenses');
const { countYours, displayNames, news } = require('./lib/model');
const { watchProblems } = require('./lib/problems');
const { Repository } = require('./lib/repository');
const { ExperimentTree } = require('./lib/tree');

const { t } = vscode.l10n;

/** How often times are redrawn and jobs on this machine are checked. */
const TICK = 60_000;

/** @param {vscode.ExtensionContext} context */
async function activate(context) {
  const log = vscode.window.createOutputChannel('expctl', { log: true });
  const tree = new ExperimentTree();
  const view = vscode.window.createTreeView('expctl.experiments', {
    treeDataProvider: tree,
    canSelectMany: true,
  });
  const page = new ExperimentPage(context.extensionUri);

  /** @type {Map<string, { repository: Repository, resources: vscode.Disposable[] }>} */
  const known = new Map();
  /** In the order of the workspace folders. */
  const repositories = () =>
    (vscode.workspace.workspaceFolders ?? []).flatMap(
      (folder) => known.get(folder.uri.toString())?.repository ?? [],
    );

  /** @param {string} key @param {unknown} value */
  const setContext = (key, value) =>
    vscode.commands.executeCommand('setContext', `expctl.${key}`, value);

  const render = () => {
    const all = repositories();
    tree.repositories = all;
    const rows = all.flatMap(({ overview }) => overview?.experiments ?? []);
    const yours = countYours(rows);
    view.badge = yours
      ? { value: yours, tooltip: t('{0} experiments are waiting for you', yours) }
      : undefined;
    // A welcome text replaces an empty tree, so it can only speak for one repository.
    const only = all.length === 1 ? all[0] : undefined;
    void setContext('state', only?.state);
    view.message = message(all);
    tree.render();
  };

  /** @param {Repository} repository @param {{ before?: import('./lib/model').Overview }} change */
  const announce = (repository, { before }) => {
    const enabled = vscode.workspace.getConfiguration('expctl').get('notifications', true);
    if (!enabled || !before || !repository.overview) {
      return;
    }
    for (const { kind, rows } of news(before.experiments, repository.overview.experiments)) {
      const names = [...displayNames(rows.map((row) => row.id)).values()].join(', ');
      const [first] = rows;
      switch (kind) {
        case 'submitted':
          void vscode.window.showInformationMessage(
            rows.length === 1 && first.submitted_by && first.job_id
              ? t('{0} submitted {1} as job {2}.', first.submitted_by, names, first.job_id)
              : t('Submitted: {0}.', names),
          );
          break;
        case 'finished':
          void vscode.window.showInformationMessage(t('Finished, ready to collect: {0}.', names));
          break;
        case 'stuck':
          void vscode.window.showWarningMessage(
            t('The job has ended, but its results could not be collected: {0}.', names),
          );
          break;
        case 'results': {
          const look = t('View');
          const pulled = rows.every((row) => row.stage !== 'pull');
          void vscode.window
            .showInformationMessage(t('Results have arrived for {0}.', names), look)
            .then((answer) => {
              if (answer) {
                const node = { kind: 'experiment', repository, row: first, name: names };
                void vscode.commands.executeCommand(pulled ? 'expctl.open' : 'expctl.pull', node);
              }
            });
          break;
        }
      }
    }
  };

  /** Follow the workspace folders that have an expctl.toml. */
  const discover = async () => {
    const folders = new Map(
      (vscode.workspace.workspaceFolders ?? []).map((folder) => [folder.uri.toString(), folder]),
    );
    for (const [key, { resources }] of known) {
      if (!folders.has(key)) {
        vscode.Disposable.from(...resources).dispose();
        known.delete(key);
      }
    }
    await Promise.all(
      [...folders].map(async ([key, folder]) => {
        if (known.has(key) || !(await hasConfig(folder))) {
          return;
        }
        const repository = new Repository(folder, log);
        /** @type {vscode.Disposable[]} */
        const resources = [repository];
        known.set(key, { repository, resources });
        resources.push(
          repository.onDidChange((change) => {
            render();
            announce(repository, change);
            void page.update(repository);
          }),
        );
        void repository.refresh();
        try {
          resources.push(await repository.followGit());
        } catch (error) {
          log.warn(error instanceof Error ? error.message : String(error));
        }
      }),
    );
    await setContext('active', known.size > 0);
    render();
  };

  const timer = setInterval(() => {
    if (!view.visible || !vscode.window.state.focused) {
      return;
    }
    for (const repository of repositories()) {
      // The scheduler does not tell when a job on this machine moves on.
      if (repository.overview?.experiments.some((row) => row.stage === 'running')) {
        void repository.refresh();
      }
    }
    tree.render();
  }, TICK);

  context.subscriptions.push(
    log,
    view,
    page,
    registerCommands(repositories, log, page, tree, context.extensionUri),
    provideLenses(repositories, tree.onDidChangeTreeData),
    watchProblems(repositories),
    view.onDidChangeVisibility(({ visible }) => {
      for (const repository of visible ? repositories() : []) {
        if (Date.now() - repository.refreshedAt > TICK) {
          void repository.refresh();
        }
      }
    }),
    vscode.workspace.onDidChangeWorkspaceFolders(discover),
    vscode.workspace.onDidChangeConfiguration((event) => {
      if (event.affectsConfiguration('expctl.path')) {
        repositories().forEach((repository) => void repository.refresh());
      }
    }),
    new vscode.Disposable(() => {
      clearInterval(timer);
      for (const { resources } of known.values()) {
        vscode.Disposable.from(...resources).dispose();
      }
    }),
  );
  await discover();
  return { repositories, tree, view, page };
}

/** @param {vscode.WorkspaceFolder} folder */
async function hasConfig(folder) {
  try {
    await vscode.workspace.fs.stat(vscode.Uri.joinPath(folder.uri, 'expctl.toml'));
    return true;
  } catch {
    return false;
  }
}

/** The line above the tree. @param {Repository[]} repositories */
function message(repositories) {
  if (repositories.length === 1 && repositories[0].state === 'failed') {
    return repositories[0].error;
  }
  if (repositories.some(({ overview }) => overview && overview.root === undefined)) {
    return t('This version of expctl leaves out who submitted a job and when. Upgrade it to see more.');
  }
  return undefined;
}

module.exports = { activate };
