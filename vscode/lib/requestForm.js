'use strict';

const vscode = require('vscode');
const { describeError } = require('./cli');
const { changesFor, fieldsOf, readScript } = require('./fields');
const { document, html, tabIcon } = require('./html');
const { shortName } = require('./model');
const { entriesOf } = require('./records');
const { share } = require('./share');

const { t } = vscode.l10n;

/**
 * @typedef {import('./repository').Repository} Repository
 * @typedef {import('./fields').Field} Field
 */

/** Scripts to suggest: what a job can run, without the parts of other projects. */
const SCRIPTS = /\.(slurm|sbatch|sh|bash|py)$/;

/** Settings that everybody has to fill in. */
const REQUIRED = new Set(['title', 'question', 'decision_rule', 'script', 'log_glob', 'metrics']);

/** @param {string} name what `expctl set` calls a setting */
function fieldLabel(name) {
  switch (name) {
    case 'title':
      return t('Title');
    case 'question':
      return t('Question');
    case 'decision_rule':
      return t('Decision Rule');
    case 'script':
      return t('Script');
    case 'args':
      return t('Arguments');
    case 'gpus':
      return t('GPUs (all of the host if empty)');
    case 'max_concurrent_nodes':
      return t('Nodes at Once (no limit if empty)');
    case 'log_glob':
      return t('Log Files');
    case 'metrics':
      return t('Metrics');
    case 'notes.requirements':
      return t('Files the Job Needs, One per Line');
    case 'notes.instructions':
      return t('Instructions for the Runner');
    default:
      return name.replace(/^notes\./, '');
  }
}

/** A form for a new request or for one that was not submitted yet. */
class RequestForm {
  /**
   * @param {vscode.Uri} extensionUri
   * @param {Repository} repository
   * @param {(id: string) => Promise<unknown>} show where to go afterwards
   */
  constructor(extensionUri, repository, show) {
    this.extensionUri = extensionUri;
    this.repository = repository;
    this.show = show;
    /** The request that is edited, if it exists already. @type {string | undefined} */
    this.id = undefined;
    /** The request whose settings a new one starts with; none is the template. @type {string | undefined} */
    this.base = undefined;
    /** @type {Field[]} */
    this.fields = [];
    /** The commit that the edited request pins. */
    this.pinned = '';
    /** Unpushed commits that the form shows. @type {string[]} */
    this.others = [];
    this.saving = false;
    this.panel = vscode.window.createWebviewPanel(
      'expctl.form',
      t('New Experiment'),
      vscode.ViewColumn.Active,
      {
        enableScripts: true,
        retainContextWhenHidden: true,
        localResourceRoots: [vscode.Uri.joinPath(extensionUri, 'media')],
      },
    );
    this.panel.iconPath = tabIcon(extensionUri);
    this.panel.webview.onDidReceiveMessage((message) => this.receive(message));
    const changes = repository.onDidChange(() => this.showCode());
    this.panel.onDidDispose(() => changes.dispose());
  }

  /**
   * @param {vscode.Uri} extensionUri
   * @param {Repository} repository
   * @param {(id: string) => Promise<unknown>} show
   * @param {{ edit?: string, source?: string }} options the request to edit, or
   *   the one that a new request starts with, which is the newest by default
   */
  static async open(extensionUri, repository, show, { edit, source }) {
    const form = new RequestForm(extensionUri, repository, show);
    try {
      await (edit ? form.edit(edit) : form.create(source));
    } catch (error) {
      form.panel.dispose();
      throw error;
    }
  }

  /** @param {string} [source] */
  async create(source) {
    this.base = source;
    if (source === undefined) {
      // `@` is the newest request; without any there is only the template.
      this.base = await this.repository
        .json('show', '@', '--no-validate')
        .then((request) => String(request.id))
        .catch(() => undefined);
    }
    await this.load();
    await this.render({ values: {}, name: '' });
  }

  /** @param {string} id */
  async edit(id) {
    this.id = id;
    await this.load();
    await this.render({ values: {}, name: shortName(id) });
  }

  async load() {
    const id = this.id ?? this.base;
    const request = await (id ? this.repository.request(id) : this.repository.json('show', '--template'));
    this.fields = fieldsOf(request, { template: !id });
    this.pinned = this.id ? String(request.code?.commit ?? '') : '';
  }

  /**
   * @param {{ values: Record<string, string>, name: string, error?: string }} state
   *   `values` are what the user typed so far, on top of the settings
   */
  async render({ values, name, error = '' }) {
    const title = this.id ? t('Edit {0}', shortName(this.id)) : t('New Experiment');
    this.panel.title = title;
    const script = values.script ?? this.fields.find((field) => field.name === 'script')?.value ?? '';
    const [scripts, known, code] = await Promise.all([
      this.repository.git('ls-files').then((files) => files.split('\n').filter((file) => SCRIPTS.test(file))),
      this.scriptFacts(script),
      this.codeFacts(),
    ]);
    /** @param {string} name */
    const input = (name) => {
      const field = this.fields.find((candidate) => candidate.name === name);
      return field && this.input(field, values[name]);
    };
    // `env.EXAMPLE_OPTION` only shows how the template is written.
    const environment = this.fields.filter((field) => /^env\.(?!EXAMPLE_)/.test(field.name));
    const added = Object.keys(values).filter(
      (key) => key.startsWith('env.') && !environment.some((field) => field.name === key),
    );
    // The instructions are written anew for most requests; other notes rarely.
    const [instructions, notes] = [true, false].map((wanted) =>
      this.fields.filter(
        ({ name, value }) =>
          name.startsWith('notes.') && (name === 'notes.instructions' && value !== '') === wanted,
      ),
    );
    /** @param {string} name */
    const valueOf = (name) =>
      (values[name] ?? this.fields.find((field) => field.name === name)?.value ?? '').replace(/\s+/g, ' ').trim();
    const nodes = valueOf('max_concurrent_nodes');
    const count = valueOf('metrics').split(/[\s,]+/).filter(Boolean).length;
    const missing = !valueOf('metrics') || !valueOf('log_glob');
    const settings = [
      count > 3 ? t('{0} metrics', count) : count > 0 && t('metrics {0}', valueOf('metrics')),
      valueOf('log_glob') && t('logs {0}', valueOf('log_glob')),
      nodes && (nodes === '1' ? t('1 node') : t('{0} nodes', nodes)),
      valueOf('gpus') && t('{0} GPUs', valueOf('gpus')),
    ]
      .filter(Boolean)
      .join(' · ');
    const today = new Date();
    const date = [today.getFullYear(), today.getMonth() + 1, today.getDate()]
      .map((part) => String(part).padStart(2, '0'))
      .join('');
    this.panel.webview.html = document(this.panel.webview, this.extensionUri, {
      title,
      script: 'form',
      body: html`
        <form data-was="${t('was: {0}')}" data-restore="${t('Restore')}">
          <h1>${title}</h1>
          ${!this.id &&
          html`<p class="base hint">${t('Starts with the settings of')}
              <button type="button" class="link" data-command="base">${
                this.base ? shortName(this.base) : t('the template')
              } ▾</button></p>
            <label for="name">${t('Name')}</label>
            <div class="name"><span>${date}-</span><input id="name" required autofocus autocomplete="off"
              spellcheck="false" pattern="[a-z0-9][a-z0-9\\-]*" value="${name}" placeholder="lr-sweep"
              title="${t('Use lowercase letters, digits, and hyphens.')}"></div>`}
          ${input('title')} ${input('question')} ${input('decision_rule')}
          ${input('script')}
          <datalist id="scripts">${scripts.map((file) => html`<option value="${file}"></option>`)}</datalist>
          ${input('args')}
          <fieldset id="environment">
            <legend>${t('Variables')}</legend>
            <datalist id="variables">${this.variables(known.variables)}</datalist>
            <template>${this.variable('', '', undefined)}</template>
            ${environment.map((field) =>
              Object.keys(values).length && !(field.name in values)
                ? ''
                : this.variable(field.name.slice(4), values[field.name] ?? field.value, field.value),
            )}
            ${added.map((key) => this.variable(key.slice(4), values[key], undefined))}
          </fieldset>
          <p><button type="button" class="link" data-command="add">+ ${t('Add Variable')}</button>
            <span class="hint" id="variables-hint">${this.variablesHint(known.variables)}</span></p>
          ${instructions.map((field) => this.input(field, values[field.name]))}
          <details class="settings" ${missing && 'open'}>
            <summary>${t('More Settings')}<span>${settings}</span></summary>
            ${input('metrics')} ${input('log_glob')}
            <div class="short">${input('gpus')}${input('max_concurrent_nodes')}</div>
            ${notes.map((field) => this.input(field, values[field.name]))}
          </details>
          <footer>
            <div id="code">${code}</div>
            <p id="error" role="alert">${error}</p>
            <p class="actions">
              <button type="submit" class="primary" value="share">${this.id ? t('Save and Push') : t('Create and Push')}</button>
              <button type="submit" value="save">${t('Save Without Pushing')}</button>
            </p>
          </footer>
        </form>`,
    });
  }

  /** @param {Field} field @param {string} [value] what the user typed */
  input({ name, kind, value: original, placeholder }, value = original) {
    const required = REQUIRED.has(name);
    const attributes = html`id="${name}" name="${name}" data-original="${original}" ${required && 'required'}
      placeholder="${placeholder}"`;
    const label = html`<label for="${name}">${fieldLabel(name)}<span class="state"></span></label>`;
    if (kind !== 'line' && kind !== 'number') {
      return html`${label}<textarea ${attributes} rows="1" ${kind !== 'prose' && html`class="code" spellcheck="false"`}>${value}</textarea>`;
    }
    return html`<div>${label}<input ${attributes} value="${value}" autocomplete="off" spellcheck="false" class="code"
      ${kind === 'number' && html`type="number" min="0"`} ${name === 'script' && html`list="scripts"`}></div>`;
  }

  /** @param {string} name @param {string} value @param {string | undefined} original */
  variable(name, value, original) {
    return html`<div class="variable">
      <input class="code variable-name" value="${name}" list="variables" autocomplete="off" spellcheck="false"
        pattern="[A-Za-z_][A-Za-z0-9_]*" placeholder="${t('Name')}" aria-label="${t('Name')}" ${original !== undefined && 'readonly'}>
      <textarea class="code variable-value" rows="1" data-original="${original}" spellcheck="false"
        placeholder="${t('Value')}" aria-label="${name || t('Value')}">${value}</textarea>
      <button type="button" data-command="remove" title="${t('Remove')}" aria-label="${t('Remove')}">✕</button>
      <span class="state"></span>
    </div>`;
  }

  /** @param {{ name: string, fallback: string }[]} variables */
  variables(variables) {
    return variables.map(({ name, fallback }) => html`<option value="${name}">${fallback}</option>`);
  }

  /** @param {{ name: string, fallback: string }[]} variables */
  variablesHint(variables) {
    return variables.length ? t('The script reads {0} variables; type to find one.', variables.length) : '';
  }

  /** What the script says as it is in the code to run. @param {string} script */
  async scriptFacts(script) {
    try {
      return readScript(await this.repository.git('show', `HEAD:${script}`), script);
    } catch {
      return { variables: [], logGlob: '' };
    }
  }

  /** Which code runs, and what else a push takes along. */
  async codeFacts() {
    const { repository } = this;
    const [head, branch, status, outbox] = await Promise.all([
      repository.git('log', '-1', '--format=%H %s'),
      repository.git('branch', '--show-current'),
      repository.git('status', '--porcelain', '-z', '--no-renames'),
      repository.loadOutbox(),
    ]);
    this.others = outbox.others;
    const [commit, ...subject] = head.split(' ');
    const paths = status.split('\0').filter(Boolean).map((entry) => entry.slice(3));
    const records = new Set(entriesOf(paths, repository.root).map((entry) => entry.path));
    // Untracked directories are listed with a slash at the end.
    const uncommitted = paths.filter((file) => !records.has(file) && !file.startsWith(`${repository.root}/`));
    const move = this.pinned && this.pinned !== commit;
    /** @param {string} summary @param {string[]} items */
    const more = (summary, items) =>
      html`<details><summary>${summary}</summary><ul>${items.slice(0, 20).map((item) => html`<li>${item}</li>`)}</ul></details>`;
    return html`
      <p class="hint line">${t('Code')}: ${move ? html`<code>${this.pinned.slice(0, 10)}</code>` : html`${branch} @ <code>${commit.slice(0, 10)}</code> ${subject.join(' ')}`}</p>
      ${move &&
      html`<p><label class="check"><input type="checkbox" id="pin"> ${t('Use the Current Code')}: ${branch} @ <code>${commit.slice(0, 10)}</code> ${subject.join(' ')}</label></p>`}
      ${uncommitted.length > 0 &&
      more(
        uncommitted.length === 1
          ? t('1 uncommitted change is not part of it')
          : t('{0} uncommitted changes are not part of it', uncommitted.length),
        uncommitted,
      )}
      ${outbox.others.length > 0 &&
      more(
        outbox.others.length === 1
          ? t('1 more commit is pushed along')
          : t('{0} more commits are pushed along', outbox.others.length),
        outbox.others,
      )}`;
  }

  async showCode() {
    if (!this.saving) {
      await this.panel.webview.postMessage({ code: (await this.codeFacts()).text });
    }
  }

  /**
   * @param {{
   *   type: 'base' | 'script' | 'save',
   *   name: string,
   *   values: Record<string, string>,
   *   edited: Record<string, string>,
   *   share: boolean,
   *   pin: boolean,
   * }} message
   */
  async receive(message) {
    try {
      switch (message.type) {
        case 'script': {
          const { variables, logGlob } = await this.scriptFacts(message.values.script);
          await this.panel.webview.postMessage({
            variables: html`${this.variables(variables)}`.text,
            hint: this.variablesHint(variables),
            logGlob: 'args' in message.values ? '' : logGlob,
          });
          break;
        }
        case 'base':
          await this.chooseBase(message);
          break;
        case 'save':
          await this.save(message);
          break;
      }
    } catch (error) {
      const text = describeError(error);
      this.repository.log.error(text);
      await this.panel.webview.postMessage({ error: text });
    }
  }

  /** @param {{ name: string, edited: Record<string, string> }} message */
  async chooseBase({ name, edited }) {
    const { repository } = this;
    const rows = [...(repository.overview?.experiments ?? []), ...(await repository.loadFinished())];
    /** @type {(vscode.QuickPickItem & { id?: string })[]} */
    const items = rows
      .sort((a, b) => b.id.localeCompare(a.id))
      .map((row) => ({ label: shortName(row.id), description: row.id.slice(0, 8), detail: row.title, id: row.id }));
    const picked = await vscode.window.showQuickPick([...items, { label: t('the template') }], {
      title: t('Start with the settings of'),
      matchOnDetail: true,
    });
    if (picked) {
      this.base = picked.id;
      await this.load();
      // What the user changed stays; everything else comes from the new base.
      const values = Object.fromEntries(this.fields.map((field) => [field.name, field.value]));
      await this.render({ values: { ...values, ...edited }, name });
    }
  }

  /** @param {{ name: string, values: Record<string, string>, share: boolean, pin: boolean }} message */
  async save({ name, values, share: push, pin }) {
    const { repository } = this;
    this.saving = true;
    try {
      const { set, unset } = changesFor(this.fields, values);
      const removed = unset.flatMap((field) => ['--unset', field]);
      if (!this.id) {
        const result = await repository.json(
          ...['new', name, '--allow-dirty', ...(this.base ? ['--from', this.base] : [])],
          ...set.flatMap((change) => ['--set', change]),
          ...removed,
        );
        this.id = String(result.experiment_id);
      } else {
        if (set.length || removed.length) {
          await repository.json('set', this.id, ...set, ...removed);
        }
        if (pin) {
          await repository.json('pin', this.id, '--allow-dirty', '--json');
        }
      }
      const id = this.id;
      try {
        if (!push) {
          await repository.expctl('validate', id);
        } else if (!(await share(repository, { ids: [id], shown: this.others }))) {
          void vscode.window.showInformationMessage(t('{0} is saved, but not pushed.', shortName(id)));
        }
      } catch (error) {
        // Everything is saved, so what is wrong is a matter of editing it.
        await this.load();
        await this.render({ values: {}, name, error: describeError(error) });
        return;
      }
      this.panel.dispose();
      // After a push, a refresh is under way already.
      await (repository.running ?? repository.refresh());
      await this.show(id);
    } finally {
      this.saving = false;
    }
  }
}

module.exports = { RequestForm };
