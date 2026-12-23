'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { changesFor, fieldsOf, readScript } = require('../lib/fields');
const model = require('../lib/model');
const records = require('../lib/records');

/** @type {import('../lib/model').Translate} */
const t = (message, ...args) => message.replace(/\{(\d)\}/g, (_, index) => String(args[index]));
const NOW = Date.parse('2026-12-22T12:00:00Z');

/** @param {string} id @param {string} stage @param {object} [facts] */
const row = (id, stage, facts = {}) => ({
  id: `20261201-${id}`,
  status: 'requested',
  title: id,
  stage,
  next: `next of ${id}`,
  ...facts,
});

test('experiments wait for the user or for somebody else, newest first', () => {
  const rows = ['share', 'new-stage', 'running', 'report', 'waiting'].map((stage, index) => ({
    ...row(stage, stage),
    id: `2026120${index + 1}-${stage}`,
  }));
  const { yours, progress } = model.groupExperiments(rows);
  assert.deepEqual(yours.map(({ stage }) => stage), ['report', 'new-stage', 'share']);
  assert.deepEqual(progress.map(({ stage }) => stage), ['waiting', 'running']);
});

test('the badge leaves out what others have to do', () => {
  const stages = ['share', 'pull', 'submit', 'collect', 'report', 'attention'];
  const others = ['running', 'waiting', 'elsewhere'];
  assert.equal(model.countYours([row('a', 'pull', { job_id: '1' })]), 0);
  assert.equal(model.countYours([row('a', 'pull', { job_id: '1', collected_at: '2026-12-22' })]), 1);
  assert.equal(model.countYours([...stages, ...others].map((stage) => row(stage, stage))), 6);
});

test('names drop the date only while they stay unique', () => {
  const names = model.displayNames(['20261201-lr', '20261202-lr', '20261202-probe']);
  assert.deepEqual([...names.values()], ['20261201-lr', '20261202-lr', 'probe']);
});

test('elapsed time matches what expctl prints', () => {
  const ago = (/** @type {number} */ minutes) =>
    model.elapsed(new Date(NOW - minutes * 60_000).toISOString(), NOW, t);
  assert.deepEqual([-5, 59, 60, 47 * 60, 72 * 60].map(ago), ['0 min', '59 min', '1 h', '47 h', '3 days']);
  assert.equal(model.elapsed(undefined, NOW, t), '');
  assert.equal(model.elapsed('soon', NOW, t), '');
});

test('a description says in words how far it is, who has it, and how long', () => {
  const facts = {
    status: 'submitted',
    submitted_by: 'george',
    job_id: '53115',
    submitted_at: '2026-12-22T09:00:00Z',
  };
  /** @param {string} stage @param {object} [more] */
  const describe = (stage, more) => model.describe(row('a', stage, more), NOW, t);
  assert.equal(describe('elsewhere', facts), 'Submitted by george · 3 h ago');
  assert.equal(describe('pull', facts), 'Submitted by george · 3 h ago');
  assert.equal(
    describe('pull', { ...facts, collected_at: '2026-12-22T11:30:00Z' }),
    'Results have arrived · 30 min ago',
  );
  assert.equal(describe('pull'), 'News on the remote');
  assert.equal(describe('running', { ...facts, status: 'RUNNING' }), 'Running · 3 h');
  assert.equal(describe('running', { ...facts, status: 'PENDING' }), 'Queued · 3 h');
  assert.equal(describe('waiting', { requested_at: '2026-12-21T22:00:00Z' }), 'Waits for the runner · 14 h');
  assert.equal(describe('collect', { status: 'TIMEOUT' }), 'Timed out · to be collected');
  assert.equal(
    describe('report', { execution: 'FAILED', collected_at: '2026-12-22T11:30:00Z' }),
    'Failed · 30 min ago',
  );
  assert.equal(
    describe('report', { execution: 'COMPLETED', collected_at: '2026-12-22T11:59:30Z' }),
    'Succeeded · just now',
  );
  assert.equal(describe('attention', { title: 'request is broken\nin two lines' }), 'request is broken');
  // An older expctl reports no facts.
  assert.deepEqual(['elsewhere', 'report', 'share'].map((stage) => describe(stage)), [
    ...['Submitted', 'Results are here', 'Not pushed yet'],
  ]);
  assert.equal(describe('new-stage'), 'next of a');
});

test('the end of a job is told in words', () => {
  const ends = ['COMPLETED', 'COMPLETED,FAILED', 'CANCELLED by 42', 'OUT_OF_MEMORY', 'FAILED,TIMEOUT', 'ODD', undefined];
  assert.deepEqual(ends.map((end) => model.outcome(end, t)), [
    ...['Succeeded', 'Partly failed', 'Cancelled', 'Out of memory', 'Failed', 'ODD', ''],
  ]);
});

test('a request that is not valid is told apart from a job that needs a look', () => {
  assert.equal(model.kindOf(row('a', 'attention', { next: 'expctl validate a' })), 'invalid');
  assert.equal(model.kindOf(row('a', 'attention', { next: 'expctl status a' })), 'attention');
  assert.equal(model.kindOf(row('a', 'report')), 'report');
});

test('the time a job took is shown as expctl shows it', () => {
  const ran = (/** @type {number} */ seconds) =>
    model.ran(
      row('a', 'report', {
        started_at: '2026-12-22T09:00:00+00:00',
        finished_at: new Date(Date.parse('2026-12-22T09:00:00Z') + seconds * 1000).toISOString(),
      }),
      t,
    );
  assert.deepEqual([0, 59, 60, 3600, 56160, 266400].map(ran), ['0 s', '59 s', '1 min', '1 h', '15 h 36 min', '3 days 2 h']);
  assert.equal(model.ran(row('a', 'report', { started_at: '2026-12-22T09:00:00Z' }), t), '');
});

test('a job without results that can be collected is for the user', () => {
  const facts = { job_id: '1', submitted_by: 'george', problem: 'no log files' };
  for (const stage of ['elsewhere', 'pull']) {
    const stuck = row('a', stage, facts);
    assert.equal(model.countYours([stuck]), 1);
    assert.equal(model.statusOf(stuck, NOW, t), 'Ended without results');
    const kinds = model.news([row('a', 'waiting')], [stuck]).map(({ kind }) => kind);
    assert.deepEqual(kinds, ['stuck']);
    assert.deepEqual(model.news([stuck], [stuck]), []);
  }
  assert.equal(model.isStuck(row('a', 'pull', { ...facts, collected_at: '2026-12-22' })), false);
  assert.equal(model.isStuck(row('a', 'collect', facts)), false);
});

test('success needs every task to have completed', () => {
  assert.equal(model.succeeded('COMPLETED'), true);
  assert.equal(model.succeeded('COMPLETED,FAILED'), false);
  assert.equal(model.succeeded('CANCELLED by 42'), false);
  assert.equal(model.succeeded('UNKNOWN'), undefined);
  assert.equal(model.succeeded(undefined), undefined);
});

test('news are the changes somebody else made, whether pulled or not', () => {
  const submitted = { job_id: '1' };
  const collected = { ...submitted, collected_at: '2026-12-22T11:30:00Z' };
  const before = [
    row('draft', 'share'),
    row('waiting', 'waiting'),
    row('job', 'elsewhere'),
    row('mine', 'running'),
    row('collected-here', 'collect'),
    row('behind', 'waiting'),
    row('results-behind', 'elsewhere'),
    row('same', 'report'),
  ];
  const after = [
    row('draft', 'waiting'),
    row('waiting', 'elsewhere'),
    row('job', 'report'),
    row('mine', 'collect'),
    row('collected-here', 'report'),
    row('behind', 'pull', submitted),
    row('results-behind', 'pull', collected),
    row('same', 'report'),
    // A colleague's own request and its result, first seen after a pull.
    row('theirs', 'report'),
  ];
  /** @param {ReturnType<typeof row>[]} from @param {ReturnType<typeof row>[]} to */
  const news = (from, to) => model.news(from, to).map(({ kind, rows }) => [kind, rows.map(({ title }) => title)]);
  assert.deepEqual(news(before, after), [
    ['submitted', ['waiting', 'behind']],
    ['finished', ['mine']],
    ['results', ['job', 'results-behind']],
  ]);
  assert.deepEqual(news(after, after), []);
  // Pulling brings nothing that was not told already.
  const pulled = after.map((item) =>
    item.stage === 'pull' ? { ...item, stage: 'collected_at' in item ? 'report' : 'elsewhere' } : item,
  );
  assert.deepEqual(news(after, pulled), []);
});

const REQUEST = `version = 1
question = "?"

[code]
commit = "abc"

[slurm]
# script = "commented"
script = "scripts/example.slurm"

[outputs]
log_glob = "x"
`;

test('problems are placed on the keys they are about', () => {
  const at = (/** @type {string} */ error) =>
    model.locateProblems(error, REQUEST, t).map(({ line }) => REQUEST.split('\n')[line]);
  assert.deepEqual(
    at(
      'request still has template placeholder values in question, slurm.script, ' +
        'outputs.metrics, notes.requirements; edit a.toml before validating',
    ),
    ['question = "?"', 'script = "scripts/example.slurm"', '[outputs]', 'version = 1'],
  );
  assert.deepEqual(at('invalid TOML in a.toml: Expected x (at line 5, column 3)'), ['commit = "abc"']);
  assert.deepEqual(at('code.commit must be a full commit'), ['commit = "abc"']);
  assert.deepEqual(at('request.version must be 1'), ['version = 1']);
  assert.deepEqual(at('something else entirely'), ['version = 1']);
});

test('text is shown as written in a tooltip', () => {
  assert.equal(model.escapeMarkdown('a_b *c* <d>\n  1. e'), 'a\\_b \\*c\\* \\<d\\>  \n1\\. e');
});

test('the usual next step comes first, and the menus offer the same actions', () => {
  const { contributes } = JSON.parse(
    fs.readFileSync(path.join(__dirname, '..', 'package.json'), 'utf8'),
  );
  const items = /** @type {{ command: string, when: string, group?: string }[]} */ (
    contributes.menus['view/item/context']
  );
  /** @param {string} when @param {string} context */
  const shown = (when, context) =>
    when.split(' || ').some((part) => {
      const [, equal, pattern] = /^viewItem (?:== (\S+)|=~ \/(.+)\/)$/.exec(part) ?? [];
      return equal ? equal === context : new RegExp(pattern).test(context);
    });
  const stages = ['share', 'pull', 'submit', 'running', 'collect', 'waiting', 'elsewhere', 'report'];
  for (const stage of [...stages, 'invalid', 'attention', 'reviewed', 'closed']) {
    const offered = items
      .filter(({ when }) => shown(when, `experiment.${stage}`))
      .map(({ command }) => command.replace('expctl.', ''));
    const actions = model.actionsFor(stage).filter((action) => action !== 'refresh');
    assert.deepEqual([...actions, 'copyId', 'openRequest'].sort(), offered.sort(), stage);
    const inline = items.find((item) => item.group === 'inline' && shown(item.when, `experiment.${stage}`));
    assert.ok(!inline || inline.command === `expctl.${actions[0]}`, stage);
  }
});

test('steps show how far an experiment is', () => {
  /** @param {string} stage @param {object} [facts] */
  const steps = (stage, facts) =>
    model.stepsOf(row('a', stage, facts)).map(({ state }) => state[0]).join('');
  assert.equal(steps('share'), 'cooo');
  assert.equal(steps('waiting'), 'dcoo');
  assert.equal(steps('elsewhere'), 'ddco');
  assert.equal(steps('pull', { job_id: '1', collected_at: '2026-12-22' }), 'ddco');
  assert.equal(steps('report'), 'dddc');
  assert.equal(steps('reviewed'), 'dddd');
  assert.equal(steps('attention', { next: 'expctl validate a' }), 'cooo');
  assert.equal(steps('attention', { job_id: '1' }), 'ddco');
  assert.equal(steps('closed', { job_id: '1' }), 'ddoo');
});

test('metrics of several experiments line up, the requested ones first', () => {
  const table = model.metricsTable(
    [
      { name: 'a', metrics: { 'a.out': { acc: 0.123456, loss: 2 } } },
      { name: 'b', metrics: { 'b.out': { loss: 1 }, broken: null } },
    ],
    ['loss', 'missing'],
  );
  assert.deepEqual(table.columns, [{ name: 'a', log: 'a.out' }, { name: 'b', log: 'b.out' }]);
  assert.deepEqual(
    table.rows.map(({ name, wanted, values }) => [name, wanted, ...values.map(model.formatMetric)]),
    [
      ['loss', true, '2', '1'],
      ['missing', true, '–', '–'],
      ['acc', false, '0.12346', '–'],
    ],
  );
  assert.equal(model.formatMetric(0.000012345678), '0.000012346');
});

test('the conclusion of a report is found when there is one', () => {
  const report = '# A\n\n## Metrics\n\nx\n\n## Conclusion\n\nKeep it.\n\n### Next\n\nMore.\n';
  assert.equal(model.conclusionOf(report), 'Keep it.\n\n### Next\n\nMore.');
  assert.equal(model.conclusionOf(`${report}\n## Later\n\ny`.replaceAll('\n', '\r\n')).split('\r\n')[0], 'Keep it.');
  assert.doesNotMatch(model.conclusionOf(`${report}\n## Later\n\ny`), /Later|y$/);
  assert.equal(model.conclusionOf('## 结论（初步）\n\n有效。'), '有效。');
  assert.equal(model.conclusionOf('## Conclusion\n\n<!-- Apply the decision\nrule. -->\n'), '');
  assert.equal(model.conclusionOf('# A\n\ntext'), '');
});

const SLURM = {
  title: 'Old',
  question: 'Q?',
  decision_rule: 'D.',
  slurm: { script: 'a.slurm', max_concurrent_nodes: 1, env: { LR: '1', EMPTY: '' } },
  outputs: { log_glob: 'logs/a-{job_id}.out', metrics: ['loss', 'acc'] },
  notes: { instructions: 'One\ntwo', other: { nested: 1 } },
};

test('a form turns into the changes that expctl has to make', () => {
  const fields = fieldsOf(SLURM);
  const values = Object.fromEntries(fields.map(({ name, value }) => [name, value]));
  assert.deepEqual(Object.keys(values), [
    ...['title', 'question', 'decision_rule', 'script', 'env.LR', 'env.EMPTY', 'max_concurrent_nodes'],
    ...['log_glob', 'metrics', 'notes.requirements', 'notes.instructions'],
  ]);
  assert.deepEqual(changesFor(fields, values), { set: [], unset: [] });
  const { 'env.EMPTY': _, ...rest } = values;
  assert.deepEqual(
    changesFor(fields, {
      ...rest,
      title: ' New = "x" ',
      'env.LR': '2',
      'env.SEED': '0',
      'env.NONE': '',
      max_concurrent_nodes: '',
      metrics: 'loss,\n acc  f1',
      'notes.requirements': 'x.pt\n\n y z.pt ',
      'notes.instructions': '',
    }),
    {
      set: [
        ...['title=New = "x"', 'env.LR=2', 'metrics=["loss","acc","f1"]'],
        ...['notes.requirements=["x.pt","y z.pt"]', 'env.SEED=0', 'env.NONE='],
      ],
      unset: ['env.EMPTY', 'max_concurrent_nodes', 'notes.instructions'],
    },
  );
});

test('a local request has arguments, and a template only shows examples', () => {
  const local = { ...SLURM, slurm: undefined, local: { script: 'a.py', args: ['--name', "it's 2"] } };
  const fields = fieldsOf(local, { template: true });
  const byName = new Map(fields.map((field) => [field.name, field]));
  assert.equal(byName.get('args')?.value, `--name 'it'"'"'s 2'`);
  assert.deepEqual(byName.get('title'), { name: 'title', kind: 'prose', value: '', placeholder: 'Old' });
  assert.equal(byName.get('gpus')?.value, '');
  const values = Object.fromEntries(fields.map(({ name, value }) => [name, value]));
  assert.deepEqual(changesFor(fields, { ...values, title: 'Old', args: '' }).set.slice(0, 2), [
    'question=',
    'decision_rule=',
  ]);
});

test('a job script tells its variables and its log files', () => {
  const script = `#!/bin/bash
#SBATCH -J cdlm-ar --nodes=1
#SBATCH -o logs/%x-%A_%a.out
LR=\${LR:-3e-4}; SEED=\${SEED-0} \${LR:-9} \${SLURM_GPUS:-8} \${A_STEP:-} \${OUT:-\${RUNS:-runs}/a}
`;
  assert.deepEqual(readScript(script, 'scripts/a.slurm'), {
    variables: [
      { name: 'LR', fallback: '3e-4' },
      { name: 'SEED', fallback: '0' },
      { name: 'A_STEP', fallback: '' },
      { name: 'OUT', fallback: '' },
      { name: 'RUNS', fallback: 'runs' },
    ],
    logGlob: 'logs/cdlm-ar-{job_id}_*.out',
  });
  const long = '#SBATCH --job-name=x\n#SBATCH --output="logs/%x-%j.out"\n';
  assert.equal(readScript(long, 'a.sh').logGlob, 'logs/x-{job_id}.out');
  assert.equal(readScript('#SBATCH -o %x_%N-%4j.log', 'b/a.sh').logGlob, 'a.sh_*-{job_id}.log');
  assert.equal(readScript('#SBATCH -o fixed.log', 'a.sh').logGlob, '');
});

test('files are sorted into what they record', () => {
  const status = [
    ...['?? expctl/requests/20261201-a.toml', ' M expctl/requests/20261201-b.toml'],
    ...[' D expctl/results/20261201-c/closed.json', '?? expctl/results/20261201-d/report.md'],
    ...['?? expctl/results/20261201-d/logs/x.out', '?? expctl/results/README', ' M train.py'],
  ].join('\0');
  const entries = records.entriesOf(records.changedPaths(`${status}\0`), 'expctl');
  assert.deepEqual(
    entries.map(({ kind, id }) => `${kind} ${id.slice(9)}`),
    ['request a', 'request b', 'closure c', 'report d', 'result d'],
  );
  assert.equal(records.commitMessage(entries), 'Request a, b; add results of d; report d; close c');
  assert.equal(
    records.summary(entries, t),
    '2 requests · results of 1 experiment · 1 report · 1 closed experiment',
  );
  const many = ['a', 'b', 'c', 'd'].map((name) => `expctl/results/20261201-${name}/report.md`);
  assert.equal(records.commitMessage(records.entriesOf(many, 'expctl')), 'Report 4 experiments');
  const [hint, command] = records.runnerCommands(['20261201-x', '20261201-y'], t).split('\n');
  assert.match(hint, /^# /);
  assert.equal(command, 'expctl run 20261201-x 20261201-y');
});

test('every text has a Chinese translation, and no translation is left over', () => {
  const root = path.join(__dirname, '..');
  const read = (/** @type {string} */ name) => fs.readFileSync(path.join(root, name), 'utf8');
  const sources = ['extension.js', ...fs.readdirSync(path.join(root, 'lib')).map((name) => `lib/${name}`)];
  const used = new Set();
  for (const source of sources) {
    for (const [, text] of read(source).matchAll(/\bt\(\s*'((?:[^'\\]|\\.)*)'/g)) {
      used.add(text.replaceAll("\\'", "'"));
    }
  }
  const translated = Object.keys(JSON.parse(read('l10n/bundle.l10n.zh-cn.json')));
  assert.deepEqual([...used].sort(), translated.sort());

  const english = JSON.parse(read('package.nls.json'));
  const chinese = JSON.parse(read('package.nls.zh-cn.json'));
  const named = [...read('package.json').matchAll(/%([\w.]+)%/g)].map(([, key]) => key);
  assert.deepEqual(Object.keys(chinese).sort(), Object.keys(english).sort());
  assert.deepEqual([...new Set(named)].sort(), Object.keys(english).sort());
});

test('every command in a menu exists and is implemented', () => {
  const root = path.join(__dirname, '..');
  const { contributes } = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
  const declared = contributes.commands.map((/** @type {{command: string}} */ item) => item.command);
  const source = fs.readFileSync(path.join(root, 'lib', 'commands.js'), 'utf8');
  const implemented = [...source.matchAll(/\b(?:register|onRepository|onExperiments?)\('(\w+)'/g)].map(
    ([, name]) => `expctl.${name}`,
  );
  assert.deepEqual(implemented.sort(), [...declared].sort());
  for (const items of Object.values(contributes.menus)) {
    for (const { command } of /** @type {{command: string}[]} */ (items)) {
      assert.ok(declared.includes(command), command);
    }
  }
});
