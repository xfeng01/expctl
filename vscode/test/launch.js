'use strict';

// Tests the extension in an installed VS Code with its own settings, so that
// a running VS Code is not disturbed. Set VSCODE_PATH to the VS Code program
// (Code.exe, code, or Electron) and EXPCTL_PATH to expctl if it is not on PATH.

const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createFixture } = require('./fixture');

const code = process.env.VSCODE_PATH;
if (!code) {
  console.error('Set VSCODE_PATH to the VS Code program.');
  process.exit(2);
}
const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'expctl-vscode-'));
let status = 1;
try {
  const { author } = createFixture(path.join(directory, 'repos'));
  const settings = path.join(directory, 'user', 'User', 'settings.json');
  fs.mkdirSync(path.dirname(settings), { recursive: true });
  fs.writeFileSync(
    settings,
    JSON.stringify({
      'expctl.path': process.env.EXPCTL_PATH ?? 'expctl',
      'git.autofetch': false,
      'git.openRepositoryInParentFolders': 'never',
      'security.workspace.trust.enabled': false,
      'telemetry.telemetryLevel': 'off',
      'update.mode': 'none',
      'workbench.startupEditor': 'none',
    }),
  );
  const env = { ...process.env };
  // Set when this runs in a terminal of VS Code, and would start plain Node.
  delete env.ELECTRON_RUN_AS_NODE;
  const result = spawnSync(
    code,
    [
      author,
      `--user-data-dir=${path.join(directory, 'user')}`,
      `--extensions-dir=${path.join(directory, 'extensions')}`,
      `--extensionDevelopmentPath=${path.join(__dirname, '..')}`,
      `--extensionTestsPath=${path.join(__dirname, 'integration.js')}`,
      '--skip-welcome',
      '--skip-release-notes',
      '--disable-gpu',
    ],
    { env, encoding: 'utf8', timeout: 120_000 },
  );
  const report = path.join(directory, 'repos', 'report.txt');
  if (fs.existsSync(report)) {
    process.stdout.write(fs.readFileSync(report, 'utf8'));
  } else {
    process.stdout.write(`${result.stdout}\n${result.stderr}\n`);
  }
  status = result.status ?? 1;
} finally {
  try {
    fs.rmSync(directory, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
  } catch {
    // Helpers of VS Code may outlive it for a moment on Windows.
    console.error(`could not remove ${directory}`);
  }
}
process.exit(status);
