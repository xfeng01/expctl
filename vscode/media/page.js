// @ts-check
'use strict';

// Runs in the tab that shows one experiment.

(() => {
  // @ts-ignore
  const vscode = acquireVsCodeApi();
  const id = document.querySelector('[data-id]')?.getAttribute('data-id') ?? '';
  const conclusion = /** @type {HTMLTextAreaElement | null} */ (document.getElementById('conclusion'));
  const save = document.querySelector('[data-command=saveReport]');
  const menu = document.querySelector('.menu');
  const folded = () => /** @type {HTMLDetailsElement[]} */ ([...document.querySelectorAll('body > details')]);
  /** @param {Element} element */
  const nameOf = (element) => element.querySelector('summary')?.textContent ?? '';

  /**
   * What the page forgets when it is replaced because something changed.
   * Conclusions that were not saved are kept for every experiment.
   * @type {{ id: string, scroll: number, open: Record<string, boolean>, drafts: Record<string, string> }}
   */
  const state = { id: '', scroll: 0, open: {}, drafts: {}, ...vscode.getState() };

  /** Until what a button started is done, nothing else can be started. @param {boolean} busy */
  const setBusy = (busy) => {
    document.querySelectorAll('button[data-command]').forEach((button) => {
      button.toggleAttribute('disabled', busy || (button === save && !conclusion?.value.trim()));
    });
  };

  const write = () => {
    conclusion?.scrollIntoView({ block: 'center' });
    conclusion?.focus();
  };

  document.addEventListener('click', (event) => {
    const element = /** @type {Element} */ (event.target);
    if (!element.closest('.menu summary')) {
      menu?.removeAttribute('open');
    }
    const target = element.closest('button, a');
    if (!(target instanceof HTMLElement)) {
      return;
    }
    const { command, open, experiment } = target.dataset;
    const href = target.getAttribute('href') ?? '';
    if (command === 'report') {
      write();
    } else if (command === 'saveReport') {
      vscode.postMessage({ command, text: conclusion?.value });
      setBusy(true);
    } else if (command || open || experiment) {
      event.preventDefault();
      vscode.postMessage({ command, open, experiment });
      setBusy(Boolean(command));
    } else if (href && !/^([a-z][a-z0-9+.-]*:|#)/i.test(href)) {
      // A link in a report is relative to the report.
      event.preventDefault();
      vscode.postMessage({ open: decodeURI(href) });
    }
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      menu?.removeAttribute('open');
    } else if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && event.target === conclusion) {
      /** @type {HTMLElement} */ (save).click();
    }
  });
  window.addEventListener('message', ({ data }) => {
    if (data.write) {
      write();
    }
    if (data.idle) {
      setBusy(false);
    }
  });

  // Long texts show their start.
  document.querySelectorAll('.clamp').forEach((text) => {
    const shorten = () => {
      if (text.scrollHeight <= text.clientHeight + 4 || text.nextElementSibling) {
        return;
      }
      const more = document.createElement('button');
      more.className = 'link';
      more.textContent = text.getAttribute('data-more');
      more.addEventListener('click', () => {
        text.classList.remove('clamp');
        more.remove();
      });
      text.after(more);
    };
    shorten();
    // The width is not final yet, and what is folded has no height.
    new ResizeObserver(shorten).observe(text);
  });

  if (conclusion && save) {
    conclusion.value = state.drafts[id] ?? '';
    const changed = () => {
      save.toggleAttribute('disabled', !conclusion.value.trim());
      // A scroll bar would take some of the width while this measures.
      conclusion.style.overflowY = 'hidden';
      conclusion.style.height = 'auto';
      conclusion.style.height = `${conclusion.scrollHeight + 2}px`;
      conclusion.style.overflowY = conclusion.scrollHeight > conclusion.clientHeight ? 'auto' : 'hidden';
      state.drafts[id] = conclusion.value;
      vscode.setState(state);
    };
    changed();
    conclusion.addEventListener('input', changed);
    conclusion.addEventListener('focus', () => vscode.postMessage({ writing: true }));
    // A click on a button takes the focus first, and needs the page as it is.
    conclusion.addEventListener('blur', () =>
      setTimeout(() => {
        if (document.activeElement !== conclusion) {
          vscode.postMessage({ writing: false });
        }
      }, 1000),
    );
  } else {
    delete state.drafts[id];
  }

  // Stay where the reader was.
  if (state.id === id) {
    for (const element of folded()) {
      element.open = state.open[nameOf(element)] ?? element.open;
    }
    window.scrollTo(0, state.scroll);
  }
  const remember = () => {
    state.id = id;
    state.scroll = window.scrollY;
    state.open = Object.fromEntries(folded().map((element) => [nameOf(element), element.open]));
    vscode.setState(state);
  };
  window.addEventListener('scroll', remember);
  folded().forEach((element) => element.addEventListener('toggle', remember));
})();
