"""Minimal HTML, inline telemetry snippets, and interactive UI for Canary Todo."""

from __future__ import annotations

import html
import json
import os
from collections.abc import Mapping
from urllib.parse import urlsplit


def browser_telemetry_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Read optional browser-only OpenPanel and OTLP env vars outside CanarySettings."""
    env = os.environ if environ is None else environ
    keys = (
        "OPENPANEL_CLIENT_ID",
        "OPENPANEL_ENVIRONMENT",
        "OPENPANEL_SCRIPT_URL",
        "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT",
        "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT",
        "NEXT_PUBLIC_GIT_SHA",
    )
    return {k: env.get(k, "").strip() for k in keys}


def _safe_http_url(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return ""
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return ""
    return cleaned


def render_openpanel_script(
    *,
    client_id: str,
    api_url: str,
    script_url: str,
    environment: str,
    service: str,
) -> str:
    """Render browser OpenPanel loader `<script>` tags with `setGlobalProperties`."""
    cid = client_id.strip()
    api = _safe_http_url(api_url)
    if not cid or not api:
        return ""
    script = _safe_http_url(script_url or f"{api.rstrip('/')}/op1.js")
    if not script:
        return ""
    api_parts = urlsplit(api)
    script_parts = urlsplit(script)
    browser_api = api
    if script_url.strip() and script_parts.netloc != api_parts.netloc:
        script_dir = script_parts.path.rpartition("/")[0]
        browser_api = f"{script_parts.scheme}://{script_parts.netloc}{script_dir}"
    props = {"source": "frontend"}
    if environment.strip():
        props["deployment_environment"] = environment.strip()
    if service.strip():
        props["service"] = service.strip()
    init_json = json.dumps(
        {"clientId": cid, "apiUrl": browser_api, "trackScreenViews": True}
    ).replace("<", "\\u003c")
    props_json = json.dumps(props).replace("<", "\\u003c")
    return (
        "<script>"
        "window.op=window.op||function(){(window.op.q=window.op.q||[]).push([].slice.call(arguments));};"
        f"window.op('init',{init_json});"
        f"window.op('setGlobalProperties',{props_json});"
        "</script>"
        f'<script async defer src="{html.escape(script, quote=True)}"></script>'
    )


def render_browser_otel_script(
    *,
    endpoint: str,
    service: str,
    environment: str,
    git_sha: str,
) -> str:
    """Render minimal browser `browser.page_load` OTLP/HTTP trace `<script>` snippet."""
    base = _safe_http_url(endpoint).rstrip("/")
    if not base:
        return ""
    traces_url = base if base.endswith("/v1/traces") else f"{base}/v1/traces"
    attrs = [
        {"key": "service.name", "value": {"stringValue": service.strip() or "browser-app"}},
        {
            "key": "deployment.environment.name",
            "value": {"stringValue": environment.strip() or "local_dev"},
        },
        {"key": "telemetry.sdk.name", "value": {"stringValue": "infra2-browser-otel"}},
    ]
    sha = git_sha.strip()
    if sha and sha.lower() != "unknown":
        attrs.append({"key": "git.commit.sha", "value": {"stringValue": sha}})
    url_json = json.dumps(traces_url).replace("<", "\\u003c")
    attrs_json = json.dumps(attrs).replace("<", "\\u003c")
    return (
        "<script>(function(){function hex(n){var b=new Uint8Array(n/2);"
        "if(window.crypto&&window.crypto.getRandomValues){window.crypto.getRandomValues(b);}"
        "else{for(var i=0;i<b.length;i++)b[i]=Math.floor(Math.random()*256);}"
        "return Array.prototype.map.call(b,function(x){return('0'+x.toString(16)).slice(-2);}).join('');}"
        f"var now=String(Date.now()*1000000);var body=JSON.stringify({{resourceSpans:[{{resource:{{attributes:{attrs_json}}},"
        "scopeSpans:[{scope:{name:'infra2.browser'},spans:[{traceId:hex(32),spanId:hex(16),name:'browser.page_load',"
        "kind:1,startTimeUnixNano:now,endTimeUnixNano:now,attributes:[{key:'url.path',value:{stringValue:"
        "String(window.location&&window.location.pathname||'/')}}]}]}]}]});"
        f"fetch({url_json},{{method:'POST',headers:{{'Content-Type':'application/json'}},body:body,keepalive:true}})"
        ".catch(function(){});})();</script>"
    )


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Canary Todo — ${CANARY_DOMAIN}</title>
  ${OPENPANEL_INIT_SCRIPT}
  ${BROWSER_OTEL_INIT_SCRIPT}
  <style>
    body { font-family: system-ui, sans-serif; background: #0b0f19; color: #e2e8f0; margin: 2rem auto; max-width: 780px; padding: 0 1rem; }
    .card { background: #111827; border: 1px solid #1f2937; border-radius: 10px; padding: 1rem; margin-bottom: 1rem; }
    .row { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: .75rem; padding: .4rem 0; }
    input { min-width: 0; max-width: 100%; box-sizing: border-box; }
    #todoList label { min-width: 11rem; overflow-wrap: anywhere; }
    .badge { padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #334155; }
    .pass { background: #064e3b; color: #34d399; } .fail { background: #7f1d1d; color: #fca5a5; } .unconfigured { background: #78350f; color: #fcd34d; }
    input, button, select, .button { padding: .45rem .7rem; border-radius: 6px; border: 1px solid #374151; background: #0f172a; color: #f8fafc; cursor: pointer; font-size: 13px; }
    .meta { color: #94a3b8; font-size: 12px; }
    .tab.on { background: #1d4ed8; border-color: #1d4ed8; }
    .avatar { width: 28px; height: 28px; border-radius: 50%; object-fit: cover; background: #334155; display: inline-flex; align-items: center; justify-content: center; font-size: 12px; font-weight: 700; flex: none; }
    #notices div { background: #064e3b; color: #a7f3d0; border-radius: 8px; padding: .5rem .8rem; margin-bottom: .5rem; }
  </style>
</head>
<body>
  <div class="card">
    <div class="row">
      <strong>Canary Todo (${CANARY_DOMAIN})</strong>
      <div>${AUTH_BADGE}</div>
    </div>
    <button id="probeBtn" onclick="runInfraProbe()">Run Probes</button>
    <div id="radarGrid"></div>
  </div>
  <div id="notices" role="status"></div>
  <div class="card">
    <form id="guest" class="row" onsubmit="submitAccount(event)" style="flex-wrap:wrap">
      <input id="emailInput" type="email" placeholder="Email" autocomplete="username" required style="flex:1">
      <input id="passwordInput" type="password" placeholder="Password (8 or more)" autocomplete="current-password" minlength="8" maxlength="128" required>
      <input id="nameInput" placeholder="Your name (to register)" maxlength="40" onkeydown="if (event.key === 'Enter' &amp;&amp; !event.isComposing) { event.preventDefault(); this.form.requestSubmit(this.form.elements.register); }">
      <button type="submit" name="signIn">Sign in</button>
      <button type="submit" name="register">Register</button>
      <button type="button" onclick="oauthSignIn('google')">Sign in with Google</button>
    </form>
    <div id="account" style="display:none">
      <div class="row">
        <span id="me" class="row"></span>
        <span>
          <label class="button">Change avatar<input id="avatarInput" type="file" accept="image/png,image/jpeg,image/webp" hidden></label>
          <button onclick="rename()">Rename</button>
          <button onclick="toggleForm('passwordForm')">Change password</button>
          <button onclick="signOut()">Sign out</button>
          <button onclick="signOutEverywhere()">Sign out everywhere</button>
          <button onclick="toggleForm('deleteForm')">Delete account</button>
        </span>
      </div>
      <form id="passwordForm" class="row" onsubmit="changePassword(event)" style="display:none;flex-wrap:wrap">
        <input id="oldPasswordInput" type="password" placeholder="Current password" autocomplete="current-password" maxlength="128" required style="flex:1">
        <input id="newPasswordInput" type="password" placeholder="New password (8 or more)" autocomplete="new-password" minlength="8" maxlength="128" required style="flex:1">
        <button type="submit">Save</button>
      </form>
      <form id="deleteForm" class="row" onsubmit="deleteAccount(event)" style="display:none;flex-wrap:wrap">
        <input id="deletePasswordInput" type="password" placeholder="Your password: deletes the account and all your todos" autocomplete="current-password" maxlength="128" required style="flex:1">
        <button type="submit">Delete for good</button>
      </form>
    </div>
  </div>
  <div class="card">
    <div class="row">
      <span><button id="tabAll" class="tab on" onclick="chooseTab('all')">All</button> <button id="tabMine" class="tab" onclick="chooseTab('mine')">Mine</button></span>
      <select id="viewSelect" onchange="chooseView(this.value)">
        <option value="all">All</option>
        <option value="last_week">Done last week</option>
        <option value="next_week">Due next week</option>
      </select>
      <button id="summaryBtn" onclick="weeklyReport()" style="display:none">Weekly report</button>
    </div>
    <div id="todoSummaryBox" style="display:none;font-size:13px;margin:.5rem 0;white-space:pre-line;"></div>
    <form id="addForm" onsubmit="addTodo(event)" class="row" style="display:none">
      <input id="todoInput" placeholder="New todo..." required maxlength="200" style="flex:1">
      <input id="dueInput" type="date" aria-label="Due date">
      <button type="submit">Add</button>
    </form>
    <p id="guestHint" class="meta">Everyone can read this list. Sign in to add a todo and to change your own.</p>
    <div id="todoList"></div>
    <div class="row"><span class="meta">The chosen view is kept in your session.</span><button onclick="endSession()">End session</button></div>
  </div>
  <div style="font-size:12px;color:#64748b">infra2 canary • ${GIT_COMMIT_SHA} • https://${CANARY_DOMAIN}</div>
  <script>
    const esc = (s) => s.replace(/[&<>"']/g, (m) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#039;'}[m]));
    const WEEK = 7 * 86400000;
    let view = 'all';
    let poll = null;
    const waiting = new Map();
    const api = (path, method = 'GET', body) => fetch(path, {method, headers: body === undefined ? {} : {'Content-Type':'application/json'}, body: body === undefined ? undefined : JSON.stringify(body)});
    function notify(text) { const n = document.createElement('div'); n.textContent = text; document.getElementById('notices').appendChild(n); setTimeout(() => n.remove(), 30000); }
    function inView(t) {
      const now = Date.now();
      if (view === 'last_week') return Boolean(t.completed_at) && now - Date.parse(t.completed_at) <= WEEK;
      if (view === 'next_week') return !t.completed && Boolean(t.due_at) && Date.parse(t.due_at) - now <= WEEK;
      return true;
    }
    function watchReminders(items) {
      const ids = new Set(items.map((t) => t.id));
      for (const t of items) {
        if (t.remind_at && !t.reminded_at) waiting.set(t.id, t.title);
        else if (t.reminded_at && waiting.delete(t.id)) notify(`Reminder: ${t.title}`);
      }
      for (const id of waiting.keys()) if (!ids.has(id)) waiting.delete(id);
      clearTimeout(poll);
      if (waiting.size) poll = setTimeout(loadTodos, 2000);
    }
    let me = null;   // the signed-in user, or null
    let tab = 'all';
    const $ = (id) => document.getElementById(id);
    // Every text of a user is escaped: a name and a title are shown to everyone.
    const face = (url, name) => url ? `<img class="avatar" alt="" src="${esc(url)}">` : `<span class="avatar">${esc((name || '?').slice(0, 1).toUpperCase())}</span>`;
    function row(t) {
      const due = t.due_at ? ` · due ${esc(t.due_at.slice(0, 10))}` : '';
      const own = Boolean(me) && t.author_id === me.id;
      // "All" says who made each todo; "Mine" needs no name.
      const who = tab === 'all' ? `${face(t.author_avatar, t.author_name)}<span class="meta">${esc(t.author_name || 'no author')}</span>` : '';
      const box = `<input type="checkbox" data-act="toggle" ${t.completed?'checked':''} ${own?'':'disabled'}>`;
      const acts = own ? '<button data-act="remind">Remind in 10s</button><button data-act="delete">Delete</button>' : '';
      return `<div class="row" data-id="${Number(t.id)}">${who}<label style="flex:1">${box} ${esc(t.title)} <span class="meta">[${esc(t.capability)}]${due}</span></label>${acts}</div>`;
    }
    async function loadTodos() {
      const res = await api(tab === 'mine' ? '/api/todos/mine' : '/api/todos');
      if (res.status === 401) return showAccount(null);
      if (!res.ok) return notify('The list is not available');
      const items = await res.json();
      // A reminder is news for the author only.
      watchReminders(items.filter((t) => me && t.author_id === me.id));
      $('todoList').innerHTML = items.filter(inView).map(row).join('') || '<p class="meta">Nothing here yet.</p>';
    }
    function showAccount(user) {
      me = user;
      $('guest').style.display = me ? 'none' : 'flex';
      $('account').style.display = me ? 'block' : 'none';
      $('addForm').style.display = me ? 'flex' : 'none';
      $('guestHint').style.display = me ? 'none' : 'block';
      $('summaryBtn').style.display = me ? '' : 'none';
      $('tabMine').style.display = me ? '' : 'none';
      closeForms();
      if (!me) { waiting.clear(); $('todoSummaryBox').style.display = 'none'; if (tab === 'mine') return chooseTab('all'); }
      else $('me').innerHTML = `${face(me.avatar, me.display_name)} <strong>${esc(me.display_name)}</strong> <span class="meta">${esc(me.email || '')}</span>`;
      return loadTodos();
    }
    async function loadAccount() {
      const res = await api('/api/users/me');
      const user = res.ok ? await res.json() : null;
      // The avatar is this App's addition to an account, so it has its own route.
      if (user) { const a = await api('/api/users/me/avatar'); user.avatar = a.ok ? (await a.json()).avatar : null; }
      return showAccount(user);
    }
    async function errorText(res) {
      const d = await res.json().catch(() => ({}));
      if (typeof d.detail === 'string') return d.detail;
      if (d.detail?.reason) return d.detail.reason;
      return d.error || (Array.isArray(d.detail) ? d.detail.map((x) => x.msg).join(', ') : String(res.status));
    }
    // Not the name of a control of the form: inside `onsubmit` a control hides a function.
    async function submitAccount(e) {
      e.preventDefault();
      const email = $('emailInput').value, password = $('passwordInput').value;
      if (e.submitter?.name === 'register') {
        const name = $('nameInput').value.trim();
        if (!name) return notify('To register, type the name that everyone sees');
        const made = await api('/api/users/register', 'POST', {email, password, display_name: name});
        if (!made.ok) return notify('Not registered: ' + await errorText(made));
      }
      const res = await fetch('/api/users/login', {method:'POST', body: new URLSearchParams({username: email, password})});
      if (res.status === 400) return notify('Wrong email or password');
      if (!res.ok) return notify('Sign-in does not work just now: ' + await errorText(res));
      $('passwordInput').value = '';
      await loadAccount();
    }
    async function oauthSignIn(provider) {
      const res = await api(`/api/users/oauth/${provider}/authorize`);
      if (!res.ok) return notify('OAuth sign-in does not work just now: ' + await errorText(res));
      const body = await res.json();
      window.location.assign(body.authorization_url);
    }
    async function signOut() { await api('/api/users/logout', 'POST'); await showAccount(null); }
    async function signOutEverywhere() {
      const res = await api('/api/users/logout-all', 'POST');
      if (!res.ok) return notify('Not signed out: ' + await errorText(res));
      await showAccount(null);
    }
    function closeForms() {
      for (const id of ['passwordForm', 'deleteForm']) { $(id).reset(); $(id).style.display = 'none'; }
    }
    function toggleForm(id) {
      const open = $(id).style.display === 'none';
      closeForms();
      if (open) $(id).style.display = 'flex';
    }
    async function changePassword(e) {
      e.preventDefault();
      const body = {old_password: $('oldPasswordInput').value, new_password: $('newPasswordInput').value};
      const res = await api('/api/users/me/password', 'POST', body);
      if (!res.ok) return notify('Password not changed: ' + await errorText(res));
      closeForms();
      notify('Password changed. Your other devices are signed out.');
    }
    async function rename() {
      const name = prompt('Your name, as everyone sees it', me.display_name);
      if (name === null) return;
      const res = await api('/api/users/me', 'PATCH', {display_name: name});
      if (!res.ok) return notify('Not renamed: ' + await errorText(res));
      await loadAccount();
    }
    async function deleteAccount(e) {
      e.preventDefault();
      if (!confirm('Delete your account and all your todos? This cannot be undone.')) return;
      const res = await api('/api/users/me', 'DELETE', {password: $('deletePasswordInput').value});
      if (!res.ok) return notify('Not deleted: ' + await errorText(res));
      await showAccount(null);
    }
    // A square of 128 pixels: a few kilobytes, whatever the size of the photo.
    async function smallPicture(file) {
      const image = await createImageBitmap(file);
      const side = Math.min(image.width, image.height);
      const canvas = document.createElement('canvas'); canvas.width = canvas.height = 128;
      canvas.getContext('2d').drawImage(image, (image.width - side) / 2, (image.height - side) / 2, side, side, 0, 0, 128, 128);
      return new Promise((done) => canvas.toBlob(done, 'image/png'));
    }
    $('avatarInput').addEventListener('change', async (e) => {
      const file = e.target.files[0]; e.target.value = '';
      if (!file) return;
      let small;
      try { small = await smallPicture(file); } catch { return notify('Not a picture'); }
      const res = await fetch('/api/users/me/avatar', {method:'PUT', headers:{'Content-Type':'image/png'}, body: small});
      if (!res.ok) return notify('Upload failed: ' + await errorText(res));
      await loadAccount();
    });
    async function addTodo(e) {
      e.preventDefault();
      const title = $('todoInput'); const due = $('dueInput');
      const body = {title: title.value, capability: 'postgres'};
      if (due.value) body.due_at = `${due.value}T12:00:00Z`;
      const res = await api('/api/todos', 'POST', body);
      if (res.ok) { window.op?.('track', 'canary_todo_created_ui', { capability: 'postgres' }); title.value = ''; due.value = ''; }
      else notify('Not added: ' + await errorText(res));
      loadTodos();
    }
    $('todoList').addEventListener('change', async (e) => {
      const line = e.target.closest('[data-id]');
      if (e.target.dataset.act !== 'toggle') return;
      const res = await api('/api/todos/' + line.dataset.id, 'PATCH', {completed: e.target.checked});
      if (!res.ok) notify('Not saved: ' + await errorText(res));
      loadTodos();
    });
    $('todoList').addEventListener('click', async (e) => {
      const line = e.target.closest('[data-id]'); const act = e.target.dataset.act;
      let res;
      if (act === 'remind') res = await api(`/api/todos/${line.dataset.id}/remind`, 'POST', {seconds: 10});
      else if (act === 'delete') res = await api('/api/todos/' + line.dataset.id, 'DELETE');
      else return;
      if (!res.ok) notify('Not done: ' + await errorText(res));
      loadTodos();
    });
    function chooseTab(value) {
      tab = value;
      $('tabAll').classList.toggle('on', tab === 'all');
      $('tabMine').classList.toggle('on', tab === 'mine');
      return loadTodos();
    }
    async function loadSession() {
      const res = await api('/api/session'); if (!res.ok) return;
      view = (await res.json()).view;
      document.getElementById('viewSelect').value = view;
    }
    async function chooseView(value) { view = value; await api('/api/session', 'PUT', {view: value}); loadTodos(); }
    async function endSession() { await api('/api/session', 'DELETE'); await loadSession(); loadTodos(); }
    async function runInfraProbe() {
      const res = await fetch('/api/canary/status'); const data = await res.json();
      window.op?.('track', 'canary_probe_clicked');
      document.getElementById('radarGrid').innerHTML = Object.entries(data.checks || {}).map(([k, v]) =>
        `<div class="row"><span>${esc(k)}</span><span class="badge ${esc(v.status)}">${esc(v.status.toUpperCase())} (${v.latency_ms ?? 0}ms)</span></div>`
      ).join('');
    }
    async function weeklyReport() {
      const box = document.getElementById('todoSummaryBox'); box.style.display = 'block'; box.textContent = 'Writing…';
      const res = await api('/api/todos/summary', 'POST', {limit: 50, stream: false});
      const d = await res.json(); const r = d.summary;
      box.textContent = r
        ? [r.headline, r.done_last_week, r.overdue, r.next_week, r.focus].filter(Boolean).join('\\n')
        : (d.detail || d.error || d.status);
    }
    loadSession().finally(loadAccount); runInfraProbe();
  </script>
</body>
</html>
"""
