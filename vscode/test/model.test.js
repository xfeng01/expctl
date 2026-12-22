'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const model = require('../lib/model');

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

test('groups keep the order in which expctl lists stages, known or not', () => {
  const groups = model.groupByStage([row('a', 'share'), row('b', 'new-stage'), row('c', 'share')]);
  assert.deepEqual([...groups.keys()], ['share', 'new-stage']);
  assert.deepEqual(groups.get('share')?.map(({ title }) => title), ['a', 'c']);
});

test('the badge leaves out what others have to do', () => {
  const stages = ['share', 'pull', 'submit', 'collect', 'report', 'attention'];
  const others = ['running', 'waiting', 'elsewhere'];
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

test('a description says who, which job, how it ended, and how long', () => {
  const facts = {
    status: 'submitted',
    submitted_by: 'george',
    job_id: '53115',
    submitted_at: '2026-12-22T09:00:00Z',
  };
  assert.equal(model.describe(row('a', 'elsewhere', facts), NOW, t), 'george · 3 h · job 53115');
  assert.equal(
    model.describe(row('a', 'running', { ...facts, status: 'RUNNING' }), NOW, t),
    'RUNNING · 3 h · job 53115',
  );
  assert.equal(
    model.describe(row('a', 'waiting', { requested_at: '2026-12-21T22:00:00Z' }), NOW, t),
    '14 h',
  );
  assert.equal(
    model.describe(
      row('a', 'report', { execution: 'FAILED', collected_at: '2026-12-22T11:30:00Z' }),
      NOW,
      t,
    ),
    'FAILED · 30 min',
  );
  const broken = row('a', 'attention', { title: 'request is broken\nin two lines' });
  assert.equal(model.describe(broken, NOW, t), 'request is broken');
  // An older expctl reports no facts.
  assert.equal(model.describe(row('a', 'elsewhere'), NOW, t), 'next of a');
});

test('success needs every task to have completed', () => {
  assert.equal(model.succeeded('COMPLETED'), true);
  assert.equal(model.succeeded('COMPLETED,FAILED'), false);
  assert.equal(model.succeeded('CANCELLED by 42'), false);
  assert.equal(model.succeeded('UNKNOWN'), undefined);
  assert.equal(model.succeeded(undefined), undefined);
});

test('news are the changes somebody else made', () => {
  const before = [
    row('draft', 'share'),
    row('waiting', 'waiting'),
    row('job', 'elsewhere'),
    row('mine', 'running'),
    row('collected-here', 'collect'),
    row('behind', 'waiting'),
    row('same', 'report'),
  ];
  const after = [
    row('draft', 'waiting'),
    row('waiting', 'elsewhere'),
    row('job', 'report'),
    row('mine', 'collect'),
    row('collected-here', 'report'),
    row('behind', 'pull'),
    row('same', 'report'),
    // A colleague's own request and its result, first seen after a pull.
    row('theirs', 'report'),
  ];
  assert.deepEqual(
    model.news(before, after).map(({ kind, rows }) => [kind, rows.map(({ title }) => title)]),
    [
      ['upstream', ['behind']],
      ['submitted', ['waiting']],
      ['finished', ['mine']],
      ['results', ['job']],
    ],
  );
  assert.deepEqual(model.news(after, after), []);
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

test('commit messages name a few requests and count many', () => {
  assert.equal(model.requestMessage(['20261201-a', '20261202-b']), 'Request a, b');
  assert.equal(model.requestMessage(['1', '2', '3', '4']), 'Request 4 experiments');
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
  const implemented = [...source.matchAll(/\b(?:register|onRepository|onExperiment)\('(\w+)'/g)].map(
    ([, name]) => `expctl.${name}`,
  );
  assert.deepEqual(implemented.sort(), [...declared].sort());
  for (const items of Object.values(contributes.menus)) {
    for (const { command } of /** @type {{command: string}[]} */ (items)) {
      assert.ok(declared.includes(command), command);
    }
  }
});
