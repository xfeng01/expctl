'use strict';

const { execFile } = require('node:child_process');
const os = require('node:os');
const path = require('node:path');
const vscode = require('vscode');

const TIMEOUT = 120_000;

/** Thrown when a command fails; `message` is what it said on stderr. */
class CommandError extends Error {
  /** @param {string} message @param {{ missing?: boolean }} [options] */
  constructor(message, { missing = false } = {}) {
    super(message);
    this.missing = missing;
  }
}

/**
 * The Git extension hides what Git said behind "Failed to execute git".
 * @param {any} error
 */
function describeError(error) {
  if (error?.gitErrorCode === 'PushRejected') {
    return vscode.l10n.t('The remote has commits that this branch lacks. Pull, then push again.');
  }
  return String(error?.stderr || error?.message || error).trim();
}

/** What was wrong with each of several requests, which expctl prints as JSON. @param {string} stdout */
function batchErrors(stdout) {
  try {
    const { failed, invalid } = JSON.parse(stdout);
    return (failed ?? invalid)
      .map((/** @type {{ experiment_id: string, error: string }} */ item) => `${item.experiment_id}: ${item.error}`)
      .join('\n');
  } catch {
    return '';
  }
}

/**
 * @param {string} command
 * @param {string[]} args
 * @param {string} cwd
 * @param {vscode.LogOutputChannel} log
 * @returns {Promise<{ stdout: string, stderr: string }>}
 */
function run(command, args, cwd, log) {
  const started = Date.now();
  return new Promise((resolve, reject) => {
    execFile(
      command,
      args,
      {
        cwd,
        timeout: TIMEOUT,
        maxBuffer: 64 * 1024 * 1024,
        windowsHide: true,
        env: { ...process.env, PYTHONUTF8: '1', GIT_TERMINAL_PROMPT: '0' },
      },
      (error, stdout, stderr) => {
        log.info(`${[command, ...args].join(' ')} (${Date.now() - started} ms)`);
        if (stderr.trim()) {
          log.info(stderr.trim());
        }
        if (!error) {
          resolve({ stdout, stderr });
          return;
        }
        if (error.code === 'ENOENT') {
          reject(new CommandError(`${command}: not found`, { missing: true }));
          return;
        }
        // expctl puts the reason after notes such as `expctl: a -> 20260101-a`.
        const reason = /^error: ([\s\S]*)/m.exec(stderr)?.[1] ?? stderr;
        reject(new CommandError(batchErrors(stdout) || reason.trim() || error.message));
      },
    );
  });
}

/** Where `uv tool install` and `pipx` put commands, which VS Code may not search. */
function fallbackPath() {
  const name = process.platform === 'win32' ? 'expctl.exe' : 'expctl';
  return path.join(os.homedir(), '.local', 'bin', name);
}

function configuredPath() {
  const configured = vscode.workspace.getConfiguration('expctl').get('path', 'expctl');
  return configured.trim() || 'expctl';
}

/**
 * @param {string[]} args
 * @param {string} cwd
 * @param {vscode.LogOutputChannel} log
 */
async function expctl(args, cwd, log) {
  const command = configuredPath();
  try {
    try {
      return await run(command, args, cwd, log);
    } catch (error) {
      if (!(error instanceof CommandError && error.missing) || command !== 'expctl') {
        throw error;
      }
      return await run(fallbackPath(), args, cwd, log);
    }
  } catch (error) {
    // What an expctl says that is older than this extension.
    if (error instanceof CommandError && /unrecognized arguments|invalid choice/.test(error.message)) {
      throw new CommandError(
        vscode.l10n.t('This needs a newer expctl. To upgrade it, run: {0}', 'uv tool upgrade expctl'),
      );
    }
    throw error;
  }
}

/**
 * @param {string[]} args
 * @param {string} cwd
 * @param {vscode.LogOutputChannel} log
 */
async function expctlJson(args, cwd, log) {
  const { stdout } = await expctl(args, cwd, log);
  try {
    return JSON.parse(stdout);
  } catch {
    throw new CommandError(`expctl ${args.join(' ')} did not print JSON`);
  }
}

/**
 * @param {string[]} args
 * @param {string} cwd
 * @param {vscode.LogOutputChannel} log
 */
async function git(args, cwd, log) {
  return (await run('git', args, cwd, log)).stdout.trimEnd();
}

module.exports = { CommandError, configuredPath, describeError, expctl, expctlJson, git };
