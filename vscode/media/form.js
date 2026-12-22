// @ts-check
'use strict';

// Runs in the form for a request.

(() => {
  // @ts-ignore
  const vscode = acquireVsCodeApi();
  const form = /** @type {HTMLFormElement} */ (document.querySelector('form'));
  const environment = /** @type {HTMLElement} */ (document.getElementById('environment'));
  const texts = /** @type {{ was: string, restore: string }} */ (form.dataset);

  /** @typedef {HTMLInputElement | HTMLTextAreaElement} Control */

  /** @param {string} id */
  const control = (id) => /** @type {Control | null} */ (document.getElementById(id));
  const variables = () => /** @type {HTMLElement[]} */ ([...environment.querySelectorAll('.variable')]);
  /** @param {HTMLElement} row */
  const parts = (row) => ({
    name: /** @type {HTMLInputElement} */ (row.querySelector('.variable-name')),
    value: /** @type {HTMLTextAreaElement} */ (row.querySelector('.variable-value')),
  });
  const named = () => /** @type {Control[]} */ ([...form.querySelectorAll('[name]')]);

  /** Every setting by the name that `expctl set` uses. */
  const values = () => {
    /** @type {Record<string, string>} */
    const all = {};
    for (const { name, value } of named()) {
      all[name] = value;
    }
    for (const row of variables()) {
      const { name, value } = parts(row);
      if (name.value) {
        all[`env.${name.value}`] = value.value;
      }
    }
    return all;
  };

  /** Those that differ from the request that the form started with. */
  const edited = () => {
    /** @type {Record<string, string>} */
    const all = {};
    for (const { name, value, dataset } of named()) {
      if (value !== dataset.original) {
        all[name] = value;
      }
    }
    for (const row of variables()) {
      const { name, value } = parts(row);
      if (name.value && value.value !== value.dataset.original) {
        all[`env.${name.value}`] = value.value;
      }
    }
    return all;
  };

  /** Say next to an input whether it still has the value it started with. @param {Control} input */
  const mark = (input) => {
    const row = input.closest('.variable');
    const state = (row ?? form.querySelector(`label[for="${input.id}"]`))?.querySelector('.state');
    const { original } = input.dataset;
    if (!state || original === undefined || (row && !original && !parts(/** @type {HTMLElement} */ (row)).name.readOnly)) {
      return;
    }
    const changed = input.value !== original;
    input.classList.toggle('changed', changed);
    state.replaceChildren();
    if (changed && original) {
      const restore = document.createElement('button');
      restore.type = 'button';
      restore.className = 'link';
      restore.textContent = texts.restore;
      restore.title = texts.was.replace('{0}', original);
      restore.addEventListener('click', () => {
        input.value = original;
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.focus();
      });
      const was = document.createElement('span');
      was.textContent = original.length <= 40 && input.classList.contains('code') ? texts.was.replace('{0}', original) : '';
      state.append(was, restore);
    }
  };

  /** @param {Control} input */
  const grow = (input) => {
    if (input.tagName === 'TEXTAREA') {
      // A scroll bar would take some of the width while this measures.
      input.style.overflowY = 'hidden';
      input.style.height = 'auto';
      input.style.height = `${input.scrollHeight + 2}px`;
      input.style.overflowY = input.scrollHeight > input.clientHeight ? 'auto' : 'hidden';
    }
  };

  /** @param {EventTarget | null} target */
  const refresh = (target) => {
    if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) {
      grow(target);
      mark(target);
    }
  };
  const refreshAll = () => form.querySelectorAll('input, textarea').forEach(refresh);

  const addVariable = () => {
    const template = /** @type {HTMLTemplateElement} */ (environment.querySelector('template'));
    environment.append(template.content.cloneNode(true));
    parts(variables().at(-1) ?? environment).name.focus();
  };

  /** @param {boolean} busy */
  const setBusy = (busy) => {
    form.querySelectorAll('footer button').forEach((button) => button.toggleAttribute('disabled', busy));
  };

  /** The log pattern that the script chosen before suggested. */
  let suggested = control('log_glob')?.value;

  form.addEventListener('input', (event) => refresh(event.target));
  form.addEventListener('change', (event) => {
    const input = /** @type {HTMLInputElement} */ (event.target);
    if (input.id === 'script') {
      vscode.postMessage({ type: 'script', values: values() });
    } else if (input.classList.contains('variable-name')) {
      // Show what the script does without the variable.
      const option = document.querySelector(`#variables option[value="${CSS.escape(input.value)}"]`);
      parts(/** @type {HTMLElement} */ (input.closest('.variable'))).value.placeholder = option?.textContent ?? '';
    }
  });
  form.addEventListener('click', (event) => {
    const button = /** @type {Element} */ (event.target).closest('[data-command]');
    switch (button?.getAttribute('data-command')) {
      case 'add':
        addVariable();
        break;
      case 'remove':
        button?.closest('.variable')?.remove();
        break;
      case 'base':
        vscode.postMessage({ type: 'base', name: control('name')?.value ?? '', edited: edited() });
        break;
    }
  });
  // A message about an input that is folded away would have no place to appear.
  form.addEventListener('invalid', (event) => {
    /** @type {Element} */ (event.target).closest('details')?.setAttribute('open', '');
  }, true);
  // What is folded had no height when the others got theirs.
  form.querySelector('.settings')?.addEventListener('toggle', refreshAll);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const { submitter } = /** @type {SubmitEvent} */ (event);
    setBusy(true);
    /** @type {HTMLElement} */ (document.getElementById('error')).textContent = '';
    vscode.postMessage({
      type: 'save',
      name: control('name')?.value ?? '',
      values: values(),
      share: submitter?.getAttribute('value') === 'share',
      pin: /** @type {HTMLInputElement | null} */ (document.getElementById('pin'))?.checked ?? false,
    });
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
      form.requestSubmit(/** @type {HTMLElement} */ (form.querySelector('button.primary')));
    } else if (
      event.key === 'Enter' &&
      /** @type {Element} */ (event.target).matches('input, .variable-value')
    ) {
      // Too easily hit to create and push something, and no variable has two lines.
      event.preventDefault();
    }
  });

  window.addEventListener('message', ({ data }) => {
    if (data.error !== undefined) {
      const error = /** @type {HTMLElement} */ (document.getElementById('error'));
      error.textContent = data.error;
      setBusy(false);
    }
    if (data.code !== undefined) {
      const pin = /** @type {HTMLInputElement | null} */ (document.getElementById('pin'))?.checked;
      /** @type {HTMLElement} */ (document.getElementById('code')).innerHTML = data.code;
      const box = /** @type {HTMLInputElement | null} */ (document.getElementById('pin'));
      if (box) {
        box.checked = pin ?? false;
      }
    }
    if (data.variables !== undefined) {
      /** @type {HTMLElement} */ (document.getElementById('variables')).innerHTML = data.variables;
      /** @type {HTMLElement} */ (document.getElementById('variables-hint')).textContent = data.hint;
    }
    const log = control('log_glob');
    if (data.logGlob && log && log.value === suggested) {
      log.value = suggested = data.logGlob;
      refresh(log);
    }
  });

  refreshAll();
  // The height that a text needs depends on the width, which a scroll bar changes too.
  let width = 0;
  new ResizeObserver(() => {
    if (form.clientWidth !== width) {
      width = form.clientWidth;
      refreshAll();
    }
  }).observe(form);
  (control('name') ?? control('title'))?.focus();
})();
