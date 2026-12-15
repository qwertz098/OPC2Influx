/**
 * OpcUA_2_InfluxDB — browser-side helpers
 * No framework, no build step. Vanilla JS only.
 */

// ---------------------------------------------------------------------------
// Tree node: subscribe/unsubscribe via HTMX (click = immediate server action)
// ---------------------------------------------------------------------------

/**
 * Shows a 4-option modal for the Name Strip Prefix choice when creating a
 * dynamic folder watcher. Resolves to 'full', 'short', 'none', or 'cancel'.
 *   - full:   strip the entire folder path (includes the folder's own name)
 *   - short:  strip everything except the folder's own name — keeps the folder
 *             name in the measurement so multiple dynamic folders sharing a
 *             common root stay distinguishable
 *   - none:   no prefix — subscriptions use the full node path as-is
 *   - cancel: abort — do not create the watcher at all (also triggered by
 *             clicking outside the dialog)
 */
function askPrefixChoice(fullPrefix, shortPrefix) {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    overlay.innerHTML =
      '<div class="modal-card">' +
        '<h3 style="margin:0 0 .5rem;font-size:1rem">Name Strip Prefix</h3>' +
        '<p class="text-sm text-muted" style="margin:0 0 1rem">' +
          'Set this now, before the first scan — InfluxDB can\'t retroactively rename ' +
          'measurements already written, so adding a prefix later would split your ' +
          'history across the long and short names.' +
        '</p>' +
        '<div class="modal-prefix-line"><span class="text-xs text-muted">Full path:</span> <code data-prefix="full"></code></div>' +
        '<div class="modal-prefix-line" style="margin-bottom:1rem"><span class="text-xs text-muted">Without folder name:</span> <code data-prefix="short"></code></div>' +
        '<button class="btn btn-ghost modal-choice" data-choice="full">Strip full path</button>' +
        '<button class="btn btn-ghost modal-choice" data-choice="short">Keep folder name out of prefix</button>' +
        '<button class="btn btn-ghost modal-choice" data-choice="none">No trim — use full node paths</button>' +
        '<button class="btn btn-ghost modal-choice" data-choice="cancel" style="color:var(--red,#ef4444)">Do not subscribe</button>' +
      '</div>';
    // textContent: the paths are node names from the OPC UA server, never markup
    overlay.querySelector('[data-prefix="full"]').textContent = fullPrefix || '(empty)';
    overlay.querySelector('[data-prefix="short"]').textContent = shortPrefix || '(empty)';
    overlay.addEventListener('click', (e) => {
      const choiceBtn = e.target.closest('button[data-choice]');
      if (choiceBtn) {
        overlay.remove();
        resolve(choiceBtn.dataset.choice);
      } else if (e.target === overlay) {
        overlay.remove();
        resolve('cancel');
      }
    });
    document.body.appendChild(overlay);
  });
}

/**
 * Handles a "Subscribe dynamically" click. If the folder is being turned ON
 * (not OFF), asks — BEFORE the initial scan runs — whether/how to add a
 * matching Name Strip Prefix for this server. Only after that (optional) step
 * does the actual subscribe/scan request fire.
 */
async function onDynFolderClick(btn) {
  const serverId     = btn.dataset.serverId;
  const nodeId       = btn.dataset.nodeId;
  const browsePath   = btn.dataset.browsePath || '';
  const displayName  = btn.dataset.displayName || '';
  const wasDynamic   = btn.dataset.wasDynamic === 'true';
  const targetId     = btn.dataset.target;

  if (!wasDynamic) {
    const segments    = browsePath.split('/').filter(Boolean);
    const fullPrefix  = segments.join('.');
    const shortPrefix = segments.slice(0, -1).join('.');
    if (fullPrefix) {
      const choice = await askPrefixChoice(fullPrefix, shortPrefix);
      if (choice === 'cancel') return; // abort — do not create the watcher
      const prefix = choice === 'full' ? fullPrefix : choice === 'short' ? shortPrefix : '';
      if (prefix) {
        await fetch('/config/servers/' + encodeURIComponent(serverId) + '/name-strip-prefixes', {
          method: 'POST',
          headers: {'Content-Type': 'application/x-www-form-urlencoded'},
          body: new URLSearchParams({prefix}),
        });
      }
    }
  }

  btn.disabled = true;
  try {
    const resp = await fetch('/browser/subscribe-folder-dynamic', {
      method: 'POST',
      headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: new URLSearchParams({
        server_id: serverId, node_id: nodeId,
        browse_path: browsePath, display_name: displayName,
      }),
    });
    const html = await resp.text();
    const target = document.getElementById(targetId);
    if (target) target.innerHTML = html;
    // Flip the button to reflect the new watcher state immediately
    const nowDynamic = !wasDynamic;
    btn.dataset.wasDynamic = nowDynamic ? 'true' : 'false';
    btn.textContent = nowDynamic ? '✕⟳' : '⟳';
    btn.title = nowDynamic
      ? 'Remove dynamic subscription watcher'
      : 'Subscribe dynamically — auto-add new nodes, disable removed ones';
    btn.classList.toggle('btn-dyn-folder--active', nowDynamic);
    // Lock/unlock this folder's own checkbox and re-render any loaded children
    // so their checkboxes pick up the new locked/unlocked state immediately.
    const li = btn.closest('.node');
    const folderCb = li && li.querySelector(':scope > .node-header > .folder-checkbox');
    if (folderCb) {
      folderCb.disabled = nowDynamic;
      folderCb.checked = nowDynamic ? true : folderCb.checked;
      folderCb.classList.toggle('subscribed--dyn', nowDynamic);
      folderCb.title = nowDynamic
        ? 'Managed by a dynamic folder watcher — release the watcher (✕⟳) to change subscriptions manually'
        : 'Empty: click to subscribe all children · Partial or full: click to unsubscribe all';
      if (nowDynamic) folderCb.dataset.dynLocked = '1';
      else delete folderCb.dataset.dynLocked;
    }
    const childrenUl = li && li.querySelector(':scope > .node-children');
    const toggleBtn = li && li.querySelector(':scope > .node-header > .node-toggle');
    if (childrenUl && toggleBtn && childrenUl.innerHTML.trim() && toggleBtn.getAttribute('hx-get')) {
      const url = toggleBtn.getAttribute('hx-get');
      const valsStr = toggleBtn.getAttribute('hx-vals');
      const params = new URLSearchParams(valsStr ? JSON.parse(valsStr) : {});
      try {
        const r = await fetch(url + '?' + params.toString());
        const childHtml = await r.text();
        if (childHtml.trim()) {
          childrenUl.innerHTML = childHtml;
          htmx.process(childrenUl);
          applyFolderHints();
        }
      } catch { /* children keep their previous rendering until next expand */ }
    }
  } finally {
    btn.disabled = false;
  }
}

/** Called when a Variable node checkbox changes — update parent folder tri-state. */
function onVariableCheckChange(checkbox) {
  let parent = checkbox.closest('.node-children');
  while (parent) {
    const li = parent.closest('.node');
    if (!li) break;
    const folderCb = li.querySelector(':scope > .node-header > .folder-checkbox');
    if (folderCb) updateFolderCheckbox(folderCb);
    parent = li.closest('.node-children');
  }
}

/**
 * Called when a folder checkbox changes.
 * Sends a recursive subscribe/unsubscribe request to the server, then reloads
 * the folder's children to reflect the new subscription state.
 * The folder is NOT expanded if it was already collapsed.
 */
function onFolderCheckChange(folderCb) {
  const li = folderCb.closest('.node');
  if (!li) return;

  // Clicking a partially-subscribed (indeterminate) folder fully unsubscribes it.
  // Native checkboxes turn an indeterminate box into "checked" on click, so use the
  // prior partial state (dataset.partial) to override the action to unsubscribe.
  const wasPartial = folderCb.dataset.partial === '1';
  let wantChecked = folderCb.checked;
  if (wasPartial) {
    wantChecked = false;
    folderCb.checked = false;
    folderCb.indeterminate = false;
  }
  delete folderCb.dataset.partial;

  const serverId = li.dataset.server;
  const nodeId = folderCb.dataset.nodeId || '';        // '' = server root
  const browsePath = folderCb.dataset.path || '';
  if (!serverId) return;

  const action = wantChecked ? 'subscribe-folder' : 'unsubscribe-folder';
  folderCb.disabled = true;

  fetch('/browser/' + action, {
    method: 'POST',
    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
    body: new URLSearchParams({server_id: serverId, node_id: nodeId, browse_path: browsePath})
  }).then(() => {
    folderCb.disabled = false;

    if (nodeId) {
      // Sub-folder: reload only this folder's children — preserves the rest of the tree.
      const childrenUl = li.querySelector(':scope > .node-children');
      const toggle = li.querySelector(':scope > .node-header > .node-toggle');
      const alreadyExpanded = toggle && toggle.classList.contains('expanded');
      if (childrenUl) {
        const params = new URLSearchParams({parent_path: browsePath});
        htmx.ajax(
          'GET',
          '/browser/nodes/' + serverId + '/' + encodeURIComponent(nodeId) + '?' + params.toString(),
          {target: childrenUl, swap: 'innerHTML'}
        );
        // Only show children if the folder was already expanded — do NOT auto-expand
        if (alreadyExpanded) childrenUl.style.display = 'block';
      }
    } else {
      // Server root: reload top-level children for this server.
      const serverLi = document.querySelector('.node--server[data-server="' + serverId + '"]');
      const reloadTarget = serverLi ? serverLi.querySelector(':scope > .node-children') : null;
      const toggle = serverLi ? serverLi.querySelector(':scope > .node-header > .node-toggle') : null;
      const alreadyExpanded = toggle && toggle.classList.contains('expanded');
      if (reloadTarget) {
        htmx.ajax('GET', '/browser/nodes/' + serverId, {target: reloadTarget, swap: 'innerHTML'});
        if (alreadyExpanded) reloadTarget.style.display = 'block';
      }
    }

    // Immediately update this folder's checkbox state and propagate upward.
    folderCb.checked = wantChecked;
    folderCb.indeterminate = false;
    _propagateFolderUp(li);
  }).catch(() => { folderCb.disabled = false; });
}

/** Walk up the tree from a node's <li> and refresh every ancestor folder checkbox. */
function _propagateFolderUp(li) {
  let parentContainer = li.closest('.node-children');
  while (parentContainer) {
    const parentLi = parentContainer.closest('.node');
    if (!parentLi) break;
    const parentFolderCb = parentLi.querySelector(':scope > .node-header > .folder-checkbox');
    if (parentFolderCb) updateFolderCheckbox(parentFolderCb);
    parentContainer = parentLi.closest('.node-children');
  }
}

/**
 * A folder is "resolved" once any of its descendant checkboxes are loaded into
 * the DOM. Before that we only have the server-side data-has-subs hint, which
 * tells us a folder has *some* subscribed descendant but not whether it's fully
 * or partially subscribed. Once resolved, the folder's own checked/indeterminate
 * state is authoritative and the hint must be ignored.
 */
function _folderResolved(folderCb) {
  const li = folderCb.closest('.node');
  if (!li) return false;
  // >1 because the folder's own checkbox is included in the query.
  return li.querySelectorAll('.node-checkbox').length > 1;
}

/** Update a folder checkbox tri-state based on subscribed children (all depths). */
function updateFolderCheckbox(folderCb) {
  // Watcher-locked folders are rendered checked+disabled server-side and must
  // not be recomputed from children state.
  if (folderCb.dataset.dynLocked) return;
  const li = folderCb.closest('.node');
  if (!li) return;

  // All variable checkboxes loaded anywhere in this subtree
  const varCbs = Array.from(li.querySelectorAll('.variable-checkbox'));
  // All child folder checkboxes (not this one) — includes loaded sub-folders at any depth
  const childFolderCbs = Array.from(li.querySelectorAll('.folder-checkbox')).filter(f => f !== folderCb);

  if (varCbs.length === 0 && childFolderCbs.length === 0) {
    // No loaded children — use server-side hint
    if (folderCb.dataset.hasSubs) {
      folderCb.indeterminate = true;
      folderCb.checked = false;
      folderCb.dataset.partial = '1';
    }
    return;
  }

  const checkedVars = varCbs.filter(cb => cb.checked).length;
  const allVarsChecked = varCbs.length === 0 || checkedVars === varCbs.length;
  const anyVarChecked  = checkedVars > 0;

  // A child folder contributes "any" if checked, indeterminate, or has data-has-subs hint
  // (data-has-subs means it has subscribed descendants even if not yet silently fetched)
  const anyFolderChecked = childFolderCbs.some(f => f.checked || f.indeterminate || !!f.dataset.hasSubs);
  // "all" only if every child is fully checked. A resolved child's own state is
  // authoritative (ignore its stale has-subs hint); an unresolved child with a
  // has-subs hint can't be assumed fully checked.
  const allFoldersFullyChecked = childFolderCbs.length === 0 ||
    childFolderCbs.every(f => f.checked && !f.indeterminate &&
      (_folderResolved(f) || !f.dataset.hasSubs));

  const allChecked = allVarsChecked && allFoldersFullyChecked;
  const anyChecked = anyVarChecked  || anyFolderChecked;

  folderCb.indeterminate = anyChecked && !allChecked;
  folderCb.checked       = allChecked && anyChecked;
  // Keep the accent color consistent with variable checkboxes: green once
  // everything below is subscribed, default blue otherwise.
  folderCb.classList.toggle('subscribed', folderCb.checked);
  // Record partial state so a click on this folder can mean "unsubscribe all"
  // (clicking a native indeterminate checkbox would otherwise turn it checked).
  if (folderCb.indeterminate) folderCb.dataset.partial = '1';
  else delete folderCb.dataset.partial;
}

/** Called when expand toggle is clicked — update chevron and show/hide children. */
function onToggleClick(btn) {
  const isExpanded = btn.classList.toggle('expanded');
  const li = btn.closest('.node');
  if (!li) return;
  const childrenUl = li.querySelector(':scope > .node-children');
  if (childrenUl) {
    childrenUl.style.display = isExpanded ? 'block' : 'none';
  }
}

// After any HTMX swap/settle, re-evaluate all folder checkboxes.
// Process bottom-up (deepest first): a parent's tri-state depends on its child
// folders' computed state, and child folders appear later in document order.
//
// Folders whose children are NOT loaded yet get their state instantly from the
// server-side data-has-subs hint (indeterminate) — deliberately NO silent
// background fetching of children: the old prefetch cascade hammered the PLC
// with one request chain per hinted folder and made the checkmarks appear
// only after seconds. Precise tri-state refinement happens naturally when the
// user actually expands a folder (its children are in the DOM then).
function applyFolderHints() {
  Array.from(document.querySelectorAll('.folder-checkbox')).reverse().forEach(function(folderCb) {
    const li = folderCb.closest('.node');
    if (!li) return;
    const varCbs = li.querySelectorAll('.variable-checkbox');
    if (varCbs.length > 0 || _folderResolved(folderCb)) {
      updateFolderCheckbox(folderCb);
      return;
    }
    if (folderCb.dataset.hasSubs) {
      folderCb.indeterminate = true;
      folderCb.dataset.partial = '1';
    }
  });
}
document.addEventListener('htmx:afterSwap', function(evt) {
  applyFolderHints();
  // Show/hide inline-edit <tr> rows (InfluxDB / SQLite config tables)
  if (evt.detail && evt.detail.target) {
    const el = evt.detail.target;
    if (el.tagName === 'TR' && el.id && (el.id.startsWith('edit-') || el.id.startsWith('retention-'))) {
      el.style.display = el.innerHTML.trim() ? '' : 'none';
    }
  }
});
document.addEventListener('htmx:afterSettle', function () {
  applyFolderHints();
  document.querySelectorAll('.auto-dismiss').forEach(el => {
    setTimeout(() => el.remove(), 2000);
  });
});

/** Reset all child toggle HTMX triggers inside a server's tree (called on ↻ refresh). */
function resetServerTree(serverId) {
  const serverLi = document.querySelector('.node--server[data-server="' + serverId + '"]');
  if (!serverLi) return;
  serverLi.querySelectorAll('.node-toggle').forEach(function(btn) {
    // Re-enable HTMX trigger so nodes can be re-fetched after server reconnect
    if (btn.getAttribute('hx-trigger') === 'none') {
      btn.setAttribute('hx-trigger', 'click once');
    }
  });
  // Also reset silentFetched guards on all child nodes
  serverLi.querySelectorAll('.node').forEach(function(li) {
    if (li.dataset.silentFetched) li.dataset.silentFetched = '';
  });
}

// On initial page load, apply hints and dismiss auto-dismiss alerts.
document.addEventListener('DOMContentLoaded', function () {
  applyFolderHints();
  document.querySelectorAll('.auto-dismiss').forEach(el => {
    setTimeout(() => el.remove(), 2000);
  });
});

// ---------------------------------------------------------------------------
// Config page helpers
// ---------------------------------------------------------------------------

function toggleAuthFields(sel) {
  const el = document.getElementById('auth-fields');
  if (el) el.style.display = sel.value === 'username' ? '' : 'none';
}

function toggleThreshold(sel) {
  const row = sel.closest('tr') || sel.closest('.form-row');
  if (!row) return;
  const thr = row.querySelector('[name="threshold"]');
  if (thr) thr.disabled = !['on_change_absolute', 'on_change_relative'].includes(sel.value);
}

// ---------------------------------------------------------------------------
// Toast notifications
// ---------------------------------------------------------------------------

function showToast(msg, type) {
  const toast = document.getElementById('toast');
  if (!toast) return;
  toast.textContent = msg;
  toast.className = 'toast toast-' + (type || 'info') + ' show';
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => { toast.className = 'toast'; }, type === 'error' ? 8000 : 3000);
}

// An htmx request the server refused (4xx / 5xx) swaps nothing: say why instead of doing nothing
document.addEventListener('htmx:responseError', e => {
  const xhr = e.detail.xhr;
  let text = (xhr.responseText || '').replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
  try { const j = JSON.parse(xhr.responseText); text = j.error || j.detail || text; } catch {}
  showToast(text && text.length < 300 ? text : `Request failed (HTTP ${xhr.status}), nothing was changed`, 'error');
});


// Side panels (Chart, History): drag the border between panel and main area to
// change the panel's width; double-click restores the default. The width is kept
// per page in this browser.
// InfluxDB target form: the History levels as a table. The form field stays the
// hidden textarea "history_buckets" (one line per level: name, resolution[,
// retention][, since date]); the table reads it and writes it back on every change.
function parseHistoryLevels(text) {
  const dur = s => { const m = /^(\d+(?:\.\d+)?)\s*([smhdwy]?)$/.exec(s.trim().toLowerCase()); return m ? [m[1], m[2] || 's'] : null; };
  const levels = [];
  for (const line of text.split('\n')) {
    const parts = line.split(',').map(p => p.trim());
    if (!parts[0]) continue;
    let since = '';
    if (/^since/i.test(parts[parts.length - 1])) since = parts.pop().slice(5).trim();
    const res = dur(parts[1] || '') || ['1', 'm'];
    const keep = parts[2] ? dur(parts[2]) : null;
    levels.push({name: parts[0], resN: res[0], resU: res[1], keepN: keep ? keep[0] : '', keepU: keep ? keep[1] : '', since});
  }
  return levels;
}

function renderHistoryLevels(form) {
  const box = form.querySelector('[data-history-levels]');
  const field = form.elements['history_buckets'];
  if (!box || !field) return;
  const levels = parseHistoryLevels(field.value);
  const opts = (units, cur) => units.map(([v, t]) => `<option value="${v}"${v === cur ? ' selected' : ''}>${t}</option>`).join('');
  const esc = s => String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
  let html = levels.length ? `<table><thead><tr><th>Bucket</th><th title="How coarse the bucket is: its task keeps one set of values per this time window">One value per</th><th title="The bucket's retention. Used when the bucket is created; History also uses it to know how far back the bucket reaches">Keeps for</th><th title="Only for a bucket set up later than the recording began: the day it has values from. Ranges before it are read from the bucket above">Values since</th><th></th></tr></thead><tbody>` : '';
  const locked = form._historyLevelsFound || new Set();      // levels that exist in InfluxDB: shown, not edited
  levels.forEach((l, i) => {
    const off = locked.has(l.name) ? ' disabled' : '';
    html += `<tr data-level="${i}"${off ? ' class="hl-locked" title="This level exists in InfluxDB (bucket and task). Name, window and retention are read from there and are changed there, not here."' : ''}>
      <td><input class="input input-sm" data-k="name" value="${esc(l.name)}" placeholder="bucket name" style="width:9rem"${off}></td>
      <td><span class="hl-pair"><input class="input input-sm hl-num" type="number" min="1" step="1" data-k="resN" value="${esc(l.resN)}"${off}>
          <select class="input input-sm" data-k="resU" style="width:auto"${off}>${opts([['s', 'seconds'], ['m', 'minutes'], ['h', 'hours'], ['d', 'days']], l.resU)}</select></span></td>
      <td><span class="hl-pair"><input class="input input-sm hl-num" type="number" min="1" step="1" data-k="keepN" value="${esc(l.keepN)}" placeholder="–"${l.keepU && !off ? '' : ' disabled'}>
          <select class="input input-sm" data-k="keepU" style="width:auto"${off}>${opts([['', 'forever'], ['h', 'hours'], ['d', 'days'], ['w', 'weeks'], ['y', 'years']], l.keepU)}</select></span></td>
      <td><input class="input input-sm" type="date" data-k="since" value="${esc(l.since)}" style="width:auto"></td>
      <td><button type="button" class="btn btn-ghost btn-xs" data-remove title="Remove this level from the list (nothing is deleted in InfluxDB)">✕</button></td>
      <td><span class="hl-missing" hidden title="InfluxDB has no bucket of this name that a downsampling task fills (or the token may not read buckets and tasks). Until it exists, History reads these ranges from the bucket above. Create it with 'Initialize buckets for archiving' (the token needs the right to create buckets and tasks) or in InfluxDB itself.">⚠ not in InfluxDB</span></td>
    </tr>`;
  });
  html += levels.length ? '</tbody></table>' : '<p class="hl-empty">No levels: History reads every range from the bucket above.</p>';
  html += `<button type="button" class="btn btn-tool btn-xs" data-add>+ Add level</button>
           <button type="button" class="btn btn-tool btn-xs" data-suggest title="Fills in two usual levels: 'medium' with one value per minute for 365 days and 'archive' with one per 15 minutes forever">Suggestion</button>`;
  box.innerHTML = html;

  // Only when InfluxDB could be asked (form._historyLevelsFound is set then)
  const markMissing = () => box.querySelectorAll('tr[data-level]').forEach(tr => {
    const name = tr.querySelector('[data-k="name"]').value.trim();
    tr.querySelector('.hl-missing').hidden = !(form._historyLevelsFound && name && !form._historyLevelsFound.has(name));
  });
  markMissing();

  const write = list => {
    field.value = list.filter(l => l.name.trim()).map(l =>
      `${l.name.trim()}, ${l.resN || 1}${l.resU}` + (l.keepU && l.keepN ? `, ${l.keepN}${l.keepU}` : '') +
      (l.since ? `, since ${l.since}` : '')).join('\n');
  };
  const read = () => Array.from(box.querySelectorAll('tr[data-level]')).map(tr => {
    const l = {};
    tr.querySelectorAll('[data-k]').forEach(el => { l[el.dataset.k] = el.value; });
    return l;
  });
  box.oninput = e => {
    if (e.target.dataset.k === 'keepU') {
      const n = e.target.closest('td').querySelector('[data-k="keepN"]');
      n.disabled = !e.target.value;
      if (e.target.value && !n.value) n.value = e.target.value === 'y' ? '1' : '365';
      if (!e.target.value) n.value = '';
    }
    write(read());
    markMissing();
  };
  box.onclick = async e => {
    const list = read();
    if (e.target.closest('[data-remove]')) {
      list.splice(+e.target.closest('tr').dataset.level, 1);
    } else if (e.target.closest('[data-add]')) {
      list.push({name: '', resN: '1', resU: 'h', keepN: '', keepU: '', since: ''});
    } else if (e.target.closest('[data-suggest]')) {
      if (list.length && !await confirmDialog('Replace the levels in the table by the suggestion?')) return;
      list.length = 0;
      list.push({name: 'medium', resN: '1', resU: 'm', keepN: '365', keepU: 'd', since: ''},
                {name: 'archive', resN: '15', resU: 'm', keepN: '', keepU: '', since: ''});
    } else return;
    // keep rows without a name while editing: render from the list, then store what is complete
    field.value = list.map(l => `${l.name.trim() || '?'}, ${l.resN || 1}${l.resU}` +
      (l.keepU && l.keepN ? `, ${l.keepN}${l.keepU}` : '') + (l.since ? `, since ${l.since}` : '')).join('\n');
    renderHistoryLevels(form);
    box.querySelectorAll('[data-k="name"]').forEach(el => { if (el.value === '?') el.value = ''; });
    write(read());
    box.querySelectorAll('tr[data-level]').forEach(tr => {
      if (!tr.querySelector('[data-k="name"]').value.trim()) tr.querySelector('.hl-missing').hidden = true;
    });
  };
}
// What InfluxDB has (detect result) into the table: found levels take their
// window and retention from InfluxDB, keep "values since", and are greyed.
// replace=false (on opening the form): only rows already in the table are
// touched, except that an empty table shows what was found.
function applyFoundHistoryLevels(form, data, replace) {
  const field = form.elements['history_buckets'];
  const mine = parseHistoryLevels(field.value);
  const found = parseHistoryLevels(data.text || '');
  const since = new Map(mine.map(l => [l.name, l.since]));
  found.forEach(l => { l.since = since.get(l.name) || ''; });
  const names = new Set(found.map(l => l.name));
  const list = replace || !mine.length ? found
    : mine.map(l => names.has(l.name) ? found.find(x => x.name === l.name) : l);
  field.value = list.map(l => `${l.name}, ${l.resN}${l.resU}` + (l.keepU && l.keepN ? `, ${l.keepN}${l.keepU}` : '') +
    (l.since ? `, since ${l.since}` : '')).join('\n');
  form._historyLevelsFound = names;
  renderHistoryLevels(form);
  return {shown: list.length, added: !replace && !mine.length && found.length > 0};
}

function initHistoryLevels(root) {
  (root || document).querySelectorAll('[data-history-levels]').forEach(async box => {
    const form = box.closest('form');
    renderHistoryLevels(form);
    const msg = form.querySelector('[data-detect-msg]');
    try {      // ask InfluxDB what exists; without the rights for it the table simply stays editable
      const resp = await fetch(`/config/influxdb/${box.dataset.targetId}/history-buckets/detect`);
      if (!resp.ok) return;
      const data = await resp.json();
      if (!data.count) {
        // Nothing found. With tasks visible, the rows of the table really are missing in
        // InfluxDB and get the hint; with none visible the token may just not read tasks
        if (data.seen && data.seen.tasks) {
          form._historyLevelsFound = new Set();
          renderHistoryLevels(form);
        }
        if (msg && form.elements['history_buckets'].value.trim()) msg.textContent = historyLevelsNotFoundText(data.seen);
        return;
      }
      const r = applyFoundHistoryLevels(form, data, false);
      if (!form.elements['history_raw_days'].value && data.raw_days) form.elements['history_raw_days'].value = data.raw_days;
      if (msg) msg.textContent = r.added
        ? `${data.count} level(s) found in InfluxDB (greyed). Save to use them for History.`
        : 'Greyed levels exist in InfluxDB' + (form.querySelector('.hl-missing:not([hidden])') ? '; the marked ones do not.' : '.');
    } catch {}
  });
}
document.addEventListener('htmx:afterSwap', evt => initHistoryLevels(evt.detail && evt.detail.target));

// Why "Read from InfluxDB" found no level: says what InfluxDB showed
function historyLevelsNotFoundText(seen) {
  if (!seen) return 'No task found that downsamples this bucket into another one.';
  if (!seen.tasks) {
    return 'InfluxDB shows this token no tasks at all. If downsampling tasks exist, the token lacks read access to tasks; ' +
           'add the levels by hand (+ Add level) or use a token that may read tasks.';
  }
  return `${seen.tasks} task(s) visible, but none copies bucket "${seen.bucket}" into another one with aggregateWindow ... to(bucket: ...). ` +
         `The tasks read from: ${seen.task_sources.join(', ') || 'no bucket recognised'}. ` +
         'If that is another bucket than the one of this target, check the Bucket field above.';
}

// InfluxDB target form: propose the History buckets from InfluxDB's buckets and tasks
async function detectHistoryBuckets(btn, targetId) {
  const form = btn.closest('form');
  const msg = form.querySelector('[data-detect-msg]');
  btn.disabled = true;
  msg.textContent = 'Reading …';
  try {
    const resp = await fetch(`/config/influxdb/${targetId}/history-buckets/detect`);
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || resp.statusText);
    applyFoundHistoryLevels(form, data, true);
    form.elements['history_raw_days'].value = data.raw_days || '';
    msg.textContent = data.count
      ? `${data.count} level(s) found in InfluxDB (greyed). Save to use them for History.`
      : historyLevelsNotFoundText(data.seen);
  } catch (e) {
    msg.textContent = 'Not readable: ' + e.message + '. If access was denied: the token needs read access to buckets and tasks. The levels can also be entered by hand.';
  } finally {
    btn.disabled = false;
  }
}

// InfluxDB target form: create the listed buckets and their downsampling tasks in InfluxDB
async function initHistoryBuckets(btn, targetId) {
  const form = btn.closest('form');
  const msg = form.querySelector('[data-detect-msg]');
  const text = form.elements['history_buckets'].value.trim();
  if (!text) { msg.textContent = 'Add the levels first (+ Add level, or Suggestion).'; return; }
  if (!await confirmDialog('Create these buckets and their downsampling tasks in InfluxDB, where they do not exist yet?\n\n' +
               text + '\n\nExisting buckets and tasks are left as they are.')) return;
  btn.disabled = true;
  msg.textContent = 'Creating …';
  try {
    const resp = await fetch(`/config/influxdb/${targetId}/history-buckets/init`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({history_buckets: text, history_raw_days: form.elements['history_raw_days'].value}),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || resp.statusText);
    form.elements['history_buckets'].value = data.text;       // new buckets carry "since <today>"
    form._historyLevelsFound = new Set(parseHistoryLevels(data.text).map(l => l.name));   // they exist now
    renderHistoryLevels(form);
    msg.textContent = data.report.join(' · ') + ' · History fields saved.';
  } catch (e) {
    msg.textContent = 'Not done: ' + e.message + '. If access was denied: the token needs the right to create buckets and tasks.';
  } finally {
    btn.disabled = false;
  }
}

// Cards with a height the user can drag (CSS resize): remember it per card
function initResizeHeights() {
  document.querySelectorAll('[data-resize-height]').forEach(el => {
    const key = 'resizeHeight:' + el.dataset.resizeHeight;
    let saved = 0;
    try { saved = parseInt(localStorage.getItem(key) || '0', 10); } catch {}
    if (saved >= 150) el.style.height = saved + 'px';
    let first = true;
    new ResizeObserver(() => {
      if (first) { first = false; return; }          // the initial layout is not a drag
      if (!el.style.height) return;                   // only what the user set by dragging
      try { localStorage.setItem(key, String(Math.round(el.getBoundingClientRect().height))); } catch {}
    }).observe(el);
  });
}

function initSideSplits() {
  document.querySelectorAll('[data-side-split]').forEach(box => {
    const key = 'sideSplit:' + box.dataset.sideSplit;
    const MIN = 180;
    const limit = w => Math.round(Math.max(MIN, Math.min(w, box.clientWidth * 0.7)));
    const apply = w => box.style.setProperty('--side-w', limit(w) + 'px');
    const saved = parseInt(localStorage.getItem(key), 10);
    if (saved) apply(saved);

    const handle = document.createElement('div');
    handle.className = 'side-split-handle';
    handle.title = 'Drag to change the width · double-click to reset';
    box.appendChild(handle);
    // Charts size themselves on window resize
    const relayout = () => window.dispatchEvent(new Event('resize'));
    let frame = 0;

    handle.addEventListener('pointerdown', e => {
      e.preventDefault();
      handle.setPointerCapture(e.pointerId);
      handle.classList.add('dragging');
      document.body.classList.add('side-split-dragging');
      const left = box.getBoundingClientRect().left;
      const move = ev => {
        apply(ev.clientX - left - handle.offsetWidth / 2);
        if (!frame) frame = requestAnimationFrame(() => { frame = 0; relayout(); });
      };
      const up = () => {
        handle.removeEventListener('pointermove', move);
        handle.classList.remove('dragging');
        document.body.classList.remove('side-split-dragging');
        const w = parseInt(box.style.getPropertyValue('--side-w'), 10);
        if (w) localStorage.setItem(key, w);
        relayout();
      };
      handle.addEventListener('pointermove', move);
      handle.addEventListener('pointerup', up, {once: true});
      handle.addEventListener('pointercancel', up, {once: true});
    });
    handle.addEventListener('dblclick', () => {
      box.style.removeProperty('--side-w');
      localStorage.removeItem(key);
      relayout();
    });
    // A narrower window must not leave the panel wider than 70 % of it
    window.addEventListener('resize', () => {
      const w = parseInt(box.style.getPropertyValue('--side-w'), 10);
      if (w && w !== limit(w)) apply(w);
    });
  });
}
initSideSplits();
initResizeHeights();
initHistoryLevels();


// Server timestamps (<time class="local-time" datetime="…UTC…">) in the viewer's
// local time, also in fragments htmx loads later (dashboard events, status)
function localizeTimes(root) {
  const pad = n => String(n).padStart(2, '0');
  (root || document).querySelectorAll('time.local-time[datetime]').forEach(el => {
    const d = new Date(el.getAttribute('datetime'));
    if (isNaN(d)) return;
    el.textContent = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
                     `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    el.title = d.toISOString().replace('T', ' ').slice(0, 19) + ' UTC';
  });
}
localizeTimes();
// afterSwap, not afterSettle: it runs in the same step as the swap, before the
// browser paints. Settling comes ~20 ms later, and until then the UTC text
// (longer, another hour) would show: a visible jump at every refresh.
document.addEventListener('htmx:afterSwap', () => localizeTimes());
document.addEventListener('htmx:afterSettle', () => localizeTimes());

// Live values change their length ("4.6" → "4.5943", "0" → "false"). An element
// that has been wide once keeps that width, so the layout around it stands still.
// Call after writing the texts: all widths are read first, then set (one layout).
function keepWidths(elements) {
  const all = [...elements].filter(el => el && el.isConnected);
  // A table cell is as wide as its column, not as its text: keep the longest text instead
  all.filter(el => el.tagName === 'TD').forEach(el => {
    const n = el.textContent.trim().length;
    if (n > (el._keptChars || 0)) {
      el._keptChars = n;
      el.style.minWidth = `calc(${n}ch + 16px)`;
    }
  });
  const list = all.filter(el => el.tagName !== 'TD');
  const widths = list.map(el => Math.ceil(el.getBoundingClientRect().width));
  list.forEach((el, i) => {
    if (widths[i] > (el._keptWidth || 0)) {
      el._keptWidth = widths[i];
      el.style.minWidth = widths[i] + 'px';
    }
  });
}
window.keepWidths = keepWidths;

// ─── Confirmation dialog ──────────────────────────────────────────────────────
// confirmDialog('Delete x?') or confirmDialog({text, more, ok, danger}) → Promise<boolean>.
// Replaces window.confirm: a <dialog> of the page, so it looks like the app and
// also shows where the browser suppresses its own dialogs.
// The first paragraph is the question; text after a blank line is the explanation.
// Deleting / removing / stopping is "danger": red button named after the action,
// and Cancel has the focus.
const CONFIRM_DANGER = /^(delete|remove|stop|unselect|discard|clear|overwrite|this will overwrite)\b/i;
function confirmDialog(options) {
  const o = typeof options === 'string' ? {text: options} : {...options};
  const dlg = document.getElementById('confirmDlg');
  if (!dlg || !dlg.showModal) return Promise.resolve(window.confirm(o.text));
  let [text, ...rest] = String(o.text || '').split(/\n\s*\n/);
  const more = o.more !== undefined ? o.more : rest.join('\n\n');
  const danger = o.danger !== undefined ? o.danger : CONFIRM_DANGER.test(text);
  const verb = (text.match(/^[A-Za-z]+/) || ['OK'])[0];
  const okBtn = document.getElementById('confirmDlgOk');
  document.getElementById('confirmDlgText').textContent = text;
  document.getElementById('confirmDlgMore').textContent = more;
  okBtn.textContent = o.ok || (danger && !/^this$/i.test(verb) ? verb : 'OK');
  okBtn.className = 'btn btn-sm ' + (danger ? 'btn-danger' : 'btn-primary');
  return new Promise(resolve => {
    dlg.returnValue = 'cancel';
    dlg.addEventListener('close', () => resolve(dlg.returnValue === 'ok'), {once: true});
    dlg.showModal();
    (danger ? document.getElementById('confirmDlgCancel') : okBtn).focus();
  });
}
window.confirmDialog = confirmDialog;

// <form data-confirm="…"> or a submit button with data-confirm: ask, then submit.
document.addEventListener('submit', e => {
  const form = e.target, btn = e.submitter;
  const text = (btn && btn.dataset.confirm) || form.dataset.confirm;
  if (!text || form._confirmed) { form._confirmed = false; return; }
  e.preventDefault();
  e.stopPropagation();
  confirmDialog(text).then(yes => {
    if (!yes) return;
    form._confirmed = true;
    if (form.requestSubmit) form.requestSubmit(btn || undefined); else form.submit();
  });
}, true);

// Phone: menu button of the navbar and "More" sheet of a tool row (.more-menu).
// A click outside, on a link / button inside or Escape closes them.
document.addEventListener('click', e => {
  const nav = document.querySelector('.navbar');
  if (nav) {
    const btn = e.target.closest('.nav-toggle');
    const open = btn ? !nav.classList.contains('open') : false;
    nav.classList.toggle('open', open);
    nav.querySelector('.nav-toggle')?.setAttribute('aria-expanded', open);
  }
  const more = e.target.closest('.more-btn');
  document.querySelectorAll('.more-menu.open').forEach(m => {
    if (more && m.contains(more)) return;
    if (e.target.closest('.more-items select')) return;      // choosing in a select keeps the sheet open
    m.classList.remove('open');
  });
  if (more) more.closest('.more-menu').classList.toggle('open');
});
document.addEventListener('change', e => { e.target.closest?.('.more-menu.open')?.classList.remove('open'); });
// A tap beside the open sheet only closes it: it must not reach the button that lies under the dimmed page
document.addEventListener('click', e => {
  const open = document.querySelector('.more-menu.open');
  if (!open || open.contains(e.target)) return;
  open.classList.remove('open');
  e.preventDefault();
  e.stopPropagation();
}, true);
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  document.querySelectorAll('.more-menu.open, .navbar.open').forEach(m => m.classList.remove('open'));
});

// (i) button: shows / hides the explanation that follows it (.info-text; the next
// one in the same container, or the next sibling of the button's paragraph)
document.addEventListener('click', e => {
  const b = e.target.closest('.info-btn');
  if (!b) return;
  let t = b.nextElementSibling;
  while (t && !t.classList.contains('info-text')) t = t.nextElementSibling;
  if (!t) { t = b.parentElement.nextElementSibling; if (!t?.classList.contains('info-text')) return; }
  t.hidden = !t.hidden;
  b.setAttribute('aria-expanded', !t.hidden);
});

// Tables with class stack-table become a list of blocks on a phone (app.css). For
// that every cell gets the head of its column (data-label) and its part in the
// block (data-m): check, title (first other column), value, actions, or none.
// A <th data-m="…"> sets the part; a column headed "Actions" is the buttons.
function labelStackTables(root) {
  (root || document).querySelectorAll('table.stack-table').forEach(table => {
    const heads = [...table.querySelectorAll('thead th')];
    const parts = heads.map(th => th.dataset.m || (th.textContent.trim() === 'Actions' ? 'actions' : ''));
    if (!parts.includes('title')) parts[parts.findIndex(p => !p)] = 'title';
    table.querySelectorAll('tbody > tr').forEach(tr => {
      if (tr.querySelector(':scope > td[colspan]')) return;            // edit form, empty state
      [...tr.children].forEach((td, i) => {
        const part = parts[i] || '', label = heads[i] ? heads[i].textContent.trim() : '';
        if (part) td.dataset.m = part;
        if (!part && label) td.dataset.label = label;
        const empty = !td.querySelector('input, select, button, a, img, svg') && ['', '–', '—'].includes(td.textContent.trim());
        if (empty && part !== 'value') td.dataset.empty = ''; else delete td.dataset.empty;
      });
    });
  });
}
document.addEventListener('DOMContentLoaded', () => labelStackTables());
document.addEventListener('htmx:afterSettle', () => labelStackTables());

// Old info symbol (.info-icon with a title): a click shows the title as a popover,
// because a phone has no hover. Click elsewhere, Escape or scrolling closes it.
document.addEventListener('click', e => {
  const icon = e.target.closest('.info-icon[title]');
  let pop = document.getElementById('infoPop');
  const same = pop && !pop.hidden && pop._for === icon;
  if (pop) pop.hidden = true;
  if (icon) e.preventDefault();          // inside a <label>: no second click on its field, which would close this again
  if (!icon || same) return;
  if (!pop) {
    pop = document.createElement('div');
    pop.id = 'infoPop'; pop.className = 'info-pop';
    document.body.appendChild(pop);
  }
  pop.textContent = icon.title;
  pop._for = icon;
  pop.hidden = false;
  const r = icon.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
  pop.style.left = Math.max(8, Math.min(r.left, innerWidth - w - 8)) + 'px';
  pop.style.top = (r.bottom + h + 8 > innerHeight && r.top - h - 6 > 0 ? r.top - h - 6 : r.bottom + 6) + 'px';
});
document.addEventListener('keydown', e => { if (e.key === 'Escape') { const p = document.getElementById('infoPop'); if (p) p.hidden = true; } });
window.addEventListener('scroll', () => { const p = document.getElementById('infoPop'); if (p) p.hidden = true; }, {passive: true});   // the page, not a list inside it
