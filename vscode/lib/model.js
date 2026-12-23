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
 * @property {string} [started_at]
 * @property {string} [finished_at]
 * @property {string} [problem] why the results of an ended job could not be collected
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

/** Whether the runner's job ended, but without results that could be collected. @param {Experiment} row */
function isStuck(row) {
  return Boolean(row.problem) && ['elsewhere', 'pull'].includes(row.stage) && !row.collected_at;
}

/** Stages in which somebody else has to act, or nobody. */
const NOT_YOURS = new Set(['running', 'waiting', 'elsewhere']);

/**
 * Results on the remote are for the user, and so is a job that will not have
 * any; that a job was submitted is only good to know.
 * @param {Experiment} row
 */
function isYours(row) {
  if (isStuck(row)) {
    return true;
  }
  return !NOT_YOURS.has(row.stage) && !(row.stage === 'pull' && row.job_id && !row.collected_at);
}

/**
 * The stage, except that a request which is not valid is told apart from a job
 * whose state is unclear: the one is edited, the other looked into.
 * @param {Experiment} row
 */
function kindOf(row) {
  return row.stage === 'attention' && row.next.startsWith('expctl validate') ? 'invalid' : row.stage;
}

/**
 * What is waiting for the user, and what goes on without them, newest first.
 * @param {Experiment[]} experiments
 */
function groupExperiments(experiments) {
  const rows = [...experiments].sort((a, b) => (a.id < b.id ? 1 : -1));
  return {
    yours: rows.filter(isYours),
    progress: rows.filter((row) => !isYours(row)),
  };
}

/** @param {Experiment[]} experiments */
function countYours(experiments) {
  return experiments.filter(isYours).length;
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

/** @param {string | undefined} since @param {number} now @param {Translate} t */
function ago(since, now, t) {
  const time = elapsed(since, now, t);
  return time && (Date.parse(since ?? '') > now - 60_000 ? t('just now') : t('{0} ago', time));
}

/** How long the job ran, if that is on record. @param {Experiment} row @param {Translate} t */
function ran(row, t) {
  const seconds = (Date.parse(row.finished_at ?? '') - Date.parse(row.started_at ?? '')) / 1000;
  if (!(seconds >= 0)) {
    return '';
  }
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) {
    return minutes ? t('{0} min', minutes) : t('{0} s', Math.floor(seconds));
  }
  const hours = Math.floor(minutes / 60);
  /** @param {(string | false)[]} parts */
  const both = (...parts) => parts.filter(Boolean).join(' ');
  return hours < 48
    ? both(t('{0} h', hours), minutes % 60 > 0 && t('{0} min', minutes % 60))
    : both(t('{0} days', Math.floor(hours / 24)), hours % 24 > 0 && t('{0} h', hours % 24));
}

/** @param {(string | undefined)[]} parts */
function join(...parts) {
  return parts.filter(Boolean).join(' · ');
}

/**
 * How a job ended.
 * @param {string | undefined} execution what the scheduler calls it
 * @param {Translate} t
 */
function outcome(execution, t) {
  const good = succeeded(execution);
  if (good !== false) {
    return good ? t('Succeeded') : (execution ?? '');
  }
  const states = (execution ?? '').split(',').map((state) => state.trim());
  if (states.some((state) => /^(COMPLETED|MIXED)/.test(state))) {
    return t('Partly failed');
  }
  const [first] = states;
  if (states.every((state) => state === first)) {
    if (first.startsWith('CANCELLED')) {
      return t('Cancelled');
    }
    if (first === 'TIMEOUT') {
      return t('Timed out');
    }
    if (first === 'OUT_OF_MEMORY') {
      return t('Out of memory');
    }
  }
  return t('Failed');
}

/** @param {Experiment} row @param {number} now @param {Translate} t */
function submitted(row, now, t) {
  return join(
    row.submitted_by ? t('Submitted by {0}', row.submitted_by) : t('Submitted'),
    ago(row.submitted_at, now, t),
  );
}

/**
 * Where an experiment stands, in a few words.
 * @param {Experiment} row
 * @param {number} now
 * @param {Translate} t
 */
function statusOf(row, now, t) {
  if (isStuck(row)) {
    return t('Ended without results');
  }
  switch (kindOf(row)) {
    case 'share':
      return t('Not pushed yet');
    case 'pull':
      if (row.collected_at) {
        return join(t('Results have arrived'), ago(row.collected_at, now, t));
      }
      return row.job_id ? submitted(row, now, t) : t('News on the remote');
    case 'submit':
      return t('Ready to submit');
    case 'waiting':
      return join(t('Waits for the runner'), elapsed(row.requested_at, now, t));
    case 'running': {
      const state = /RUNNING/i.test(row.status)
        ? t('Running')
        : /PENDING/i.test(row.status)
          ? t('Queued')
          : t('Submitted');
      return join(state, elapsed(row.submitted_at, now, t));
    }
    case 'elsewhere':
      return submitted(row, now, t);
    case 'collect':
      return join(outcome(row.status, t), t('to be collected'));
    case 'report':
      return join(outcome(row.execution, t) || t('Results are here'), ago(row.collected_at, now, t));
    case 'invalid':
      return t('Not valid yet');
    case 'attention':
      return t('Needs attention');
    case 'reviewed':
      return t('Done');
    case 'closed':
      return t('Closed');
    default:
      return row.next;
  }
}

/**
 * The short text next to an experiment's name.
 * @param {Experiment} row
 * @param {number} now
 * @param {Translate} t
 */
function describe(row, now, t) {
  // The title of an invalid request is what is wrong with it.
  return ['attention', 'reviewed', 'closed'].includes(row.stage)
    ? row.title.split('\n')[0]
    : statusOf(row, now, t);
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

/** How much is known to have happened: 1 if a job was submitted, 2 if it has results. @param {Experiment} row */
function progressOf(row) {
  switch (row.stage) {
    case 'elsewhere':
      return 1;
    case 'pull':
      return row.collected_at ? 2 : 1;
    case 'report':
      return 2;
    default:
      return 0;
  }
}

/**
 * What happened between two overviews that is worth a notification. It makes
 * no difference whether it was pulled or is still on the remote.
 * @param {Experiment[]} before
 * @param {Experiment[]} after
 * @returns {{ kind: 'submitted' | 'finished' | 'results' | 'stuck', rows: Experiment[] }[]}
 */
function news(before, after) {
  const known = new Map(before.map((row) => [row.id, row]));
  /** @param {(row: Experiment, from: Experiment) => boolean} happened */
  const rows = (happened) =>
    after.filter((row) => {
      const from = known.get(row.id);
      return from !== undefined && happened(row, from);
    });
  /** @param {number} progress */
  const reached = (progress) =>
    rows(
      (row, from) =>
        progressOf(row) === progress &&
        progressOf(from) < progress &&
        // Somebody who runs it on this machine knows about it.
        !['collect', 'running'].includes(from.stage),
    );
  return [
    { kind: /** @type {const} */ ('submitted'), rows: reached(1).filter((row) => !isStuck(row)) },
    {
      kind: /** @type {const} */ ('finished'),
      rows: rows((row, from) => row.stage === 'collect' && from.stage === 'running'),
    },
    { kind: /** @type {const} */ ('results'), rows: reached(2) },
    { kind: /** @type {const} */ ('stuck'), rows: rows((row, from) => isStuck(row) && !isStuck(from)) },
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
 * What can be done with an experiment, the usual next step first. These are
 * names of commands; the menus in package.json offer the same ones.
 * @param {string} kind
 * @returns {string[]}
 */
function actionsFor(kind) {
  switch (kind) {
    case 'share':
      return ['share', 'edit', 'pin', 'newFrom', 'close'];
    case 'pull':
      return ['pull', 'newFrom'];
    case 'submit':
      return ['submit', 'edit', 'pin', 'newFrom', 'close'];
    case 'waiting':
      return ['copyCommands', 'edit', 'pin', 'newFrom', 'close'];
    case 'running':
      return ['followLogs', 'newFrom'];
    case 'elsewhere':
      return ['refresh', 'newFrom', 'rerun', 'close'];
    case 'collect':
      return ['collect', 'newFrom', 'rerun', 'close'];
    case 'report':
      return ['report', 'newFrom', 'rerun', 'editReport', 'close'];
    case 'invalid':
      return ['edit', 'pin', 'newFrom', 'close'];
    case 'attention':
      return ['next', 'newFrom', 'close'];
    case 'reviewed':
      return ['newFrom', 'editReport', 'rerun'];
    case 'closed':
      return ['reopen', 'newFrom'];
    default:
      return ['newFrom'];
  }
}

/**
 * How far an experiment is on its way from request to report.
 * @param {Experiment} row
 * @returns {{ name: 'push' | 'job' | 'results' | 'report', state: 'done' | 'current' | 'open' }[]}
 */
function stepsOf(row) {
  /** The step that is next, by stage. @type {Record<string, number>} */
  const position = {
    share: 0,
    submit: 1,
    waiting: 1,
    running: 2,
    elsewhere: 2,
    collect: 2,
    report: 3,
    reviewed: 4,
  };
  // News on the remote is as far as its receipt says, but has to be pulled.
  const current =
    position[row.stage] ?? (row.collected_at ? (row.stage === 'pull' ? 2 : 3) : row.job_id ? 2 : kindOf(row) === 'invalid' ? 0 : 1);
  return /** @type {const} */ (['push', 'job', 'results', 'report']).map((name, index) => ({
    name,
    state: index < current ? 'done' : index === current && row.stage !== 'closed' ? 'current' : 'open',
  }));
}

/**
 * Metrics of one or more experiments side by side, one column for each log.
 * @param {{ name: string, metrics: Record<string, unknown> }[]} experiments
 * @param {string[]} wanted the metrics that the request asks for, shown first
 */
function metricsTable(experiments, wanted) {
  const columns = experiments.flatMap(({ name, metrics }) =>
    Object.entries(metrics)
      .filter(([, values]) => values !== null && typeof values === 'object')
      .map(([log, values]) => ({
        name,
        log,
        values: /** @type {Record<string, unknown>} */ (values),
      })),
  );
  const names = new Set([...wanted, ...columns.flatMap(({ values }) => Object.keys(values))]);
  return {
    columns: columns.map(({ name, log }) => ({ name, log })),
    rows: [...names].map((name) => ({
      name,
      wanted: wanted.includes(name),
      values: columns.map(({ values }) => values[name]),
    })),
  };
}

/**
 * The section of a report that says what follows, or nothing while it is empty.
 * @param {string} report
 */
function conclusionOf(report) {
  const [, text = ''] = /^## (?:Conclusion|结论)[^\n]*\n([^]*?)(?=^## |(?![^]))/m.exec(report) ?? [];
  return text.replace(/<!--[^]*?-->/g, '').trim();
}

/** A number with the digits that matter in a comparison. @param {unknown} value */
function formatMetric(value) {
  if (value === undefined || value === null) {
    return '–';
  }
  return typeof value === 'number' && !Number.isInteger(value)
    ? String(Number(value.toPrecision(5)))
    : String(value);
}

module.exports = {
  actionsFor,
  ago,
  conclusionOf,
  countYours,
  describe,
  displayNames,
  elapsed,
  escapeMarkdown,
  findKey,
  formatMetric,
  groupExperiments,
  isStuck,
  kindOf,
  locateProblems,
  metricsTable,
  news,
  outcome,
  ran,
  shortName,
  statusOf,
  stepsOf,
  succeeded,
};
