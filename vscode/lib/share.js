'use strict';

const vscode = require('vscode');
const { CommandError } = require('./cli');
const { shortName } = require('./model');
const { commitMessage, idsOf, runnerCommands, summary } = require('./records');

const { t } = vscode.l10n;

/**
 * @typedef {import('./repository').Repository} Repository
 * @typedef {import('./records').Entry} Entry
 */

/** @param {Repository} repository @param {string} title @param {() => Promise<unknown>} task */
async function withProgress(repository, title, task) {
  try {
    await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Notification, title },
      task,
    );
  } finally {
    void repository.refresh();
  }
}

/** @param {Repository} repository */
async function pull(repository) {
  await withProgress(repository, t('Pulling…'), () => pullChanges(repository));
}

/** @param {Repository} repository */
async function pullChanges(repository) {
  try {
    await (await repository.gitRepository()).pull();
  } catch (/** @type {any} */ error) {
    // Without a setting, Git does not combine branches that went apart.
    if (!/divergent branches/.test(error?.stderr ?? '')) {
      throw error;
    }
    await repository.git('merge', '--no-edit', '@{upstream}');
  }
}

/**
 * Whether a commit gets to the remote with this push or is already there.
 * @param {Repository} repository @param {string} commit
 */
async function isReachable(repository, commit) {
  try {
    await repository.git('merge-base', '--is-ancestor', commit, 'HEAD');
    return true;
  } catch {
    try {
      return (await repository.git('branch', '--remotes', '--contains', commit)) !== '';
    } catch {
      return false;
    }
  }
}

/** The pinned commits that nobody else could fetch. @param {Repository} repository @param {string[]} ids */
async function unreachable(repository, ids) {
  /** @type {Map<string, string>} */
  const commits = new Map();
  for (const id of ids) {
    const bytes = await vscode.workspace.fs.readFile(repository.requestUri(id));
    const commit = /^\s*commit\s*=\s*["']([0-9a-f]{40})["']/m.exec(new TextDecoder().decode(bytes))?.[1];
    if (commit && !commits.has(commit)) {
      commits.set(commit, id);
    }
  }
  const checked = await Promise.all(
    [...commits].map(async ([commit, id]) => ((await isReachable(repository, commit)) ? [] : [{ commit, id }])),
  );
  return checked.flat();
}

/** The remote branch to push to, after offering to create one. @param {Repository} repository */
async function upstreamOf(repository) {
  if (repository.overview?.upstream) {
    return { upstream: repository.overview.upstream, publish: undefined };
  }
  const [remote] = (await repository.git('remote')).split('\n').filter(Boolean);
  const branch = (await repository.gitRepository()).state.HEAD?.name;
  if (!remote || !branch) {
    throw new CommandError(t('There is no remote branch to push to.'));
  }
  const proceed = t('Publish Branch');
  const answer = await vscode.window.showInformationMessage(
    t('{0} is not on the remote yet. Publish it to {1}?', branch, remote),
    { modal: true },
    proceed,
  );
  return answer === proceed
    ? { upstream: `${remote}/${branch}`, publish: { remote, branch } }
    : undefined;
}

/**
 * Commit requests, reports, and other records, and only them, and push.
 *
 * Pushing some experiments needs no more questions than the click on them. But
 * a push takes every other unpushed commit along, so there is one that names
 * those, unless whoever calls this has shown them already.
 * @param {Repository} repository
 * @param {{ ids?: string[], shown?: string[] }} [options] `ids` limits what is
 *   committed; `shown` are the commits that go along which the user has seen
 * @returns {Promise<boolean>} whether it was pushed
 */
async function share(repository, { ids, shown } = {}) {
  const outbox = await repository.loadOutbox();
  /** @param {Entry} entry */
  const chosen = (entry) => !ids || ids.includes(entry.id);
  const changed = outbox.changed.filter(chosen);
  const entries = [...changed, ...outbox.committed.filter(chosen)];
  const requests = (
    await Promise.all(
      idsOf(entries, 'request').map(async (id) => ((await repository.hasRequest(id)) ? [id] : [])),
    )
  ).flat();
  if (requests.length) {
    await repository.expctl('validate', ...requests);
  }
  const target = await upstreamOf(repository);
  if (!target) {
    return false;
  }
  const { upstream, publish } = target;
  const lost = await unreachable(repository, requests);
  if (lost.length) {
    const proceed = t('Push Anyway');
    const answer = await vscode.window.showWarningMessage(
      t('The runner cannot fetch the code of these requests.'),
      {
        modal: true,
        detail: lost
          .map(({ commit, id }) =>
            t(
              'Commit {0}, which {1} is pinned to, is on no remote branch.',
              commit.slice(0, 7),
              shortName(id),
            ),
          )
          .join('\n'),
      },
      proceed,
    );
    if (answer !== proceed) {
      return false;
    }
  }

  const along = outbox.others.filter((commit) => !shown?.includes(commit));
  const ask = !ids || along.length > 0;
  let message = commitMessage(changed);
  if (ask && changed.length) {
    const answer = await vscode.window.showInputBox({
      title: t('Commit and Push to {0}', upstream),
      prompt: [
        summary(entries, t),
        along.length === 1 && t('1 more commit goes along: {0}', along[0]),
        along.length > 1 && t('{0} more commits go along: {1}', along.length, along.join('; ')),
      ]
        .filter(Boolean)
        .join(' · '),
      value: message,
      validateInput: (value) => (value.trim() ? undefined : t('A commit message is needed.')),
    });
    if (!answer) {
      return false;
    }
    message = answer.trim();
  } else if (ask) {
    const proceed = t('Push');
    const answer = await vscode.window.showInformationMessage(
      t('Push to {0}?', upstream),
      { modal: true, detail: [summary(entries, t), ...along].filter(Boolean).join('\n') },
      proceed,
    );
    if (answer !== proceed) {
      return false;
    }
  }
  await withProgress(repository, t('Pushing to {0}…', upstream), async () => {
    if (changed.length) {
      const paths = changed.map(({ path }) => path);
      await repository.git('add', '--all', '--', ...paths);
      // Naming the files keeps whatever else is staged out of the commit.
      await repository.git('commit', '-m', message, '--', ...paths);
    }
    await push(repository, publish);
  });
  void announce(repository, upstream, requests);
  return true;
}

/** @param {Repository} repository @param {{ remote: string, branch: string }} [publish] */
async function push(repository, publish) {
  const git = await repository.gitRepository();
  if (publish) {
    await git.push(publish.remote, publish.branch, true);
    return;
  }
  try {
    await git.push();
  } catch (/** @type {any} */ error) {
    if (error?.gitErrorCode !== 'PushRejected') {
      throw error;
    }
    const proceed = t('Pull and Push');
    const answer = await vscode.window.showWarningMessage(
      t('The remote has commits that this branch lacks.'),
      { modal: true, detail: t('Your commit is made. Pull those commits, then push both?') },
      proceed,
    );
    if (answer !== proceed) {
      throw error;
    }
    await pullChanges(repository);
    await git.push();
  }
}

/**
 * Say that it worked, and help to tell the runner.
 * @param {Repository} repository @param {string} upstream @param {string[]} requests
 */
async function announce(repository, upstream, requests) {
  const text = t('Pushed to {0}.', upstream);
  if (!requests.length) {
    void vscode.window.showInformationMessage(text);
    return;
  }
  if (await vscode.window.showInformationMessage(text, t('Copy Commands for the Runner'))) {
    await copyCommands(repository, requests);
  }
}

/** @param {Repository} repository @param {string[]} ids */
async function copyCommands(repository, ids) {
  const { root, overview } = repository;
  const commands = runnerCommands(ids, { root, pushes: overview?.push_results ?? false }, t);
  await vscode.env.clipboard.writeText(commands);
  void vscode.window.showInformationMessage(
    t('Copied. Send it to the runner: it submits the jobs and sends back the results.'),
  );
}

module.exports = { copyCommands, pull, share, withProgress };
