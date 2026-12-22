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
        reject(new CommandError(reason.trim() || error.message));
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
    return await run(command, args, cwd, log);
  } catch (error) {
    if (!(error instanceof CommandError && error.missing) || command !== 'expctl') {
      throw error;
    }
    return run(fallbackPath(), args, cwd, log);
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
  return (await run('git', args, cwd, log)).stdout.trim();
}

module.exports = { CommandError, configuredPath, expctl, expctlJson, git };
