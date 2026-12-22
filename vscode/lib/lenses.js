'use strict';

const path = require('node:path');
const vscode = require('vscode');
const { actionsFor, kindOf, shortName, statusOf } = require('./model');

const { t } = vscode.l10n;

/**
 * Buttons above the first line of a request or report, because that is where
 * somebody is who writes them by hand.
 * @param {() => import('./repository').Repository[]} repositories
 * @param {vscode.Event<unknown>} changed
 */
function provideLenses(repositories, changed) {
  /** @param {vscode.Uri} uri */
  const find = (uri) => {
    for (const repository of repositories()) {
      const file = path.relative(repository.uri().fsPath, uri.fsPath).split(path.sep).join('/');
      const [, request, report] =
        /^(?:requests\/([^/]+)\.toml|results\/([^/]+)\/report\.md)$/.exec(file) ?? [];
      if (request || report) {
        return { repository, id: request ?? report };
      }
    }
    return undefined;
  };

  return vscode.languages.registerCodeLensProvider(
    [{ pattern: '**/requests/*.toml' }, { pattern: '**/results/*/report.md' }],
    {
      onDidChangeCodeLenses: /** @type {vscode.Event<void>} */ (changed),
      async provideCodeLenses(document) {
        const found = find(document.uri);
        const row = found && (await found.repository.experiment(found.id));
        if (!row) {
          return [];
        }
        const { repository, id } = found;
        const node = { kind: 'experiment', repository, row, name: shortName(id) };
        const { changed: files, committed } = repository.outbox;
        const actions = actionsFor(kindOf(row));
        /** @param {string} title @param {string} command */
        const lens = (title, command) =>
          new vscode.CodeLens(new vscode.Range(0, 0, 0, 0), {
            title,
            command: `expctl.${command}`,
            arguments: [node],
          });
        return [
          lens(statusOf(row, Date.now(), t), 'open'),
          ...([...files, ...committed].some((entry) => entry.id === id)
            ? [lens(`$(cloud-upload) ${t('Push')}`, 'share')]
            : []),
          ...(document.uri.path.endsWith('.toml') && actions.includes('edit')
            ? [lens(`$(edit) ${t('Edit in a Form')}`, 'edit')]
            : []),
          ...(document.uri.path.endsWith('.toml') && actions.includes('pin')
            ? [lens(`$(pin) ${t('Use the Current Code')}`, 'pin')]
            : []),
        ];
      },
    },
  );
}

module.exports = { provideLenses };
