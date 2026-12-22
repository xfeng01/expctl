'use strict';

const vscode = require('vscode');
const model = require('./model');

const { t } = vscode.l10n;

/**
 * @typedef {import('./repository').Repository} Repository
 * @typedef {import('./model').Experiment} Experiment
 *
 * @typedef {{ kind: 'repository', repository: Repository }} RepositoryNode
 * @typedef {{ kind: 'upstream', repository: Repository }} UpstreamNode
 * @typedef {{ kind: 'group', repository: Repository, stage: string, count: number }} GroupNode
 * @typedef {{ kind: 'experiment', repository: Repository, row: Experiment, name: string }} ExperimentNode
 * @typedef {{ kind: 'logs', repository: Repository, files: vscode.Uri[] }} LogsNode
 * @typedef {{ kind: 'file', repository: Repository, uri: vscode.Uri }} FileNode
 * @typedef {RepositoryNode | UpstreamNode | GroupNode | ExperimentNode | LogsNode | FileNode} Node
 */

/** More logs than this get a folder of their own. */
const LOGS_INLINE = 3;

/** Longer groups start collapsed, so that they do not bury the ones below. */
const LONG_GROUP = 20;

/** @param {string} stage */
function stageLabel(stage) {
  switch (stage) {
    case 'share':
      return t('To Push');
    case 'pull':
      return t('News on the Remote');
    case 'submit':
      return t('Ready to Submit');
    case 'running':
      return t('Queued or Running');
    case 'collect':
      return t('Finished, Not Collected');
    case 'waiting':
      return t('Waiting to Be Submitted');
    case 'elsewhere':
      return t('Submitted');
    case 'report':
      return t('Results to Read');
    case 'attention':
      return t('Needs Attention');
    case 'finished':
      return t('Done');
    default:
      return stage;
  }
}

/** @param {Experiment} row */
function experimentIcon(row) {
  /** @param {string} id @param {string} [color] */
  const icon = (id, color) =>
    new vscode.ThemeIcon(id, color ? new vscode.ThemeColor(color) : undefined);
  switch (row.stage) {
    case 'share':
      return icon('cloud-upload', 'charts.yellow');
    case 'pull':
      return icon('cloud-download', 'charts.blue');
    case 'submit':
      return icon('play-circle', 'charts.blue');
    case 'running':
      return /RUNNING/i.test(row.status) ? icon('sync~spin', 'charts.blue') : icon('clock');
    case 'collect':
      return icon('inbox', 'charts.blue');
    case 'waiting':
      return icon('clock');
    case 'elsewhere':
      return icon('server-process', 'charts.blue');
    case 'report':
      switch (model.succeeded(row.execution)) {
        case true:
          return icon('pass', 'testing.iconPassed');
        case false:
          return icon('error', 'testing.iconFailed');
        default:
          return icon('output');
      }
    case 'attention':
      return icon('warning', 'list.warningForeground');
    case 'reviewed':
      return icon('check');
    case 'closed':
      return icon('circle-slash');
    default:
      return icon('beaker');
  }
}

/** @param {vscode.Uri} uri */
async function exists(uri) {
  try {
    await vscode.workspace.fs.stat(uri);
    return true;
  } catch {
    return false;
  }
}

/** @param {vscode.Uri} directory */
async function filesIn(directory) {
  try {
    const entries = await vscode.workspace.fs.readDirectory(directory);
    return entries
      .filter(([, type]) => type & vscode.FileType.File)
      .map(([name]) => vscode.Uri.joinPath(directory, name))
      .sort((a, b) => a.path.localeCompare(b.path, undefined, { numeric: true }));
  } catch {
    return [];
  }
}

/**
 * What to show for an experiment when it is selected: its conclusion if there
 * is one, else what was measured, else what was asked.
 * @param {Repository} repository @param {string} id
 */
async function mainFile(repository, id) {
  for (const name of ['report.md', 'metrics.json']) {
    const uri = repository.uri('results', id, name);
    if (await exists(uri)) {
      return uri;
    }
  }
  return repository.requestUri(id);
}

/** @implements {vscode.TreeDataProvider<Node>} */
class ExperimentTree {
  constructor() {
    /** @type {Repository[]} */
    this.repositories = [];
    /** @type {vscode.EventEmitter<void>} */
    this.changed = new vscode.EventEmitter();
    this.onDidChangeTreeData = this.changed.event;
  }

  render() {
    this.changed.fire();
  }

  /** @param {Node} [node] @returns {Promise<Node[]>} */
  async getChildren(node) {
    if (!node) {
      return this.repositories.length === 1
        ? this.repositoryChildren(this.repositories[0])
        : this.repositories.map((repository) => ({ kind: 'repository', repository }));
    }
    switch (node.kind) {
      case 'repository':
        return this.repositoryChildren(node.repository);
      case 'group':
        return this.groupChildren(node);
      case 'experiment':
        return this.experimentChildren(node);
      case 'logs':
        return node.files.map((uri) => ({ kind: 'file', repository: node.repository, uri }));
      default:
        return [];
    }
  }

  /** @param {Repository} repository @returns {Node[]} */
  repositoryChildren(repository) {
    const overview = repository.overview;
    if (!overview) {
      return [];
    }
    /** @type {Node[]} */
    const nodes = [];
    if (overview.behind) {
      nodes.push({ kind: 'upstream', repository });
    }
    for (const [stage, rows] of model.groupByStage(overview.experiments)) {
      nodes.push({ kind: 'group', repository, stage, count: rows.length });
    }
    const finished = overview.reviewed + (overview.closed ?? 0) + (overview.collected ?? 0);
    if (finished) {
      nodes.push({ kind: 'group', repository, stage: 'finished', count: finished });
    }
    return nodes;
  }

  /** @param {GroupNode} node @returns {Promise<Node[]>} */
  async groupChildren({ repository, stage }) {
    const rows =
      stage === 'finished'
        ? await repository.loadFinished()
        : (repository.overview?.experiments ?? []).filter((row) => row.stage === stage);
    const names = model.displayNames(rows.map((row) => row.id));
    return rows.map((row) => ({
      kind: 'experiment',
      repository,
      row,
      name: names.get(row.id) ?? row.id,
    }));
  }

  /** @param {ExperimentNode} node @returns {Promise<Node[]>} */
  async experimentChildren({ repository, row }) {
    const results = repository.uri('results', row.id);
    const files = await filesIn(results);
    const logs = await filesIn(vscode.Uri.joinPath(results, 'logs'));
    /** @param {vscode.Uri} uri @returns {Node} */
    const file = (uri) => ({ kind: 'file', repository, uri });
    return [
      file(repository.requestUri(row.id)),
      ...files.map(file),
      ...(logs.length > LOGS_INLINE
        ? [/** @type {Node} */ ({ kind: 'logs', repository, files: logs })]
        : logs.map(file)),
    ];
  }

  /** @param {Node} node */
  getTreeItem(node) {
    const { Collapsed, Expanded } = vscode.TreeItemCollapsibleState;
    switch (node.kind) {
      case 'repository': {
        const item = new vscode.TreeItem(node.repository.folder.name, Expanded);
        item.id = node.repository.path;
        item.iconPath = new vscode.ThemeIcon('repo');
        item.description = node.repository.error.split('\n')[0];
        item.tooltip = node.repository.error || node.repository.path;
        return item;
      }
      case 'upstream': {
        const { upstream, behind = 0 } = node.repository.overview ?? {};
        const item = new vscode.TreeItem(
          behind === 1
            ? t('{0} has 1 new commit', upstream ?? '')
            : t('{0} has {1} new commits', upstream ?? '', behind),
        );
        item.contextValue = 'upstream';
        item.iconPath = new vscode.ThemeIcon('repo-pull', new vscode.ThemeColor('charts.blue'));
        item.tooltip = t('Pull to see what arrived.');
        item.command = { command: 'expctl.pull', title: '', arguments: [node] };
        return item;
      }
      case 'group': {
        const item = new vscode.TreeItem(
          stageLabel(node.stage),
          node.stage === 'finished' || node.count > LONG_GROUP ? Collapsed : Expanded,
        );
        item.id = `${node.repository.path}#${node.stage}`;
        item.contextValue = `group.${node.stage}`;
        item.description = String(node.count);
        return item;
      }
      case 'experiment':
        return this.experimentItem(node);
      case 'logs': {
        const item = new vscode.TreeItem('logs', Collapsed);
        item.iconPath = vscode.ThemeIcon.Folder;
        item.description = String(node.files.length);
        return item;
      }
      case 'file': {
        const item = new vscode.TreeItem(node.uri);
        item.iconPath = vscode.ThemeIcon.File;
        item.contextValue = 'file';
        item.command = { command: 'vscode.open', title: '', arguments: [node.uri] };
        return item;
      }
    }
  }

  /** @param {ExperimentNode} node */
  experimentItem(node) {
    const { row, repository } = node;
    const item = new vscode.TreeItem(node.name, vscode.TreeItemCollapsibleState.Collapsed);
    item.id = `${repository.path}#${row.stage}#${row.id}`;
    item.contextValue = `experiment.${row.stage}`;
    item.description = model.describe(row, Date.now(), t);
    item.iconPath = experimentIcon(row);
    item.accessibilityInformation = {
      label: `${node.name}, ${stageLabel(row.stage)}, ${item.description}`,
    };
    item.command = { command: 'expctl.open', title: '', arguments: [node] };
    return item;
  }

  /**
   * The question and decision rule are only read when somebody looks at them.
   * @param {vscode.TreeItem} item @param {Node} node
   */
  async resolveTreeItem(item, node) {
    if (node.kind !== 'experiment') {
      return item;
    }
    const { row, repository } = node;
    const tooltip = new vscode.MarkdownString();
    /** @param {string} heading @param {unknown} text */
    const section = (heading, text) => {
      if (typeof text === 'string' && text) {
        tooltip.appendMarkdown(`\n\n**${heading}**  \n${model.escapeMarkdown(text)}`);
      }
    };
    tooltip.appendMarkdown(
      `**${model.escapeMarkdown(row.title)}**\n\n${row.id} · ${model.escapeMarkdown(row.status)}`,
    );
    section(t('Next'), row.next);
    try {
      const request = await repository.json('show', row.id, '--json');
      section(t('Question'), request.question);
      section(t('Decision Rule'), request.decision_rule);
    } catch {
      // An unreadable request already says so in its status and title.
    }
    item.tooltip = tooltip;
    return item;
  }
}

module.exports = { ExperimentTree, mainFile, stageLabel };
