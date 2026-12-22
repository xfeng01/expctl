'use strict';

const vscode = require('vscode');
const { CommandError, expctl, expctlJson, git } = require('./cli');

/**
 * The part of the built-in Git extension's API that is used here.
 * @typedef {object} GitRepository
 * @property {vscode.Uri} rootUri
 * @property {{ HEAD?: { name?: string, commit?: string, ahead?: number, behind?: number }, onDidChange: vscode.Event<void> }} state
 * @property {() => Promise<void>} fetch
 * @property {() => Promise<void>} pull
 * @property {() => Promise<void>} push
 *
 * @typedef {'loading' | 'ready' | 'missing' | 'failed'} State
 */

/** Files change in bursts, for example while results are pulled. */
const SETTLE = 800;

/** One workspace folder with an expctl.toml, and what expctl says about it. */
class Repository {
  /** @param {vscode.WorkspaceFolder} folder @param {vscode.LogOutputChannel} log */
  constructor(folder, log) {
    this.folder = folder;
    this.path = folder.uri.fsPath;
    this.log = log;
    /** @type {State} */
    this.state = 'loading';
    this.error = '';
    /** @type {import('./model').Overview | undefined} */
    this.overview = undefined;
    /** @type {Promise<import('./model').Experiment[]> | undefined} */
    this.finished = undefined;
    this.refreshedAt = 0;
    /** @type {Promise<void> | undefined} */
    this.running = undefined;
    this.again = false;
    /** @type {NodeJS.Timeout | undefined} */
    this.timer = undefined;
    this.changed = new vscode.EventEmitter();
    /** @type {vscode.Event<{ before?: import('./model').Overview }>} */
    this.onDidChange = this.changed.event;
    /** @type {vscode.Disposable | undefined} */
    this.watcher = undefined;
    this.watch('expctl');
  }

  dispose() {
    clearTimeout(this.timer);
    this.watcher?.dispose();
    this.changed.dispose();
  }

  get root() {
    return this.overview?.root ?? 'expctl';
  }

  /** @param {string[]} segments below the directory with requests and results */
  uri(...segments) {
    return vscode.Uri.joinPath(this.folder.uri, this.root, ...segments);
  }

  /** @param {string} id */
  requestUri(id) {
    return this.uri('requests', `${id}.toml`);
  }

  /** @param {string} root */
  watch(root) {
    this.watcher?.dispose();
    const watcher = vscode.workspace.createFileSystemWatcher(
      new vscode.RelativePattern(
        this.folder,
        `{expctl.toml,${root}/requests/*.toml,${root}/results/**}`,
      ),
    );
    watcher.onDidCreate(() => this.refreshSoon());
    watcher.onDidChange(() => this.refreshSoon());
    watcher.onDidDelete(() => this.refreshSoon());
    this.watcher = watcher;
  }

  refreshSoon() {
    clearTimeout(this.timer);
    this.timer = setTimeout(() => void this.refresh(), SETTLE);
  }

  /** Ask expctl again. Calls during a refresh share one more refresh after it. */
  refresh() {
    if (this.running) {
      this.again = true;
      return this.running;
    }
    this.running = (async () => {
      do {
        this.again = false;
        await this.load();
      } while (this.again);
    })().finally(() => {
      this.running = undefined;
    });
    return this.running;
  }

  async load() {
    const before = this.overview;
    const root = this.root;
    try {
      this.overview = await expctlJson([], this.path, this.log);
      this.state = 'ready';
      this.error = '';
    } catch (error) {
      // Keep showing what was known, unless there is nothing to show.
      this.state = error instanceof CommandError && error.missing ? 'missing' : 'failed';
      this.error = error instanceof Error ? error.message : String(error);
      this.log.error(this.error);
    }
    this.finished = undefined;
    this.refreshedAt = Date.now();
    if (this.root !== root) {
      this.watch(this.root);
    }
    this.changed.fire({ before });
  }

  /** Reviewed and closed experiments, newest first. Loaded when first shown. */
  loadFinished() {
    const statuses = ['reviewed', 'closed'];
    if (this.overview?.collected) {
      statuses.push('collected');
    }
    this.finished ??= expctlJson(
      ['list', '--status', statuses.join(','), '--all', '--long', '--json'],
      this.path,
      this.log,
    ).then((rows) =>
      rows.map((/** @type {import('./model').Experiment} */ row) => ({
        ...row,
        stage: row.status === 'closed' ? 'closed' : 'reviewed',
        next: '',
      })),
    );
    return this.finished;
  }

  /** @param {string[]} args */
  expctl(...args) {
    return expctl(args, this.path, this.log);
  }

  /** @param {string[]} args */
  json(...args) {
    return expctlJson(args, this.path, this.log);
  }

  /** @param {string[]} args */
  git(...args) {
    return git(args, this.path, this.log);
  }

  /** This checkout in the built-in Git extension, which knows the credentials. */
  async gitRepository() {
    const extension = vscode.extensions.getExtension('vscode.git');
    const api = (await extension?.activate())?.getAPI(1);
    /** @type {GitRepository | null | undefined} */
    const found = api?.getRepository(this.folder.uri) ?? (await api?.openRepository?.(this.folder.uri));
    if (!found) {
      throw new CommandError(vscode.l10n.t('The Git extension does not know this repository.'));
    }
    return found;
  }

  /** Refresh whenever a commit, fetch, pull, or push changed what is shared. */
  async followGit() {
    const repository = await this.gitRepository();
    const position = () => {
      const { commit, ahead, behind } = repository.state.HEAD ?? {};
      return [commit, ahead, behind].join(' ');
    };
    let last = position();
    return repository.state.onDidChange(() => {
      if (position() !== last) {
        last = position();
        this.refreshSoon();
      }
    });
  }
}

module.exports = { Repository };
