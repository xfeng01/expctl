'use strict';

const crypto = require('node:crypto');
const vscode = require('vscode');

/** HTML that is safe to insert; everything else is escaped. */
class Html {
  /** @param {string} text */
  constructor(text) {
    this.text = text;
  }
}

/** @param {unknown} value @returns {string} */
function render(value) {
  if (value instanceof Html) {
    return value.text;
  }
  if (Array.isArray(value)) {
    return value.map(render).join('');
  }
  if (value === undefined || value === null || value === false) {
    return '';
  }
  return String(value).replace(/[&<>"']/g, (character) => `&#${character.charCodeAt(0)};`);
}

/** @param {TemplateStringsArray} strings @param {unknown[]} values */
function html(strings, ...values) {
  return new Html(strings.reduce((text, part, index) => text + render(values[index - 1]) + part));
}

/**
 * A tab that shows `body` and runs media/<script>.js.
 * @param {vscode.Webview} webview
 * @param {vscode.Uri} extensionUri
 * @param {{ title: string, script: string, body: Html }} page
 */
function document(webview, extensionUri, { title, script, body }) {
  const nonce = crypto.randomBytes(16).toString('hex');
  /** @param {string} name */
  const media = (name) => webview.asWebviewUri(vscode.Uri.joinPath(extensionUri, 'media', name)).toString();
  const policy = [
    "default-src 'none'",
    `style-src ${webview.cspSource}`,
    `img-src ${webview.cspSource} https: data:`,
    `script-src 'nonce-${nonce}'`,
  ].join('; ');
  return html`<!DOCTYPE html>
<html lang="${vscode.env.language}">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="${policy}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="${media('page.css')}">
<title>${title}</title>
</head>
<body>
${body}
<script nonce="${nonce}" src="${media(`${script}.js`)}"></script>
</body>
</html>`.text;
}

/** @param {vscode.Uri} extensionUri */
function tabIcon(extensionUri) {
  /** @param {string} name */
  const media = (name) => vscode.Uri.joinPath(extensionUri, 'media', name);
  return { light: media('tab-light.svg'), dark: media('tab-dark.svg') };
}

module.exports = { Html, document, html, tabIcon };
