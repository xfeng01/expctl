'use strict';

// What the files below requests/ and results/ record. Plain data in, plain
// data out.

const { shortName } = require('./model');

/**
 * @typedef {'request' | 'report' | 'closure' | 'result'} Kind
 * @typedef {{ kind: Kind, id: string, path: string }} Entry a file that the remote lacks
 */

/**
 * @param {string[]} paths relative to the repository, with forward slashes
 * @param {string} root the directory with requests and results
 * @returns {Entry[]}
 */
function entriesOf(paths, root) {
  return paths.flatMap((path) => {
    const inside = path.startsWith(`${root}/`) ? path.slice(root.length + 1) : '';
    const [, request] = /^requests\/([^/]+)\.toml$/.exec(inside) ?? [];
    const [, id, file] = /^results\/([^/]+)\/(.+)$/.exec(inside) ?? [];
    /** @type {Kind} */
    const kind = request
      ? 'request'
      : file === 'report.md'
        ? 'report'
        : file === 'closed.json'
          ? 'closure'
          : 'result';
    return request || id ? [{ kind, id: request ?? id, path }] : [];
  });
}

/**
 * The paths in `git status --porcelain -z --no-renames`.
 * @param {string} output
 */
function changedPaths(output) {
  return output.split('\0').filter(Boolean).map((entry) => entry.slice(3));
}

/** @param {Entry[]} entries @param {Kind} kind the experiments with such files */
function idsOf(entries, kind) {
  return [...new Set(entries.filter((entry) => entry.kind === kind).map(({ id }) => id))];
}

/**
 * A commit message, which names a few experiments and counts many.
 * @param {Entry[]} entries
 */
function commitMessage(entries) {
  /** @param {string} verb @param {Kind} kind */
  const part = (verb, kind) => {
    const ids = idsOf(entries, kind);
    const names = ids.length > 3 ? `${ids.length} experiments` : ids.map(shortName).join(', ');
    return ids.length ? [`${verb} ${names}`] : [];
  };
  const parts = [
    ...part('request', 'request'),
    ...part('add results of', 'result'),
    ...part('report', 'report'),
    ...part('close', 'closure'),
  ].join('; ');
  return parts.charAt(0).toUpperCase() + parts.slice(1);
}

/**
 * What there is to push, in a few words.
 * @param {Entry[]} entries
 * @param {import('./model').Translate} t
 */
function summary(entries, t) {
  const [requests, results, reports, closures] = /** @type {Kind[]} */ ([
    'request',
    'result',
    'report',
    'closure',
  ]).map((kind) => idsOf(entries, kind).length);
  return [
    requests && (requests === 1 ? t('1 request') : t('{0} requests', requests)),
    results && (results === 1 ? t('results of 1 experiment') : t('results of {0} experiments', results)),
    reports && (reports === 1 ? t('1 report') : t('{0} reports', reports)),
    closures && (closures === 1 ? t('1 closed experiment') : t('{0} closed experiments', closures)),
  ]
    .filter(Boolean)
    .join(' · ');
}

/**
 * All that the person who runs these requests has to do, ready to paste.
 * @param {string[]} ids
 * @param {import('./model').Translate} t
 */
function runnerCommands(ids, t) {
  return [
    `# ${t('In the repository, for example in tmux. Needs expctl 0.17: uv tool upgrade expctl')}`,
    `expctl run ${ids.join(' ')}`,
  ].join('\n');
}

module.exports = { changedPaths, commitMessage, entriesOf, idsOf, runnerCommands, summary };
