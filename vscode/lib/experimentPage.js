'use strict';

const path = require('node:path');
const vscode = require('vscode');
const { Html, document, html, tabIcon } = require('./html');
const model = require('./model');

const { t } = vscode.l10n;

/**
 * @typedef {import('./repository').Repository} Repository
 * @typedef {import('./model').Experiment} Experiment
 */

/** More files than this are only counted. */
const FILES = 40;

/** More logs than this are only among the files. */
const LOGS = 4;

/** @param {string} action the name of a command */
function actionLabel(action) {
  switch (action) {
    case 'share':
      return t('Push');
    case 'edit':
      return t('Edit');
    case 'pin':
      return t('Use the Current Code');
    case 'newFrom':
      return t('New from This');
    case 'close':
      return t('Close…');
    case 'pull':
      return t('Pull and View');
    case 'submit':
      return t('Submit in Terminal');
    case 'copyCommands':
      return t('Copy the Command for the Runner');
    case 'followLogs':
      return t('Follow Logs');
    case 'refresh':
      return t('Check for News');
    case 'rerun':
      return t('Run Again…');
    case 'collect':
      return t('Collect Results');
    case 'report':
      return t('Write Conclusion');
    case 'editReport':
      return t('Open Report in Editor');
    case 'reopen':
      return t('Reopen');
    case 'openRequest':
      return t('Open TOML File');
    case 'copyId':
      return t('Copy ID');
    default:
      return t('Run Suggested Command');
  }
}

/** What to do now, or who it waits for. @param {Experiment} row */
function advice(row) {
  if (model.isStuck(row)) {
    return t('The job has ended, but the runner could not collect its results: {0}', row.problem ?? '');
  }
  switch (model.kindOf(row)) {
    case 'share':
      return t('Read it through, then push it to hand it over.');
    case 'pull':
      return row.collected_at
        ? t('The results have arrived. Pull them to have a look.')
        : t('The job was submitted. Its results are not here yet.');
    case 'submit':
      return t('This can be submitted on this machine.');
    case 'waiting':
      return t('Handed over. The runner has not submitted it yet.');
    case 'running':
    case 'elsewhere':
      return t('The job was submitted. Its results are not here yet.');
    case 'collect':
      return t('The job has ended. Collect its logs and metrics.');
    case 'report':
      return model.succeeded(row.execution) === false
        ? t('The job did not succeed. Look at its log, then run it again or write down what follows.')
        : t('The results are here. What do they say about the decision rule?');
    case 'invalid':
      return [t('Something in the request has to be fixed first:'), row.title].join('\n');
    case 'attention':
      return [row.title, row.next].filter(Boolean).join('\n');
    default:
      return '';
  }
}

/** @param {'push' | 'job' | 'results' | 'report'} name */
function stepLabel(name) {
  switch (name) {
    case 'push':
      return t('Push');
    case 'job':
      return t('Job');
    case 'results':
      return t('Results');
    case 'report':
      return t('Conclusion');
  }
}

/** @param {Experiment} row */
function steps(row) {
  return html`<ol class="steps">${model.stepsOf(row).map(
    ({ name, state }) => html`<li class="${state}">${stepLabel(name)}</li>`,
  )}</ol>`;
}

/** Which experiment, whose job, and how and when it ended. @param {Experiment} row */
function facts(row) {
  const now = Date.now();
  const good = model.succeeded(row.execution);
  const ran = model.ran(row, t);
  const parts = [
    row.id,
    row.submitted_by,
    row.job_id && t('job {0}', row.job_id),
    row.execution &&
      html`<span class="${good ? 'good' : good === false && 'bad'}">${model.outcome(row.execution, t)}</span>`,
    ran && t('ran {0}', ran),
    model.ago(row.collected_at ?? row.submitted_at ?? row.requested_at, now, t),
  ].filter(Boolean);
  return html`<p class="facts">${parts.map((part, index) => html`${index > 0 && ' · '}${part}`)}</p>`;
}

/** @param {string} title @param {unknown} body */
const section = (title, body) => html`<section><h2>${title}</h2>${body}</section>`;

/** Something that is only looked up now and then. @param {string} title @param {unknown} body @param {boolean} [open] */
const folded = (title, body, open = false) =>
  html`<details ${open && 'open'}><summary>${title}</summary>${body}</details>`;

/** @param {unknown} text */
const prose = (text) => html`<p class="prose">${text}</p>`;

/** Text that can be long; the page shows its start. @param {unknown} text */
const long = (text) => html`<p class="prose clamp" data-more="${t('Show All')}">${text}</p>`;

/**
 * @param {{ name: string, metrics: Record<string, unknown> }[]} experiments
 * @param {string[]} wanted
 * @param {string[]} logs those of the first experiment, which can be opened
 */
function metrics(experiments, wanted, logs) {
  const table = model.metricsTable(experiments, wanted);
  /** @param {(typeof table.rows)[number][]} rows */
  const body = (rows) =>
    rows.map(
      ({ name, values }) =>
        html`<tr><th scope="row">${name}</th>${values.map(
          (value) => html`<td title="${value}">${model.formatMetric(value)}</td>`,
        )}</tr>`,
    );
  const rest = table.rows.filter((row) => !row.wanted);
  const head = html`<thead><tr><th></th>${table.columns.map(
    ({ name, log }) =>
      html`<th scope="col">${experiments.length > 1 && html`<b>${name}</b><br>`}${
        name === experiments[0].name && logs.includes(log) ? logLink(log) : log
      }</th>`,
  )}</tr></thead>`;
  /** @param {Html[]} rows */
  const scrolled = (rows) => html`<div class="scroll"><table>${head}<tbody>${rows}</tbody></table></div>`;
  return html`
    ${scrolled(body(table.rows.filter((row) => row.wanted)))}
    ${rest.length > 0 &&
    html`<details class="more"><summary>${t('{0} more metrics in the logs', rest.length)}</summary>${scrolled(body(rest))}</details>`}
    <p><button class="link" data-command="compare">${t('Compare with Other Experiments…')}</button></p>`;
}

/** @param {string} log */
const logLink = (log) => html`<a href="#" data-open="logs/${log}">${log}</a>`;

/** @param {Record<string, unknown>} facts leaves out those without a value */
function list(facts) {
  return html`<dl>${Object.entries(facts)
    .filter(([, value]) => value !== undefined && value !== '')
    .map(([name, value]) => html`<dt>${name}</dt><dd>${value}</dd>`)}</dl>`;
}

/** @param {string} name */
function noteLabel(name) {
  switch (name) {
    case 'requirements':
      return t('Files the Job Needs');
    case 'instructions':
      return t('Instructions for the Runner');
    default:
      return name;
  }
}

/** @param {any} request */
function settings(request) {
  const run = request.local ?? request.slurm ?? {};
  const { code = {}, outputs = {}, notes = {} } = request;
  return list({
    [t('Code')]: html`${code.branch} @ <code title="${code.commit}">${String(code.commit).slice(0, 10)}</code>`,
    [t('Script')]: run.script && html`<a href="#" data-open="/${run.script}">${run.script}</a>`,
    [t('Arguments')]: run.args?.length ? html`<code>${run.args.join(' ')}</code>` : undefined,
    [t('Environment')]:
      Object.keys(run.env ?? {}).length > 0
        ? html`<table class="env">${Object.entries(run.env).map(
            ([name, value]) => html`<tr><th scope="row">${name}</th><td>${value}</td></tr>`,
          )}</table>`
        : undefined,
    GPU: run.gpus,
    [t('Nodes at Once')]: run.max_concurrent_nodes,
    [t('Log Files')]: outputs.log_glob && html`<code>${outputs.log_glob}</code>`,
    [t('Metrics')]: outputs.metrics?.join(', '),
    ...Object.fromEntries(
      Object.entries(notes)
        .filter(([, value]) => typeof value === 'string' || value?.length)
        .map(([name, value]) => [
          noteLabel(name),
          html`<span class="prose">${Array.isArray(value) ? value.join('\n') : value}</span>`,
        ]),
    ),
    [t('Rerun of')]:
      request.rerun_of &&
      html`<a href="#" data-experiment="${request.rerun_of}">${request.rerun_of}</a> ${request.rerun_reason}`,
  });
}

/** @param {vscode.Uri} uri */
async function readText(uri) {
  try {
    return new TextDecoder().decode(await vscode.workspace.fs.readFile(uri));
  } catch {
    return undefined;
  }
}

/** Every file below a directory. @param {vscode.Uri} directory @returns {Promise<vscode.Uri[]>} */
async function filesBelow(directory) {
  /** @type {[string, vscode.FileType][]} */
  let entries = [];
  try {
    entries = await vscode.workspace.fs.readDirectory(directory);
  } catch {
    return [];
  }
  const found = await Promise.all(
    entries.map(async ([name, type]) => {
      const uri = vscode.Uri.joinPath(directory, name);
      return type & vscode.FileType.Directory ? filesBelow(uri) : [uri];
    }),
  );
  return found.flat().sort((a, b) => a.path.localeCompare(b.path, undefined, { numeric: true }));
}

/** @param {Repository} repository @param {string} id @returns {Promise<Record<string, unknown> | undefined>} */
async function readMetrics(repository, id) {
  try {
    return JSON.parse((await readText(repository.uri('results', id, 'metrics.json'))) ?? '');
  } catch {
    return undefined;
  }
}

/**
 * Who ran it, when, and how it ended. The overview only says so for
 * experiments that are not finished.
 * @param {string | undefined} receipt
 */
function receiptFacts(receipt) {
  try {
    const { job_id, submitted_by, submitted_at, collection } = JSON.parse(receipt ?? '');
    return {
      job_id,
      submitted_by,
      submitted_at,
      collected_at: collection?.collected_at,
      execution: collection?.scheduler?.state,
      started_at: collection?.scheduler?.started_at,
      finished_at: collection?.scheduler?.finished_at,
    };
  } catch {
    return {};
  }
}

/** One tab that shows the experiment which was selected last. */
class ExperimentPage {
  /** @param {vscode.Uri} extensionUri */
  constructor(extensionUri) {
    this.extensionUri = extensionUri;
    /** @type {vscode.WebviewPanel | undefined} */
    this.panel = undefined;
    /** @type {{ repository: Repository, id: string, compared: string[] } | undefined} */
    this.shown = undefined;
    this.body = '';
    /** Whether the user is writing a conclusion, and whether the page is older than what is known. */
    this.writing = false;
    this.stale = false;
  }

  dispose() {
    this.panel?.dispose();
  }

  /** @param {Repository} repository @param {string} id @param {boolean} [preserveFocus] */
  async show(repository, id, preserveFocus = false) {
    if (this.shown?.id !== id || this.shown.repository !== repository) {
      this.shown = { repository, id, compared: [] };
      this.writing = false;
    }
    const title = model.shortName(id);
    const options = {
      enableScripts: true,
      localResourceRoots: [vscode.Uri.joinPath(this.extensionUri, 'media'), repository.uri('results')],
    };
    if (this.panel) {
      this.panel.webview.options = options;
      this.panel.reveal(undefined, preserveFocus);
    } else {
      const panel = vscode.window.createWebviewPanel(
        'expctl.experiment',
        title,
        { viewColumn: vscode.ViewColumn.Active, preserveFocus },
        options,
      );
      panel.iconPath = tabIcon(this.extensionUri);
      panel.onDidDispose(() => {
        this.panel = this.shown = undefined;
        this.body = '';
      });
      panel.webview.onDidReceiveMessage((message) => this.receive(message));
      this.panel = panel;
    }
    this.panel.title = title;
    await this.render();
  }

  /** Show an experiment and go to where its conclusion is written. @param {Repository} repository @param {string} id */
  async write(repository, id) {
    await this.show(repository, id);
    await this.panel?.webview.postMessage({ write: true });
  }

  /** Something changed in a repository. @param {Repository} repository */
  async update(repository) {
    if (this.shown?.repository === repository) {
      // A new page would interrupt who is typing.
      this.stale = this.writing;
      if (!this.writing) {
        await this.render();
      }
    }
  }

  async render() {
    const shown = this.shown;
    if (!shown) {
      return;
    }
    const body = await this.content(shown.repository, shown.id, shown.compared);
    // Another experiment may have been selected in the meantime.
    if (!this.panel || this.shown !== shown || body.text === this.body) {
      return;
    }
    this.body = body.text;
    this.panel.webview.html = document(this.panel.webview, this.extensionUri, {
      title: shown.id,
      script: 'page',
      body,
    });
  }

  /** @param {Repository} repository @param {string} id @param {string[]} compared */
  async content(repository, id, compared) {
    const results = repository.uri('results', id);
    const [known, request, measured, report, closure, receipt, files] = await Promise.all([
      repository.experiment(id),
      repository.request(id).catch((/** @type {Error} */ error) => ({ title: id, question: error.message })),
      readMetrics(repository, id),
      readText(vscode.Uri.joinPath(results, 'report.md')),
      readText(vscode.Uri.joinPath(results, 'closed.json')),
      readText(vscode.Uri.joinPath(results, 'receipt.json')),
      filesBelow(results),
    ]);
    if (!known) {
      return html`<h1>${id}</h1><p>${t('This experiment is not in the repository any more.')}</p>`;
    }
    const row = { ...receiptFacts(receipt), ...known };
    const others = await Promise.all(
      compared.map(async (other) => ({
        name: model.shortName(other),
        metrics: (await readMetrics(repository, other)) ?? {},
      })),
    );
    const { changed, committed } = repository.outbox;
    const unsent = [...changed, ...committed].some((entry) => entry.id === id);
    const actions = model.actionsFor(model.kindOf(row));
    if (row.stage === 'report' && model.succeeded(row.execution) === false) {
      // A failed job is more often repeated than varied.
      actions.splice(1, 2, 'rerun', 'newFrom');
    }
    if (unsent && !actions.includes('share')) {
      actions.unshift('share');
    }
    const [first, second, ...rest] = actions;
    // Where nothing is left to do or to be done here, no button stands out.
    const primary =
      unsent || !(['reviewed', 'closed', 'elsewhere'].includes(row.stage) || (row.stage === 'pull' && !row.collected_at));
    /** @param {string} action @param {boolean} [stands] */
    const button = (action, stands = false) =>
      html`<button class="${stands && 'primary'}" data-command="${action}">${actionLabel(action)}</button>`;

    const logs = files
      .map((file) => path.posix.relative(results.path, file.path))
      .flatMap((name) => (name.startsWith('logs/') ? [name.slice(5)] : []));
    const measurements = measured
      ? metrics([{ name: model.shortName(id), metrics: measured }, ...others], request.outputs?.metrics ?? [], logs)
      : logs.length > 0 &&
        html`<p>${t('No metrics were found in the logs.')} ${logs.slice(0, LOGS).map((log) => html`${logLink(log)} `)}</p>`;
    const conclusion =
      row.stage === 'report' &&
      section(
        t('Conclusion'),
        html`<textarea id="conclusion" rows="4" aria-label="${t('Conclusion')}"
            placeholder="${t('What does the decision rule say, and what comes next?')}"></textarea>
          <p class="actions"><button class="primary" data-command="saveReport" disabled>${t('Save and Push')}</button>
            <button class="link" data-command="editReport">${t('Write a longer report in the editor')}</button></p>`,
      );
    // The page starts with the title already.
    const text = report?.replace(/^# (.*)\r?\n/, (line, heading) => (heading.trim() === request.title ? '' : line));
    const rule = [t('Decision Rule'), long(request.decision_rule)];
    const question = [t('Question'), long(request.question)];
    // Before a request is handed over, somebody has to check all of it.
    const checking = ['share', 'submit', 'invalid'].includes(model.kindOf(row));
    /** @param {unknown[]} part */
    const plain = ([title, body]) => section(String(title), body);
    const written = model.conclusionOf(text ?? '');
    const whole = text && (await this.markdown(text, results));
    const content =
      text !== undefined
        ? [
            written
              ? section(t('Conclusion'), await this.markdown(written, results))
              : html`<section>${whole}</section>`,
            // A report without a conclusion shows them already.
            measurements && (written ? section : folded)(t('Results'), measurements),
            written && folded(t('Whole Report'), whole),
            folded(t('Question and Decision Rule'), [plain(question), plain(rule)]),
          ]
        : measurements
          ? [section(t('Results'), measurements), plain(rule), conclusion, plain(question)]
          : checking
            ? [
                section(t('Question'), prose(request.question)),
                section(t('Decision Rule'), prose(request.decision_rule)),
                section(t('What Will Run'), settings(request)),
              ]
            : [plain(question), plain(rule), conclusion];
    /** @param {vscode.Uri[]} found */
    const list = (found) =>
      html`<ul class="files">${found.slice(0, FILES).map((file) => {
        const name = path.posix.relative(results.path, file.path);
        return html`<li><a href="#" data-open="${name}">${name}</a></li>`;
      })}${found.length > FILES && html`<li>${t('and {0} more', found.length - FILES)}</li>`}</ul>`;
    return html`
      <header data-id="${id}">
        <h1>${request.title}</h1>
        ${facts(row)}
        ${row.stage === 'closed'
          ? prose(t('Closed: {0}', JSON.parse(closure || '{}').reason ?? ''))
          : steps(row)}
        <p class="prose advice">${unsent && row.stage === 'reviewed' ? t('The conclusion is not pushed yet.') : advice(row)}</p>
        <div class="actions">${button(first, primary)}${second && button(second)}
          <details class="menu"><summary>${t('More')}</summary>
            <div>${[...rest, 'openRequest', 'copyId'].map((action) => button(action))}</div></details></div>
      </header>
      ${content}
      ${checking
        ? files.length > 0 && folded(t('Files'), list(files))
        : folded(t('Settings and Files'), [settings(request), files.length > 0 && list(files)])}`;
  }

  /** Rendered by the Markdown preview of VS Code. @param {string} text @param {vscode.Uri} directory */
  async markdown(text, directory) {
    /** @type {string} */
    let rendered;
    try {
      rendered = await vscode.commands.executeCommand('markdown.api.render', text);
    } catch {
      return prose(text);
    }
    return html`<article class="report">${new Html(
      rendered.replace(/(<img\b[^>]*\ssrc=")(?![a-z][a-z0-9+.-]*:)([^"]+)/gi, (_, start, source) => {
        const file = vscode.Uri.joinPath(directory, decodeURI(source));
        return `${start}${this.panel?.webview.asWebviewUri(file)}`;
      }),
    )}</article>`;
  }

  /**
   * @param {{ command?: string, text?: string, open?: string, experiment?: string, writing?: boolean }} message
   *   `text` is the conclusion to save
   */
  async receive({ command, text, open, experiment, writing }) {
    if (!this.shown) {
      return;
    }
    if (writing !== undefined) {
      this.writing = writing;
      if (!writing && this.stale) {
        this.stale = false;
        await this.render();
      }
      return;
    }
    const { repository, id } = this.shown;
    if (experiment) {
      await this.show(repository, experiment);
    } else if (open) {
      // Relative to the results, or to the repository with a slash in front.
      const directory = open.startsWith('/') ? repository.folder.uri : repository.uri('results', id);
      const file = vscode.Uri.joinPath(directory, open);
      if (file.path.startsWith(`${repository.folder.uri.path}/`)) {
        await vscode.commands.executeCommand('vscode.open', file, { viewColumn: vscode.ViewColumn.Beside });
      }
    } else if (command) {
      try {
        await this.act(command, text);
      } finally {
        // The page has no buttons to press in the meantime.
        await this.panel?.webview.postMessage({ idle: true });
      }
    }
  }

  /** @param {string} command @param {string} [text] */
  async act(command, text) {
    if (!this.shown) {
      return;
    }
    const { repository, id } = this.shown;
    if (command === 'compare') {
      await this.compare();
    } else {
      const row = await repository.experiment(id);
      if (row) {
        const node = { kind: 'experiment', repository, row, name: model.shortName(id) };
        this.writing = false;
        await vscode.commands.executeCommand(`expctl.${command}`, node, ...(text === undefined ? [] : [text]));
      }
    }
  }

  async compare() {
    const shown = this.shown;
    if (!shown) {
      return;
    }
    const { repository, id, compared } = shown;
    const rows = [...(repository.overview?.experiments ?? []), ...(await repository.loadFinished())];
    const measured = await Promise.all(
      rows.map(async (row) => ((await readMetrics(repository, row.id)) ? [row] : [])),
    );
    const picked = await vscode.window.showQuickPick(
      measured
        .flat()
        .filter((row) => row.id !== id)
        .sort((a, b) => b.id.localeCompare(a.id))
        .map((row) => ({
          label: model.shortName(row.id),
          description: row.title,
          picked: compared.includes(row.id),
          id: row.id,
        })),
      {
        canPickMany: true,
        matchOnDescription: true,
        title: t('Compare {0} with', model.shortName(id)),
      },
    );
    if (picked) {
      shown.compared = picked.map((item) => item.id);
      await this.render();
    }
  }
}

module.exports = { ExperimentPage };
