'use strict';

const path = require('node:path');
const vscode = require('vscode');
const { CommandError } = require('./cli');
const { locateProblems } = require('./model');

/**
 * Show what `expctl validate` says about open requests as problems.
 * @param {() => import('./repository').Repository[]} repositories
 */
function watchProblems(repositories) {
  const collection = vscode.languages.createDiagnosticCollection('expctl');

  /** @param {vscode.TextDocument} document */
  const validate = async (document) => {
    const directory = path.dirname(document.uri.fsPath);
    const id = path.basename(document.uri.fsPath, '.toml');
    const repository = repositories().find(
      (candidate) => candidate.uri('requests').fsPath === directory,
    );
    if (!repository || !document.uri.fsPath.endsWith('.toml') || document.isDirty) {
      return;
    }
    /** @type {{ line: number, message: string }[]} */
    let problems = [];
    try {
      await repository.expctl('validate', id);
    } catch (error) {
      if (!(error instanceof CommandError) || error.missing) {
        return;
      }
      problems = locateProblems(error.message, document.getText(), vscode.l10n.t);
    }
    if (document.isClosed) {
      return;
    }
    collection.set(
      document.uri,
      problems.map(({ line, message }) => {
        const { range, firstNonWhitespaceCharacterIndex } = document.lineAt(line);
        const problem = new vscode.Diagnostic(
          range.with(new vscode.Position(line, firstNonWhitespaceCharacterIndex)),
          message,
        );
        problem.source = 'expctl';
        return problem;
      }),
    );
  };

  for (const document of vscode.workspace.textDocuments) {
    void validate(document);
  }
  return vscode.Disposable.from(
    collection,
    vscode.workspace.onDidOpenTextDocument(validate),
    vscode.workspace.onDidSaveTextDocument(validate),
    vscode.workspace.onDidCloseTextDocument((document) => collection.delete(document.uri)),
  );
}

module.exports = { watchProblems };
