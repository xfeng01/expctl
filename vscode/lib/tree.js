'use strict';

const vscode = require('vscode');
const model = require('./model');
const { summary } = require('./records');

const { t } = vscode.l10n;

/**
 * @typedef {import('./repository').Repository} Repository
 * @typedef {import('./model').Experiment} Experiment
 * @typedef {'yours' | 'progress' | 'finished'} Group
 *
 * @typedef {{ kind: 'repository', repository: Repository }} RepositoryNode
 * @typedef {{ kind: 'outbox' | 'upstream', repository: Repository }} ActionNode a row that does something
 * @typedef {{ kind: 'batch', repository: Repository, stage: 'submit' | 'collect', rows: Experiment[] }} BatchNode the same for several experiments
 * @typedef {{ kind: 'group', repository: Repository, group: Group, rows: Experiment[], count: number }} GroupNode
 * @typedef {{ kind: 'experiment', repository: Repository, row: Experiment, name: string }} ExperimentNode
 * @typedef {{ kind: 'more', repository: Repository, group: Group, count: number }} MoreNode
 * @typedef {RepositoryNode | ActionNode | BatchNode | GroupNode | ExperimentNode | MoreNode} Node
 */

/** More rows than this are shown on request, so that they do not bury the next group. */
const ROWS = 12;

/** @param {Experiment} row */
function experimentIcon(row) {
  /** @param {string} id @param {string} [color] */
  const icon = (id, color) =>
    new vscode.ThemeIcon(id, color ? new vscode.ThemeColor(color) : undefined);
  if (model.isStuck(row)) {
    return icon('warning', 'list.warningForeground');
  }
  switch (row.stage) {
    case 'share':
      return icon('cloud-upload', 'charts.yellow');
    case 'pull':
      return row.job_id && !row.collected_at
        ? icon('server-process', 'charts.blue')
        : icon('cloud-download', 'charts.blue');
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

/** @implements {vscode.TreeDataProvider<Node>} */
class ExperimentTree {
  constructor() {
    /** @type {Repository[]} */
    this.repositories = [];
    /** Groups that show all of their rows. @type {Set<string>} */
    this.unfolded = new Set();
    /** @type {vscode.EventEmitter<void>} */
    this.changed = new vscode.EventEmitter();
    this.onDidChangeTreeData = this.changed.event;
  }

  render() {
    this.changed.fire();
  }

  /** @param {MoreNode} node */
  showAll({ repository, group }) {
    this.unfolded.add(`${repository.path}#${group}`);
    this.render();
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
    const { experiments } = overview;
    const { changed, committed } = repository.outbox;
    const finished = overview.reviewed + (overview.closed ?? 0) + (overview.collected ?? 0);
    /** @type {Node[]} */
    const nodes = [];
    if (changed.length || committed.length) {
      nodes.push({ kind: 'outbox', repository });
    }
    if (overview.behind) {
      nodes.push({ kind: 'upstream', repository });
    }
    for (const stage of /** @type {const} */ (['submit', 'collect'])) {
      const rows = experiments.filter((row) => row.stage === stage);
      if (rows.length > 1) {
        nodes.push({ kind: 'batch', repository, stage, rows });
      }
    }
    for (const [group, rows] of Object.entries(model.groupExperiments(experiments))) {
      if (rows.length) {
        nodes.push({ kind: 'group', repository, group: /** @type {Group} */ (group), rows, count: rows.length });
      }
    }
    if (finished) {
      nodes.push({ kind: 'group', repository, group: 'finished', rows: [], count: finished });
    }
    return nodes;
  }

  /** @param {GroupNode} node @returns {Promise<Node[]>} */
  async groupChildren({ repository, group, rows: known }) {
    const rows = group === 'finished' ? await repository.loadFinished() : known;
    const names = model.displayNames(rows.map((row) => row.id));
    /** @type {Node[]} */
    const nodes = rows.map((row) => ({
      kind: 'experiment',
      repository,
      row,
      name: names.get(row.id) ?? row.id,
    }));
    // One more row would take as much space as saying that there is one.
    if (group === 'finished' || rows.length <= ROWS + 1 || this.unfolded.has(`${repository.path}#${group}`)) {
      return nodes;
    }
    return [...nodes.slice(0, ROWS), { kind: 'more', repository, group, count: rows.length - ROWS }];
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
      case 'outbox': {
        const { changed, committed } = node.repository.outbox;
        const item = new vscode.TreeItem(
          t('Push {0}', summary([...changed, ...committed], t)),
        );
        item.iconPath = new vscode.ThemeIcon('cloud-upload', new vscode.ThemeColor('charts.yellow'));
        item.tooltip = [...changed, ...committed].map(({ path }) => path).join('\n');
        item.command = { command: 'expctl.share', title: '', arguments: [node] };
        return item;
      }
      case 'upstream': {
        const { upstream, behind = 0 } = node.repository.overview ?? {};
        const item = new vscode.TreeItem(
          behind === 1 ? t('Pull 1 new commit') : t('Pull {0} new commits', behind),
        );
        item.iconPath = new vscode.ThemeIcon('cloud-download', new vscode.ThemeColor('charts.blue'));
        item.tooltip = upstream ?? '';
        item.command = { command: 'expctl.pull', title: '', arguments: [node] };
        return item;
      }
      case 'batch': {
        const { stage, rows } = node;
        const submit = stage === 'submit';
        const item = new vscode.TreeItem(
          submit
            ? t('Submit {0} requests', rows.length)
            : t('Collect the results of {0} jobs', rows.length),
        );
        item.iconPath = new vscode.ThemeIcon(submit ? 'play' : 'inbox', new vscode.ThemeColor('charts.blue'));
        item.tooltip = rows.map((row) => row.id).join('\n');
        item.command = { command: `expctl.${stage}`, title: '', arguments: [node] };
        return item;
      }
      case 'group': {
        const { repository, group, rows, count } = node;
        const label =
          group === 'yours' ? t('Your Turn') : group === 'progress' ? t('In Progress') : t('Done');
        const item = new vscode.TreeItem(label, group === 'finished' ? Collapsed : Expanded);
        item.id = `${repository.path}#${group}`;
        item.contextValue = rows.some((row) => row.stage === 'waiting') ? 'group.waiting' : 'group';
        item.description = String(count);
        return item;
      }
      case 'experiment':
        return this.experimentItem(node);
      case 'more': {
        const item = new vscode.TreeItem(t('Show {0} more', node.count));
        item.iconPath = new vscode.ThemeIcon('ellipsis');
        item.command = { command: 'expctl.showAll', title: '', arguments: [node] };
        return item;
      }
    }
  }

  /** @param {ExperimentNode} node */
  experimentItem(node) {
    const { row, repository } = node;
    const item = new vscode.TreeItem(node.name);
    item.id = `${repository.path}#${row.id}`;
    item.contextValue = `experiment.${model.kindOf(row)}`;
    item.description = model.describe(row, Date.now(), t);
    item.iconPath = experimentIcon(row);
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
        const short = text.length > 400 ? `${text.slice(0, 400)}…` : text;
        tooltip.appendMarkdown(`\n\n**${heading}**  \n${model.escapeMarkdown(short)}`);
      }
    };
    tooltip.appendMarkdown(
      `**${model.escapeMarkdown(row.title)}**\n\n${row.id} · ${model.escapeMarkdown(
        model.statusOf(row, Date.now(), t),
      )}`,
    );
    try {
      const request = await repository.request(row.id);
      section(t('Question'), request.question);
      section(t('Decision Rule'), request.decision_rule);
    } catch {
      // An unreadable request already says so in its title.
    }
    item.tooltip = tooltip;
    return item;
  }
}

module.exports = { ExperimentTree };
