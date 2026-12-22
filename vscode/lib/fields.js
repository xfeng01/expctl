'use strict';

// Between a request and the inputs of a form. Plain data in, plain data out.

/**
 * One setting of a request. `name` is what `expctl set` calls it.
 * @typedef {'line' | 'prose' | 'words' | 'lines' | 'args' | 'number'} Kind
 * @typedef {{ name: string, kind: Kind, value: string, placeholder?: string }} Field
 */

/** What the template only has to show what belongs there. */
const EXAMPLES = new Set([
  'title',
  'question',
  'decision_rule',
  'script',
  'log_glob',
  'metrics',
  'notes.requirements',
]);

/** @param {string[]} words */
function shellJoin(words) {
  return words
    .map((word) => (/^[\w@%+=:,./-]+$/.test(word) ? word : `'${word.replaceAll("'", `'"'"'`)}'`))
    .join(' ');
}

/**
 * The settings of a request in the order a form shows them.
 * @param {any} request what `expctl show` prints
 * @param {{ template?: boolean }} [options]
 * @returns {Field[]}
 */
function fieldsOf(request, { template = false } = {}) {
  const local = Boolean(request.local);
  const run = (local ? request.local : request.slurm) ?? {};
  const outputs = request.outputs ?? {};
  /** @param {unknown} value */
  const text = (value) => (value === undefined ? '' : String(value));
  /** @type {Field[]} */
  const fields = [
    { name: 'title', kind: 'prose', value: text(request.title) },
    { name: 'question', kind: 'prose', value: text(request.question) },
    { name: 'decision_rule', kind: 'prose', value: text(request.decision_rule) },
    { name: 'script', kind: 'line', value: text(run.script) },
  ];
  if (local) {
    fields.push({ name: 'args', kind: 'args', value: shellJoin(run.args ?? []) });
  }
  for (const [name, value] of Object.entries(run.env ?? {})) {
    fields.push({ name: `env.${name}`, kind: 'line', value: text(value) });
  }
  fields.push(
    local
      ? { name: 'gpus', kind: 'number', value: text(run.gpus) }
      : { name: 'max_concurrent_nodes', kind: 'number', value: text(run.max_concurrent_nodes) },
    { name: 'log_glob', kind: 'line', value: text(outputs.log_glob) },
    { name: 'metrics', kind: 'words', value: (outputs.metrics ?? []).join(' ') },
  );
  for (const [name, value] of Object.entries({ requirements: [], ...request.notes })) {
    if (typeof value === 'string') {
      fields.push({ name: `notes.${name}`, kind: 'prose', value });
    } else if (Array.isArray(value) && value.every((item) => typeof item === 'string')) {
      fields.push({ name: `notes.${name}`, kind: 'lines', value: value.join('\n') });
    }
  }
  return template
    ? fields.map((field) =>
        EXAMPLES.has(field.name) ? { ...field, value: '', placeholder: field.value } : field,
      )
    : fields;
}

/** @param {Kind} kind @param {string} text */
function normalize(kind, text) {
  switch (kind) {
    case 'words':
      return text.split(/[\s,]+/).filter(Boolean).join(' ');
    case 'lines':
      return text.split('\n').map((line) => line.trim()).filter(Boolean).join('\n');
    default:
      return text.trim();
  }
}

/** Settings without a value are left out, except where nothing is a value too. */
const KEEPS_EMPTY = /^(env\.|title$|question$|decision_rule$|script$|log_glob$|metrics$)/;

/**
 * What `expctl` has to change to turn the request into what a form says.
 * @param {Field[]} fields what the request had
 * @param {Record<string, string>} values what the form has; a missing one was removed
 * @returns {{ set: string[], unset: string[] }}
 */
function changesFor(fields, values) {
  /** @type {string[]} */
  const set = [];
  /** @type {string[]} */
  const unset = [];
  const before = new Map(fields.map((field) => [field.name, field]));
  for (const name of new Set([...before.keys(), ...Object.keys(values)])) {
    const field = before.get(name);
    const kind = field?.kind ?? 'line';
    const old = field && normalize(kind, field.placeholder ?? field.value);
    const now = name in values ? normalize(kind, values[name]) : undefined;
    if (now === old) {
      continue;
    }
    if (now === undefined || (now === '' && !KEEPS_EMPTY.test(name))) {
      unset.push(name);
    } else if (kind === 'words' || kind === 'lines') {
      set.push(`${name}=${JSON.stringify(now.split(kind === 'words' ? ' ' : '\n').filter(Boolean))}`);
    } else {
      set.push(`${name}=${now}`);
    }
  }
  return { set, unset };
}

/**
 * What a job script tells about the requests that run it: the variables it
 * reads, with their defaults, and where it logs.
 * @param {string} text
 * @param {string} script its path
 * @returns {{ variables: { name: string, fallback: string }[], logGlob: string }}
 */
function readScript(text, script) {
  /** @type {Map<string, string>} */
  const variables = new Map();
  for (const [, name, fallback = ''] of text.matchAll(/\$\{([A-Z_][A-Z0-9_]*):?-(?:([^{}]*)\})?/g)) {
    if (!variables.has(name) && !name.startsWith('SLURM_')) {
      variables.set(name, fallback);
    }
  }
  /** @param {string} long @param {string} short */
  const option = (long, short) =>
    new RegExp(`^#SBATCH\\s+(?:.*\\s)?(?:--${long}[=\\s]\\s*|-${short}\\s*)["']?([^\\s"']+)`, 'm').exec(text)?.[1];
  const job = option('job-name', 'J') ?? script.split('/').pop() ?? '';
  const logGlob = (option('output', 'o') ?? '')
    .replaceAll('%x', job)
    .replace(/%\d*[jA]/, '{job_id}')
    .replace(/%\d*[a-zA-Z]/g, '*');
  return {
    variables: [...variables].map(([name, fallback]) => ({ name, fallback })),
    logGlob: logGlob.includes('{job_id}') ? logGlob : '',
  };
}

module.exports = { changesFor, fieldsOf, readScript };
