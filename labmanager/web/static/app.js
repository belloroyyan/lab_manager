/* Lab Manager web UI. One file, no dependencies; every page registers a handler in `pages`. */
(() => {
'use strict';
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const csrf = $('meta[name=csrf]').content;
const FINISHED = ['done', 'failed', 'cancelled'];

async function api(url, body) {
  const opt = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, body: JSON.stringify(body)};
  try {
    const r = await fetch(url, opt);
    const j = await r.json().catch(() => ({ok: false, message: 'The server sent an unexpected answer.'}));
    if (r.status === 401) { j.message = 'Your session ended. Re-open the link printed in the Lab Manager console.'; }
    return j;
  } catch (e) { return {ok: false, message: 'Cannot reach Lab Manager. Is it still running?'}; }
}

const selectedValues = el => [...el.selectedOptions].map(o => o.value);

function formData(form) {
  const o = {};
  $$('input[name],select[name],textarea[name]', form).forEach(el => {
    o[el.name] = el.type === 'checkbox' ? el.checked : el.value;
  });
  return o;
}

async function busy(btn, fn) {
  if (btn) btn.disabled = true;
  try { return await fn(); } finally { if (btn) btn.disabled = false; }
}

function showResult(el, res, extra = '') {
  const cls = res.ok ? 'ok' : 'bad';
  const warn = (res.warnings || []).map(w => `<p class="w">${esc(w)}</p>`).join('');
  const probs = (res.problems || []).map(p => `<p class="w">${esc(p)}</p>`).join('');
  el.innerHTML = `<div class="res ${cls}"><p>${esc(res.message || (res.ok ? 'Done.' : 'Something went wrong.'))}</p>${warn}${probs}</div>${extra}`;
}

function table(cols, rows, opt = {}) {
  if (!rows.length) return `<p class="hint">${esc(opt.empty || 'Nothing to show.')}</p>`;
  const head = cols.map(c => `<th>${esc(c.h)}</th>`).join('');
  const body = rows.map(r => `<tr>${cols.map(c => `<td class="${c.cls || ''}">${c.f ? c.f(r) : esc(r[c.k])}</td>`).join('')}</tr>`).join('');
  return `<div class="tablewrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
const pathCell = k => ({h: '', k, cls: 'path', f: r => esc(r[k])});

/* ---- session tape ------------------------------------------------------ */
const tape = {expanded: new Set(), waiters: {}, timer: null, key: ''};
function renderTape(jobs) {
  const list = $('#tape-list'); const key = JSON.stringify(jobs.map(j => [j.id, j.state, j.done, j.total, j.line_count, tape.expanded.has(j.id)]));
  $('#tape-count').textContent = jobs.length ? `${jobs.length} job${jobs.length > 1 ? 's' : ''}` : 'no jobs yet';
  if (!jobs.length || key === tape.key) return;
  tape.key = key;
  const box = $('#tape-scroll'); const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  list.innerHTML = jobs.map(j => {
    const open = tape.expanded.has(j.id); const lines = open ? j.lines : j.lines.slice(-8);
    const hidden = j.line_count - lines.length;
    const running = !FINISHED.includes(j.state);
    return `<li class="job" data-id="${j.id}"><header data-toggle="${j.id}"><span><span class="t">${new Date(j.started * 1000).toLocaleTimeString()}</span> <span class="cmd">${esc(j.title)}</span></span><span class="st ${j.state}">${j.state}</span></header>
      ${running ? `<progress max="${j.total || 1}" value="${j.total ? j.done : 0}" ${j.total ? '' : 'class="indeterminate"'}></progress><div>${esc(j.label)} ${j.total ? `(${j.done}/${j.total})` : ''} <button class="small ghost" data-cancel="${j.id}">Cancel</button></div>` : ''}
      ${hidden > 0 ? `<div class="more">... ${hidden} earlier line(s), click the title to show all</div>` : ''}
      ${lines.map(l => `<div class="ln ${l.level}">${esc(l.msg)}</div>`).join('')}</li>`;
  }).join('');
  if (stick) box.scrollTop = box.scrollHeight;
}
async function pollTape() {
  clearTimeout(tape.timer);
  let active = 0;
  try {
    const j = await api('/api/jobs');
    if (j.jobs) {
      renderTape(j.jobs); active = j.active;
      j.jobs.forEach(job => { if (FINISHED.includes(job.state) && tape.waiters[job.id]) { tape.waiters[job.id](job); delete tape.waiters[job.id]; } });
    }
  } catch (e) { /* keep polling */ }
  tape.timer = setTimeout(pollTape, active ? 700 : 4000);
}
$('#tape-list').addEventListener('click', e => {
  const t = e.target.closest('[data-toggle]'); const c = e.target.closest('[data-cancel]');
  if (c) { api(`/api/jobs/${c.dataset.cancel}/cancel`, {}); return; }
  if (t) { tape.expanded.has(t.dataset.toggle) ? tape.expanded.delete(t.dataset.toggle) : tape.expanded.add(t.dataset.toggle); tape.key = ''; pollTape(); }
});
/* Start-job responses look like {ok:true, job:"id"}; this waits for the job and returns ITS result. */
function runJob(start) {
  if (!start.ok || !start.job) return Promise.resolve(start);
  return new Promise(resolve => { tape.waiters[start.job] = job => resolve(job.result || {ok: false, message: 'The job ended without a result.'}); pollTape(); });
}

/* ---- preview, then confirm --------------------------------------------- */
function confirmBox(out, html, opt) {
  out.innerHTML = `<div class="plan">${html}<div class="confirm">
    ${opt.word ? `<label>Type ${esc(opt.word)} to continue<input type="text" id="cw" autocomplete="off"></label>` : ''}
    <div class="actions"><button id="cgo" class="${opt.danger ? 'danger' : ''}" ${opt.word ? 'disabled' : ''}>${esc(opt.label)}</button><button id="cno" class="ghost" type="button">Cancel</button></div></div></div>`;
  const go = $('#cgo', out), cw = $('#cw', out);
  if (cw) cw.addEventListener('input', () => { go.disabled = cw.value.trim() !== opt.word; });
  $('#cno', out).onclick = () => { out.innerHTML = ''; };
  go.onclick = () => busy(go, async () => {
    const res = await opt.run(cw ? cw.value.trim() : '');
    showResult(out, res, opt.after ? opt.after(res) : '');
    if (opt.done) opt.done(res);
  });
}
const bytes = n => { const u = ['B','KB','MB','GB','TB']; let i = 0; n = Number(n) || 0; while (n >= 1024 && i < 4) { n /= 1024; i++; } return `${n.toFixed(i ? 1 : 0)} ${u[i]}`; };
const when = t => t ? new Date(t).toLocaleString() : 'never';

/* ---- status shown on every page ------------------------------------------ */
let lastStatus = null;
async function refreshStatus() {
  const s = await api('/api/status'); if (!s.ok) return null; lastStatus = s;
  $('#open-console').disabled = !!s.allow_remote;
  if (s.allow_remote) $('#open-console').title = 'Disabled: the web UI is accepting remote connections';
  const L = s.listener;
  $('#rail-listener').textContent = L.running ? `on, port ${L.port}` : 'off';
  $('#lamp-listener').className = 'lamp ' + (L.running ? 'on' : '');
  $('#rail-admin').textContent = s.is_admin ? 'yes' : 'no';
  $('#lamp-admin').className = 'lamp ' + (s.is_admin ? 'on' : 'warn');
  return s;
}

/* ---- switch to the console (the console has [W] for the other direction) ---- */
(() => {
  const btn = $('#open-console'), msg = $('#switch-msg'); let timer;
  btn.addEventListener('click', () => busy(btn, async () => {
    const r = await api('/api/switch/console', {}); msg.textContent = r.message || '';
    clearTimeout(timer); timer = setTimeout(() => { msg.textContent = ''; }, 9000);
  }));
})();

/* ---- pages ----------------------------------------------------------------- */
const pages = {};

pages.dashboard = async () => {
  const s = await refreshStatus(); if (!s) return;
  const id = s.identity, L = s.listener;
  const lamp = (ok, t, f) => `<i class="lamp ${ok ? 'on' : 'bad'}"></i>${esc(ok ? t : f)}`;
  $('#readout').innerHTML = `
    <dt>Lab</dt><dd>${esc(s.lab)}</dd>
    <dt>Administrator rights</dt><dd><i class="lamp ${s.is_admin ? 'on' : 'warn'}"></i>${s.is_admin ? 'Yes' : 'No (needed for firewall rules and system scans)'}</dd>
    <dt>Secret key</dt><dd>${lamp(id.has_key, 'Present', 'Missing: generate or import one')}</dd>
    <dt>Signing key (remote commands)</dt><dd>${id.has_admin_private_key ? 'Private key on this PC' : (id.has_admin_public_key ? 'Public key only (can verify, not sign)' : 'Not set up')}</dd>
    <dt>Listener</dt><dd>${lamp(L.running, `Running on UDP ${L.port}`, `Stopped (port ${L.configured_port})`)}</dd>
    <dt>Known devices</dt><dd>${s.devices}</dd>
    <dt>Last LAN inventory</dt><dd>${s.last_scan ? esc(when(s.last_scan.at)) : 'none yet'}</dd>
    <dt>Key storage</dt><dd>${esc(id.protection === 'none' ? 'file permissions only (not Windows)' : id.protection || 'unknown')}</dd>`;
  const n = [];
  (s.settings_problems || []).forEach(p => n.push(`<div class="notice"><b>Settings problem:</b> ${esc(p)} <a href="/settings">Fix in Settings</a></div>`));
  (s.migration_notes || []).forEach(p => n.push(`<div class="notice">Your settings were updated: ${esc(p)}</div>`));
  if (id.legacy_backup_exists) n.push(`<div class="notice">An old plain-text copy of your key file still exists (<span class="path">lab_secret.json.legacy</span>). Once you have checked everything works, delete it. <a href="/keys">Keys &amp; identity</a></div>`);
  if (!id.has_key) n.push(`<div class="notice">No secret key yet, so scanning, messaging and the listener cannot work. <a href="/keys">Set one up</a></div>`);
  $('#notices').innerHTML = n.join('');
};

pages.storage = async () => {
  const d = await api('/api/drives');
  $('#drives').innerHTML = (d.drives || []).map(x => `<button type="button" class="chip" data-path="${esc(x.letter)}">${esc(x.name)} (${esc(x.letter)}) ${x.free_gb} GB free</button>`).join('') || '<span class="hint">No drives detected.</span>';
  $('#drives').onclick = e => { const b = e.target.closest('[data-path]'); if (b) $('#sort-form [name=path]').value = b.dataset.path; };
  $('#sort-form').onsubmit = async e => {
    e.preventDefault(); const f = e.target, out = $('#sort-out'), data = formData(f);
    await busy($('button', f), async () => {
      const r = await api('/api/storage/plan', data);
      if (!r.ok) return showResult(out, r);
      const p = r.data.plan;
      const cats = Object.entries(p.by_category).map(([k, v]) => `<li>${esc(k)}: ${v}</li>`).join('');
      const first = p.moves.slice(0, 8).map(m => `<li class="path">${esc(m.src.split(/[\\/]/).pop())} &rarr; ${esc(m.category)}</li>`).join('');
      confirmBox(out, `<h3>${p.count} item(s) will be ${p.mode === 'copy' ? 'copied' : 'moved'} inside <span class="path">${esc(p.root)}</span></h3><ul>${cats}</ul><ul>${first}</ul>
        ${p.skipped.length ? `<p class="hint">${p.skipped.length} item(s) will be left alone (folders, links, the output folder).</p>` : ''}`,
        {label: `${p.mode === 'copy' ? 'Copy' : 'Move'} ${p.count} item(s)`, run: async () => runJob(await api('/api/storage/run', {plan_id: r.data.plan_id}))});
    });
  };
};

pages.backup = async () => {
  const enc = $('#bk-enc'); enc.onchange = () => { $('#bk-pw-wrap').hidden = !enc.checked; };
  const loadList = async () => {
    const r = await api('/api/backup/list'); $('#bk-folder').textContent = r.folder || '';
    $('#bk-list').innerHTML = table([{h: 'File', k: 'name', cls: 'path'}, {h: 'Size', k: 'size', cls: 'num'}, {h: 'Created', k: 'modified'}], r.backups || [], {empty: 'No backups yet.'});
  };
  loadList();
  $('#bk-form').onsubmit = async e => {
    e.preventDefault(); const f = e.target, out = $('#bk-out'), data = formData(f);
    if (data.encrypted && !data.password) return showResult(out, {ok: false, message: 'Enter a password for the encrypted archive.'});
    await busy($('button[type=submit]', f), async () => {
      out.innerHTML = '<p class="hint">Measuring the folders...</p>';
      const r = await runJob(await api('/api/backup/plan', {sources: data.sources, destination: data.destination, encrypted: data.encrypted}));
      if (!r.ok && !(r.data && r.data.plan)) return showResult(out, r);
      const p = r.data.plan;
      const rows = table([{h: 'Folder', k: 'path', cls: 'path'}, {h: 'Files', k: 'files', cls: 'num'}, {h: 'Size', cls: 'num', f: s => bytes(s.bytes)}, {h: 'Excluded', k: 'skipped', cls: 'num'}, {h: 'Empty', k: 'empty', cls: 'num'}], p.sources);
      const msgs = p.errors.map(x => `<p class="w">${esc(x)}</p>`).join('') + p.warnings.map(x => `<p class="w">${esc(x)}</p>`).join('');
      if (!p.sources.length) return confirmBox(out, `<h3>Nothing can be backed up</h3>${msgs}`, {label: 'OK', run: async () => ({ok: false, message: 'Fix the problems above and preview again.'})});
      confirmBox(out, `<h3>${p.total_files} file(s), ${esc(p.total_size)}</h3><p class="path">To: ${esc(p.destination)}</p>
        <p class="hint">Exclusion rules are ${p.skip_rules ? 'ON (executables and ignored folders are skipped)' : 'OFF (everything is included)'}. ${p.encrypted ? 'Archive will be password protected.' : ''}</p>${rows}${msgs}`,
        {label: 'Create backup', run: async () => runJob(await api('/api/backup/run', {plan_id: r.data.plan_id, password: data.password})),
         after: res => res.data && res.data.archive ? `<p class="hint path">${esc(res.data.archive)}</p>` : '', done: loadList});
    });
  };
};

pages.cleanup = () => {
  $('#top-form').onsubmit = async e => {
    e.preventDefault(); const out = $('#top-out');
    await busy($('button', e.target), async () => {
      out.innerHTML = '<p class="hint">Measuring...</p>';
      const r = await runJob(await api('/api/clean/top', formData(e.target)));
      showResult(out, r, r.ok ? table([{h: 'Folder', k: 'path', cls: 'path'}, {h: 'Size', k: 'size', cls: 'num'}, {h: '', f: x => `<span class="bar" style="width:${x.percent * 1.6}px"></span> ${x.percent}%`}], r.data.rows) : '');
    });
  };
  $('#temp-form').onsubmit = async e => {
    e.preventDefault(); const out = $('#temp-out');
    await busy($('button', e.target), async () => {
      out.innerHTML = '<p class="hint">Looking...</p>';
      const r = await runJob(await api('/api/clean/temp/plan', formData(e.target)));
      if (!r.ok) return showResult(out, r);
      const p = r.data.plan;
      const warn = p.warnings.map(w => `<p class="w">${esc(w)}</p>`).join('');
      const items = p.items.slice(0, 15).map(i => `<li class="path">${esc(i.path)} (${bytes(i.bytes)}, ${i.age_hours} h old)</li>`).join('');
      if (!p.count) return showResult(out, {ok: true, message: `Nothing to delete. ${p.skipped_recent} recent item(s) were kept.`}, warn);
      confirmBox(out, `<h3>${p.count} item(s), about ${esc(p.total_size)}, will be permanently deleted</h3><p class="hint">Looked in: <span class="path">${esc(p.targets.join('; '))}</span><br>Older than ${p.min_age_hours} h. Kept ${p.skipped_recent} recent and ${p.skipped_excluded} excluded item(s).</p><ul>${items}</ul>${p.truncated ? '<p class="hint">...and more.</p>' : ''}${warn}`,
        {word: 'DELETE', danger: true, label: `Delete ${p.count} item(s)`, run: async w => runJob(await api('/api/clean/temp/run', {plan_id: r.data.plan_id, confirm: w}))});
    });
  };
  $('#rb-check').onclick = async ev => busy(ev.target, async () => {
    const out = $('#rb-out'), r = await api('/api/clean/recycle');
    if (!r.ok || !r.data.items) return showResult(out, r.ok ? {ok: true, message: 'The Recycle Bin is empty.'} : r);
    confirmBox(out, `<h3>Recycle Bin: ${esc(r.message)}</h3><p class="hint">Emptying cannot be undone.</p>`,
      {word: 'EMPTY', danger: true, label: 'Empty Recycle Bin', run: async w => api('/api/clean/recycle/empty', {confirm: w})});
  });
  $('#large-form').onsubmit = async e => {
    e.preventDefault(); const out = $('#large-out');
    await busy($('button', e.target), async () => {
      const r = await api('/api/clean/large/plan', formData(e.target));
      if (!r.ok) return showResult(out, r);
      const p = r.data.plan; if (!p.count) return showResult(out, {ok: true, message: 'No files that large were found.'});
      confirmBox(out, `<h3>${p.count} file(s), ${esc(p.total_size)}, will be ${p.mode === 'copy' ? 'copied' : 'moved'} to <span class="path">${esc(p.review_folder)}</span></h3>
        ${table([{h: 'File', k: 'src', cls: 'path'}, {h: 'Size', k: 'size', cls: 'num'}], p.items.slice(0, 15))}`,
        {label: `${p.mode === 'copy' ? 'Copy' : 'Move'} ${p.count} file(s)`, run: async () => runJob(await api('/api/clean/large/run', {plan_id: r.data.plan_id}))});
    });
  };
};

pages.venv = async () => {
  const load = async () => {
    const r = await api('/api/venv/list'); $('#venv-folder').textContent = r.folder || '';
    const v = r.venvs || [];
    $('#venv-list').innerHTML = table([{h: 'Name', k: 'name'}, {h: 'Location', k: 'path', cls: 'path'},
      {h: '', f: x => `<button class="small ghost" data-pk="${esc(x.name)}">Packages</button> <button class="small ghost" data-up="${esc(x.name)}">Upgrade all packages</button>`}], v, {empty: 'No environments in the default folder yet.'})
      + (v.length > 1 ? '<div class="actions mt-sm"><button class="small" data-up="__all__">Upgrade every environment</button></div>' : '');
    $$('.venv-select').forEach(s => { s.innerHTML = v.map(x => `<option>${esc(x.name)}</option>`).join(''); });
  };
  await load();
  $('#venv-list').onclick = async e => {
    const pk = e.target.closest('[data-pk]'), up = e.target.closest('[data-up]'), out = $('#venv-out');
    if (pk) { const r = await api('/api/venv/packages', {name: pk.dataset.pk});
      showResult(out, r, r.ok ? `<p class="hint">${esc(r.data.pip_version)}</p>` + table([{h: 'Package', k: 'name'}, {h: 'Version', k: 'version'}], r.data.packages) : ''); }
    if (up) await busy(up, async () => showResult(out, await runJob(await api('/api/venv/upgrade', {name: up.dataset.up}))));
  };
  $('#venv-create').onsubmit = async e => { e.preventDefault();
    await busy($('button', e.target), async () => { showResult($('#venv-out'), await runJob(await api('/api/venv/create', formData(e.target)))); load(); }); };
  $('#venv-install').onsubmit = async e => { e.preventDefault();
    await busy($('button', e.target), async () => showResult($('#venv-out'), await runJob(await api('/api/venv/install', formData(e.target))))); };
};

pages.git = async () => {
  const load = async () => {
    const r = await api('/api/git/repos'); $('#git-folder').textContent = r.folder || '';
    $('#git-list').innerHTML = table([{h: 'Repository', k: 'name'}, {h: 'Location', k: 'path', cls: 'path'}, {h: '', f: x => `<button class="small ghost" data-pull="${esc(x.name)}">Update (pull)</button>`}], r.repos || [], {empty: 'No repositories cloned yet.'});
  };
  await load();
  $('#git-clone').onsubmit = async e => { e.preventDefault();
    await busy($('button[type=submit]', e.target), async () => { showResult($('#git-out'), await runJob(await api('/api/git/clone', formData(e.target)))); load(); }); };
  $('#git-list').onclick = async e => { const b = e.target.closest('[data-pull]');
    if (b) await busy(b, async () => showResult($('#git-out'), await runJob(await api('/api/git/pull', {name: b.dataset.pull})))); };
  $('#git-bash').onclick = async ev => busy(ev.target, async () => showResult($('#git-out'), await api('/api/git/bash', {})));
};

pages.tasks = async () => {
  const loadDevices = async () => {
    const r = await api('/api/net/devices'), agents = (r.devices || []).filter(d => d.port);
    const opts = agents.map(d => `<option value="${esc(d.ip)}">${esc(d.hostname || d.ip)} (${esc(d.ip)})</option>`).join('');
    $('#task-ip').innerHTML = opts;
    $('#remote-op-ip').innerHTML = opts;
    $('#remote-git-ip').innerHTML = opts;
    $('#remote-settings-ip').innerHTML = opts;
  };
  await loadDevices();
  $('#task-form').onsubmit = async e => { e.preventDefault(); const d = formData(e.target), out = $('#task-out'), ips = selectedValues($('#task-ip'));
    if (!ips.length) return showResult(out, {ok: false, message: 'Scan the network first so there is a device to choose.'});
    await busy($('button[type=submit]', e.target), async () => {
      const r = await runJob(await api('/api/net/task', {task: d.task, ips}));
      const rows = r.data && r.data.results ? table([{h: 'Device', k: 'ip', cls: 'path'}, {h: 'Result', f: x => x.ok ? 'Completed' : `<span class="status bad">${esc(x.error || 'Failed')}</span>`}], Object.entries(r.data.results).map(([ip, v]) => ({ip, ...v}))) : '';
      const detail = r.ok && r.data && r.data.results ? Object.entries(r.data.results).filter(([, v]) => v.data && Object.keys(v.data).length).map(([ip, v]) => `<h3>${esc(ip)}</h3><pre class="path">${esc(JSON.stringify(v.data, null, 2))}</pre>`).join('') : '';
      showResult(out, r, rows + detail);
    }); };
  $('#task-capabilities').onclick = async ev => busy(ev.target, async () => {
    const ips = selectedValues($('#task-ip')), out = $('#task-out');
    if (!ips.length) return showResult(out, {ok: false, message: 'Scan the network first so there is a device to choose.'});
    const r = await api('/api/net/task/capabilities', {ips});
    const caps = r.data && r.data.capabilities || {};
    showResult(out, r, r.ok ? Object.entries(caps).map(([ip, rows]) => `<h3>${esc(ip)}</h3>` + (Array.isArray(rows) ? table([{h: 'Task', k: 'task'}, {h: 'Description', k: 'description'}, {h: 'Read-only', k: 'read_only'}], rows) : `<p class="w">${esc(rows.error || 'Unavailable')}</p>`)).join('') : '');
  });
  const remoteKind = $('#remote-op-kind'), remoteFields = $('#remote-op-fields'), remoteOut = $('#remote-op-out');
  const renderRemoteFields = () => {
    const commonMode = '<label>Action<select name="mode"><option value="move">Move</option><option value="copy">Copy</option></select></label>';
    if (remoteKind.value === 'files.sort') {
      remoteFields.innerHTML = `<div class="row"><label>Folder on endpoint<input name="root" type="text" required maxlength="1024" placeholder="Full folder path"></label>
        <label>Sort type<select name="kind"><option value="rule">Sort by file type</option><option value="series">Group media by series</option></select></label>${commonMode}</div>
        <label id="remote-dir-wrap" class="inline"><input name="include_directories" type="checkbox"> Include folders (rule sorting only)</label>`;
    } else if (remoteKind.value === 'backup.create') {
      remoteFields.innerHTML = `<label>Source folders, one per line<textarea name="sources" required placeholder="C:\\Users\\lab\\Documents"></textarea></label>
        <label>Backup destination on endpoint (optional)<input name="destination" type="text" maxlength="1024" placeholder="Leave blank for the configured default"></label>
        <label class="inline"><input name="encrypted" type="checkbox"> Encrypt the archive (set its password after preview)</label>`;
    } else if (remoteKind.value === 'cleanup.temp') {
      remoteFields.innerHTML = `<label>Minimum file age in hours<input name="min_age_hours" type="number" min="0" max="8760" step="1" value="24" required></label>`;
    } else {
      remoteFields.innerHTML = `<div class="row"><label>Folder on endpoint<input name="source" type="text" required maxlength="1024" placeholder="Full folder path"></label>
        <label>Minimum file size (MB)<input name="min_size_mb" type="number" min="1" max="100000" step="1" value="100" required></label>${commonMode}</div>`;
    }
    remoteFields.onchange = ev => {
      if (ev.target.name === 'kind') $('#remote-dir-wrap', remoteFields).hidden = ev.target.value !== 'rule';
    };
  };
  renderRemoteFields(); remoteKind.onchange = renderRemoteFields;
  $('#remote-op-form').onsubmit = async e => {
    e.preventDefault(); const form = e.target, d = formData(form), operation = d.operation;
    const ip = d.ip, adminPassword = d.admin_password;
    if (!ip) return showResult(remoteOut, {ok: false, message: 'Scan the network first so there is a known agent to choose.'});
    const params = {operation};
    if (operation === 'files.sort') {
      params.root = d.root.trim(); params.kind = d.kind; params.mode = d.mode;
      params.include_directories = d.kind === 'rule' && d.include_directories;
    } else if (operation === 'backup.create') {
      params.sources = d.sources.split(/[\n|]/).map(x => x.trim()).filter(Boolean);
      params.destination = d.destination.trim() || null; params.encrypted = d.encrypted;
    } else if (operation === 'cleanup.temp') {
      params.min_age_hours = Number(d.min_age_hours);
    } else {
      params.source = d.source.trim(); params.min_size_mb = Number(d.min_size_mb); params.mode = d.mode;
    }
    await busy($('button[type=submit]', form), async () => {
      remoteOut.innerHTML = '<p class="hint">Requesting a signed preview from the selected endpoint...</p>';
      const r = await runJob(await api('/api/net/operation/plan', {ip, operation, params, admin_password: adminPassword}));
      $('[name=admin_password]', form).value = '';
      if (!r.ok || !r.data || !r.data.plan_id) return showResult(remoteOut, r);
      const preview = esc(JSON.stringify(r.data.preview || {}, null, 2));
      const encrypted = operation === 'backup.create' && params.encrypted;
      const credentials = `<label>Administrator signing-key password<input type="password" id="remote-exec-admin" autocomplete="current-password" required maxlength="256"></label>`
        + (encrypted ? '<label>Archive password<input type="password" id="remote-exec-backup" autocomplete="new-password" required maxlength="256"></label>' : '');
      confirmBox(remoteOut, `<h3>${esc(operation)} preview on ${esc(r.data.agent_id || ip)}</h3>
        <p class="hint">This endpoint plan expires in ${esc(r.data.expires_in_seconds)} seconds and can be used once. The displayed preview is generated on that endpoint.</p>
        <pre class="path">${preview}</pre>${credentials}`,
        {word: 'EXECUTE', danger: true, label: 'Execute reviewed endpoint plan', run: async word => {
          const signing = $('#remote-exec-admin', remoteOut).value;
          if (!signing) return {ok: false, message: 'Enter the administrator signing-key password.'};
          const payload = {ip, plan_id: r.data.plan_id, admin_password: signing, confirm: word};
          if (encrypted) {
            const archivePassword = $('#remote-exec-backup', remoteOut).value;
            if (!archivePassword) return {ok: false, message: 'Enter the archive password.'};
            payload.backup_password = archivePassword;
          }
          const result = await runJob(await api('/api/net/operation/execute', payload));
          $('#remote-exec-admin', remoteOut).value = '';
          if ($('#remote-exec-backup', remoteOut)) $('#remote-exec-backup', remoteOut).value = '';
          return result;
        }});
    });
  };
  const gitKind = $('#remote-git-kind'), gitFields = $('#remote-git-fields'), gitOut = $('#remote-git-out');
  const renderGitFields = () => {
    gitFields.innerHTML = gitKind.value === 'git.clone'
      ? `<div class="row"><label>HTTPS repository URL<input name="url" type="url" required maxlength="1024" placeholder="https://github.com/org/repository.git"></label>
          <label>Repository identifier <small>Must match the repository name; it becomes the endpoint folder.</small><input name="name" type="text" required maxlength="64" pattern="[A-Za-z0-9][A-Za-z0-9._-]{0,63}" placeholder="repository"></label></div>`
      : `<label>Repository identifier <small>Folder name inside the endpoint Git workspace.</small><input name="name" type="text" required maxlength="64" pattern="[A-Za-z0-9][A-Za-z0-9._-]{0,63}" placeholder="repository"></label>`;
  };
  renderGitFields(); gitKind.onchange = renderGitFields;
  $('#remote-git-form').onsubmit = async e => {
    e.preventDefault(); const form = e.target, d = formData(form), operation = d.operation;
    if (!d.ip) return showResult(gitOut, {ok: false, message: 'Scan the network first so there is a known agent to choose.'});
    const params = {operation, name: d.name.trim()}; if (operation === 'git.clone') params.url = d.url.trim();
    await busy($('button[type=submit]', form), async () => {
      gitOut.innerHTML = '<p class="hint">Requesting a signed Git preview from the selected endpoint...</p>';
      const r = await runJob(await api('/api/net/git/plan', {ip: d.ip, operation, params, admin_password: d.admin_password}));
      form.admin_password.value = '';
      if (!r.ok || !r.data || !r.data.plan_id) return showResult(gitOut, r);
      const preview = esc(JSON.stringify(r.data.preview || {}, null, 2));
      confirmBox(gitOut, `<h3>${esc(operation)} preview on ${esc(r.data.agent_id || d.ip)}</h3>
        <p class="hint">The endpoint will use only its fixed Git workspace and ${operation === 'git.pull' ? 'git pull --ff-only' : 'git clone'}. This plan expires in ${esc(r.data.expires_in_seconds)} seconds and can be used once.</p>
        <pre class="path">${preview}</pre><label>Administrator signing-key password<input type="password" id="remote-git-exec-admin" autocomplete="current-password" required maxlength="256"></label>`,
        {word: 'EXECUTE', danger: true, label: 'Execute reviewed Git plan', run: async word => {
          const signing = $('#remote-git-exec-admin', gitOut).value;
          if (!signing) return {ok: false, message: 'Enter the administrator signing-key password.'};
          const result = await runJob(await api('/api/net/git/execute', {ip: d.ip, plan_id: r.data.plan_id, admin_password: signing, confirm: word}));
          $('#remote-git-exec-admin', gitOut).value = ''; return result;
        }});
    });
  };
  const settingsForm = $('#remote-settings-form'), settingsOut = $('#remote-settings-out');
  settingsForm.onsubmit = async e => {
    e.preventDefault(); const form = e.target, d = formData(form);
    if (!d.ip) return showResult(settingsOut, {ok: false, message: 'Scan the network first so there is a known agent to choose.'});
    let changes;
    try { changes = JSON.parse(d.changes); } catch (_) { return showResult(settingsOut, {ok: false, message: 'Changes must be a valid JSON object.'}); }
    if (!changes || Array.isArray(changes) || typeof changes !== 'object') return showResult(settingsOut, {ok: false, message: 'Changes must be a JSON object.'});
    await busy($('button[type=submit]', form), async () => {
      settingsOut.innerHTML = '<p class="hint">Requesting a signed settings preview from the selected endpoint...</p>';
      const r = await runJob(await api('/api/net/settings/plan', {ip: d.ip, operation: 'settings.update', params: {operation: 'settings.update', changes}, admin_password: d.admin_password}));
      form.admin_password.value = '';
      if (!r.ok || !r.data || !r.data.plan_id) return showResult(settingsOut, r);
      const preview = esc(JSON.stringify(r.data.preview || {}, null, 2));
      confirmBox(settingsOut, `<h3>Agent settings preview on ${esc(r.data.agent_id || d.ip)}</h3>
        <p class="hint">Only the allowlisted scalar settings are accepted. This endpoint plan expires in ${esc(r.data.expires_in_seconds)} seconds and can be used once.</p>
        <pre class="path">${preview}</pre><label>Administrator signing-key password<input type="password" id="remote-settings-exec-admin" autocomplete="current-password" required maxlength="256"></label>`,
        {word: 'EXECUTE', danger: true, label: 'Execute reviewed settings plan', run: async word => {
          const signing = $('#remote-settings-exec-admin', settingsOut).value;
          if (!signing) return {ok: false, message: 'Enter the administrator signing-key password.'};
          const result = await runJob(await api('/api/net/settings/execute', {ip: d.ip, plan_id: r.data.plan_id, admin_password: signing, confirm: word}));
          $('#remote-settings-exec-admin', settingsOut).value = ''; return result;
        }});
    });
  };
  $('#data-clear').onclick = async ev => busy(ev.target, async () => {
    const out = $('#data-clear-out'), r = await api('/api/data/summary');
    if (!r.ok) return showResult(out, r);
    const d = r.devices || {}, t = r.telemetry || {};
    confirmBox(out, `<h3>Select local records to delete</h3>
      <label class="inline"><input type="checkbox" id="del-devices"> Saved devices (${d.devices || 0})</label>
      <label class="inline"><input type="checkbox" id="del-telemetry"> Telemetry scans (${t.scans || 0}, ${t.records || 0} records)</label>
      <label class="inline"><input type="checkbox" id="del-events"> Tracked events (${(r.events || {}).events || 0})</label>
      <p class="w">This cannot be undone. Keys, settings, logs, backups, reports, and endpoint data are not affected.</p>`,
      {word: 'CLEAR DATA', danger: true, label: 'Delete selected records', run: async word => {
        const deleteList = []; if ($('#del-devices', out).checked) deleteList.push('devices'); if ($('#del-telemetry', out).checked) deleteList.push('telemetry'); if ($('#del-events', out).checked) deleteList.push('events');
        if (!deleteList.length) return {ok: false, message: 'Select at least one record type.'};
        return api('/api/data/clear', {delete: deleteList, confirm: word});
      }});
  });
};

 pages.plem = async () => {
  const list = $('#plem-profile-list'), select = $('#plem-profile-select'), status = $('#plem-platform');
  const out = $('#plem-preview-out'), importOut = $('#plem-import-out');
  let supportedHere = false;
  const loadProfiles = async () => {
    const r = await api('/api/plem/profiles');
    if (!r.ok) { showResult(list, r); return; }
    supportedHere = !!r.supported_here;
    status.textContent = supportedHere ? 'Windows supported; target is this Lab Manager PC' : 'Unavailable on this platform; PLEM draft runs on Windows only';
    const rows = r.profiles || [];
    select.innerHTML = rows.map(p => `<option value="${esc(p.id)}">${esc(p.name)} ${esc(p.version)} — ${esc(p.source)}</option>`).join('');
    const cols = [
      {h: 'Profile', f: p => `${esc(p.name)} <span class="path">${esc(p.version)}</span>`},
      {h: 'Steps', k: 'step_count', cls: 'num'}, {h: 'Source', k: 'source'},
      {h: 'Description', k: 'description'},
      {h: '', f: p => p.source === 'Imported' ? `<button type="button" class="small danger" data-plem-delete="${esc(p.id)}" data-name="${esc(p.name)}" data-version="${esc(p.version)}">Delete version</button>` : 'Built-in'}
    ];
    list.innerHTML = table(cols, rows, {empty: 'No valid profiles found. Import a YAML profile to begin.'});
    $('#plem-preview-form button[type=submit]').disabled = !supportedHere || !rows.length;
  };
  await loadProfiles();
  list.onclick = e => {
    const b = e.target.closest('[data-plem-delete]'); if (!b) return;
    const profileId = b.dataset.plemDelete, name = b.dataset.name, version = b.dataset.version;
    const phrase = `DELETE PROFILE ${name} ${version}`;
    confirmBox(importOut, `<h3>Remove imported profile ${esc(name)} ${esc(version)}?</h3><p class="hint">This deletes only the stored profile file. It does not undo prior provisioning.</p>`,
      {word: phrase, danger: true, label: 'Delete profile', run: async confirm => api('/api/plem/profiles/delete', {profile_id: profileId, confirm}), done: loadProfiles});
  };
  $('#plem-import-form').onsubmit = async e => {
    e.preventDefault(); const form = e.target, d = formData(form);
    await busy($('button[type=submit]', form), async () => {
      const r = await api('/api/plem/profiles/import', d);
      showResult(importOut, r);
      if (r.ok) { form.profile_yaml.value = ''; await loadProfiles(); if (r.data && r.data.profile) select.value = r.data.profile.id; }
    });
  };
  $('#plem-preview-form').onsubmit = async e => {
    e.preventDefault(); const form = e.target, d = formData(form);
    if (!supportedHere) return showResult(out, {ok: false, message: 'PLEM provisioning is available only on Windows in this draft.'});
    await busy($('button[type=submit]', form), async () => {
      out.innerHTML = '<p class="hint">Validating the profile and inspecting the local target…</p>';
      const r = await api('/api/plem/preview', d);
      if (!r.ok) return showResult(out, r);
      const plan = r.plan || {}, steps = plan.steps || [];
      const stepRows = table([
        {h: 'Step', k: 'id'}, {h: 'Action', k: 'action'},
        {h: 'State', k: 'state'}, {h: 'Details', k: 'detail'}
      ], steps, {empty: 'The profile has no steps.'});
      confirmBox(out, `<h3>${esc(plan.profile)} ${esc(plan.version)} on ${esc(r.target)}</h3>
        <p class="hint">Target root: <span class="path">${esc(plan.target_root)}</span></p>
        <p class="hint">Plan fingerprint: <span class="path">${esc(plan.plan_digest)}</span></p>
        ${stepRows}<p class="w">Package installation changes this PC. Review the profile and target before approving.</p>`,
        {word: plan.confirmation, danger: true, label: 'Apply this profile to this PC', run: async confirm => {
          const result = await runJob(await api('/api/plem/apply', {plan_id: r.plan_id, confirm}));
          return result;
        }, after: result => result.data ? `<p class="hint">Completed steps: ${esc((result.data.completed_steps || []).join(', ') || 'none')}${result.data.failed_step ? `<br>Stopped at: ${esc(result.data.failed_step)}` : ''}${result.data.error ? `<br>${esc(result.data.error)}` : ''}</p>` : '', done: loadProfiles});
    });
  };
 };

 pages.network = async () => {
  let eventPage = 1;
  const loadEvents = async () => {
    const f = $('#events-filter'); const params = new URLSearchParams(new FormData(f)); params.set('page', eventPage);
    const r = await api('/api/events?' + params.toString());
    const rows = r.events || [];
    $('#events-meta').textContent = `${r.total || 0} matching events · ${r.retained || 0} retained (limit ${r.retention_limit || 'configured'})`;
    $('#events-page').textContent = `Page ${r.page || 1} of ${r.pages || 1}`; $('#events-prev').disabled = (r.page || 1) <= 1; $('#events-next').disabled = (r.page || 1) >= (r.pages || 1);
    $('#events-list').innerHTML = table([
      {h: 'Time', f: x => esc(when(x.timestamp))}, {h: 'Agent', k: 'agent_id'},
      {h: 'Event', k: 'event'}, {h: 'Source', f: x => esc(x.source === 'remote' ? (x.source_ip || 'agent') : 'this PC')},
      {h: 'Details', f: x => `<code>${esc(JSON.stringify(x.details || {}))}</code>`}
    ], rows, {empty: 'No tracked events yet. Start an agent or collect events from known PCs.'});
  };
  const loadDevices = async () => {
    const r = await api('/api/net/devices'), dev = r.devices || [];
    $('#devices').innerHTML = table([{h: 'Address', k: 'ip', cls: 'path'}, {h: 'Name', k: 'hostname'}, {h: 'Agent port', f: x => esc(x.port ?? '-')},
      {h: 'Status', f: x => `<span class="status ${esc(x.status)}">${esc(x.status)}</span>`}, {h: 'Last seen', k: 'last_seen'}], dev, {empty: 'No devices saved yet. Run a scan.'});
    const agents = dev.filter(d => d.port);
    const opts = agents.map(d => `<option value="${esc(d.ip)}">${esc(d.hostname || d.ip)} (${esc(d.ip)})</option>`).join('');
    $('#msg-ip').innerHTML = opts; $$('.dev-select').forEach(s => { s.innerHTML = opts; });
  };
  const loadListener = async () => {
    const r = await api('/api/net/listener'); await refreshStatus();
    $('#ls-read').innerHTML = `<dt>State</dt><dd><i class="lamp ${r.running ? 'on' : 'bad'}"></i>${r.running ? 'Running on UDP ' + r.port + (r.in_this_process ? ' (started from this page)' : ' (separate process, PID ' + r.pid + ')') : 'Stopped'}</dd>
      <dt>Configured port</dt><dd>${r.configured_port}</dd><dt>Secret key</dt><dd>${r.has_key ? 'Present' : 'Missing'}</dd>
      <dt>Firewall rule</dt><dd>${r.firewall_rule ? 'Present' : 'Not found'}</dd><dt>Start at logon</dt><dd>${r.startup_task ? 'Yes' : 'No'}</dd>`;
    $('#port-form [name=port]').value = r.configured_port;
  };
  loadDevices(); loadListener(); loadEvents();
  $('#events-refresh').onclick = async ev => busy(ev.target, loadEvents);
  $('#events-filter').onsubmit = async e => { e.preventDefault(); eventPage = 1; await loadEvents(); };
  $('#events-prev').onclick = async () => { eventPage = Math.max(1, eventPage - 1); await loadEvents(); };
  $('#events-next').onclick = async () => { eventPage += 1; await loadEvents(); };
  $('#events-collect').onclick = async ev => busy(ev.target, async () => {
    const r = await runJob(await api('/api/net/events/collect', {}));
    showResult($('#events-out'), r); await loadEvents();
  });
  $('#scan').onclick = async ev => busy(ev.target, async () => { const r = await runJob(await api('/api/net/scan', {})); showResult($('#scan-out'), r); loadDevices(); });
  const modeSel = $('#msg-form [name=mode]'); modeSel.onchange = () => { $('#msg-ip-wrap').hidden = modeSel.value !== 'selected'; };
  $('#msg-form').onsubmit = async e => { e.preventDefault(); const d = formData(e.target);
    await busy($('button', e.target), async () => {
      const r = await runJob(await api('/api/net/message', {mode: d.mode, ips: d.mode === 'selected' ? selectedValues($('#msg-ip')) : [], text: d.text}));
      const rows = r.data && r.data.results ? table([{h: 'Device', k: 'ip', cls: 'path'}, {h: 'Result', k: 'r'}], Object.entries(r.data.results).map(([ip, r]) => ({ip, r}))) : '';
      showResult($('#msg-out'), r, rows); }); };
  $('#ls-start').onclick = async ev => busy(ev.target, async () => { showResult($('#ls-out'), await api('/api/net/listener/start', {})); loadListener(); });
  $('#ls-stop').onclick = async ev => busy(ev.target, async () => { showResult($('#ls-out'), await api('/api/net/listener/stop', {})); loadListener(); });
  $('#ls-free').onclick = async ev => busy(ev.target, async () => {
    const out = $('#ls-out'), r = await api('/api/net/listener/free', {dry_run: true});
    const owners = (r.data && r.data.owners) || [];
    if (!owners.length) return showResult(out, {ok: true, message: 'The port is free.'});
    const foreign = owners.some(o => !o.is_lab_manager);
    confirmBox(out, `<h3>${owners.length} program(s) hold the port</h3>${table([{h: 'PID', k: 'pid'}, {h: 'Program', k: 'name'}, {h: 'Path', k: 'exe', cls: 'path'}, {h: 'Verified Lab Manager', f: o => o.is_lab_manager ? 'Yes' : '<b>No</b>'}], owners)}
      ${foreign ? '<p class="w">At least one is NOT verified as Lab Manager. Stopping it may break another program.</p>' : ''}`,
      {word: foreign ? 'KILL' : 'STOP', danger: true, label: 'Stop it', run: async w => api('/api/net/listener/free', {dry_run: false, confirm: w}), done: loadListener});
  });
  $('#port-form').onsubmit = async e => { e.preventDefault();
    await busy($('button', e.target), async () => { showResult($('#ls-out'), await api('/api/net/port', formData(e.target))); loadListener(); }); };
  $('#remote-form').onsubmit = async e => { e.preventDefault(); const d = formData(e.target);
    const ips = selectedValues($('#remote-form [name=ips]'));
    if (!ips.length) return showResult($('#remote-out'), {ok: false, message: 'Scan the network first so there is a device to choose.'});
    await busy($('button', e.target), async () => {
      const r = await api('/api/net/remote', {cmd: d.cmd, ips, password: d.password, confirm: d.confirm});
      showResult($('#remote-out'), r, r.data && r.data.results ? table([{h: 'Device', k: 'ip', cls: 'path'}, {h: 'Result', k: 'r'}], Object.entries(r.data.results).map(([ip, r]) => ({ip, r}))) : '');
      e.target.password.value = ''; }); };
};

function reportView(r) {
  const p = r.data.report;
  const sum = `<p><b>${p.scanned}</b> device(s) on the LAN, <b>${p.responded}</b> reported, <b>${p.no_response}</b> without an agent response. ${p.critical} critical flag(s), ${p.warnings} warning(s).</p>`;
  const dev = table([{h: 'Status', f: d => `<span class="status ${esc(d.status)}">${esc(d.status)}</span>`}, {h: 'PC', k: 'agent_id'}, {h: 'Bench', k: 'bench'}, {h: 'Address', k: 'ip_on_lan', cls: 'path'},
    {h: 'RAM used', cls: 'num', f: d => `${d.ram_used_percent}%`}, {h: 'Disks', f: d => d.storage.map(s => `${esc(s.device)} ${s.used_percent}%`).join('<br>')},
    {h: 'Notes', f: d => d.note.map(esc).join('<br>')}], p.devices, {empty: 'No device reported telemetry.'});
  return `<div class="plan">${sum}${dev}<div class="actions mt-sm"><button id="mkpdf">Create PDF report</button></div><div id="pdf-res"></div></div>`;
}
function bindPdf(out, r, reload) {
  const b = $('#mkpdf', out); if (!b) return;
  b.onclick = () => busy(b, async () => {
    const p = await api('/api/io/pdf', {report_id: r.data.report_id});
    showResult($('#pdf-res', out), p, p.ok ? `<p><a href="/reports/${encodeURIComponent(p.data.file)}">Download ${esc(p.data.file)}</a></p>` : '');
    if (reload) reload();
  });
}

pages.inventory = () => {
  const loadPdfs = async () => {
    const r = await api('/api/io/pdfs');
    $('#pdf-note').textContent = 'Saved in the reports folder of your workspace.';
    $('#pdfs').innerHTML = table([{h: 'File', f: f => `<a href="/reports/${encodeURIComponent(f.name)}">${esc(f.name)}</a>`}, {h: 'Size', cls: 'num', f: f => bytes(f.size)}], r.files || [], {empty: 'No PDF reports yet.'});
  };
  loadPdfs();
  $('#sw').onclick = async ev => busy(ev.target, async () => {
    const r = await api('/api/io/software', {}), s = r.data.summary;
    showResult($('#sw-out'), {ok: s.missing_count === 0, message: `Compliance ${s.comp_percentage}% (${s.installed} of ${s.total_checked} programs found)`},
      table([{h: 'Program', k: 'name'}, {h: 'Status', f: x => x.installed ? 'Installed' : '<b>Missing</b>'}, {h: 'Version', f: x => esc(x.version || '')}, {h: 'Path', f: x => `<span class="path">${esc(x.path || '')}</span>`}], r.data.items));
  });
  const show = (out, r) => { showResult(out, r); if (r.ok) { out.insertAdjacentHTML('beforeend', reportView(r)); bindPdf(out, r, loadPdfs); } };
  $('#lan').onclick = async ev => busy(ev.target, async () => { const out = $('#rep-out'); out.innerHTML = '<p class="hint">Scanning. Progress is on the tape.</p>'; show(out, await runJob(await api('/api/io/lan', {}))); });
  $('#last').onclick = async ev => busy(ev.target, async () => show($('#rep-out'), await api('/api/io/last-scan')));
};

function envView(d) {
  if (!d) return '<p class="hint">No previous environment scan found.</p>';
  return `<dl class="read"><dt>Scanned</dt><dd>${esc(when(d.timestamp))}</dd><dt>Python</dt><dd>${esc(d.python_version)}</dd><dt>Git</dt><dd>${esc(d.git_version)}</dd><dt>Administrator</dt><dd>${d.is_admin ? 'Yes' : 'No'}</dd></dl>
    <h3>Folders</h3>${table([{h: 'Folder', k: 'path', cls: 'path'}, {h: 'Status', k: 'status'}, {h: 'Environments', f: f => esc(f.venvs ?? '')}], d.folders || [])}
    <h3>Environments</h3>${table([{h: 'Name', k: 'name'}, {h: 'pip', k: 'pip_version'}, {h: 'Packages', k: 'package_count', cls: 'num'}, {h: 'Problem', k: 'error'}], d.venvs || [], {empty: 'No environments found.'})}`;
}
pages.system = async () => {
  const s = await refreshStatus();
  if (s && !s.is_admin) { $('#admin-note').hidden = false; if (!s.windows) $('#admin-note').textContent = 'System scans (sfc/DISM) are only available on Windows.'; $('#scan-btn').disabled = true; }
  const f = $('#scan-form'); f.restore.onchange = () => { $('#repair-wrap').hidden = !f.restore.checked; };
  $('#env-form').onsubmit = async e => { e.preventDefault();
    await busy($('button[type=submit]', e.target), async () => { const out = $('#env-out'); const r = await runJob(await api('/api/sys/env', formData(e.target))); showResult(out, r, r.ok ? envView(r.data.status) : ''); }); };
  $('#env-last').onclick = async () => { const r = await api('/api/sys/env/last'); $('#env-out').innerHTML = envView(r.status); };
  f.onsubmit = async e => { e.preventDefault(); const d = formData(f);
    await busy($('#scan-btn'), async () => showResult($('#scan-out'), await runJob(await api('/api/sys/scan', {restore: d.restore, confirm: d.confirm})))); };
};

pages.keys = async () => {
  const load = async () => {
    const s = await api('/api/keys/status'); await refreshStatus();
    $('#key-read').innerHTML = `<dt>Secret key</dt><dd>${s.has_key ? 'Present' : 'Missing'}</dd><dt>Operator password</dt><dd>${s.has_password ? 'Set' : 'Not set'}</dd>
      <dt>Signing key</dt><dd>${s.has_admin_private_key ? 'Private key on this PC' : s.has_admin_public_key ? 'Public key only (fingerprint ' + esc(s.admin_key_fingerprint) + ')' : 'Not set up'}</dd>
      <dt>Stored with</dt><dd>${esc(s.protection === 'none' ? 'file permissions only' : s.protection)}</dd>`;
    $('#cur-pw').hidden = !s.has_password; $('#cur-pw input').required = !!s.has_password;
    $('#legacy').innerHTML = s.legacy_backup_exists ? `<div class="notice">An old plain-text copy of the key file still exists. After you have checked everything works, delete it. <button class="small danger" id="leg-del" type="button">Delete old copy</button></div>` : '';
    const b = $('#leg-del'); if (b) b.onclick = () => confirmBox($('#legacy'), '<h3>Delete the old plain-text key file?</h3>', {word: 'DELETE', danger: true, label: 'Delete', run: w => api('/api/keys/legacy/delete', {confirm: w}), done: load});
    return s;
  };
  let st = await load();
  $('#id-form').onsubmit = async e => { e.preventDefault(); const d = formData(e.target);
    await busy($('button', e.target), async () => { const r = await api('/api/keys/identity', d); showResult($('#id-out'), r, r.ok && r.data.notes ? `<ul>${r.data.notes.map(n => `<li>${esc(n)}</li>`).join('')}</ul>` : ''); st = await load(); }); };
  $('#k-gen').onclick = async ev => {
    const out = $('#k-out');
    if (st.has_key) return confirmBox(out, '<h3>Replace the secret key?</h3><p class="hint">Every lab PC must receive the new key again, or it will stop answering.</p>', {word: 'REPLACE', danger: true, label: 'Replace key', run: w => api('/api/keys/generate', {confirm: w}), done: async () => { st = await load(); }});
    await busy(ev.target, async () => { showResult(out, await api('/api/keys/generate', {})); st = await load(); });
  };
  $('#k-import').onsubmit = async e => { e.preventDefault(); await busy($('button', e.target), async () => { showResult($('#k-out'), await api('/api/keys/import', formData(e.target))); st = await load(); }); };
  $('#k-export').onsubmit = async e => { e.preventDefault(); await busy($('button', e.target), async () => { const r = await api('/api/keys/export', formData(e.target)); showResult($('#k-out'), r, r.ok ? `<p class="path">${esc(r.data.file)}</p>` : ''); }); };
  $('#a-form').onsubmit = async e => { e.preventDefault(); const d = formData(e.target), out = $('#a-out');
    const go = async w => api('/api/keys/admin', {password: d.password, confirm: w});
    if (st.has_admin_private_key) return confirmBox(out, '<h3>Replace the signing key?</h3><p class="hint">The old key stops working on every lab PC until they get a new bundle.</p>', {word: 'REPLACE', danger: true, label: 'Replace', run: go, done: async () => { st = await load(); }});
    await busy($('button', e.target), async () => { showResult(out, await go('')); e.target.password.value = ''; st = await load(); }); };
};

pages.settings = async () => {
  const out = $('#set-out'), form = $('#set-form');
  const r = await api('/api/settings'); if (!r.ok) return showResult(out, r);
  const hidden = new Set(r.immutable);
  const leaves = [];
  (function walk(o, path) { for (const [k, v] of Object.entries(o)) {
    if (hidden.has(k)) continue;
    if (v && typeof v === 'object' && !Array.isArray(v)) walk(v, [...path, k]); else leaves.push({path: [...path, k], v}); } })(r.settings, []);
  const sections = {}; leaves.forEach(l => { (sections[l.path[0]] = sections[l.path[0]] || []).push(l); });
  const field = l => {
    const name = l.path.join('.'), label = l.path.slice(1).join(' > '), t = Array.isArray(l.v) ? 'list' : typeof l.v;
    const b = r.bounds[l.path[l.path.length - 1]];
    const hint = b ? `<small>${b[0]} to ${b[1]}</small>` : (t === 'list' ? '<small>One per line</small>' : '');
    if (t === 'boolean') return `<label class="inline"><input type="checkbox" data-path="${esc(name)}" data-type="boolean" ${l.v ? 'checked' : ''}> ${esc(label)}</label>`;
    if (t === 'list') return `<label>${esc(label)}${hint}<textarea data-path="${esc(name)}" data-type="list">${esc(l.v.join('\n'))}</textarea></label>`;
    if (t === 'number') return `<label>${esc(label)}${hint}<input type="number" data-path="${esc(name)}" data-type="number" value="${esc(l.v)}" ${b ? `min="${b[0]}" max="${b[1]}"` : ''}></label>`;
    return `<label>${esc(label)}<input type="text" data-path="${esc(name)}" data-type="string" value="${esc(l.v)}"></label>`;
  };
  form.innerHTML = Object.entries(sections).map(([s, ls]) => `<section class="op"><h2>${esc(s)}</h2>${ls.map(field).join('')}</section>`).join('') + '<div class="actions"><button type="submit">Save settings</button></div>';
  if (r.problems.length) showResult(out, {ok: false, message: 'The saved settings have problems:', problems: r.problems});
  const orig = Object.fromEntries(leaves.map(l => [l.path.join('.'), JSON.stringify(Array.isArray(l.v) ? l.v : l.v)]));
  form.onsubmit = async e => { e.preventDefault(); const changes = {};
    $$('[data-path]', form).forEach(el => {
      let v = el.dataset.type === 'boolean' ? el.checked : el.dataset.type === 'list' ? el.value.split('\n').map(s => s.trim()).filter(Boolean)
            : el.dataset.type === 'number' ? (el.value === '' ? el.value : Number(el.value)) : el.value;
      if (JSON.stringify(v) !== orig[el.dataset.path]) changes[el.dataset.path] = v; });
    if (!Object.keys(changes).length) return showResult(out, {ok: true, message: 'Nothing changed.'});
    await busy($('button', form), async () => { const res = await api('/api/settings', {changes}); showResult(out, res); if (res.ok) { Object.keys(changes).forEach(k => { orig[k] = JSON.stringify(changes[k]); }); } scrollTo(0, 0); });
  };
  $('#reset-form').onsubmit = async e => { e.preventDefault(); await busy($('button', e.target), async () => { const res = await api('/api/settings/reset', formData(e.target)); showResult($('#reset-out'), res); if (res.ok) setTimeout(() => location.reload(), 900); }); };
};

pages.logs = () => {
  const load = async () => {
    const r = await api('/api/logs?limit=' + $('#log-form [name=limit]').value), s = r.summary || {};
    $('#log-sum').textContent = `${s.total || 0} entries: ${s.critical || 0} critical, ${s.error || 0} errors, ${s.warning || 0} warnings.`;
    $('#log-lines').innerHTML = (r.lines || []).map(l => `<div class="logline ${l.level}">${esc(l.text)}</div>`).join('') || '<p class="hint log-empty">The log is empty.</p>';
  };
  load(); $('#log-form').onsubmit = e => { e.preventDefault(); load(); };
  $('#clr-form').onsubmit = async e => { e.preventDefault(); await busy($('button', e.target), async () => { showResult($('#clr-out'), await api('/api/logs/clear', formData(e.target))); load(); }); };
};

pages.help = async () => {
  const h = await api('/api/help'); $('#help-text').textContent = h.text || '';
  $('#upd').onclick = async ev => busy(ev.target, async () => {
    const r = await api('/api/update/check', {}), d = r.data || {};
    const link = d.update_available && /^https:\/\//.test(d.url || '') ? `<p><a href="${esc(d.url)}" target="_blank" rel="noopener noreferrer">Open the release page</a></p><p class="hint">${esc(d.notes || '')}</p>` : '';
    const apply = d.auto_update_available ? `<div class="plan"><h3>Verified installer update</h3><p class="hint">Installer: <span class="path">${esc(d.asset_name)}</span>. The download is verified before Inno Setup handles the upgrade.</p><label>Type UPDATE to continue<input type="text" id="update-confirm" autocomplete="off"></label><div class="actions"><button id="apply-update" class="danger" type="button" disabled>Download and run installer v${esc(d.latest)}</button></div></div>` : '';
    showResult($('#upd-out'), r, link);
    if (apply) {
      $('#upd-out').insertAdjacentHTML('beforeend', apply);
      const input = $('#update-confirm'), button = $('#apply-update');
      input.oninput = () => { button.disabled = input.value.trim() !== 'UPDATE'; };
      button.onclick = () => busy(button, async () => {
        const result = await api('/api/update/apply', {version: d.latest, confirm: input.value.trim()});
        showResult($('#upd-out'), result);
      });
    }
  });
};

/* ---- start ---------------------------------------------------------------------- */
pollTape();
refreshStatus(); setInterval(refreshStatus, 15000);
const init = pages[document.body.dataset.page]; if (init) init();
})();
