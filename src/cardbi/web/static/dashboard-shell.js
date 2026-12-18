/* Presentation adapter. Native controls remain the controller's source of truth. */
(function (global) {
  'use strict';
  function createDashboardShell(host) {
    const cleanup = [];
    let disposed = false;
    const on = (element, type, fn) => {
      if (!element) return;
      element.addEventListener(type, fn);
      cleanup.push(() => element.removeEventListener(type, fn));
    };
    const dialog = host.querySelector('#dashboard-collection-drawer');
    const opener = host.querySelector('#dashboard-open-collection');
    const toggle = host.querySelector('#dashboard-toggle-nav');
    let navOpen = false;
    function nav(open) {
      navOpen = open;
      host.classList.toggle('dashboard-nav-open', open);
      if (toggle) toggle.setAttribute('aria-expanded', String(open));
    }
    function close() { if (dialog && dialog.open) dialog.close(); }
    on(opener, 'click', event => {
      event.preventDefault();
      if (dialog && !dialog.open) dialog.showModal();
    });
    on(dialog, 'close', () => { if (!disposed && opener) opener.focus(); });
    // Native cancel handling supplies Escape and browser focus management.
    host.querySelectorAll('[data-close-collection]').forEach(button => {
      on(button, 'click', event => { event.preventDefault(); close(); });
    });
    // Only an entire pointer gesture outside the dialog can dismiss it.
    let backdropDown = false;
    const outside = event => {
      if (event.target !== dialog) return false;
      const r = dialog.getBoundingClientRect();
      return event.clientX < r.left || event.clientX > r.right ||
        event.clientY < r.top || event.clientY > r.bottom;
    };
    on(dialog, 'pointerdown', event => { backdropDown = outside(event); });
    on(dialog, 'click', event => {
      if (backdropDown && outside(event)) close();
      backdropDown = false;
    });
    on(toggle, 'click', event => { event.preventDefault(); nav(!navOpen); });
    on(host.querySelector('#dashboard-close-nav'), 'click', () => { nav(false); toggle?.focus(); });
    on(host, 'keydown', event => { if (event.key === 'Escape' && navOpen) { nav(false); toggle?.focus(); } });
    on(host, 'click', event => {
      const anchor = event.target.closest && event.target.closest('a[href]');
      if (anchor) {
        if (anchor.getAttribute?.('href') === '#dashboard-actions-panel') {
          const panel = host.querySelector('#dashboard-actions-panel');
          if (panel) panel.open = true;
        }
        nav(false);
      }
    });
    nav(false);
    const adapters = [];
    if (typeof global.TomSelect === 'function') {
      host.querySelectorAll('select[data-search-select]').forEach(select => {
        if (select.tomselect) return;
        const prefix = 'cardbi:';
        const encode = value => prefix + value;
        const saved = ['tabindex', 'aria-hidden'].map(key => [key, select.getAttribute(key)]);
        const hidden = select.hidden;
        const proxy = select.ownerDocument.createElement('select');
        proxy.multiple = select.multiple;
        // No name: the original remains the only form-data control.
        for (const key of ['aria-label', 'aria-labelledby', 'aria-describedby']) {
          if (select.getAttribute(key)) proxy.setAttribute(key, select.getAttribute(key));
        }
        if (!proxy.getAttribute('aria-label') && !proxy.getAttribute('aria-labelledby') && select.labels) {
          proxy.setAttribute('aria-label', Array.from(select.labels, label => label.textContent).join(' '));
        }
        select.after(proxy);
        select.hidden = true;
        select.setAttribute('tabindex', '-1');
        select.setAttribute('aria-hidden', 'true');
        const widget = new global.TomSelect(proxy, {
          create: false, plugins: select.multiple ? ['remove_button'] : [],
          placeholder: select.dataset?.placeholder || '搜索或选择',
          hidePlaceholder: true,
          maxItems: select.multiple ? null : 1
        });
        let syncing = false;
        let disabledState;
        function sync() {
          if (syncing) return;
          syncing = true;
          try {
            const rows = Array.from(select.options);
            const desired = new Set(rows.map(row => encode(row.value)));
            rows.forEach(row => {
              const key = encode(row.value);
              const data = {value: key, text: row.text, disabled: row.disabled};
              const existing = widget.options[key];
              if (!existing) widget.addOption(data);
              else if (existing.text !== row.text || Boolean(existing.disabled) !== row.disabled) widget.updateOption(key, data);
            });
            const values = rows.filter(row => row.selected).map(row => encode(row.value));
            if (JSON.stringify(widget.items) !== JSON.stringify(values)) widget.setValue(values, true);
            Object.keys(widget.options).forEach(key => {
              if (!desired.has(key)) widget.removeOption(key, true);
            });
            const disabled = select.matches(':disabled');
            if (disabled !== disabledState) {
              disabledState = disabled;
              if (disabled) widget.disable(); else widget.enable();
            }
          } finally { syncing = false; }
        }
        function changed() {
          if (syncing || disposed) return;
          const values = new Set(widget.items.filter(key => key.startsWith(prefix)).map(key => key.slice(prefix.length)));
          Array.from(select.options).forEach(option => { option.selected = values.has(option.value); });
          const EventClass = select.ownerDocument.defaultView.Event;
          select.dispatchEvent(new EventClass('change', {bubbles: true}));
          sync(); // A controller listener may have restored the accepted selection.
        }
        widget.on('change', changed);
        on(select, 'change', sync);
        sync();
        cleanup.push(() => {
          widget.off('change', changed);
          select.hidden = hidden;
          saved.forEach(([key, value]) => {
            if (value === null) select.removeAttribute(key); else select.setAttribute(key, value);
          });
        });
        adapters.push({sync, widget, proxy});
      });
    }
    const observer = new global.MutationObserver(() => {
      if (!disposed) adapters.forEach(adapter => adapter.sync());
    });
    observer.observe(host, {
      subtree: true, childList: true, characterData: true, attributes: true,
      attributeFilter: ['disabled', 'selected', 'value', 'label']
    });
    return {dispose() {
      if (disposed) return;
      disposed = true;
      observer.disconnect();
      cleanup.forEach(remove => remove());
      close();
      adapters.forEach(adapter => { adapter.widget.destroy(); adapter.proxy.remove(); });
      nav(false);
    }};
  }
  global.CardBIDashboardShell = {createDashboardShell};
})(window);
