'use strict';

// Runs inside VS Code, started by launch.js.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vscode = require('vscode');
const { collected, git, runnerSubmits } = require('./fixture');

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
  const extension = vscode.extensions.getExtension('xfeng01.expctl');
  assert.ok(extension);
  const { repositories, tree, view } = await extension.activate();
  const [repository] = repositories();
  await until('the first overview', () => repository.state === 'ready');

  /** The tree as text, one level of groups and their experiments. */
  const shown = async () => {
    /** @type {Record<string, string[]>} */
    const groups = {};
    for (const node of await tree.getChildren()) {
      const item = tree.getTreeItem(node);
      const children = await tree.getChildren(node);
      groups[node.stage ?? node.kind] = children.map((/** @type {any} */ child) => {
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

  /** @type {[string, () => Promise<void>][]} */
  const tests = [
    ['shows every stage of the handoff', async () => {
      const groups = await shown();
      assert.deepEqual(Object.keys(groups), ['share', 'waiting', 'elsewhere', 'report', 'finished']);
      assert.match(groups.share[0], /^draft \| What draft does to the loss$/);
      assert.match(groups.waiting[0], /^warmup \| \d+ min$/);
      assert.deepEqual(groups.elsewhere, ['decoder | george · 3 h · job 53115']);
      assert.deepEqual(groups.report.sort(), ['dropout | FAILED · 40 min', 'stagger | COMPLETED · 40 min']);
      assert.deepEqual(groups.finished.map((text) => text.split(' ')[0]).sort(), ['baseline', 'old-idea']);
      assert.equal(view.badge?.value, 3);
    }],
    ['lists and opens the files of an experiment', async () => {
      const node = await find('stagger');
      const files = (await tree.getChildren(node)).map((/** @type {any} */ file) => path.basename(file.uri.fsPath));
      assert.deepEqual(files, ['20261201-stagger.toml', 'metrics.json', 'receipt.json', 'run.out']);
      await vscode.commands.executeCommand('expctl.open', node);
      assert.equal(path.basename(vscode.window.activeTextEditor?.document.fileName ?? ''), 'metrics.json');
      const item = await tree.resolveTreeItem(tree.getTreeItem(node), node);
      assert.match(item.tooltip.value, /Keep it if the loss falls\\\./);
    }],
    ['commits and pushes only the request', async () => {
      fs.writeFileSync(path.join(author, 'notes.txt'), 'mine');
      git(author, 'add', 'notes.txt');
      const dialog = answering('showInformationMessage', 'Commit and Push');
      await vscode.commands.executeCommand('expctl.share', await find('draft'));
      dialog.restore();
      assert.equal(dialog.calls[0][0], 'Push 1 request to origin/main?');
      assert.equal(git(author, 'log', '-1', '--format=%s', 'origin/main'), 'Request draft');
      assert.equal(git(author, 'show', '--format=', '--name-only', 'HEAD'), 'expctl/requests/20261202-draft.toml');
      assert.equal(git(author, 'status', '--porcelain'), 'A  notes.txt');
      git(author, 'rm', '-q', '-f', 'notes.txt');
      await until('the request to wait', async () => (await find('draft')).row.stage === 'waiting');
    }],
    ['tells about news on the remote and pulls it', async () => {
      git(runner, 'pull', '-q');
      runnerSubmits(runner, '20261201-warmup');
      const dialog = answering('showInformationMessage', 'Pull');
      await vscode.commands.executeCommand('expctl.refresh');
      await until('the pull', async () => (await find('warmup')).row.stage === 'elsewhere');
      dialog.restore();
      assert.deepEqual(dialog.calls.map(([text]) => text).slice(0, 2), [
        'There is news on the remote about warmup.',
        'george submitted warmup as job 60001.',
      ]);
      assert.equal(repository.overview.behind, 0);
    }],
    ['notices a fetch and a changed file by itself', async () => {
      const dialog = answering('showInformationMessage');
      collected(runner, '20261201-warmup', 'COMPLETED');
      git(runner, 'add', '-A');
      git(runner, 'commit', '-q', '-m', 'Results');
      git(runner, 'push', '-q');
      git(author, 'fetch', '-q');
      await until('the fetch to show', () => repository.overview.behind === 1);
      git(author, 'pull', '-q');
      await until('the results', async () => (await find('warmup')).row.stage === 'report');
      dialog.restore();
      assert.deepEqual(dialog.calls.at(-1), ['Results have arrived for warmup.']);
    }],
    ['creates a request and marks what is left to fill in', async () => {
      const dialog = answering('showInputBox', 'probe', 'A probe');
      await vscode.commands.executeCommand('expctl.new');
      dialog.restore();
      const document = vscode.window.activeTextEditor?.document;
      assert.match(document?.fileName ?? '', /\d{8}-probe\.toml$/);
      assert.match(document?.getText() ?? '', /title = "A probe"/);
      const problems = /** @type {vscode.Diagnostic[]} */ (
        await until('problems', () => {
          const found = vscode.languages.getDiagnostics(document?.uri ?? vscode.Uri.file('/'));
          return found.length && found;
        })
      );
      assert.equal(problems[0].source, 'expctl');
      assert.match(document?.lineAt(problems[0].range.start.line).text ?? '', /^question = /);
    }],
    ['closes an experiment with a reason and reopens it', async () => {
      const dialog = answering('showInputBox', 'superseded');
      await vscode.commands.executeCommand('expctl.close', await find('decoder'));
      dialog.restore();
      const node = await find('decoder');
      assert.equal(node.row.stage, 'closed');
      await vscode.commands.executeCommand('expctl.reopen', node);
      assert.equal((await find('decoder')).row.stage, 'elsewhere');
    }],
    ['starts a report', async () => {
      const node = await find('stagger');
      await vscode.commands.executeCommand('expctl.report', node);
      assert.equal(path.basename(vscode.window.activeTextEditor?.document.fileName ?? ''), 'report.md');
      await until('the review', async () => (await find('stagger')).row.stage === 'reviewed');
    }],
    ['leaves the submit command for the user to confirm', async () => {
      await vscode.commands.executeCommand('expctl.submit', await find('draft'));
      assert.ok(vscode.window.terminals.some(({ name }) => name === 'expctl: author'));
      assert.ok(!fs.existsSync(path.join(author, 'expctl', 'results', '20261202-draft')));
      // A shell in the test directory would keep it from being removed.
      vscode.window.terminals.forEach((terminal) => terminal.dispose());
    }],
    ['reports a failure and recovers from a missing command', async () => {
      git(author, 'add', '-A');
      git(author, 'commit', '-q', '-m', 'Report');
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
