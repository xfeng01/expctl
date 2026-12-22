'use strict';

// Plain data in, plain data out: everything here can be tested without VS Code.

/**
 * One row of the JSON that a bare `expctl` prints. Facts that are not on
 * record, or that an older expctl does not report, are missing.
 * @typedef {object} Experiment
 * @property {string} id
 * @property {string} status
 * @property {string} title
 * @property {string} stage
 * @property {string} next
 * @property {string} [requested_at]
 * @property {string} [job_id]
 * @property {string} [submitted_by]
 * @property {string} [submitted_at]
 * @property {string} [host]
 * @property {string} [collected_at]
 * @property {string} [execution]
 *
 * @typedef {object} Overview
 * @property {Experiment[]} experiments
 * @property {number} reviewed
 * @property {number} closed
 * @property {number} collected
 * @property {string | null} [upstream]
 * @property {number} [behind]
 * @property {string} [root]
 *
 * @typedef {(message: string, ...args: (string | number)[]) => string} Translate
 */

/** Stages in which somebody else has to act, or nobody. */
const NOT_YOURS = new Set(['running', 'waiting', 'elsewhere']);

/**
 * Group rows by stage, in the order expctl lists them.
 * @param {Experiment[]} experiments
 */
function groupByStage(experiments) {
  /** @type {Map<string, Experiment[]>} */
  const groups = new Map();
  for (const row of experiments) {
    groups.set(row.stage, [...(groups.get(row.stage) ?? []), row]);
  }
  return groups;
}

/** @param {Experiment[]} experiments */
function countYours(experiments) {
  return experiments.filter((row) => !NOT_YOURS.has(row.stage)).length;
}

/** @param {string} id */
function shortName(id) {
  return id.replace(/^\d{8}-/, '');
}

/**
 * Names for display: without the date unless two of them would look the same.
 * @param {string[]} ids
 */
function displayNames(ids) {
  /** @type {Map<string, number>} */
  const seen = new Map();
  for (const id of ids) {
    seen.set(shortName(id), (seen.get(shortName(id)) ?? 0) + 1);
  }
  return new Map(
    ids.map((id) => [id, seen.get(shortName(id)) === 1 ? shortName(id) : id]),
  );
}

/**
 * @param {string | undefined} since ISO time
 * @param {number} now
 * @param {Translate} t
 */
function elapsed(since, now, t) {
  const start = Date.parse(since ?? '');
  if (Number.isNaN(start)) {
    return '';
  }
  const minutes = Math.max(0, Math.floor((now - start) / 60_000));
  if (minutes < 60) {
    return t('{0} min', minutes);
  }
  const hours = Math.floor(minutes / 60);
  return hours < 48 ? t('{0} h', hours) : t('{0} days', Math.floor(hours / 24));
}

/**
 * The short text next to an experiment's name. Its group already says which
 * stage it is in, so this only adds who, which job, how it ended, and how long.
 * @param {Experiment} row
 * @param {number} now
 * @param {Translate} t
 */
function describe(row, now, t) {
  const job = row.job_id ? t('job {0}', row.job_id) : '';
  /** @type {(string | undefined)[]} */
  let parts = [];
  switch (row.stage) {
    case 'submit':
    case 'waiting':
      parts = [elapsed(row.requested_at, now, t)];
      break;
    case 'running':
      // Job IDs can be long, so they come last.
      parts = [row.status, elapsed(row.submitted_at, now, t), job];
      break;
    case 'elsewhere':
      parts = [row.submitted_by, elapsed(row.submitted_at, now, t), job];
      break;
    case 'collect':
      parts = [row.status, job];
      break;
    case 'report':
      parts = [row.execution, elapsed(row.collected_at, now, t)];
      break;
    case 'share':
    case 'pull':
    case 'attention':
    case 'reviewed':
    case 'closed':
      // The title of an invalid request is what is wrong with it.
      return row.title.split('\n')[0];
  }
  return parts.filter(Boolean).join(' · ') || row.next;
}

/**
 * Whether a job ended well; undefined while that is unknown or undecided.
 * @param {string | undefined} execution
 */
function succeeded(execution) {
  const states = (execution ?? '').split(',').map((state) => state.trim());
  if (states.every((state) => state === 'COMPLETED')) {
    return true;
  }
  const failed = /^(FAILED|CANCELLED|TIMEOUT|OUT_OF_MEMORY|NODE_FAIL|BOOT_FAIL|DEADLINE|PREEMPTED|MIXED)/;
  return states.some((state) => failed.test(state)) ? false : undefined;
}

/**
 * What happened between two overviews that is worth a notification.
 * @param {Experiment[]} before
 * @param {Experiment[]} after
 * @returns {{ kind: 'upstream' | 'submitted' | 'finished' | 'results', rows: Experiment[] }[]}
 */
function news(before, after) {
  const stages = new Map(before.map((row) => [row.id, row.stage]));
  /** @param {string} stage @param {(from: string | undefined) => boolean} arrived */
  const entered = (stage, arrived) =>
    after.filter((row) => {
      const from = stages.get(row.id);
      return row.stage === stage && from !== stage && arrived(from);
    });
  /** @param {string | undefined} from */
  const wasOpen = (from) => from !== undefined;
  return [
    { kind: /** @type {const} */ ('upstream'), rows: entered('pull', () => true) },
    { kind: /** @type {const} */ ('submitted'), rows: entered('elsewhere', wasOpen) },
    {
      kind: /** @type {const} */ ('finished'),
      rows: entered('collect', (from) => from === 'running'),
    },
    {
      // Somebody who collects on this machine knows about it.
      kind: /** @type {const} */ ('results'),
      rows: entered('report', (from) => wasOpen(from) && from !== 'collect' && from !== 'running'),
    },
  ].filter(({ rows }) => rows.length > 0);
}

/**
 * The line a TOML key such as `slurm.script` is on. A missing key gives the
 * line of its table, and a missing table gives undefined.
 * @param {string[]} lines
 * @param {string} key
 */
function findKey(lines, key) {
  const parts = key.split('.');
  const name = parts.pop() ?? '';
  const table = parts.join('.');
  let current = '';
  /** @type {number | undefined} */
  let header;
  for (const [index, line] of lines.entries()) {
    const section = /^\s*\[([^\][]+)\]/.exec(line);
    if (section) {
      current = section[1].trim();
      if (current === table) {
        header = index;
      }
    } else if (current === table && line.split('=')[0].trim() === name) {
      return index;
    }
  }
  return header;
}

/**
 * Turn an `expctl validate` error into problems at the lines it is about.
 * @param {string} error
 * @param {string} text the request file
 * @param {Translate} t
 * @returns {{ line: number, message: string }[]}
 */
function locateProblems(error, text, t) {
  const lines = text.split(/\r?\n/);
  const syntax = /\(at line (\d+), column \d+\)/.exec(error);
  if (syntax) {
    return [{ line: Math.min(Number(syntax[1]), lines.length) - 1, message: error }];
  }
  const placeholders = /placeholder values in ([\w., ]+);/.exec(error);
  if (placeholders) {
    return placeholders[1].split(', ').map((key) => ({
      line: findKey(lines, key) ?? 0,
      message: t('{0} still has the value from the template.', key),
    }));
  }
  for (const [mention] of error.matchAll(/\b[a-z_]+(?:\.[a-z_]+)*\b/g)) {
    // An ordinary word only counts when it is a key that TOML text would have.
    const line = findKey(lines, mention.replace(/^request\./, ''));
    if (line !== undefined) {
      return [{ line, message: error }];
    }
  }
  return [{ line: 0, message: error }];
}

/**
 * Text as Markdown that shows it unchanged. Unlike `appendText` of VS Code,
 * this keeps the spaces, so that long lines can wrap.
 * @param {string} text
 */
function escapeMarkdown(text) {
  return text
    .trim()
    .replace(/[\\`*_{}[\]()#+\-.!<>~|&]/g, '\\$&')
    .replace(/\s*\n\s*/g, '  \n');
}

/**
 * The commit message for new or changed requests.
 * @param {string[]} ids
 */
function requestMessage(ids) {
  return ids.length > 3
    ? `Request ${ids.length} experiments`
    : `Request ${ids.map(shortName).join(', ')}`;
}

module.exports = {
  countYours,
  describe,
  displayNames,
  elapsed,
  escapeMarkdown,
  findKey,
  groupByStage,
  locateProblems,
  news,
  requestMessage,
  shortName,
  succeeded,
};
