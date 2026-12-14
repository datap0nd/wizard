// Wizard's helpers for Gemini's portal scripts, available as W in every evaluate step. They carry what Metronome
// learned driving ASAP (MicroStrategy Web inside a portal shell) and GSCM (TOBESOFT Nexacro) into reusable calls, so a
// script reads data instead of rediscovering the portal. Every helper only reads; the browser refuses writes anyway.
const W = (() => {
  const W = {};
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  W.sleep = sleep;

  // A failure with a code Wizard reads ([CODE] at the start of the message, failures.py): what its bounded recovery
  // acts on in code, and what the run's record says happened.
  W.fail = (code, message) => { const error = new Error(`[${code}] ${message}`); error.code = code; throw error; };
  // Metadata kept for this tab (sessionStorage: this person's own browser profile, gone when the browser closes): a
  // menu, a resolved target, a prompt list, a definition. Never rows, never a token. A read that fails keeps nothing.
  W.cache = async (key, ms, read) => {
    const name = 'wizard:cache:' + key;
    try {
      const kept = JSON.parse(sessionStorage.getItem(name) || 'null');
      if (kept && Date.now() - kept.at < ms) return kept.value;
    } catch (e) { /* no storage on this page */ }
    const value = await read();
    try { sessionStorage.setItem(name, JSON.stringify({at: Date.now(), value})); } catch (e) { /* too large, or no storage */ }
    return value;
  };
  W.cache.clear = (prefix = '') => {
    try { for (const key of Object.keys(sessionStorage)) if (key.startsWith('wizard:cache:' + prefix)) sessionStorage.removeItem(key); } catch (e) { /* none */ }
  };

  // A value that survives the trip back to Wizard: no DOM nodes, functions or cycles, bounded size.
  W.plain = (value, depth = 0, seen = new WeakSet()) => {
    if (value === undefined) return null;
    if (value === null || typeof value === 'boolean' || typeof value === 'string') return value;
    if (typeof value === 'number') return Number.isFinite(value) ? value : String(value);
    if (typeof value === 'bigint') return value.toString();
    if (typeof value === 'function') return null;
    if (depth > 12) return '…';
    if (typeof Node !== 'undefined' && value instanceof Node) return W.describe(value);
    if (value instanceof Date) return value.toISOString();
    if (typeof value !== 'object') return String(value);
    if (seen.has(value)) return '(cycle)';
    seen.add(value);
    const listLike = Array.isArray(value) || (typeof NodeList !== 'undefined' && value instanceof NodeList) ||
      (typeof HTMLCollection !== 'undefined' && value instanceof HTMLCollection);
    if (listLike) return Array.from(value).slice(0, 100000).map(v => W.plain(v, depth + 1, seen));
    const out = {};
    let n = 0;
    for (const key of Object.keys(value)) {
      if (n++ > 500) { out['…'] = 'more keys'; break; }
      try { out[key] = W.plain(value[key], depth + 1, seen); } catch (e) { out[key] = '(unreadable)'; }
    }
    return out;
  };

  // A table ({columns, rows}: what W.nexacro.read, readGrid, bookmarks and menu return) as a list of row objects, to
  // filter or map in a script. Return the table itself to cite it.
  W.objects = table => (table && Array.isArray(table.rows) ? table.rows.map(r => Object.fromEntries((table.columns || []).map((c, i) => [c, r[i]]))) : []);

  W.text = el => (el ? (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim() : '');
  W.visible = el => {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  W.describe = el => {
    if (!el || el.nodeType !== 1) return null;
    return {tag: el.tagName.toLowerCase(), id: el.id || undefined, text: W.text(el).slice(0, 120) || undefined,
            role: el.getAttribute('role') || undefined, name: el.getAttribute('name') || el.getAttribute('aria-label') || undefined};
  };
  W.waitFor = async (check, ms = 30000, every = 250) => {
    const end = Date.now() + ms;
    while (Date.now() < end) {
      try { const value = await check(); if (value) return value; } catch (e) { /* not yet */ }
      await sleep(every);
    }
    throw new Error(`waited ${Math.round(ms / 1000)} s without the condition becoming true`);
  };
  W.fetchText = async (url, options = {}) => {
    const response = await fetch(url, {credentials: 'include', ...options});
    const text = await response.text();
    return {status: response.status, ok: response.ok, contentType: (response.headers.get('content-type') || '').split(';')[0], text};
  };
  W.fetchJson = async (url, options = {}) => {
    const result = await W.fetchText(url, {headers: {Accept: 'application/json', ...(options.headers || {})}, ...options});
    try { result.json = JSON.parse(result.text); } catch (e) { result.json = null; }
    delete result.text;
    return result;
  };

  // Tables on screen: an HTML table (or ARIA grid) as {columns, rows, total_rows}.
  W.readTable = (target = 'table', nth = 0) => {
    let el = target;
    if (typeof target === 'string') {
      const text = target.startsWith('text=') ? target.slice(5) : null;
      const found = text
        ? [...document.querySelectorAll('table, [role=grid]')].filter(t => W.text(t).includes(text))
        : [...document.querySelectorAll(target)];
      el = found.filter(W.visible)[nth] || found[nth];
    }
    if (!el) throw new Error(`no table matches ${String(target)}`);
    const table = el.matches('table, [role=grid]') ? el : el.querySelector('table, [role=grid]') || el;
    const rowEls = [...table.querySelectorAll('tr, [role=row]')];
    const grid = [];
    const spans = [];
    rowEls.forEach((tr, r) => {
      const cells = [...tr.children].filter(c => c.matches('td, th, [role=cell], [role=gridcell], [role=columnheader], [role=rowheader]'));
      const row = grid[r] = grid[r] || [];
      let c = 0;
      for (const cell of cells) {
        while (row[c] !== undefined) c++;
        const colspan = Math.min(Number(cell.getAttribute('colspan')) || 1, 50), rowspan = Math.min(Number(cell.getAttribute('rowspan')) || 1, 50);
        const value = W.text(cell);
        for (let dr = 0; dr < rowspan; dr++) for (let dc = 0; dc < colspan; dc++) {
          grid[r + dr] = grid[r + dr] || [];
          grid[r + dr][c + dc] = value;
        }
        if (cell.matches('th, [role=columnheader]')) spans[r] = true;
        c += colspan;
      }
    });
    // Header rows: the leading rows made of header cells; without any, the first row names the columns.
    let headerCount = 0;
    while (headerCount < grid.length && spans[headerCount]) headerCount++;
    headerCount = Math.max(1, headerCount);
    const width = Math.max(0, ...grid.map(r => (r ? r.length : 0)));
    const columns = [];
    for (let c = 0; c < width; c++) {
      const parts = [];
      for (let r = 0; r < headerCount; r++) { const v = grid[r] && grid[r][c]; if (v && parts[parts.length - 1] !== v) parts.push(v); }
      let name = parts.join(' / ') || `column_${c + 1}`;
      while (columns.includes(name)) name += '_';
      columns.push(name);
    }
    const rows = grid.slice(headerCount).filter(r => r && r.some(v => v !== '' && v !== undefined))
      .map(r => columns.map((_, c) => W.number(r[c])));
    return {columns, rows, total_rows: rows.length};
  };
  // "1,234.5" -> 1234.5, "(12)" -> -12, "12%" stays text; anything else unchanged.
  W.number = value => {
    if (typeof value !== 'string') return value === undefined ? null : value;
    const t = value.trim();
    if (!/^\(?-?[\d,]*\.?\d+\)?$/.test(t) || (t.includes(',') && !/^\(?-?\d{1,3}(,\d{3})*(\.\d+)?\)?$/.test(t))) return value;
    const n = Number(t.replace(/[(),]/g, ''));
    return Number.isFinite(n) ? (t.startsWith('(') ? -n : n) : value;
  };

  // What is on this page, for exploring: controls with a selector to click, tables, frames, text, and which portal
  // technology is present. Secrets are never included (W.mstr.session() reports only whether the session is signed in).
  W.look = (limit = 60) => {
    const controls = [];
    const seen = new Set();
    const selectorFor = el => {
      if (el.id && document.querySelectorAll(`[id="${CSS.escape(el.id)}"]`).length === 1) return `[id="${el.id}"]`;
      const name = el.getAttribute('name');
      if (name) return `${el.tagName.toLowerCase()}[name="${name}"]`;
      const text = W.text(el);
      if (text && text.length <= 60) return `text=${text}`;
      return null;
    };
    for (const el of document.querySelectorAll('a, button, input, select, textarea, [role=button], [role=link], [role=tab], [role=menuitem], [role=option], [role=combobox], [onclick], [id*="btn_"], [id*="cbo_"], [id*="grd_"]')) {
      if (controls.length >= limit) break;
      if (!W.visible(el)) continue;
      const own = el.id ? el.id.split(':')[0] : '';
      if (own && seen.has(own)) continue;
      if (own) seen.add(own);
      const label = W.text(el).slice(0, 80) || el.getAttribute('aria-label') || el.getAttribute('title') || el.value || el.getAttribute('placeholder') || '';
      controls.push({kind: el.getAttribute('role') || el.type || el.tagName.toLowerCase(), label: String(label).slice(0, 80),
                     selector: selectorFor(el), id: own.length > 100 ? '…' + own.slice(-100) : own || undefined});
    }
    const tables = [...document.querySelectorAll('table, [role=grid]')].filter(W.visible).slice(0, 12).map((t, i) => {
      const rows = t.querySelectorAll('tr, [role=row]');
      const head = rows[0] ? [...rows[0].children].map(W.text).slice(0, 20) : [];
      return {index: i, rows: rows.length, first_row: head, id: t.id || undefined};
    }).filter(t => t.rows > 1);
    const tech = {nexacro: typeof nexacro !== 'undefined' && !!nexacro && typeof nexacro.getApplication === 'function',
                  microstrategy_session: !!W.mstr.globals(), content_frame: !!document.querySelector('iframe#content-frame'),
                  superset: !!document.querySelector('#app[data-bootstrap]') || location.pathname.startsWith('/superset')};
    if (tech.nexacro) {
      try { tech.nexacro_report_forms = W.nexacro.activeForms(); tech.nexacro_busy = W.nexacro.busy(); } catch (e) { /* not ready */ }
    }
    const loading = !!document.querySelector('#loading-spinner-container, .loading-spinner-container, .loading-overlay') &&
      [...document.querySelectorAll('#loading-spinner-container, .loading-spinner-container, .loading-overlay')].some(W.visible);
    return {title: document.title, url: location.pathname + location.search.slice(0, 200), technology: tech, loading,
            controls, tables, text: (document.body ? document.body.innerText : '').replace(/\n{2,}/g, '\n').slice(0, 3000),
            captured_requests: W.requests().length};
  };

  // Data requests this page made (kept in the page by Wizard). Each: {index, method, url, status, contentType, size,
  // body (first 500 characters), at}. W.request(i) is the full one; W.replay(i, change) sends it again.
  const store = () => (typeof window !== 'undefined' && window.__wizardRequests) || [];
  W.requests = (pattern = null) => store().map((r, index) => ({index, method: r.method, url: r.url.slice(0, 4000), status: r.status,
    contentType: r.contentType, size: r.size, body: r.body ? String(r.body).slice(0, 200000) : null, at: r.at, via: r.via}))
    .filter(r => !pattern || (pattern instanceof RegExp ? pattern.test(r.url) : r.url.includes(pattern)));
  W.request = index => {
    const all = store();
    const item = typeof index === 'number' ? all[index] : [...all].reverse().find(r => (index instanceof RegExp ? index.test(r.url) : r.url.includes(index)));
    if (!item) throw new Error(`no captured request ${String(index)}; W.requests() lists them`);
    return item;
  };
  // Send a captured request again, changing its body or URL: change = {body} | {replace: [[from, to], ...]} | {url}.
  // Uses the page's own session; Wizard still refuses anything that would write.
  W.replay = async (index, change = {}) => {
    const item = W.request(index);
    let body = change.body !== undefined ? change.body : item.body;
    let url = change.url || item.url;
    for (const [from, to] of change.replace || []) {
      body = typeof body === 'string' ? body.split(from).join(to) : body;
    }
    const headers = {...item.headers, ...(change.headers || {})};
    for (const name of Object.keys(headers)) if (/^(content-length|cookie|host)$/i.test(name)) delete headers[name];
    const response = await fetch(url, {method: item.method, headers, body: item.method === 'GET' ? undefined : body, credentials: 'include'});
    const text = await response.text();
    return {status: response.status, contentType: (response.headers.get('content-type') || '').split(';')[0], text};
  };
  // A response body in any format the portals use, as {datasets: {name: {columns, rows}}, parameters}.
  W.parse = text => {
    const t = String(text || '');
    if (t.startsWith('SSV')) return W.parseSSV(t);
    const s = t.trimStart();
    if (s.startsWith('<')) return W.parseXML(t);
    if (s.startsWith('{') || s.startsWith('[')) return {json: JSON.parse(t)};
    return {text: t.slice(0, 5000)};
  };
  // Nexacro SSV: records end with \x1e, units with \x1f, \x03 is null. Datasets start "Dataset:name", then a
  // "_RowType_" column record, then rows whose first unit is the row type.
  W.parseSSV = text => {
    const RS = '\x1e', US = '\x1f', NULL = '\x03';
    const records = String(text).split(RS);
    const out = {parameters: {}, datasets: {}};
    let current = null;
    for (let i = 1; i < records.length; i++) {
      const record = records[i].replace(/^\r?\n/, '');
      if (record === '' || record === '\r\n') { current = null; continue; }
      if (record.startsWith('Dataset:')) { current = {columns: [], rows: []}; out.datasets[record.slice(8).trim()] = current; continue; }
      if (current && record.startsWith('_RowType_')) { current.columns = record.split(US).slice(1).map(c => c.split(':')[0]); continue; }
      if (current && record.startsWith('_Const_')) continue;
      if (current && current.columns.length) {
        const units = record.split(US);
        if (units[0] === 'D') continue;
        current.rows.push(current.columns.map((_, c) => (units[c + 1] === NULL || units[c + 1] === undefined ? null : W.number(units[c + 1]))));
        continue;
      }
      for (const unit of record.split(US)) {
        const at = unit.indexOf('=');
        if (at > 0) out.parameters[unit.slice(0, at).split(':')[0]] = unit.slice(at + 1);
      }
    }
    return out;
  };
  // Nexacro (and generic) XML datasets: <Parameter id=…>, <Dataset id=…><ColumnInfo><Column id=…/>…<Rows><Row><Col id=…>.
  W.parseXML = text => {
    const doc = new DOMParser().parseFromString(String(text), 'application/xml');
    const out = {parameters: {}, datasets: {}};
    for (const p of doc.getElementsByTagName('Parameter')) out.parameters[p.getAttribute('id')] = p.textContent;
    for (const ds of doc.getElementsByTagName('Dataset')) {
      const columns = [...ds.getElementsByTagName('Column')].map(c => c.getAttribute('id'));
      const rows = [...ds.getElementsByTagName('Row')].filter(r => r.getAttribute('type') !== 'delete').map(r => {
        const values = {};
        for (const col of r.getElementsByTagName('Col')) values[col.getAttribute('id')] = col.textContent;
        return columns.map(c => (c in values ? W.number(values[c]) : null));
      });
      out.datasets[ds.getAttribute('id')] = {columns, rows};
    }
    return out;
  };

  // ---- GSCM: TOBESOFT Nexacro (from Metronome's GSCM adapter) ------------------------------------------------------
  // DOM ids are component paths (mainframe.VFrameSet.WorkFrame0.form.grd_list); a ":text"/":icontext" suffix is the
  // rendered caption of the component before it. Report windows are WorkFrame<N>; mainframe.waitwindow is the busy
  // overlay. Data lives in Datasets: read them instead of the screen.
  W.nexacro = {
    app: () => {
      if (typeof nexacro === 'undefined' || !nexacro || typeof nexacro.getApplication !== 'function') {
        throw new Error('nexacro is not in this frame; try the page itself or another frame');
      }
      return nexacro.getApplication();
    },
    resolve: path => {
      const pick = (col, key) => {
        if (!col) return null;
        try { if (col[key] != null) return col[key]; } catch (e) { /* no such key */ }
        try { if (Array.isArray(col)) { const named = col.find(x => x && (x.name === key || x.id === key)); if (named) return named; } } catch (e) { /* none */ }
        try { if (typeof col.get_item === 'function') { const v = col.get_item(key); if (v != null) return v; } } catch (e) { /* none */ }
        return null;
      };
      const parts = String(path || '').split(':', 1)[0].split('.')
        .filter(part => part && part !== '__proto__' && part !== 'prototype' && part !== 'constructor');
      const walk = (start, steps) => {
        let c = start;
        for (const part of steps) {
          let next = null;
          try { if (c && c[part] != null) next = c[part]; } catch (e) { /* not a property */ }
          if (!next && c) for (const k of ['components', 'frames', 'tabpages', 'all']) { try { next = pick(c[k], part); } catch (e) { /* none */ } if (next) break; }
          if (!next) return null;
          c = next;
        }
        return c;
      };
      const found = walk(W.nexacro.app(), parts);
      if (found || !parts.length) return found;
      // A pop-up (a Configuration dialog) is not under the application: its path starts with the pop-up's own name.
      for (const frame of W.nexacro.popupFrames()) {
        if (String(frame.name || frame.id || '') === parts[0]) { const inside = walk(frame, parts.slice(1)); if (inside) return inside; }
      }
      return null;
    },
    busy: () => {
      const o = document.getElementById('mainframe.waitwindow');
      if (!o) return false;
      const s = getComputedStyle(o);
      return s.display !== 'none' && s.visibility !== 'hidden' && o.getClientRects().length > 0;
    },
    // Waits until the overlay has been hidden for six checks in a row (Metronome's rule), at most ms.
    idle: async (ms = 120000) => {
      let quiet = 0;
      await W.waitFor(() => { quiet = W.nexacro.busy() ? 0 : quiet + 1; return quiet >= 6; }, ms, 500);
      return true;
    },
    // The visible report forms (WorkFrame<N>.form paths); usually exactly one is the active report.
    activeForms: () => {
      const wf = /(?:^|\.)work_?frame\d*(?:\.|$)/i;
      const bad = /(?:^|\.)(?:topframe|mdiframe|leftframe|bottomframe|setting\d*|waitwindow)(?:\.|$)/i;
      const out = new Set();
      for (const el of document.querySelectorAll('[id]')) {
        const id = String(el.id).split(':', 1)[0];
        if (!wf.test(id) || bad.test(id) || !W.visible(el)) continue;
        const m = id.match(/^(.*?work_?frame\d*)\.form(?:\.|$)/i);
        if (m) out.add(m[1] + '.form');
      }
      return [...out];
    },
    // The report title shown in a form (Metronome reads the sta_/lbl_/txt_ ...title component).
    title: formPath => {
      const form = String(formPath || W.nexacro.activeForms()[0] || '');
      const ids = [...document.querySelectorAll('[id]')].map(e => String(e.id).split(':', 1)[0])
        .filter(id => id.startsWith(form) && /(sta|lbl|txt)_?(user)?(bookmark|report)?_?(name|title)$/i.test(id));
      for (const id of ids) {
        const c = W.nexacro.resolve(id);
        try { const v = c && (typeof c.get_text === 'function' ? c.get_text() : c.text); if (v) return String(v); } catch (e) { /* next */ }
      }
      return null;
    },
    dataset: (owner, name) => {
      let ds = null;
      try { ds = owner[name] || (owner.datasets && (owner.datasets[name] || (typeof owner.datasets.get_item === 'function' && owner.datasets.get_item(name)))) || (owner.form && owner.form[name]); } catch (e) { /* none */ }
      return ds || null;
    },
    // The Dataset a Grid shows (getBindDataset, _binddataset, binddataset name looked up through the parents).
    boundDataset: grid => {
      if (typeof grid === 'string') grid = W.nexacro.resolve(grid);
      if (!grid) return null;
      let ds = null, name = null;
      try { if (typeof grid.getBindDataset === 'function') ds = grid.getBindDataset(); } catch (e) { /* older build */ }
      try { if (!ds && grid._binddataset) ds = grid._binddataset; } catch (e) { /* none */ }
      try { if (!ds && grid.binddataset) name = grid.binddataset; } catch (e) { /* none */ }
      try { if (!name && !ds && typeof grid.get_binddataset === 'function') name = grid.get_binddataset(); } catch (e) { /* none */ }
      if (typeof ds === 'string') { name = ds; ds = null; }
      if (!ds && name) {
        name = String(name).replace(/^@/, '');
        let o = grid;
        for (let d = 0; o && d < 12 && !ds; d++) { ds = W.nexacro.dataset(o, name); try { o = o.parent; } catch (e) { o = null; } }
        try { ds = ds || W.nexacro.app()[name]; } catch (e) { /* none */ }
      }
      return ds;
    },
    columns: ds => {
      const cols = [];
      if (!ds || typeof ds !== 'object') return cols;
      try {
        if (typeof ds.getColCount === 'function' && typeof ds.getColID === 'function') {
          for (let i = 0; i < ds.getColCount(); i++) cols.push(ds.getColID(i));
        }
      } catch (e) { /* fall back below */ }
      if (!cols.length) {
        try { for (const info of (ds.colinfos || [])) cols.push(info.id || info.name); } catch (e) { /* none */ }
      }
      return cols.filter(Boolean);
    },
    // The Datasets a form holds itself (its objects: the search's input datasets, the reply's), bound to anything or not.
    ownDatasets: form => {
      const out = [], seen = new Set();
      const consider = (key, ds) => {
        if (!ds || typeof ds !== 'object' || typeof ds.getRowCount !== 'function' || typeof ds.getColumn !== 'function' ||
            seen.has(ds)) return;
        seen.add(ds);
        out.push({name: String(ds.name || ds.id || key), ds});
      };
      for (const k of ['objects', 'all']) {
        let col; try { col = form && form[k]; } catch (e) { continue; }
        if (!col || typeof col.length !== 'number') continue;
        for (let i = 0; i < col.length && i < 5000; i++) { try { const item = col[i]; consider(item && (item.name || item.id), item); } catch (e) { /* skip */ } }
      }
      try { for (const key of Object.keys(form || {})) { try { consider(key, form[key]); } catch (e) { /* a getter that throws */ } } } catch (e) { /* none */ }
      return out;
    },
    // A form given as a path ('mainframe....WorkFrame0.form', W.nexacro.activeForms()) or as the form itself.
    form: target => {
      if (target && typeof target === 'object') return target;
      const found = target ? W.nexacro.resolve(target) : null;
      if (!found) throw new Error(`no component at ${target}: give a form's path as W.nexacro.activeForms() lists them, or the form itself`);
      return found;
    },
    // A Dataset by name: a path, an application Dataset, or one a report form (or an open pop-up) holds.
    findDataset: name => {
      const key = String(name || '').replace(/^@/, '');
      let ds = null;
      try { ds = W.nexacro.resolve(key); } catch (e) { /* not a path */ }
      if (ds && typeof ds.getRowCount === 'function') return ds;
      try { ds = W.nexacro.app()[key]; } catch (e) { ds = null; }
      if (ds && typeof ds.getRowCount === 'function') return ds;
      const forms = [];
      try { for (const f of W.nexacro.activeForms()) { const c = W.nexacro.resolve(f); if (c) forms.push(c); } } catch (e) { /* none */ }
      try { for (const frame of W.nexacro.popupFrames()) { if (frame && frame.form) forms.push(frame.form); } } catch (e) { /* none */ }
      for (const form of forms) {
        const hit = W.nexacro.dataset(form, key) || (W.nexacro.ownDatasets(form).find(d => d.name === key) || {}).ds;
        if (hit && typeof hit.getRowCount === 'function') return hit;
      }
      return null;
    },
    // A Dataset as a table. limit caps the rows read (all by default); columns defaults to every column.
    read: (ds, {columns = null, limit = Infinity, unfiltered = false} = {}) => {
      const asked = ds;
      if (typeof ds === 'string') ds = W.nexacro.findDataset(ds);
      if (!ds || typeof ds.getRowCount !== 'function') {
        throw new Error(typeof asked === 'string'
          ? `no Dataset named ${asked} in the application, the report forms or the open pop-ups: W.nexacro.datasets(form) lists a form's`
          : `not a Dataset (${asked === undefined ? 'undefined' : asked === null ? 'null' : typeof asked}): pass a Dataset's name or W.nexacro.boundDataset(grid)`);
      }
      const cols = columns || W.nexacro.columns(ds);
      const nf = unfiltered && typeof ds.getRowCountNF === 'function' && typeof ds.getColumnNF === 'function';
      const total = nf ? ds.getRowCountNF() : ds.getRowCount();
      const rows = [];
      for (let r = 0; r < Math.min(total, limit); r++) {
        rows.push(cols.map(c => { const v = nf ? ds.getColumnNF(r, c) : ds.getColumn(r, c); return v === undefined ? null : W.plain(v); }));
      }
      return {columns: cols, rows, total_rows: total, dataset: String(ds.name || ds.id || '')};
    },
    // Every Dataset bound to a component inside a form (grids, combos), with its size and the component's path:
    // where a report's data is. W.nexacro.read(W.nexacro.boundDataset(entry.path)) reads one.
    datasets: formPath => {
      const app = W.nexacro.app();
      const root = formPath ? W.nexacro.form(formPath) : app.mainframe;
      if (typeof formPath === 'object' && formPath) formPath = String(formPath._unique_id || formPath.name || formPath.id || 'form');
      const out = [], seen = new Set();
      const visit = (c, path, d) => {
        if (!c || typeof c !== 'object' || d > 16 || seen.has(c)) return;
        seen.add(c);
        let ds = null;
        try { if (typeof c.getBindDataset === 'function' || c.binddataset) ds = W.nexacro.boundDataset(c); } catch (e) { /* none */ }
        if (ds && typeof ds.getRowCount === 'function') {
          out.push({path, component: String(c.name || c.id || ''), dataset: String(ds.name || ds.id || ''), rows: ds.getRowCount(),
                    columns: W.nexacro.columns(ds)});
        }
        for (const k of ['components', 'frames']) {
          let children; try { children = c[k]; } catch (e) { continue; }
          if (!children || typeof children.length !== 'number') continue;
          for (let i = 0; i < children.length && i < 5000; i++) {
            try { const child = children[i]; visit(child, `${path}.${child.name || child.id || i}`, d + 1); } catch (e) { /* skip */ }
          }
        }
        try { if (c.form) visit(c.form, `${path}.form`, d + 1); } catch (e) { /* none */ }
      };
      visit(root, formPath || 'mainframe', 0);
      // Then the form's own Datasets nothing on screen shows (a search's inputs, a reply kept apart): read one by name.
      if (formPath) {
        const shown = new Set(out.map(o => o.dataset));
        for (const {name, ds} of W.nexacro.ownDatasets(root)) {
          if (shown.has(name)) continue;
          let rows = null; try { rows = ds.getRowCount(); } catch (e) { /* none */ }
          out.push({path: null, component: null, dataset: name, rows, columns: W.nexacro.columns(ds), bound: false});
        }
      }
      return out;
    },
    // The rows a Grid shows: W.nexacro.readGrid('mainframe.VFrameSet.WorkFrame0.form.grd_list').
    readGrid: (grid, options = {}) => {
      const ds = W.nexacro.boundDataset(grid);
      if (!ds) throw new Error(`no Dataset is bound to ${typeof grid === 'string' ? grid : 'that grid'}`);
      return W.nexacro.read(ds, options);
    },
    // The person's GSCM bookmarks (Setting > Favorite), from the application dataset gds_bookmark. A scope tab's rows
    // load only after the tab was opened once in the Favorite dialog.
    bookmarks: () => {
      const ds = W.nexacro.app().gds_bookmark;
      if (!ds) return null;
      const columns = ['userreportid', 'userreportname', 'publicscope', 'scope', 'gbm', 'menuscope', 'menuid', 'menuname', 'menugroupid', 'menugroupname'];
      return W.nexacro.read(ds, {columns, unfiltered: true});
    },
    // The menu tree as one table to return and cite: the application Dataset of menus, every row. GSCM keeps it in
    // gds_topMenu (seen on the work PC, 29 Oct 2026); otherwise the biggest application Dataset named like a menu.
    // other_menu_datasets names the rest (a left or favourite menu). menu(name) reads a named one.
    menu: (name = null) => {
      const app = W.nexacro.app();
      const menus = W.nexacro.appDatasets().filter(s => /menu/i.test(s.name));
      const chosen = name || (menus.find(s => /^gds_?top_?menu$/i.test(s.name)) || menus[0] || {}).name;
      const ds = chosen ? W.nexacro.lookup(app, chosen) : null;
      if (!ds) throw new Error(`no menu Dataset${name ? ` named ${name}` : ''}: W.nexacro.appDatasets() lists the application's Datasets`);
      return {...W.nexacro.read(ds), dataset: chosen,
              other_menu_datasets: menus.filter(s => s.name !== chosen).map(s => `${s.name} (${s.rows} rows)`)};
    },
    // A Dataset by name as a component sees it: its own form, then each parent, then the application.
    lookup: (owner, name) => {
      name = String(name || '').replace(/^@/, '');
      let o = owner, ds = null;
      for (let d = 0; o && d < 12 && !ds; d++) { ds = W.nexacro.dataset(o, name); try { o = o.parent; } catch (e) { o = null; } }
      try { ds = ds || W.nexacro.app()[name]; } catch (e) { /* none */ }
      return ds && typeof ds.getRowCount === 'function' ? ds : null;
    },
    // The application's own Datasets (gds_*: the menu tree, codes, the user, bookmarks), biggest first: the menu
    // Dataset lists every report with its menu id, so the reports are found without clicking through menus.
    appDatasets: () => {
      const app = W.nexacro.app();
      const out = [], seen = new Set();
      const consider = (name, ds) => {
        if (!ds || typeof ds !== 'object' || typeof ds.getRowCount !== 'function' || seen.has(ds)) return;
        seen.add(ds);
        out.push({name: String(ds.name || ds.id || name), rows: ds.getRowCount(), columns: W.nexacro.columns(ds)});
      };
      for (const key of Object.keys(app)) { try { consider(key, app[key]); } catch (e) { /* a getter that throws */ } }
      try {
        const all = app.all;
        if (all && typeof all.length === 'number') for (let i = 0; i < all.length && i < 2000; i++) { try { const item = all[i]; consider(item && (item.name || item.id), item); } catch (e) { /* skip */ } }
      } catch (e) { /* no collection */ }
      return out.sort((a, b) => b.rows - a.rows);
    },
    // The pop-up windows open now (a report's Configuration dialog, a filter picker): Nexacro keeps them apart from
    // mainframe, so a walk from the application never meets them.
    popupFrames: () => {
      const out = [];
      try {
        const frames = typeof nexacro.getPopupFrames === 'function' ? nexacro.getPopupFrames() : null;
        const count = frames ? (typeof frames.length === 'number' ? frames.length : (frames.get_length ? frames.get_length() : 0)) : 0;
        for (let i = 0; i < count; i++) {
          const frame = frames[i] || (typeof frames.get_item === 'function' ? frames.get_item(i) : null);
          if (frame) out.push(frame);
        }
      } catch (e) { /* none open */ }
      return out;
    },
    // Every visible control whose caption, name or id matches `pattern` (text or RegExp), anywhere on screen: the report
    // and its toolbar (MdiFrame: a report's Configuration button may sit there, not in the report form), the top bar and
    // pop-ups. Read from the page's own ids (component paths; a caption is the element with the ":text" suffix), so
    // each match has a selector a click step can use.
    find: (pattern, {limit = 1000} = {}) => {
      const re = pattern instanceof RegExp ? pattern : new RegExp(String(pattern).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
      const found = new Map();
      for (const el of document.querySelectorAll('[id]')) {
        const id = String(el.id);
        const path = id.split(':', 1)[0];
        const label = document.getElementById(path + ':text') || document.getElementById(path + ':icontext');
        const caption = label ? (label.innerText || label.textContent || '').trim() : '';
        const name = path.split('.').pop() || '';
        if (!(caption && re.test(caption)) && !re.test(name)) continue;
        const owner = document.getElementById(path) || el;
        if (!W.visible(owner) || found.has(path)) continue;
        let type = '', enable = null;
        try { const c = W.nexacro.resolve(path); if (c) { type = String(c._type_name || ''); enable = c.enable === false ? false : true; } } catch (e) { /* not resolvable */ }
        found.set(path, {path, name, text: caption || null, type: type || null, ...(enable === false ? {enable} : {}),
                         where: /\.MdiFrame\./i.test(path) ? 'report toolbar' : /\.TopFrame\./i.test(path) ? 'top bar'
                           : /work_?frame/i.test(path) ? 'report' : 'pop-up or other', selector: `[id="${path}"]`});
        if (found.size >= limit) break;
      }
      return [...found.values()];
    },
    // Everything a configuration dialog offers, in one read: its controls (category and option buttons, tabs, radios,
    // checkboxes, with their state) and every list it shows (a Grid, ListBox or tree bound to a Dataset: its rows,
    // which columns are check marks, which rows are ticked). target: a path or component; default the newest pop-up,
    // else the active report. Read it after each category you open: a dialog often shows one category's list at a time.
    options: (target = null, {rows: maxRows = 20000} = {}) => {
      const popups = W.nexacro.popupFrames();
      let root = typeof target === 'string' ? W.nexacro.resolve(target) : target;
      let where = typeof target === 'string' ? target : target ? 'given component' : '';
      if (!root && popups.length) { root = popups[popups.length - 1]; where = `pop-up ${root.name || root.id || popups.length - 1}`; }
      if (!root) { where = W.nexacro.activeForms()[0] || ''; root = where ? W.nexacro.resolve(where) : null; }
      if (!root) throw new Error('no pop-up or report form is open');
      const get = (c, k) => { try { const g = c['get_' + k]; return typeof g === 'function' ? g.call(c) : c[k]; } catch (e) { return undefined; } };
      const controls = [], lists = [], seen = new Set(), sets = new Set();
      const flag = v => v === null || v === undefined || v === '' || [0, 1, true, false, '0', '1', 'Y', 'N', 'y', 'n', 'true', 'false'].includes(v);
      const ticked = v => [1, true, '1', 'Y', 'y', 'true'].includes(v);
      const visit = (c, path, d) => {
        if (!c || typeof c !== 'object' || d > 20 || seen.has(c) || controls.length >= 5000) return;
        seen.add(c);
        const type = String(c._type_name || '');
        if (/Button|Tab|Radio|CheckBox|Static|Menu/i.test(type) && !/Frame|Form$/i.test(type)) {
          const text = get(c, 'text');
          if (text != null && String(text).trim()) {
            const item = {path, type, text: String(text).slice(0, 120)};
            const value = get(c, 'value');
            if (value != null && value !== '') item.value = W.plain(value);
            if (get(c, 'visible') === false) item.visible = false;
            if (get(c, 'enable') === false) item.enable = false;
            controls.push(item);
          }
        }
        let ds = null;
        try { ds = typeof c.getInnerDataset === 'function' ? c.getInnerDataset() : null; } catch (e) { /* none */ }
        try { if (!ds && (typeof c.getBindDataset === 'function' || c.binddataset)) ds = W.nexacro.boundDataset(c); } catch (e) { /* none */ }
        if (ds && typeof ds.getRowCount === 'function' && !sets.has(ds)) {
          sets.add(ds);
          const table = W.nexacro.read(ds, {limit: maxRows});
          const checks = table.columns.filter((_, i) => table.rows.length && table.rows.every(r => flag(r[i]))
                                                     && table.rows.some(r => r[i] !== null && r[i] !== ''));
          const at = checks.map(name => table.columns.indexOf(name));
          lists.push({path, type, dataset: table.dataset, columns: table.columns, rows: table.rows, total_rows: table.total_rows,
                      check_columns: checks,
                      ticked_rows: at.length ? table.rows.map((r, i) => (at.some(j => ticked(r[j])) ? i : -1)).filter(i => i >= 0) : []});
        }
        for (const k of ['components', 'frames', 'tabpages']) {
          let children; try { children = c[k]; } catch (e) { continue; }
          if (!children || typeof children.length !== 'number') continue;
          for (let i = 0; i < children.length && i < 5000; i++) {
            try { const child = children[i]; visit(child, `${path}.${child.name || child.id || i}`, d + 1); } catch (e) { /* skip */ }
          }
        }
        try { if (c.form) visit(c.form, `${path}.form`, d + 1); } catch (e) { /* none */ }
      };
      visit(root, String(root.name || root.id || where || 'root'), 0);
      return {where, popups_open: popups.length, controls, lists};
    },
    // Every function of a form, its child forms (divs, tabs) and the open pop-ups: [where, name, fn]. own: the form's own
    // functions and its class's, not those every form inherits.
    _functionsOf: (root, where) => {
      const out = [], seen = new Set();
      const visit = (c, path, d) => {
        if (!c || typeof c !== 'object' || d > 10 || seen.has(c)) return;
        seen.add(c);
        const names = new Set();
        let o = c;
        for (let k = 0; o && k < 2 && o !== Object.prototype; k++) { try { Object.getOwnPropertyNames(o).forEach(n => names.add(n)); } catch (e) { /* none */ } o = Object.getPrototypeOf(o); }
        for (const name of names) {
          if (name === 'constructor' || name.startsWith('_')) continue;
          let fn; try { fn = c[name]; } catch (e) { continue; }
          if (typeof fn === 'function') out.push([path, name, fn]);
        }
        for (const k of ['components', 'tabpages']) {
          let children; try { children = c[k]; } catch (e) { continue; }
          if (!children || typeof children.length !== 'number') continue;
          for (let i = 0; i < children.length && i < 5000; i++) {
            try { const child = children[i]; if (child && child.form) visit(child.form, `${path}.${child.name || child.id || i}.form`, d + 1); } catch (e) { /* skip */ }
          }
        }
      };
      visit(root, where, 0);
      return out;
    },
    // A function's full code, to read what it sends or does: W.nexacro.source('fn_search') looks in the active report,
    // its child forms, the pop-ups, the top, left and toolbar forms and the application, in that order.
    source: (name, where = null) => {
      const places = where ? [[where, where === 'application' ? W.nexacro.app() : W.nexacro.resolve(where)]]
        : [...W.nexacro.activeForms().map(p => [p, W.nexacro.resolve(p)]),
           ...W.nexacro.popupFrames().map(f => [String(f.name || f.id || 'popup'), f.form || f]), ...W.nexacro.places()];
      for (const [path, owner] of places) {
        if (!owner) continue;
        for (const [at, fname, fn] of W.nexacro._functionsOf(owner, path)) {
          if (fname === name) { const text = String(fn); return {where: at, name, length: text.length, source: text}; }
        }
      }
      throw new Error(`no function ${name}${where ? ' at ' + where : ''}: W.nexacro.transactions() lists the report's functions`);
    },
    // Every data request a report's own code can send, read from its functions instead of watching the screen: each call
    // of transaction() (or a wrapper whose name says transaction, tran or service) with its arguments as written (service
    // id, address, input and output datasets, extra arguments, callback), every address ending in .do in its code, and
    // the application's wrappers, which say how an address is completed. Complete by construction: a request the screen
    // never sent is listed too. Read the arguments' datasets (W.nexacro.read) for the parameters each request carries.
    transactions: (formPath = null) => {
      const roots = formPath ? [[formPath, W.nexacro.resolve(formPath)]]
        : [...W.nexacro.activeForms().map(p => [p, W.nexacro.resolve(p)]),
           ...W.nexacro.popupFrames().map(f => [String(f.name || f.id || 'popup'), f.form || f])];
      if (!roots.some(([, r]) => r)) throw new Error('no report is open: open one first (W.nexacro.open)');
      const split = text => {  // a call's arguments, at the top level only (quotes, brackets and braces kept whole)
        const args = []; let depth = 0, quote = null, start = 0;
        for (let i = 0; i < text.length; i++) {
          const ch = text[i];
          if (quote) { if (ch === '\\') { i++; continue; } if (ch === quote) quote = null; continue; }
          if (ch === '"' || ch === "'" || ch === '`') { quote = ch; continue; }
          if ('([{'.includes(ch)) depth++;
          else if (')]}'.includes(ch)) { if (depth === 0) { args.push(text.slice(start, i).trim()); return {args, end: i}; } depth--; }
          else if (ch === ',' && depth === 0) { args.push(text.slice(start, i).trim()); start = i + 1; }
        }
        return {args, end: text.length};
      };
      const unquote = a => (/^(["'`])[\s\S]*\1$/.test(a || '') ? a.slice(1, -1) : a);
      const calls = [], addresses = new Set(), functions = [];
      const caller = /\b((?:this|application|nexacro\.getApplication\(\))\s*\.\s*)?([A-Za-z_$][\w$]*(?:transaction|Transaction|tran|Tran|service|Service)[\w$]*|transaction)\s*\(/g;
      for (const [root, owner] of roots) {
        if (!owner) continue;
        for (const [where, name, fn] of W.nexacro._functionsOf(owner, root)) {
          const text = String(fn);
          const sends = /transaction|\.do\b/.test(text);
          functions.push({where, name, length: text.length, ...(sends ? {sends: true} : {})});
          for (const m of text.matchAll(/["'`]([^"'`\s]*\.do)(?:\?[^"'`]*)?["'`]/g)) addresses.add(m[1]);
          caller.lastIndex = 0;
          let m;
          while ((m = caller.exec(text)) && calls.length < 10000) {
            if (/^function$/.test(m[2])) continue;
            const {args} = split(text.slice(m.index + m[0].length));
            // A call that sends: transaction() itself, or a wrapper given an address (a .do route, svc::name, a path).
            if (args.length < 2 || (!/transaction/i.test(m[2]) && !/\.do\b|::|\//.test(args[1]))) continue;
            calls.push({where, function: name, calls: m[2], service: unquote(args[0]), address: unquote(args[1]),
                        input: unquote(args[2] || ''), output: unquote(args[3] || ''), arguments: unquote(args[4] || ''),
                        callback: unquote(args[5] || ''), raw: (m[0] + args.join(', ') + ')').slice(0, 20000)});
          }
        }
      }
      const wrappers = [];
      try {
        for (const [where, name, fn] of W.nexacro._functionsOf(W.nexacro.app(), 'application')) {
          if (/tran|service/i.test(name)) wrappers.push({where, name, source: String(fn).replace(/\s+/g, ' ').slice(0, 20000)});
        }
      } catch (e) { /* no application */ }
      return {calls, addresses: [...addresses], wrappers,
              functions: functions.filter(f => f.sends).concat(functions.filter(f => !f.sends))};
    },
    // Where the client keeps its own functions: the application, the top, left and toolbar forms, the report forms.
    places: () => {
      const places = [['application', W.nexacro.app()]];
      for (const path of ['mainframe.VFrameSet.TopFrame.form', 'mainframe.VFrameSet.LeftFrame.form', 'mainframe.VFrameSet.MdiFrame.form', ...W.nexacro.activeForms()]) {
        const form = W.nexacro.resolve(path);
        if (form) places.push([path, form]);
      }
      return places;
    },
    // Calls one of the client's own functions with its owner as `this`, as the client does. Taken out of its form a
    // function fails (a run of 3 Nov 2026: "this.gfn_isNull is not a function"). name: 'fn_openMenu' (the first place
    // that has it, in W.nexacro.functions() order) or 'mainframe.VFrameSet.TopFrame.form.fn_openMenu' (that place).
    call: (name, ...args) => {
      const text = String(name || '');
      const cut = text.lastIndexOf('.');
      const fname = cut < 0 ? text : text.slice(cut + 1);
      const where = cut < 0 ? null : text.slice(0, cut);
      const owners = where === null ? W.nexacro.places()
        : [[where, where === 'application' ? W.nexacro.app() : W.nexacro.resolve(where)]];
      for (const [, owner] of owners) {
        let fn = null;
        try { fn = owner && owner[fname]; } catch (e) { /* none */ }
        if (typeof fn === 'function') return fn.apply(owner, args);
      }
      throw new Error(`no client function ${text}${where ? '' : ' on the application or its forms'}: W.nexacro.functions() lists them`);
    },
    // Waits until the client has finished starting: the application with its mainframe, the client's own functions
    // loaded, and no busy overlay. Calls made while it starts fail in different ways ("Cannot read properties of
    // undefined (reading 'mainframe')", a function missing on its form): call this after any page load.
    // {menu: true} also waits until the menu Dataset has rows: the application is there before its menu is, and a
    // menu read in between answers an empty table that looks like "no reports".
    ready: async (ms = 90000, {menu = false} = {}) => {
      try {
        await W.waitFor(() => {
          const app = W.nexacro.app();
          return app && app.mainframe && W.nexacro.functions(undefined, 1).length > 0 && !W.nexacro.busy() &&
            (!menu || W.nexacro.state().menu_rows > 0);
        }, ms, 500);
      } catch (e) {
        W.fail('APPLICATION_NOT_READY', `the portal's client had not finished starting after ${Math.round(ms / 1000)} s (${W.nexacro.state().stage})`);
      }
      await W.nexacro.idle(Math.min(ms, 30000)).catch(() => null);
      return true;
    },
    // What the client is doing now, without waiting or sending anything: loading (the page), starting (the application
    // or its own functions are not there yet), menu_loading (it runs, its menu Dataset has no rows yet), busy (the
    // overlay shows), ready, sign_in, or elsewhere (no Nexacro client on this page).
    state: () => {
      let defined = false, app = null, functions = 0, menu = null, busy = false;
      try { defined = typeof nexacro !== 'undefined' && !!nexacro && typeof nexacro.getApplication === 'function'; } catch (e) { defined = false; }
      try { app = defined ? W.nexacro.app() : null; } catch (e) { app = null; }
      const mainframe = !!(app && app.mainframe);
      try { functions = mainframe ? W.nexacro.functions(undefined, 1).length : 0; } catch (e) { functions = 0; }
      try { menu = mainframe ? W.nexacro.menu().total_rows : null; } catch (e) { menu = null; }
      try { busy = W.nexacro.busy(); } catch (e) { busy = false; }
      const form = [...document.querySelectorAll('input[type=password]')].some(W.visible);
      const stage = form ? 'sign_in' : !defined ? (document.readyState === 'complete' ? 'elsewhere' : 'loading')
        : !mainframe || !functions ? 'starting' : menu === 0 ? 'menu_loading' : busy ? 'busy' : 'ready';
      return {stage, session: stage === 'ready' || stage === 'busy', application: !!app, mainframe, functions, menu_rows: menu, busy};
    },
    // Waits for a Dataset a report fills after its search: until it exists, the overlay has cleared and (rows) it holds
    // that many rows. A Dataset that is not there yet and one that is still being filled both read as "no data"
    // otherwise. Returns the table; a Dataset that never came is APPLICATION_NOT_READY, not an empty result.
    waitData: async (name, {ms = 60000, rows = 0} = {}) => {
      let ds = null;
      try {
        await W.waitFor(() => { ds = W.nexacro.findDataset(name); return ds && !W.nexacro.busy() && ds.getRowCount() >= rows; }, ms, 500);
      } catch (e) {
        if (!ds) W.fail('APPLICATION_NOT_READY', `the Dataset ${name} was not there after ${Math.round(ms / 1000)} s: the report's form had not finished opening`);
      }
      return W.nexacro.read(ds);
    },
    // Opens a report the way the client's menu does, in one step: waits for the client, calls its open function (the
    // map's topic names it, e.g. W.nexacro.open('fn_openMenu', 'DB4009')) with its owner as `this`, waits for the
    // report's window and the overlay, and says which form and title it found.
    open: async (name, ...args) => {
      const options = args.length > 1 && args[args.length - 1] && typeof args[args.length - 1] === 'object' ? args.pop() : {};
      const ms = options.ms || 120000;
      await W.nexacro.ready(ms);
      const before = new Set(W.nexacro.activeForms());
      const titleBefore = W.nexacro.title();
      const value = await W.nexacro.call(name, ...args);
      let form = null;
      await W.waitFor(() => {
        form = W.nexacro.activeForms().find(f => !before.has(f)) || null;
        return form || (W.nexacro.title() && W.nexacro.title() !== titleBefore);
      }, Math.min(ms, 60000), 500).catch(() => null);
      await W.nexacro.idle(ms).catch(() => null);
      form = form || W.nexacro.activeForms()[0] || null;
      return {called: String(name), args, returned: value === undefined ? null : value, form,
              title: form ? W.nexacro.title(form) : null, new_window: !!form && !before.has(form)};
    },
    // The client's own functions (gfn_/fn_ by Nexacro convention): shortcuts such as opening a report by menu id. On
    // the application, the top, left and toolbar forms and the active report, with the start of each source to read
    // its parameters. pattern: a RegExp or text to choose other names.
    functions: (pattern = /^(g|l|c)?fn_|^gfn|^fn[A-Z]/, limit = 5000) => {
      const re = pattern instanceof RegExp ? pattern : new RegExp(String(pattern), 'i');
      const out = [];
      for (const [where, owner] of W.nexacro.places()) {
        const names = new Set();
        let o = owner;
        for (let d = 0; o && d < 2 && o !== Object.prototype; d++) { try { Object.getOwnPropertyNames(o).forEach(n => names.add(n)); } catch (e) { /* none */ } o = Object.getPrototypeOf(o); }
        for (const name of names) {
          if (!re.test(name)) continue;
          let fn; try { fn = owner[name]; } catch (e) { continue; }
          if (typeof fn !== 'function') continue;
          out.push({where, name, source: String(fn).replace(/\s+/g, ' ').slice(0, 240)});
          if (out.length >= limit) return out;
        }
      }
      return out;
    },
    // A report form's inputs (filters, buttons, grids): type, name, caption, value, and a combo's options from its
    // inner Dataset as "code = label" (the first `options`, with the count). What a question needs to set filters.
    inputs: (formPath = null, {options = 5000} = {}) => {
      const start = formPath || W.nexacro.activeForms()[0];
      const root = start ? W.nexacro.resolve(start) : null;
      if (!root) throw new Error(`no form at ${start || 'the active report'}; open a report first`);
      const out = [], seen = new Set();
      const kinds = /Combo|Calendar|Edit|TextArea|Radio|CheckBox|ListBox|Spin|Button|Grid|DateField|ListView/i;
      const get = (c, k) => { try { const g = c['get_' + k]; return typeof g === 'function' ? g.call(c) : c[k]; } catch (e) { return undefined; } };
      const visit = (c, path, d) => {
        if (!c || typeof c !== 'object' || d > 20 || seen.has(c) || out.length >= 5000) return;
        seen.add(c);
        const type = String(c._type_name || (c.constructor && c.constructor.name) || '');
        if (kinds.test(type) && !/Frame|Form$/i.test(type)) {
          const item = {path, type, name: String(c.name || c.id || '')};
          const text = get(c, 'text');
          if (text != null && text !== '') item.text = String(text).slice(0, 120);
          const value = get(c, 'value');
          if (value != null && value !== '') item.value = W.plain(value);
          if (get(c, 'visible') === false) item.visible = false;
          if (get(c, 'enable') === false) item.enable = false;
          let inner = null;
          try { inner = typeof c.getInnerDataset === 'function' ? c.getInnerDataset() : null; } catch (e) { /* none */ }
          if (!inner) { const name = get(c, 'innerdataset'); if (name) inner = typeof name === 'string' ? W.nexacro.lookup(c.parent || root, name) : name; }
          if (inner && typeof inner.getRowCount === 'function') {
            const code = get(c, 'codecolumn'), label = get(c, 'datacolumn');
            item.options_dataset = String(inner.name || inner.id || '');
            item.options_count = inner.getRowCount();
            const columns = [code, label].filter(Boolean);
            if (columns.length) item.options = W.nexacro.read(inner, {columns, limit: options}).rows.map(r => r.join(' = '));
          }
          if (/Grid/i.test(type)) {
            const ds = W.nexacro.boundDataset(c);
            if (ds) { item.dataset = String(ds.name || ds.id || ''); item.rows = ds.getRowCount(); item.columns = W.nexacro.columns(ds); }
          }
          out.push(item);
        }
        for (const k of ['components', 'frames']) {
          let children; try { children = c[k]; } catch (e) { continue; }
          if (!children || typeof children.length !== 'number') continue;
          for (let i = 0; i < children.length && i < 5000; i++) {
            try { const child = children[i]; visit(child, `${path}.${child.name || child.id || i}`, d + 1); } catch (e) { /* skip */ }
          }
        }
        try { if (c.form) visit(c.form, `${path}.form`, d + 1); } catch (e) { /* none */ }
      };
      visit(root, start, 0);
      return out;
    },
  };

  // ---- ASAP: a portal shell with MicroStrategy Web in iframe#content-frame (from Metronome's ASAP adapter) -----------
  W.mstr = {
    globals: () => {
      try {
        // eslint-disable-next-line no-undef
        const common = typeof _COMMON_INFO !== 'undefined' ? _COMMON_INFO : window._COMMON_INFO;
        // eslint-disable-next-line no-undef
        const session = typeof _SESSION !== 'undefined' ? _SESSION : window._SESSION;
        return common && session ? {common, session} : null;
      } catch (e) { return null; }
    },
    fromHtml: html => {
      const grab = name => {
        const m = new RegExp(`(?:const|var|let)\\s+${name}\\s*=\\s*\\{`).exec(html);
        if (!m) return null;
        let depth = 0, i = m.index + m[0].length - 1, inString = null;
        for (let j = i; j < html.length; j++) {
          const ch = html[j];
          if (inString) { if (ch === '\\') j++; else if (ch === inString) inString = null; continue; }
          if (ch === '"' || ch === "'") inString = ch;
          else if (ch === '{') depth++;
          else if (ch === '}' && --depth === 0) { try { return JSON.parse(html.slice(i, j + 1)); } catch (e) { return null; } }
        }
        return null;
      };
      const common = grab('_COMMON_INFO'), session = grab('_SESSION');
      return common && session ? {common, session} : null;
    },
    raw: () => {
      let found = W.mstr.globals();
      const docs = [document];
      for (const f of document.querySelectorAll('iframe, frame')) { try { if (f.contentDocument) docs.push(f.contentDocument); } catch (e) { /* other origin */ } }
      for (const d of docs) { if (found) break; try { found = W.mstr.fromHtml(d.documentElement.outerHTML); } catch (e) { /* none */ } }
      return found;
    },
    // Where MicroStrategy Web lives and the person's role menu. The session token stays inside these helpers.
    // Read it on the signed-in landing page: report pages may not carry it.
    session: () => {
      const found = W.mstr.raw();
      if (!found) return null;
      const path = String(found.common.MSTR_CUSTOM_WEB_CONTEXT_PATH || '/mstr').replace(/\/$/, '');
      return {web_base: location.origin + path, main_menu_id: found.common.MSTR_MAIN_MENU_ID || null,
              signed_in: !!found.session.MSTRWEB_AUTH_TOKEN_ENC};
    },
    // One menu folder from {web_base}/menuInfo.do (POST, authToken + depth), unwrapped: {id, name, children}.
    menu: async (folderId = null, depth = 1, {fresh = false} = {}) => {
      const found = W.mstr.raw();
      if (!found || !found.session.MSTRWEB_AUTH_TOKEN_ENC) W.fail('REPORTING_SESSION_UNAVAILABLE', 'no ASAP session on this page; open the ASAP start page first');
      const path = String(found.common.MSTR_CUSTOM_WEB_CONTEXT_PATH || '/mstr').replace(/\/$/, '');
      const id = folderId || found.common.MSTR_MAIN_MENU_ID;
      const read = async () => {
        let response;
        try {
          response = await fetch(`${location.origin}${path}/menuInfo.do?folderId=${encodeURIComponent(id)}`, {
            method: 'POST', credentials: 'include', redirect: 'manual',
            headers: {Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest', 'Content-Type': 'application/x-www-form-urlencoded'},
            body: new URLSearchParams({authToken: found.session.MSTRWEB_AUTH_TOKEN_ENC, depth: String(depth)}).toString()});
        } catch (e) { W.fail('TRANSIENT_NETWORK_FAILURE', `menuInfo.do did not answer: ${e.message}`); }
        if (response.type === 'opaqueredirect') W.fail('SESSION_EXPIRED', 'menuInfo.do answered with a redirect: the reporting session ended');
        const status = response.status;
        if (!response.ok) W.fail(status === 401 ? 'SESSION_EXPIRED' : status === 403 ? 'ACCESS_DENIED' : status >= 500 ? 'TRANSIENT_NETWORK_FAILURE' : 'REPORT_EXECUTION_FAILED', `menuInfo.do answered ${status}`);
        const text = await response.text();
        let value;
        try { value = JSON.parse(text); } catch (e) { W.fail('SESSION_EXPIRED', 'menuInfo.do answered a page, not JSON: the reporting session ended'); }
        if (value && typeof value === 'object' && 'data' in value) {
          const code = value.errorCode;
          if (!(code == null || code === 0 || code === '0' || String(code).toLowerCase() === 'success')) {
            W.fail(String(code) === '401' ? 'SESSION_EXPIRED' : String(code) === '403' ? 'ACCESS_DENIED' : 'REPORT_EXECUTION_FAILED', `menuInfo.do error ${code}`);
          }
          value = value.data;
          if (typeof value === 'string') value = JSON.parse(value);
          if (Array.isArray(value)) value = {id, children: value};
        }
        return value;
      };
      if (fresh) return read();
      try { return await W.cache(`mstr:menu:${id}:${depth}`, 600000, read); } catch (e) { W.cache.clear('mstr:'); throw e; }
    },
    // The whole report menu as paths: [{path: [top, group, report], id}], walked the way Metronome does.
    reports: async () => {
      const clean = name => String(name || '').replace(/^\d+\./, '').replace(/\s+/g, ' ').trim();
      const kids = node => (node && (node.children || node.child)) || [];
      const out = [];
      const walk = (node, parents) => {
        const name = clean(node.name);
        const path = name ? [...parents, name] : parents;
        const children = kids(node);
        if (children.length) for (const child of children) walk(child, path);
        else if (node.id && path.length >= 2) out.push({path, id: String(node.id)});
      };
      let root = await W.mstr.menu(null, 1);
      if (!kids(root).length) root = await W.mstr.menu(null, 2);
      for (const top of kids(root)) {
        const subtree = top.id ? await W.mstr.menu(top.id, 2) : top;
        const prefix = subtree && clean(subtree.name) !== clean(top.name) ? [clean(top.name)] : [];
        walk(subtree && kids(subtree).length ? subtree : top, prefix);
      }
      return out;
    },
    // MicroStrategy's own document: the newest live iframe#content-frame (it is replaced on every report open and RUN).
    contentWindow: () => {
      const frames = [...document.querySelectorAll('iframe#content-frame')].reverse();
      for (const f of frames) { try { if (f.contentWindow && f.contentDocument) return f.contentWindow; } catch (e) { /* replaced */ } }
      return null;
    },
    loading: (doc = document) => [...doc.querySelectorAll('#loading-spinner-container, .loading-spinner-container, .loading-overlay')].some(W.visible),
    // A report has rendered when "Data rows:" shows, or (raw-data views) a table of 2+ rows with a download hint.
    rendered: (doc = document) => {
      const text = doc.body ? doc.body.innerText : '';
      if (/Data rows:/.test(text)) return true;
      return /to download raw data/i.test(text) && [...doc.querySelectorAll('table')].some(t => t.querySelectorAll('tr').length >= 2);
    },

    // ---- Readiness: is the reporting application on this page, and does its session answer? -------------------------
    // Signed in to the portal is not the same as the reporting application being ready (owner, 14 Dec 2026: a read
    // failed "the reporting session is unavailable" on a signed-in ASAP). Wizard checks this itself before a read and
    // after a failure (portal_browser.py); a script may call W.mstr.ready() too, and needs no recovery of its own.
    //
    // What this page holds now, without a request. stage: sign_in (a sign-in form shows), landing (the shell with its
    // session), report (a report frame is open in it), signed_out (the shell without a session), loading (the page has
    // not finished), elsewhere (no shell on this page: a light page, an error page, another portal). Never the token.
    state: () => {
      let found = null;
      try { found = W.mstr.raw(); } catch (e) { found = null; }
      const session = !!(found && found.session && found.session.MSTRWEB_AUTH_TOKEN_ENC);
      const frame = !!W.mstr.contentWindow();
      const form = [...document.querySelectorAll('input[type=password]')].some(W.visible);
      const loading = document.readyState !== 'complete' || W.mstr.loading(document);
      const stage = form ? 'sign_in' : session ? (frame ? 'report' : 'landing') : found ? 'signed_out' : loading ? 'loading' : 'elsewhere';
      const mark = window.__wizardReady;
      return {stage, session, content_frame: frame, loading, verified_ms_ago: mark ? Date.now() - mark.at : null};
    },
    // One light authorized read (the first level of the person's own menu, not from the cache): the reporting session
    // answers, or the code of why not. A page that was checked says so until it is left (state().verified_ms_ago).
    verify: async () => {
      const state = W.mstr.state();
      if (!state.session) {
        return {ok: false, code: state.stage === 'sign_in' ? 'AUTHENTICATION_REQUIRED' : 'REPORTING_SESSION_UNAVAILABLE',
                said: `no reporting session on this page (${state.stage})`};
      }
      try {
        await W.mstr.menu(null, 1, {fresh: true});
        window.__wizardReady = {at: Date.now()};
        return {ok: true, by: 'menu'};
      } catch (e) {
        window.__wizardReady = null;
        W.cache.clear('mstr:');  // what was kept under a session that no longer answers is not trusted
        return {ok: false, code: e.code || 'REPORTING_SESSION_UNAVAILABLE', said: String(e.message || e).slice(0, 200)};
      }
    },
    // Waits until the reporting application is on this page (its scripts may finish after the page has loaded) and
    // its session answers. It cannot open another page: when the application is not here, the coded failure tells
    // Wizard, which opens the portal's start page and runs the steps again.
    ready: async ({timeout = 20000, verify = true} = {}) => {
      const end = Math.min(Date.now() + timeout, (W.deadline || Infinity) - 1500);
      let state = W.mstr.state();
      while (!state.session && state.stage !== 'sign_in' && Date.now() < end) { await sleep(250); state = W.mstr.state(); }
      if (state.stage === 'sign_in') W.fail('AUTHENTICATION_REQUIRED', 'the portal shows its sign-in page');
      if (!state.session) W.fail('REPORTING_SESSION_UNAVAILABLE', `the portal's reporting application is not on this page (${state.stage})`);
      if (verify && !(state.verified_ms_ago !== null && state.verified_ms_ago < 240000)) {
        const verdict = await W.mstr.verify();
        if (!verdict.ok) W.fail(verdict.code, verdict.said);
      }
      return {...W.mstr.state(), state: 'reporting_session_ready'};
    },
  };

  // ---- MicroStrategy's REST API, in the person's own session ---------------------------------------------------------
  // One execution layer for reports, dossiers and documents, so a script gives a target, its answers and what it wants,
  // and does not rebuild the workflow: resolve (a menu shortcut to what it opens), inspect, prompts, values, execute,
  // visualizations, read. Written against MicroStrategy's published REST shapes (the same ones asap_library.py holds)
  // and proved on a simulated server only: on a portal that does not serve this API, base() says so with a code and
  // the report is read through its screen or its own data request, as before. Every failure is coded (W.fail). The
  // API's session token is asked from the signed-in session, kept in this page and never returned.
  (() => {
    const hold = () => {
      if (!window.__wizardMstr) Object.defineProperty(window, '__wizardMstr', {value: {}, enumerable: false, configurable: true});
      return window.__wizardMstr;
    };
    const KINDS = {3: 'report', 8: 'folder', 18: 'shortcut'};
    const kindOf = o => (Number(o.type) === 55 ? (Number(o.subtype) === 14081 ? 'dossier' : 'document') : KINDS[Number(o.type)] || `type ${o.type}`);
    const id = value => encodeURIComponent(String(value));
    // Where the API answers: GET <base>/api/status is public and says the server's version.
    const base = async (given = null) => {
      if (!given && hold().base) return hold().base;
      const session = W.mstr.session();
      const first = location.pathname.split('/').filter(Boolean)[0];
      const candidates = [given, '/MicroStrategyLibrary', session && new URL(session.web_base).pathname, '/MicroStrategy', first && '/' + first, '']
        .filter(c => typeof c === 'string').map(c => c.replace(/\/$/, ''));
      for (const path of [...new Set(candidates)]) {
        try {
          const reply = await fetch(`${location.origin}${path}/api/status`, {credentials: 'include', headers: {Accept: 'application/json'}});
          if (reply.ok && (reply.headers.get('content-type') || '').includes('json')) { hold().base = location.origin + path; return hold().base; }
        } catch (e) { /* not here */ }
      }
      W.fail('UNSUPPORTED_OPERATION', "this portal does not serve MicroStrategy's REST API where Wizard looked (<path>/api/status): read the report through its screen or its own data request instead");
    };
    const token = async (root, fresh = false) => {
      const kept = hold();
      if (kept.authToken !== undefined && !fresh) return kept.authToken;
      let value = null;
      try {
        const reply = await fetch(`${root}/api/auth/token`, {credentials: 'include', headers: {Accept: 'application/json'}});
        value = reply.ok ? reply.headers.get('x-mstr-authtoken') : null;
      } catch (e) { value = null; }
      Object.defineProperty(kept, 'authToken', {value, enumerable: false, configurable: true, writable: true});
      return value;
    };
    const failFor = (status, json, text, what) => {
      const words = String((json && (json.message || json.errorMessage || json.error)) || '').slice(0, 300) || (json ? '' : text.slice(0, 120));
      const said = `${what} answered ${status}${words ? ': ' + words : ''}`;
      const code = String((json && json.code) || '');
      if (!json && /^\s*</.test(text)) W.fail('SESSION_EXPIRED', `${what} answered a page, not JSON: the session ended`);
      if (status === 401 || code === 'ERR009' || /session[^.]{0,40}(expired|invalid|timed out)|re-?authenticate|log ?in (failed|required)/i.test(words)) W.fail('SESSION_EXPIRED', said);
      if (status === 403 || /privilege|permission|access (is )?denied|not authori[sz]ed/i.test(words)) W.fail('ACCESS_DENIED', said);
      if (/prompt[^.]{0,60}(required|not answered|unanswered|missing)|required prompt/i.test(words)) W.fail('MISSING_PARAMETERS', said);
      if (/invalid (value|answer|element)|not a valid|answer[^.]{0,40}invalid/i.test(words)) W.fail('INVALID_PARAMETERS', said);
      if (status === 404 || /not found|does not exist/i.test(words)) W.fail('TARGET_NOT_FOUND', said);
      if (status === 502 || status === 503 || status === 504) W.fail('TRANSIENT_NETWORK_FAILURE', said);
      W.fail('REPORT_EXECUTION_FAILED', said);
    };
    // One call. The session's token and the project go in headers; an error is a coded failure whatever its HTTP
    // status (an error envelope with 200, a sign-in page in place of JSON). A session the API calls expired is asked
    // for once more from the signed-in session before the call fails.
    const call = async (method, path, {project = null, body = undefined, again = true} = {}) => {
      const root = await base();
      const headers = {Accept: 'application/json'};
      const auth = await token(root);
      if (auth) headers['X-MSTR-AuthToken'] = auth;
      if (project) headers['X-MSTR-ProjectID'] = project;
      if (body !== undefined) headers['Content-Type'] = 'application/json';
      let reply;
      try {
        reply = await fetch(`${root}/api${path}`, {method, credentials: 'include', redirect: 'manual', headers,
                                                  body: body === undefined ? undefined : JSON.stringify(body)});
      } catch (e) { W.fail('TRANSIENT_NETWORK_FAILURE', `${method} ${path} did not reach the server: ${e.message}`); }
      if (reply.type === 'opaqueredirect') W.fail('SESSION_EXPIRED', `${method} ${path} answered with a redirect: the session needs renewing`);
      const text = reply.status === 204 ? '' : await reply.text();
      let json = null;
      try { json = text ? JSON.parse(text) : null; } catch (e) { json = null; }
      const envelope = !!json && !Array.isArray(json) && typeof json.code === 'string' && /^ERR\d+/.test(json.code);
      if ((reply.status === 401 || (envelope && json.code === 'ERR009')) && again) {
        await token(root, true);
        return call(method, path, {project, body, again: false});
      }
      if (!reply.ok || envelope || (text && json === null)) failFor(reply.status, json, text, `${method} ${path.split('?')[0]}`);
      return {status: reply.status, json};
    };
    const projects = () => W.cache('mstr:projects', 600000, async () => ((await call('GET', '/projects')).json || []).map(p => ({id: p.id, name: p.name})));

    // What an id is and what it opens. A menu shortcut resolves to its target (the id to run is the target's, not the
    // shortcut's); a report, a dossier or a document is itself. The project is found when it is not given.
    const resolve = async (target, {project = null, type = null} = {}) => {
      if (target && typeof target === 'object' && target.kind && target.id) return target;  // resolved before
      const asked = String((target && target.id) || target || '').trim();
      if (!asked) W.fail('MISSING_PARAMETERS', 'no target id was given');
      project = project || (target && target.project) || null;
      return W.cache(`mstr:object:${asked}:${project || ''}:${type || ''}`, 600000, async () => {
        const pool = project ? [project] : (await projects()).map(p => p.id).slice(0, 8);
        let denied = null;
        for (const p of pool.length ? pool : [null]) {
          for (const t of type ? [type] : [18, 55, 3, 8]) {
            let found = null;
            try { found = (await call('GET', `/objects/${id(asked)}?type=${t}`, {project: p})).json; } catch (e) {
              if (e.code === 'ACCESS_DENIED') denied = e;
              if (['TARGET_NOT_FOUND', 'ACCESS_DENIED', 'REPORT_EXECUTION_FAILED', 'INVALID_PARAMETERS'].includes(e.code)) continue;
              throw e;
            }
            if (!found || !found.id) continue;
            if (Number(found.type) === 18) {
              const to = found.target || found.shortcutTarget;
              if (!to || !to.id) W.fail('TARGET_TYPE_MISMATCH', `${asked} is a shortcut that does not say what it opens`);
              return {id: String(to.id), name: to.name || found.name || null, kind: kindOf(to), type: Number(to.type),
                      subtype: to.subtype ?? null, project: p, via: {shortcut: asked, name: found.name || null}};
            }
            return {id: String(found.id), name: found.name || null, kind: kindOf(found), type: Number(found.type),
                    subtype: found.subtype ?? null, project: p};
          }
        }
        if (denied) throw denied;
        W.fail('TARGET_NOT_FOUND', `no report, dossier, document, shortcut or folder answers to ${asked}. An id from the shell's menu is not always an object id: read the live menu for that entry, or find the request the shell sends when it opens it`);
      });
    };
    const runs = t => ['report', 'dossier', 'document'].includes(t.kind);
    const promptPath = (t, instance = null) => `/${t.kind === 'report' ? 'reports' : 'documents'}/${id(t.id)}${instance ? `/instances/${id(instance)}` : ''}/prompts`;
    const shape = p => {
      const answers = p.defaultAnswer ?? p.defaultAnswers ?? p.answers ?? null;
      return {id: p.id || p.key || null, key: p.key || p.id || null, name: p.name || p.title || null, title: p.title || p.name || null,
              type: p.type || null, required: !!(p.required ?? p.isRequired),
              has_default: answers != null && !(Array.isArray(answers) && !answers.length), default: answers,
              min: p.min ?? null, max: p.max ?? null, source: p.source ? (p.source.name || p.source.id || null) : null};
    };
    // The prompts of a target: which are required and what each defaults to. Replies differ by version (a list, or
    // {prompts: [...]}; required or isRequired; defaultAnswer or answers): all are read into one shape.
    const prompts = async (target, {instance = null, ...options} = {}) => {
      const t = await resolve(target, options);
      if (!runs(t)) W.fail('TARGET_TYPE_MISMATCH', `${t.id} is a ${t.kind}, which has no prompts`);
      const read = async () => {
        const got = (await call('GET', promptPath(t, instance), {project: t.project})).json;
        return (Array.isArray(got) ? got : (got && (got.prompts || got.result)) || []).map(shape);
      };
      return {target: t, prompts: instance ? await read() : await W.cache(`mstr:prompts:${t.id}`, 600000, read)};
    };
    // The values one prompt offers, to choose an answer from (search narrows a long list).
    const values = async (target, prompt, {limit = 200, search = null, instance = null, ...options} = {}) => {
      const t = await resolve(target, options);
      const key = String((prompt && (prompt.id || prompt.key)) || prompt);
      const query = `?limit=${limit}` + (search ? `&searchPattern=${encodeURIComponent(search)}` : '');
      const got = (await call('GET', `${promptPath(t, instance)}/${id(key)}/objects${query}`, {project: t.project})).json;
      const list = Array.isArray(got) ? got : (got && (got.objects || got.elements || got.result)) || [];
      return {target: t, prompt: key, values: list.map(o => ({id: o.id ?? null, name: o.name ?? o.value ?? null})),
              total: (got && got.totalItems) ?? list.length};
    };
    const definition = (t, path) => W.cache(`mstr:definition:${t.id}`, 600000, async () => (await call('GET', path, {project: t.project})).json);
    // What a dossier shows: each visualization with its chapter and page. A layout is not data.
    const visualizations = async (target, options = {}) => {
      const t = await resolve(target, options);
      if (t.kind !== 'dossier' && t.kind !== 'document') W.fail('TARGET_TYPE_MISMATCH', `${t.id} is a ${t.kind}: only a dossier has visualizations`);
      const found = await definition(t, `/v2/dossiers/${id(t.id)}/definition`);
      const list = [];
      for (const chapter of (found && found.chapters) || []) {
        for (const page of chapter.pages || []) {
          for (const v of page.visualizations || []) {
            list.push({chapter: chapter.key, chapter_name: chapter.name || null, page: page.key, page_name: page.name || null,
                       key: v.key, name: v.name || null, type: v.visualizationType || v.type || null});
          }
        }
      }
      return {target: t, visualizations: list};
    };
    // A target in one look: what it is, what it holds (a report's attributes and metrics, a dossier's visualizations)
    // and its prompts. This is a description: it holds no rows.
    const inspect = async (target, options = {}) => {
      const t = await resolve(target, options);
      const out = {target: t};
      if (t.kind === 'report') {
        const found = await definition(t, `/v2/reports/${id(t.id)}`);
        const grid = (found && ((found.definition && found.definition.grid) || found.grid)) || {};
        const header = (grid.columns || []).find(c => c.type == null || c.type === 'templateMetrics');
        out.definition = {attributes: (grid.rows || []).map(a => a.name), metrics: ((header && header.elements) || []).map(m => m.name)};
      } else if (t.kind === 'dossier' || t.kind === 'document') {
        out.visualizations = (await visualizations(t)).visualizations;
      } else {
        W.fail('TARGET_TYPE_MISMATCH', `${t.id} is a ${t.kind}: it does not run; name a report, a dossier or a document inside it`);
      }
      try { out.prompts = (await prompts(t)).prompts; } catch (e) { out.prompts = []; out.prompts_note = String(e.message || e).slice(0, 200); }
      return out;
    };
    // An execution's id, whichever name this version gives it (instanceId, mid, id, instance.id).
    const instanceOf = json => {
      const found = json && (json.instanceId || json.mid || json.id || (json.instance && (json.instance.id || json.instance.mid)));
      return found ? String(found) : null;
    };
    const prompted = json => !!json && (json.status === 2 || /prompt/i.test(String(json.status || '')) || json.prompted === true);
    const pending = reply => reply.status === 202 || (!!reply.json && !reply.json.data && !reply.json.definition &&
      /^(3|4|5|pending|running|executing|queued|processing)$/i.test(String(reply.json.status ?? '')));
    const names = p => [p.key, p.id, p.name, p.title].filter(Boolean).map(v => String(v).toLowerCase());
    const answerFor = (asked, p) => { const hit = Object.keys(asked).find(k => names(p).includes(String(k).toLowerCase())); return hit === undefined ? undefined : asked[hit]; };
    const answerOf = (p, value) => {
      const head = {key: p.key, id: p.id, type: p.type};
      if (value && typeof value === 'object' && !Array.isArray(value) && ('answers' in value || 'useDefault' in value)) return {...head, ...value};
      if (Array.isArray(value)) return {...head, answers: value.map(v => (v && typeof v === 'object' ? v : {name: String(v)}))};
      return {...head, answers: value};
    };
    // Starts one execution and answers its prompts: `answers` by a prompt's name, title, key or id; a prompt without
    // an answer takes its default; a required prompt with neither is MISSING_PARAMETERS, naming it. An answer for a
    // prompt the target does not have is refused: a filter that was asked for is never dropped silently.
    const execute = async (target, {answers = {}, limit = 1000, ...options} = {}) => {
      const t = await resolve(target, options);
      if (!runs(t)) W.fail('TARGET_TYPE_MISMATCH', `${t.id} is a ${t.kind}: only a report, a dossier or a document runs`);
      const made = t.kind === 'report'
        ? await call('POST', `/v2/reports/${id(t.id)}/instances?offset=0&limit=${limit}`, {project: t.project, body: {}})
        : await call('POST', `/${t.kind === 'dossier' ? 'dossiers' : 'documents'}/${id(t.id)}/instances`, {project: t.project, body: {}});
      const instance = instanceOf(made.json);
      if (!instance) W.fail('REPORT_EXECUTION_FAILED', 'the server returned no execution (no instance id in its reply)');
      const run = {id: instance, target: t, answered: [], first: made.status === 202 ? null : made.json};
      if (prompted(made.json) || Object.keys(answers).length) {
        const open = (await prompts(t, {instance})).prompts;
        const unknown = Object.keys(answers).filter(k => !open.some(p => names(p).includes(String(k).toLowerCase())));
        if (unknown.length) {
          W.fail('INVALID_PARAMETERS', `the target has no prompt named ${unknown.join(', ')}` + (open.length ? `: its prompts are ${open.map(p => p.name || p.key).join(', ')}` : ' (it has no prompts)') + `. The execution is ${instance}.`);
        }
        const missing = open.filter(p => p.required && !p.has_default && answerFor(answers, p) === undefined);
        if (missing.length) {
          W.fail('MISSING_PARAMETERS', `required prompt(s) without an answer: ${missing.map(p => p.name || p.key).join(', ')}. W.mstr.prompts(target) lists every prompt and its default; W.mstr.values(target, prompt) lists what one offers. The execution is ${instance}.`);
        }
        if (open.length) {
          const body = {prompts: open.map(p => { const v = answerFor(answers, p); return v === undefined ? {key: p.key, id: p.id, type: p.type, useDefault: true} : answerOf(p, v); })};
          await call('PUT', `${promptPath(t, instance)}/answers`, {project: t.project, body});
          run.answered = open.map(p => { const v = answerFor(answers, p); return {prompt: p.name || p.key, answer: v === undefined ? '(its default)' : v}; });
          run.first = null;
        }
      }
      return run;
    };
    // A v2 grid (attribute headers on rows, metrics on columns) as columns and rows.
    const tableOf = json => {
      const grid = json && json.definition && json.definition.grid;
      const data = (json && json.data) || {};
      if (!grid) W.fail('SCHEMA_CHANGED', 'the reply holds no grid (definition.grid): it may be a graph or another layout. W.mstr.visualizations(target) lists what the target shows');
      const attributes = grid.rows || [];
      const header = (grid.columns || []).find(c => c.type == null || c.type === 'templateMetrics');
      const metrics = ((header && header.elements) || []).map(m => m.name);
      const heads = (data.headers && data.headers.rows) || [];
      const raw = (data.metricValues && data.metricValues.raw) || [];
      const rows = heads.map((head, r) => [
        ...head.map((e, i) => { const el = ((attributes[i] || {}).elements || [])[e] || {}; return (el.formValues || [el.name])[0] ?? null; }),
        ...(raw[r] || metrics.map(() => null))]);
      if (!heads.length) for (const line of raw) rows.push(line);  // metrics alone: no attribute on the rows
      const paging = data.paging || {};
      return {columns: [...attributes.map(a => a.name), ...metrics], rows, total: Number.isFinite(paging.total) ? paging.total : rows.length};
    };
    const pageOf = (run, viz, offset, limit) => {
      const t = run.target;
      return t.kind === 'report'
        ? call('GET', `/v2/reports/${id(t.id)}/instances/${id(run.id)}?offset=${offset}&limit=${limit}`, {project: t.project})
        : call('GET', `/v2/dossiers/${id(t.id)}/instances/${id(run.id)}/chapters/${id(viz.chapter)}/visualizations/${id(viz.key)}?offset=${offset}&limit=${limit}`, {project: t.project});
    };
    // Rows of a report, or of one grid of a dossier, from the target to the table: resolve, run once, answer the
    // prompts, wait for the run (asking for the same execution again, with longer pauses), read every page up to
    // `limit`. What comes back says what was read: the object, the answers given, the pages. A run that is still going
    // when the time is up comes back as {status: 'pending', instance}: give that instance to the next call; a second
    // execution is never started for it.
    const read = async (target, {answers = {}, instance = null, visualization = null, limit = 5000, page = 1000, timeout = 120000, ...options} = {}) => {
      const t = await resolve((instance && instance.target) || target, options);
      let viz = null;
      if (t.kind !== 'report') {
        const all = (await visualizations(t)).visualizations;
        const asked = visualization ? String(visualization.key || visualization).toLowerCase() : null;
        const grids = all.filter(v => /grid/i.test(String(v.type || '')));
        viz = asked ? all.find(v => [v.key, v.name].some(n => String(n || '').toLowerCase() === asked)) : grids.length === 1 ? grids[0] : all.length === 1 ? all[0] : null;
        const listed = all.slice(0, 30).map(v => `${v.name || v.key} (${v.type || 'visualization'}, ${v.key})`).join('; ');
        if (!viz) W.fail(asked ? 'TARGET_NOT_FOUND' : 'MISSING_PARAMETERS', (asked ? `no visualization ${asked}` : 'name the visualization to read (visualization: its key or name)') + `: ${listed || 'the dossier lists none'}`);
      }
      const run = instance && instance.id ? {id: String(instance.id), target: t, answered: instance.answered || [], first: null}
        : await execute(t, {answers, limit: Math.min(page, limit)});
      const ref = {id: run.id, target: t, answered: run.answered};
      const end = Math.min(Date.now() + timeout, (W.deadline || Infinity) - 3000);
      let pause = 500;
      let reply = run.first && t.kind === 'report' ? {status: 200, json: run.first} : null;
      for (;;) {
        if (!reply) reply = await pageOf(run, viz, 0, Math.min(page, limit));
        if (!pending(reply)) break;
        if (Date.now() + pause > end) {
          return {status: 'pending', instance: ref, said: 'the report is still running: call W.mstr.read(target, {instance}) with this instance; do not start it a second time'};
        }
        await sleep(pause);
        pause = Math.min(4000, Math.round(pause * 1.6));
        reply = null;
      }
      if (prompted(reply.json) && !reply.json.data) W.fail('MISSING_PARAMETERS', `the execution ${run.id} still waits for prompt answers: W.mstr.prompts(target, {instance: '${run.id}'}) lists them`);
      const first = tableOf(reply.json);
      const rows = first.rows;
      while (rows.length < Math.min(first.total, limit) && Date.now() < end) {
        const more = tableOf((await pageOf(run, viz, rows.length, Math.min(page, limit - rows.length))).json);
        if (!more.rows.length) break;
        rows.push(...more.rows);
      }
      return {columns: first.columns, rows, total_rows: Math.max(first.total, rows.length),
              paging: {total: first.total, fetched: rows.length, complete: rows.length >= first.total},
              report: {id: t.id, name: t.name, kind: t.kind, ...(t.via ? {via_shortcut: t.via.shortcut} : {}), ...(viz ? {visualization: viz.name || viz.key} : {})},
              instance: {id: run.id}, answered: run.answered};
    };
    Object.assign(W.mstr, {resolve, inspect, prompts, values, visualizations, execute, read,
                           rest: {base, projects, get: (path, options = {}) => call('GET', path, {project: options.project || null})}});
  })();

  // ---- BDP: Apache Superset under the person's own sign-in ----------------------------------------------------------
  // SQL Lab runs a query at one of two addresses, by Superset's version: POST /superset/sql_json/ (1.x and 2.0, kept in
  // 2.1) and POST /api/v1/sqllab/execute/ (2.1 on, the only one from 3.0). A query that runs in the background is
  // followed where that version's own SQL Lab follows it, and its rows are read from the results backend:
  //   legacy  GET /superset/queries/<ms>                       GET /superset/results/<key>/?rows=N
  //   api     GET /api/v1/query/updated_since?q=(...:<ms>)     GET /api/v1/sqllab/results/?q=(key:'<key>',rows:N)
  // W.superset.sql sends the query to the address that answered before in this tab, and to the other one only when
  // Superset says that address is not there (404/405 from its router, never a 404 about the query) or not this
  // person's (401, or a 403 without an error type): none of those runs anything, so a query never runs twice.
  const SQL_ROUTES = {
    api: {
      execute: '/api/v1/sqllab/execute/',
      poll: since => `/api/v1/query/updated_since?q=${encodeURIComponent(`(last_updated_ms:${since})`)}`,
      find: (json, clientId) => ((json && json.result) || []).find(q => q && q.id === clientId) || null,
      results: (key, rows) => `/api/v1/sqllab/results/?q=${encodeURIComponent(`(key:'${String(key).replace(/!/g, '!!').replace(/'/g, "!'")}',rows:${rows})`)}`,
    },
    legacy: {
      execute: '/superset/sql_json/',
      poll: since => `/superset/queries/${since}`,
      find: (json, clientId) => (json && typeof json === 'object' && !Array.isArray(json) && json[clientId]) || null,
      results: (key, rows) => `/superset/results/${encodeURIComponent(key)}/?rows=${rows}`,
    },
  };
  const CSRF_PATH = '/api/v1/security/csrf_token/';
  const SQL_MAX_ROWS = 50000;  // the rows a portal read keeps as evidence (portal_tools.MAX_EVIDENCE_ROWS)
  const SQL_MEMO = 'wizard.superset';
  // What this tab learned about this Superset, for the rest of the browser session (sessionStorage is per tab and
  // origin): which SQL Lab address answered, and which databases run queries in the background. Never a token or rows.
  const memo = (update = null) => {
    let value = {};
    try { value = JSON.parse(sessionStorage.getItem(SQL_MEMO) || '{}') || {}; } catch (e) { value = window.__wizardSuperset || {}; }
    if (update) {
      value = {...value, ...update};
      try { sessionStorage.setItem(SQL_MEMO, JSON.stringify(value)); } catch (e) { window.__wizardSuperset = value; }
    }
    return value;
  };
  const clip = (text, n) => {
    const t = String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
    return t.length > n ? t.slice(0, n - 1) + '…' : t;
  };
  const stop = text => (/[.…!?]$/.test(text) ? text : text + '.');  // Superset's own message may end a sentence
  // What Superset said: its first error's message, type and issue codes (SIP-40 errors), else FAB's message, else text.
  const said = (json, text) => {
    const first = (json && Array.isArray(json.errors) && json.errors[0]) || {};
    let message = first.message || (json && (json.message || json.error || json.errorMessage || json.msg)) ||
      String(text || '').replace(/<(script|style)[\s\S]*?<\/\1>/gi, ' ').replace(/<[^>]+>/g, ' ');
    if (typeof message !== 'string') message = JSON.stringify(message);
    const issues = ((first.extra && first.extra.issue_codes) || []).map(i => i && i.code).filter(Boolean);
    return {message: clip(message, 400), type: first.error_type || null, issues};
  };
  const HINTS = {
    signed_out: 'Not signed in: ask the person to sign in again (Settings → Portals → Sign in to the portals).',
    forbidden: 'No permission for this database or table: access is requested in the information catalog.',
    route_missing: "Check Superset's address in Settings → Portals.",
    not_found: 'Check the id with W.superset.databases().',
    sql: "Fix the SQL from Superset's message; Wizard does not retry it.",
    timeout: 'Filter on the partition/date column, aggregate, ask for fewer rows, or give the step a longer timeout_ms.',
    results: 'It ran but its rows could not be read: run it again with {runAsync: false}.',
    csrf: 'Superset refused its CSRF token twice: ask the person to sign in again.',
    server: 'Superset itself failed (not a SQL mistake): try again later.',
    network: "It did not reach Superset: Wizard refused it (see the step's log) or the network failed.",
    refused: '',
  };
  const sqlError = (kind, text) => {
    // No final period: Wizard ends the step's message with one.
    const error = new Error(`SQL Lab: ${text}${HINTS[kind] ? ' ' + HINTS[kind] : ''}`.replace(/\.$/, ''));
    error.kind = kind;
    return error;
  };
  // One request to this Superset, ended at `end` (aborted then, so nothing is left running in the page). Same origin
  // only: the person's cookies and Superset's token go nowhere else.
  const call = async (method, path, {body, token, end}) => {
    const left = end - Date.now();
    if (left < 250) return {method, path, status: 0, timedOut: true};
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), left);
    try {
      const response = await fetch(path, {
        method, credentials: 'same-origin', redirect: 'manual', cache: 'no-store', signal: controller.signal,
        headers: {Accept: 'application/json', ...(body === undefined ? {} : {'Content-Type': 'application/json'}),
                  ...(token ? {'X-CSRFToken': token} : {})},
        body: body === undefined ? undefined : JSON.stringify(body)});
      const text = await response.text();
      let json = null;
      try { json = JSON.parse(text); } catch (e) { /* not JSON: a sign-in or error page */ }
      return {method, path, status: response.status, redirected: response.type === 'opaqueredirect', json, text};
    } catch (error) {
      const timedOut = !!error && error.name === 'AbortError';
      return {method, path, status: 0, timedOut, failed: timedOut ? null : String((error && error.message) || error)};
    } finally {
      clearTimeout(timer);
    }
  };
  // What a reply means: null when it carries an answer, else why not (the kind picks the hint, and whether the other
  // SQL Lab address is worth trying).
  const kindOf = r => {
    if (r.timedOut) return 'timeout';
    if (r.failed) return 'network';
    if (r.redirected) return 'signed_out';
    const {message, type} = said(r.json, r.text);
    const untyped = !type || type === 'GENERIC_BACKEND_ERROR';
    if (r.status >= 200 && r.status < 300) {
      if (r.json && typeof r.json === 'object') return null;
      return /type=["']?password|sign[ -]?in|log[ -]?in/i.test(r.text || '') ? 'signed_out' : 'server';
    }
    if (r.status === 401) return 'signed_out';
    if ((r.status === 404 || r.status === 405) && untyped) return 'route_missing';
    if (r.status === 403 && untyped) return 'route_forbidden';
    if (r.status === 400 && /csrf/i.test(message)) return 'csrf';
    if (r.status === 403 || (type && /SECURITY_ACCESS_ERROR|MISSING_OWNERSHIP|PERMISSIONS_ERROR/.test(type))) return 'forbidden';
    if (r.status === 408 || r.status === 504 || (type && /TIMEOUT/.test(type))) return 'timeout';
    if (type === 'DATABASE_NOT_FOUND_ERROR') return 'not_found';
    if (r.status === 410 || (type && /RESULTS_BACKEND/.test(type))) return 'results';
    if (r.status >= 500 && untyped) return 'server';
    return 'sql';
  };
  // "POST /superset/sql_json/ answered 500 GENERIC_DB_ENGINE_ERROR (issue 1002): <Superset's message>."
  const answered = (r, n = 140) => {
    if (r.timedOut) return `${r.method} ${r.path} got no answer in time.`;
    if (r.failed) return `${r.method} ${r.path} failed (${clip(r.failed, 60)}).`;
    if (r.redirected) return `${r.method} ${r.path} was redirected to a sign-in page.`;
    const {message, type, issues} = said(r.json, r.text);
    const label = [type, issues.length ? `(issue ${issues.join(', ')})` : ''].filter(Boolean).join(' ');
    return stop(`${r.method} ${r.path} answered ${r.status}${label ? ' ' + label : ''}${message ? ': ' + clip(message, n) : ''}`);
  };
  // A query running in the background, followed where this version's SQL Lab follows it until it ends.
  const follow = async (route, query, end) => {
    if (!query.id) throw sqlError('server', `${route.execute} answered with neither rows nor a query to follow.`);
    const since = Math.floor(Number(query.startDttm) || Number(query.changedOn) || Date.now() - 60000) - 1000;
    for (let wait = 500; ; wait = Math.min(wait * 2, 3000)) {
      if (Date.now() + wait >= end) {
        throw sqlError('timeout', `query ${query.id} was still running in Superset when the step's time ran out ` +
                                  `(followed at GET ${route.poll(since).split('?')[0]}).`);
      }
      await sleep(wait);
      const r = await call('GET', route.poll(since), {end});
      const kind = kindOf(r);
      if (kind) throw sqlError(['route_missing', 'route_forbidden'].includes(kind) ? 'server' : kind, `following query ${query.id}: ${answered(r)}`);
      const found = route.find(r.json, query.id);
      const state = String((found && found.state) || '').toLowerCase();
      if (state === 'success') return found;
      if (['failed', 'stopped', 'timed_out'].includes(state)) {
        const detail = said({errors: (found.extra && found.extra.errors) || []}, '');
        const label = [detail.type, detail.issues.length ? `(issue ${detail.issues.join(', ')})` : ''].filter(Boolean).join(' ');
        throw sqlError(state === 'timed_out' ? 'timeout' : state === 'stopped' ? 'server' : 'sql',
                       stop(`query ${query.id} ${state} in Superset${label ? ' ' + label : ''}: ${clip(found.errorMessage || detail.message || state, 140)}`));
      }
    }
  };
  // Superset's result as {columns, rows, total_rows}: column names as text, each row in column order, null for a
  // missing value, at most `limit` rows. total_rows counts the rows Superset returned; limit_reached says more may exist.
  const table = (payload, limit) => {
    const data = Array.isArray(payload.data) ? payload.data : [];
    let columns = (payload.columns || []).map(c => String(c && typeof c === 'object' ? (c.column_name ?? c.name) : c));
    if (!columns.length && data.length && data[0] && !Array.isArray(data[0])) columns = Object.keys(data[0]);
    const rows = data.slice(0, limit).map(row => (Array.isArray(row)
      ? columns.map((_, i) => (row[i] === undefined ? null : row[i]))
      : columns.map(c => (row == null || row[c] === undefined ? null : row[c]))));
    const out = {columns, rows, total_rows: data.length};
    const factor = payload.query && payload.query.limitingFactor;
    if (data.length >= limit || payload.displayLimitReached || factor === 'DROPDOWN' || factor === 'QUERY_AND_DROPDOWN') out.limit_reached = true;
    return out;
  };
  // The token Superset wants on a POST: from its API, else from the page Superset rendered.
  const csrf = async end => {
    const r = await call('GET', CSRF_PATH, {end});
    const token = r.json && typeof r.json.result === 'string' ? r.json.result : null;
    return token || document.querySelector('input#csrf_token, input[name=csrf_token]')?.value || null;
  };
  // The characters of SQL outside comments, with their index; a quoted text or name is one item, its opening quote
  // (postgres_query._code, so the check below and portals.sql_problem read a statement the same way).
  const sqlCode = text => {
    const out = [];
    for (let i = 0, n = text.length; i < n; i += 1) {
      const c = text[i], start = i;
      if (c === "'") {
        const escapes = i > 0 && 'eE'.includes(text[i - 1]);
        i += 1;
        while (i < n && !(text[i] === "'" && !(i + 1 < n && text[i + 1] === "'"))) i += (text[i] === "'" || (escapes && text[i] === '\\')) ? 2 : 1;
      } else if (c === '"') {
        i = text.indexOf('"', i + 1);
        if (i < 0) i = n;
      } else if (text.startsWith('--', i)) {
        i = text.indexOf('\n', i);
        i = (i < 0 ? n : i) - 1;
        continue;
      } else if (text.startsWith('/*', i)) {
        let depth = 1;
        i += 2;
        while (i < n && depth) {
          const opens = text.startsWith('/*', i), closes = text.startsWith('*/', i);
          depth += opens ? 1 : closes ? -1 : 0;
          i += opens || closes ? 2 : 1;
        }
        i -= 1;
        continue;
      } else if (c === '$') {
        const tag = /^\$[A-Za-z_]?[A-Za-z0-9_]*\$/.exec(text.slice(i));
        if (tag) {
          const close = text.indexOf(tag[0], i + tag[0].length);
          i = close < 0 ? n : close + tag[0].length - 1;
        }
      }
      out.push([start, c]);
    }
    return out;
  };

  W.superset = {
    csrf: async () => csrf(Date.now() + 30000),
    databases: async () => {
      const r = await W.fetchJson('/api/v1/database/?q=' + encodeURIComponent('(page_size:100)'));
      const list = (r.json?.result || []).map(d => ({id: d.id, name: d.database_name, backend: d.backend, allow_dml: d.allow_dml,
                                                       allow_run_async: !!d.allow_run_async}));
      if (list.length) memo({async: Object.fromEntries(list.map(d => [d.id, d.allow_run_async]))});
      return list;
    },
    schemas: async databaseId => (await W.fetchJson(`/api/v1/database/${databaseId}/schemas/`)).json?.result || [],
    // Why Wizard refuses this SQL, or null: portals.sql_problem's rules and words, checked before anything is sent (the
    // browser checks the request itself again). One statement; SELECT, WITH, SHOW, EXPLAIN, DESCRIBE or VALUES; no word
    // that writes outside comments and quoted text.
    check: sql => {
      const original = String(sql == null ? '' : sql);
      let cut = null;  // without_terminator: drop a final semicolon followed only by blanks and comments
      for (const [i, c] of sqlCode(original)) {
        if (c === ';') { if (cut === null) cut = i; } else if (!/\s/.test(c)) cut = null;
      }
      const text = (cut === null ? original : original.slice(0, cut)).trim();
      if (!text) return 'the SQL is empty';
      const code = sqlCode(text).map(([, c]) => c).join('');
      if (code.includes(';')) return 'SQL Lab runs one statement at a time';
      if (!/^\s*(\(\s*)*(select|with|show|explain|describe|desc|values)\b/i.test(code)) return 'only SELECT (or WITH ... SELECT) runs in SQL Lab';
      const write = /\b(insert|update|delete|merge|upsert|drop|create|alter|truncate|grant|revoke|copy|call|into|overwrite|analyze|analyse|vacuum|execute|exec|refresh|optimize|msck)\b/i.exec(code);
      return write ? `the SQL contains ${write[1].toUpperCase()}` : null;
    },
    // One read-only statement through SQL Lab: {columns, rows, total_rows[, limit_reached]}. Options: schema; limit
    // (rows, default 1000, at most 50000); runAsync (default: as the database is set up, the way Superset's own SQL Lab
    // runs it); timeout_ms (default: what is left of the step's time).
    sql: async (databaseId, sql, {schema = null, limit = 1000, runAsync = null, timeout_ms: ms = null} = {}) => {
      const problem = W.superset.check(sql);
      if (problem) throw sqlError('refused', `Wizard refused the query before sending it: ${problem}.`);
      const id = Number(databaseId);
      if (!Number.isInteger(id) || id <= 0) throw sqlError('not_found', `${clip(JSON.stringify(databaseId), 40)} is not a database id.`);
      const rows = Math.max(1, Math.min(Math.floor(Number(limit)) || 1000, SQL_MAX_ROWS));
      const end = Math.min(W.deadline ? W.deadline - 1000 : Date.now() + 120000, ms ? Date.now() + Number(ms) : Infinity);
      let background = runAsync;
      if (background === null || background === undefined) {
        if (!(String(id) in (memo().async || {}))) { try { await W.superset.databases(); } catch (e) { /* run it in the foreground */ } }
        background = !!(memo().async || {})[id];
      }
      const body = {database_id: id, sql: String(sql), schema: schema || null, runAsync: !!background, queryLimit: rows,
                    select_as_cta: false, expand_data: false, tab: 'Wizard', templateParams: null, client_id: ''};
      const known = memo().route;
      const order = known === 'legacy' ? ['legacy', 'api'] : ['api', 'legacy'];
      const tried = [];
      let token = await csrf(end);
      for (const name of order) {
        const route = SQL_ROUTES[name];
        let r;
        for (let attempt = 0; ; attempt += 1) {
          body.client_id = Math.random().toString(36).slice(2, 12).padEnd(10, '0');  // Superset keeps 11 characters
          r = await call('POST', route.execute, {body, token, end});
          if (kindOf(r) !== 'csrf' || attempt) break;
          token = await csrf(end);  // an expired token: once more with a fresh one
        }
        tried.push(r);
        const kind = kindOf(r);
        if (kind === 'route_missing' || kind === 'route_forbidden' || (kind === 'signed_out' && r.status === 401)) continue;
        if (kind) {
          if (kind !== 'network' && kind !== 'timeout' && kind !== 'signed_out') memo({route: name});
          const first = tried.length > 1 ? ` (after ${tried[0].method} ${tried[0].path} answered ${tried[0].status})` : '';
          throw sqlError(kind, answered(r).replace(/\.$/, '') + first + '.');
        }
        memo({route: name});
        let payload = r.json;
        const status = String(payload.status || '').toLowerCase();
        if (['failed', 'stopped', 'timed_out'].includes(status)) {
          throw sqlError(status === 'timed_out' ? 'timeout' : 'sql', stop(`${r.method} ${r.path} said the query ${status}: ${clip(payload.error || said(payload, '').message, 140)}`));
        }
        if (!Array.isArray(payload.data)) {
          const query = payload.query || {};
          const done = String(query.state || '').toLowerCase() === 'success' ? query : await follow(route, query, end);
          if (!done.resultsKey) throw sqlError('results', `query ${query.id} succeeded but Superset kept no results for it.`);
          const got = await call('GET', route.results(done.resultsKey, rows), {end});
          const gotKind = kindOf(got);
          if (gotKind) {
            got.path = got.path.split('?')[0].replace(encodeURIComponent(done.resultsKey), '<key>');
            throw sqlError(['route_missing', 'route_forbidden'].includes(gotKind) ? 'results' : gotKind, answered(got));
          }
          payload = got.json;
          const gotStatus = String(payload.status || 'success').toLowerCase();
          if (gotStatus !== 'success') throw sqlError('sql', stop(`query ${query.id} ${gotStatus}: ${clip(payload.error || said(payload, '').message, 140)}`));
        }
        return table(payload, rows);
      }
      const steps = tried.map(r => `${r.method} ${r.path} (${r.status})`).join(', then at the fallback ');
      const last = tried.filter(r => kindOf(r) !== 'route_missing').pop();
      if (!last) throw sqlError('route_missing', stop(`not served at ${steps}: ${clip(said(tried[0].json, tried[0].text).message, 90)}`));
      const kind = kindOf(last) === 'route_forbidden' ? 'forbidden' : kindOf(last);
      throw sqlError(kind, stop(`refused at ${steps}: ${clip(said(last.json, last.text).message, 90)}`));
    },
  };
  return W;
})();
