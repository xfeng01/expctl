'use strict';

// Runs inside VS Code, started by launch.js.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vscode = require('vscode');
const { collected, git, runnerSubmits } = require('./fixture');
const { RequestForm } = require('../lib/requestForm');

/** @param {string} what @param {() => unknown} condition */
async function until(what, condition) {
  const deadline = Date.now() + 15_000;
  while (Date.now() < deadline) {
    const value = await condition();
    if (value) {
      return value;
    }
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  throw new Error(`timed out waiting for ${what}`);
}

/** Answer the next dialogs instead of a person. @param {string} name @param {unknown[]} answers */
function answering(name, ...answers) {
  /** @type {any} */
  const window = vscode.window;
  const original = window[name];
  /** @type {any[][]} */
  const calls = [];
  window[name] = async (/** @type {any[]} */ ...args) => {
    calls.push(args);
    return answers.shift();
  };
  return { calls, restore: () => (window[name] = original) };
}

async function run() {
  const author = vscode.workspace.workspaceFolders?.[0].uri.fsPath ?? '';
  const runner = path.join(path.dirname(author), 'runner');
  const extension = vscode.extensions.getExtension('pride7.expctl');
  assert.ok(extension);
  const { repositories, tree, view, page } = await extension.activate();
  const [repository] = repositories();
  await until('the first overview', () => repository.state === 'ready');

  /** The tree as text, one level of groups and their experiments. */
  const shown = async () => {
    /** @type {Record<string, string[]>} */
    const groups = {};
    for (const node of await tree.getChildren()) {
      const item = tree.getTreeItem(node);
      const children = await tree.getChildren(node);
      if (node.kind !== 'group') {
        groups[String(item.label)] = [];
        continue;
      }
      groups[node.group] = children.map((/** @type {any} */ child) => {
        const { label, description } = tree.getTreeItem(child);
        return `${label} | ${description}`;
      });
      assert.ok(item.label);
    }
    return groups;
  };
  /** @param {string} name */
  const find = async (name) => {
    for (const group of await tree.getChildren()) {
      for (const node of await tree.getChildren(group)) {
        if (node.name === name) {
          return node;
        }
      }
    }
    throw new Error(`${name} is not in the tree`);
  };

  /** Open a form with a command and act on what its page would send. @param {string} command @param {unknown[]} args */
  const openForm = async (command, ...args) => {
    /** @type {RequestForm | undefined} */
    let opened;
    const { edit, create } = RequestForm.prototype;
    RequestForm.prototype.edit = function (/** @type {string} */ id) {
      opened = this;
      return edit.call(this, id);
    };
    RequestForm.prototype.create = function (/** @type {string | undefined} */ source) {
      opened = this;
      return create.call(this, source);
    };
    await vscode.commands.executeCommand(command, ...args);
    Object.assign(RequestForm.prototype, { edit, create });
    assert.ok(opened);
    const form = opened;
    const values = Object.fromEntries(form.fields.map(({ name, value }) => [name, value]));
    /** @param {object} message */
    const send = (message) =>
      form.receive({ type: 'save', name: '', edited: {}, share: false, pin: false, values, ...message });
    return { form, values, send };
  };

  /** @type {[string, () => Promise<void>][]} */
  const tests = [
    ['shows whose turn it is', async () => {
      const groups = await shown();
      assert.deepEqual(Object.keys(groups), ['Push 1 request', 'yours', 'progress', 'finished']);
      assert.deepEqual(groups.yours, [
        ...['draft | Not pushed yet', 'stagger | Succeeded · 40 min ago', 'dropout | Failed · 40 min ago'],
      ]);
      assert.match(groups.progress[0], /^warmup \| Waits for the runner · \d+ min$/);
      assert.equal(groups.progress[1], 'decoder | Submitted by george · 3 h ago');
      assert.deepEqual(groups.finished.map((text) => text.split(' ')[0]).sort(), ['baseline', 'old-idea']);
      assert.equal(view.badge?.value, 3);
    }],
    ['keeps a long group short until asked, and offers to handle many at once', async () => {
      const { overview } = repository;
      const [draft] = overview.experiments;
      const many = Array.from({ length: 20 }, (_, index) => ({
        ...draft,
        id: `20261110-run-${String(index).padStart(2, '0')}`,
        stage: 'submit',
      }));
      repository.overview = { ...overview, experiments: [...overview.experiments, ...many] };
      const groups = await shown();
      assert.ok('Submit 20 requests' in groups);
      assert.equal(groups.yours.length, 13);
      assert.match(groups.yours[12], /^Show 11 more/);
      const yours = (await tree.getChildren()).find((/** @type {any} */ node) => node.group === 'yours');
      await vscode.commands.executeCommand('expctl.showAll', (await tree.getChildren(yours)).at(-1));
      assert.equal((await shown()).yours.length, 23);
      repository.overview = overview;
      tree.render();
    }],
    ['shows an experiment and its files', async () => {
      const node = await find('stagger');
      await vscode.commands.executeCommand('expctl.open', node);
      assert.equal(page.panel.title, 'stagger');
      assert.match(page.body, /What stagger does to the loss/);
      assert.match(page.body, /<td title="0.5">0.5<\/td>/);
      assert.match(page.body, /class="primary" data-command="report"/);
      assert.match(page.body, /<th scope="col"><a href="#" data-open="logs\/run.out">/);
      assert.deepEqual(
        [...page.body.matchAll(/<li><a href="#" data-open="([^"]+)"/g)].map(([, name]) => name),
        ['logs/run.out', 'metrics.json', 'receipt.json'],
      );
      const pick = answering('showQuickPick', [{ id: '20261201-baseline' }]);
      await page.receive({ command: 'compare' });
      pick.restore();
      assert.deepEqual(pick.calls[0][0].map((/** @type {any} */ item) => item.label), ['dropout', 'baseline']);
      assert.match(page.body, /<b>baseline<\/b>/);
      await page.receive({ open: '/scripts/run.slurm' });
      assert.equal(path.basename(vscode.window.activeTextEditor?.document.fileName ?? ''), 'run.slurm');
      const item = await tree.resolveTreeItem(tree.getTreeItem(node), node);
      assert.match(item.tooltip.value, /Keep it if the loss falls\\\./);
    }],
    ['shows all of a request before it is handed over', async () => {
      await vscode.commands.executeCommand('expctl.open', await find('draft'));
      assert.match(page.body, /<h2>What Will Run<\/h2><dl>[^]*scripts\/run\.slurm/);
      assert.match(page.body, /class="primary" data-command="share"/);
    }],
    ['commits and pushes only the request', async () => {
      fs.writeFileSync(path.join(author, 'notes.txt'), 'mine');
      git(author, 'add', 'notes.txt');
      const none = answering('showInputBox');
      await vscode.commands.executeCommand('expctl.share', await find('draft'));
      none.restore();
      assert.equal(none.calls.length, 0);
      assert.equal(git(author, 'log', '-1', '--format=%s', 'origin/main'), 'Request draft');
      assert.equal(git(author, 'show', '--format=', '--name-only', 'HEAD'), 'expctl/requests/20261202-draft.toml');
      assert.equal(git(author, 'status', '--porcelain'), 'A  notes.txt');
      git(author, 'rm', '-q', '-f', 'notes.txt');
      await until('the request to wait', async () => (await find('draft')).row.stage === 'waiting');
    }],
    ['tells about a submitted job without a pull', async () => {
      git(runner, 'pull', '-q');
      runnerSubmits(runner, '20261201-warmup');
      const dialog = answering('showInformationMessage');
      await vscode.commands.executeCommand('expctl.refresh');
      await until('the news', async () => (await find('warmup')).row.stage === 'pull');
      dialog.restore();
      assert.deepEqual(dialog.calls, [['george submitted warmup as job 60001.']]);
      assert.match((await shown()).progress.join('\n'), /^warmup \| Submitted by george/m);
      assert.ok('Pull 1 new commit' in (await shown()));
    }],
    ['notices results on the remote by itself, and shows them with one click', async () => {
      const dialog = answering('showInformationMessage', 'View');
      collected(runner, '20261201-warmup', 'COMPLETED');
      git(runner, 'add', '-A');
      git(runner, 'commit', '-q', '-m', 'Results');
      git(runner, 'push', '-q');
      // As with git.autofetch. A fetch in a terminal is only noticed once the window has the focus.
      await (await repository.gitRepository()).fetch();
      await until('the results', async () => (await find('warmup')).row.stage === 'report');
      await until('the page', () => page.panel?.title === 'warmup' && /<textarea id="conclusion"/.test(page.body));
      dialog.restore();
      // Once, and not again after the pull.
      assert.deepEqual(dialog.calls, [['Results have arrived for warmup.', 'View']]);
      assert.equal(repository.overview.behind, 0);
    }],
    ['copies the command for the runner', async () => {
      const dialog = answering('showInformationMessage');
      await vscode.commands.executeCommand('expctl.copyCommands', await find('draft'));
      dialog.restore();
      const text = await vscode.env.clipboard.readText();
      assert.match(text, /^expctl run 20261202-draft$/m);
    }],
    ['marks what is left to fill in', async () => {
      const id = '20261203-by-hand';
      const uri = vscode.Uri.file(path.join(author, 'expctl', 'requests', `${id}.toml`));
      const template = fs.readFileSync(path.join(author, 'expctl', 'templates', 'request.toml'), 'utf8');
      fs.writeFileSync(uri.fsPath, template.replaceAll('YYYYMMDD-short-name', id));
      const document = await vscode.workspace.openTextDocument(uri);
      await vscode.window.showTextDocument(document);
      const problems = /** @type {vscode.Diagnostic[]} */ (
        await until('problems', () => {
          const found = vscode.languages.getDiagnostics(uri);
          return found.length && found;
        })
      );
      assert.equal(problems[0].source, 'expctl');
      assert.match(document.lineAt(problems[0].range.start.line).text, /^question = /);
      // A refresh that was under way may have asked Git before the file was there.
      await until('the draft', () => repository.outbox.changed.some((/** @type {any} */ entry) => entry.id === id));
      await until('its row', () => find('by-hand').catch(() => undefined));
      const lenses = /** @type {vscode.CodeLens[]} */ (
        await vscode.commands.executeCommand('vscode.executeCodeLensProvider', uri)
      );
      assert.deepEqual(lenses.map(({ command }) => command?.title.replace(/^\$\(.*\) /, '')), [
        ...['Not valid yet', 'Push', 'Edit in a Form', 'Use the Current Code'],
      ]);
      // A form can finish it, although it is not valid yet.
      const { values, send } = await openForm('expctl.edit', await find('by-hand'));
      assert.equal(values.question, 'What uncertainty does this experiment resolve?');
      await send({ values: { ...values, question: 'Does it work?' } });
      assert.equal((await find('by-hand')).row.stage, 'share');
      assert.equal(page.panel.title, 'by-hand');
      await vscode.commands.executeCommand('workbench.action.closeAllEditors');
      fs.unlinkSync(uri.fsPath);
      await until('the draft to go', () => find('by-hand').then(() => false, () => true));
    }],
    ['creates a request from another one and pushes it at once', async () => {
      fs.writeFileSync(
        path.join(author, 'scripts', 'sweep.slurm'),
        '#!/bin/bash\n#SBATCH -J sweep\n#SBATCH -o logs/%x-%j.out\necho ${LR:-1}\n',
      );
      git(author, 'add', 'scripts');
      git(author, 'commit', '-q', '-m', 'Add a sweep');
      fs.writeFileSync(path.join(author, 'todo.txt'), 'not committed');
      const { form, values, send } = await openForm('expctl.newFrom', await find('stagger'));
      assert.equal(form.base, '20261201-stagger');
      assert.match(form.panel.webview.html, /Add a sweep/);
      assert.match(form.panel.webview.html, /1 uncommitted change is not part of it/);
      assert.match(form.panel.webview.html, /<option value="scripts\/sweep.slurm">/);
      assert.equal((await form.scriptFacts('scripts/sweep.slurm')).logGlob, 'logs/sweep-{job_id}.out');
      const none = answering('showInputBox');
      await send({
        name: 'lr-2',
        values: { ...values, title: 'LR 2', script: 'scripts/sweep.slurm', 'env.LR': '2' },
        share: true,
      });
      none.restore();
      assert.equal(none.calls.length, 0);
      const row = (await find('lr-2')).row;
      assert.equal(row.stage, 'waiting');
      assert.equal(page.panel.title, 'lr-2');
      assert.match(page.body, /class="primary" data-command="copyCommands"/);
      const [subject, before] = git(author, 'log', '-2', '--format=%s', 'origin/main').split('\n');
      assert.deepEqual([subject, before], ['Request lr-2', 'Add a sweep']);
      const text = fs.readFileSync(path.join(author, 'expctl', 'requests', `${row.id}.toml`), 'utf8');
      assert.match(text, /title = "LR 2"\n[^]*\[slurm\.env\]\nLR = "2"/);
      fs.unlinkSync(path.join(author, 'todo.txt'));
    }],
    ['keeps a request that is not valid open for editing', async () => {
      const { form, values, send } = await openForm('expctl.new');
      assert.match(String(form.base), /-lr-2$/);
      await send({ name: 'broken', values: { ...values, script: 'scripts/none.slurm' }, share: true });
      assert.match(String(form.id), /-broken$/);
      assert.match(form.panel.webview.html, /scripts\/none.slurm does not exist at commit/);
      await send({ values: { ...values, 'env.LR': '3' }, pin: true });
      const { row } = await find('broken');
      assert.equal(row.stage, 'share');
      const text = fs.readFileSync(path.join(author, 'expctl', 'requests', `${row.id}.toml`), 'utf8');
      assert.match(text, /LR = "3"/);
      assert.ok(text.includes(git(author, 'rev-parse', 'HEAD')));
      fs.unlinkSync(path.join(author, 'expctl', 'requests', `${row.id}.toml`));
      await until('the draft to go', () => find('broken').then(() => false, () => true));
    }],
    ['pulls when the remote has moved on, and pushes again', async () => {
      git(runner, 'pull', '-q');
      runnerSubmits(runner, git(runner, 'ls-files', '--', '*lr-2.toml').slice(16, -5));
      const node = await find('lr-2');
      await repository.json('set', node.row.id, 'title=LR two');
      const dialog = answering('showWarningMessage', 'Pull and Push');
      await vscode.commands.executeCommand('expctl.share', node);
      dialog.restore();
      assert.equal(dialog.calls[0][0], 'The remote has commits that this branch lacks.');
      assert.equal(git(author, 'status', '--porcelain', '--branch'), '## main...origin/main');
      await until('the receipt', async () => (await find('lr-2')).row.stage === 'elsewhere');
    }],
    ['closes an experiment with a reason and reopens it', async () => {
      const dialog = answering('showInputBox', '-superseded');
      const both = [await find('decoder'), await find('lr-2')];
      await vscode.commands.executeCommand('expctl.close', both[0], both);
      dialog.restore();
      assert.equal(dialog.calls[0][0].title, 'Close 2 Experiments');
      const closed = [await find('decoder'), await find('lr-2')];
      assert.deepEqual(closed.map(({ row }) => row.stage), ['closed', 'closed']);
      await vscode.commands.executeCommand('expctl.reopen', closed[0], closed);
      assert.equal((await find('decoder')).row.stage, 'elsewhere');
    }],
    ['takes a conclusion on the page and pushes it', async () => {
      const node = await find('stagger');
      await vscode.commands.executeCommand('expctl.report', node);
      assert.match(page.body, /<textarea id="conclusion"/);
      // The page stays as it is while somebody writes.
      await page.receive({ writing: true });
      const body = page.body;
      node.repository.overview.experiments.find((/** @type {any} */ row) => row === node.row).submitted_by = 'fred';
      await page.update(repository);
      assert.equal(page.body, body);
      await page.receive({ writing: false });
      assert.match(page.body, /fred/);
      const none = answering('showInputBox');
      await page.receive({ command: 'saveReport', text: '-It does not help.\n\nNext: *dropout*' });
      none.restore();
      assert.equal(none.calls.length, 0);
      assert.equal((await find('stagger')).row.stage, 'reviewed');
      await until('the report on the page', () => /<em>dropout<\/em>/.test(page.body));
      assert.doesNotMatch(page.body, /<textarea|class="primary"/);
      assert.ok(page.body.indexOf('It does not help.') < page.body.indexOf('data-command="compare"'));
      assert.match(page.body, /george · job 53115 · <span class="good">Succeeded/);
      assert.equal(git(author, 'log', '-1', '--format=%s', 'origin/main'), 'Report stagger');
      assert.match(git(author, 'show', '--format=', '--name-only', 'origin/main'), /stagger\/report\.md$/);
    }],
    ['starts a longer report in the editor and pushes whatever there is', async () => {
      await vscode.commands.executeCommand('expctl.editReport', await find('dropout'));
      assert.equal(path.basename(vscode.window.activeTextEditor?.document.fileName ?? ''), 'report.md');
      await until('the review', async () => (await find('dropout')).row.stage === 'reviewed');
      await until('the report to be offered', async () => 'Push 1 report' in (await shown()));
      await page.show(repository, '20261201-dropout');
      assert.match(page.body, /class="primary" data-command="share"/);
      const dialog = answering('showInputBox', 'My words');
      await vscode.commands.executeCommand('expctl.share');
      dialog.restore();
      assert.equal(dialog.calls[0][0].title, 'Commit and Push to origin/main');
      assert.equal(dialog.calls[0][0].value, 'Report dropout');
      assert.equal(dialog.calls[0][0].prompt, '1 report');
      assert.equal(git(author, 'log', '-1', '--format=%s', 'origin/main'), 'My words');
    }],
    ['leaves the submit command for the user to confirm', async () => {
      await vscode.commands.executeCommand('expctl.submit', await find('draft'));
      assert.ok(vscode.window.terminals.some(({ name }) => name === 'expctl: author'));
      assert.ok(!fs.existsSync(path.join(author, 'expctl', 'results', '20261202-draft')));
      // A shell in the test directory would keep it from being removed.
      vscode.window.terminals.forEach((terminal) => terminal.dispose());
    }],
    ['reports a failure and recovers from a missing command', async () => {
      const dialog = answering('showErrorMessage');
      await vscode.commands.executeCommand('expctl.pin', await find('decoder'));
      dialog.restore();
      assert.match(dialog.calls[0][0], /receipt|submitted/);

      const config = vscode.workspace.getConfiguration('expctl');
      const command = config.get('path');
      await config.update('path', path.join(author, 'no-such-expctl'), vscode.ConfigurationTarget.Global);
      await until('the missing state', () => repository.state === 'missing');
      await config.update('path', command, vscode.ConfigurationTarget.Global);
      await until('recovery', () => repository.state === 'ready');
    }],
  ];

  /** @type {string[]} */
  const report = [];
  let failures = 0;
  for (const [name, body] of tests) {
    const started = Date.now();
    try {
      await body();
      report.push(`ok   ${name} (${Date.now() - started} ms)`);
    } catch (error) {
      failures += 1;
      report.push(`FAIL ${name}\n${error instanceof Error ? error.stack : error}`);
    }
  }
  fs.writeFileSync(path.join(path.dirname(author), 'report.txt'), `${report.join('\n')}\n`);
  if (failures) {
    throw new Error(`${failures} of ${tests.length} tests failed`);
  }
}

module.exports = { run };
