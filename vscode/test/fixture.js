'use strict';

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const SCRIPT = '#!/bin/bash\n#SBATCH --nodes=1\necho loss: 1\n';

/** @param {string} cwd @param {string[]} args */
function git(cwd, ...args) {
  return execFileSync('git', args, { cwd, encoding: 'utf8', stdio: 'pipe' }).trim();
}

/** @param {string} file @param {string | object} content */
function write(file, content) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, typeof content === 'string' ? content : JSON.stringify(content, null, 2));
}

/** @param {string} id @param {string} commit */
function request(id, commit) {
  return `version = 1
id = "${id}"
title = "What ${id.slice(9)} does to the loss"
question = "Does it help?"
decision_rule = "Keep it if the loss falls."

[code]
branch = "main"
commit = "${commit}"
worktree = "wt-${id.slice(9)}"

[slurm]
script = "scripts/run.slurm"

[outputs]
log_glob = "logs/run-{job_id}.out"
metrics = ["loss"]
`;
}

/** @param {string} repo @param {string} id @param {object} [fields] */
function receipt(repo, id, fields = {}) {
  write(path.join(repo, 'expctl', 'results', id, 'receipt.json'), {
    backend: 'slurm',
    status: 'submitted',
    job_id: '53115',
    submission_attempt_id: id,
    submitted_by: 'george',
    submitted_at: new Date(Date.now() - 3 * 3600_000).toISOString(),
    ...fields,
  });
}

/** @param {string} repo @param {string} id @param {string} state */
function collected(repo, id, state) {
  const results = path.join(repo, 'expctl', 'results', id);
  receipt(repo, id, {
    status: 'collected',
    collection: {
      collected_at: new Date(Date.now() - 40 * 60_000).toISOString(),
      scheduler: {
        state,
        started_at: new Date(Date.now() - 140 * 60_000).toISOString(),
        finished_at: new Date(Date.now() - 45 * 60_000).toISOString(),
      },
      logs: [],
    },
  });
  write(path.join(results, 'metrics.json'), { 'run.out': { loss: 0.5 } });
  write(path.join(results, 'logs', 'run.out'), 'loss: 0.5\n');
}

/** @param {string} repo @param {string} message */
function commitAll(repo, message) {
  git(repo, 'add', '-A');
  git(repo, 'commit', '-q', '-m', message);
}

/**
 * A remote and the clones of an author and a runner, with experiments in
 * different stages of the handoff.
 * @param {string} directory
 */
function createFixture(directory) {
  const remote = path.join(directory, 'remote.git');
  const author = path.join(directory, 'author');
  const runner = path.join(directory, 'runner');
  fs.mkdirSync(directory, { recursive: true });
  git(directory, 'init', '-q', '--bare', '-b', 'main', remote);
  git(directory, 'init', '-q', '-b', 'main', author);
  /** @param {string} repo @param {string} name */
  const identify = (repo, name) => {
    git(repo, 'config', 'user.name', name);
    git(repo, 'config', 'user.email', `${name}@example.invalid`);
    git(repo, 'config', 'core.autocrlf', 'false');
  };
  identify(author, 'author');
  git(author, 'remote', 'add', 'origin', remote);
  write(path.join(author, 'expctl.toml'), 'version = 1\n');
  write(path.join(author, 'scripts', 'run.slurm'), SCRIPT);
  commitAll(author, 'code');
  const commit = git(author, 'rev-parse', 'HEAD');
  const requests = path.join(author, 'expctl', 'requests');
  /** @param {string} id */
  const add = (id) => write(path.join(requests, `${id}.toml`), request(id, commit));
  write(path.join(author, 'expctl', 'templates', 'request.toml'), request('YYYYMMDD-short-name', commit)
    .replace('Does it help?', 'What uncertainty does this experiment resolve?'));
  for (const name of ['warmup', 'decoder', 'stagger', 'dropout', 'old-idea', 'baseline']) {
    add(`20261201-${name}`);
  }
  receipt(author, '20261201-decoder');
  collected(author, '20261201-stagger', 'COMPLETED');
  collected(author, '20261201-dropout', 'FAILED');
  collected(author, '20261201-baseline', 'COMPLETED');
  write(path.join(author, 'expctl', 'results', '20261201-baseline', 'report.md'), '# Baseline\n');
  write(path.join(author, 'expctl', 'results', '20261201-old-idea', 'closed.json'), {
    reason: 'superseded',
  });
  commitAll(author, 'requests');
  git(author, 'push', '-q', '-u', 'origin', 'main');
  git(directory, '-c', 'core.autocrlf=false', 'clone', '-q', remote, runner);
  identify(runner, 'george');
  add('20261202-draft');
  return { author, runner };
}

/** The runner submits a request and pushes the receipt. @param {string} runner @param {string} id */
function runnerSubmits(runner, id) {
  receipt(runner, id, { job_id: '60001' });
  commitAll(runner, `Submit ${id}`);
  git(runner, 'push', '-q');
}

module.exports = { collected, createFixture, git, runnerSubmits };
