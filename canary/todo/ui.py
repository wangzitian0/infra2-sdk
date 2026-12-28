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
    props = {"source": "frontend"}
    if environment.strip():
        props["deployment_environment"] = environment.strip()
    if service.strip():
        props["service"] = service.strip()
    init_json = json.dumps({"clientId": cid, "apiUrl": api, "trackScreenViews": True}).replace(
        "<", "\\u003c"
    )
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
        f"var now=String(Date.now()*1000000);var body=JSON.stringify({{resourceSpans:[{{resource:{{attributes:{attrs_json}}}}},"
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
    .row { display: flex; justify-content: space-between; align-items: center; gap: .75rem; padding: .4rem 0; }
    .badge { padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #334155; }
    .pass { background: #064e3b; color: #34d399; } .fail { background: #7f1d1d; color: #fca5a5; } .unconfigured { background: #78350f; color: #fcd34d; }
    input, button, select, .button { padding: .45rem .7rem; border-radius: 6px; border: 1px solid #374151; background: #0f172a; color: #f8fafc; cursor: pointer; font-size: 13px; }
    .meta { color: #94a3b8; font-size: 12px; }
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
    <div class="row">
      <strong>Todos</strong>
      <select id="viewSelect" onchange="chooseView(this.value)">
        <option value="all">All</option>
        <option value="last_week">Done last week</option>
        <option value="next_week">Due next week</option>
      </select>
      <button id="summaryBtn" onclick="weeklyReport()">Weekly report</button>
    </div>
    <div id="todoSummaryBox" style="display:none;font-size:13px;margin:.5rem 0;white-space:pre-line;"></div>
    <form onsubmit="addTodo(event)" class="row">
      <input id="todoInput" placeholder="New todo..." required style="flex:1">
      <input id="dueInput" type="date" aria-label="Due date">
      <button type="submit">Add</button>
    </form>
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
    function row(t) {
      const due = t.due_at ? ` · due ${esc(t.due_at.slice(0, 10))}` : '';
      const file = t.attachment_key
        ? `<button data-act="download" data-key="${esc(t.attachment_key)}">Quote</button>`
        : '<label class="button">Attach quote<input type="file" accept="text/plain,.txt" data-act="attach" hidden></label>';
      return `<div class="row" data-id="${t.id}" data-key="${esc(t.attachment_key || '')}"><label style="flex:1"><input type="checkbox" data-act="toggle" ${t.completed?'checked':''}> ${esc(t.title)} <span class="meta">[${esc(t.capability)}]${due}</span></label>${file}<button data-act="remind">Remind in 10s</button><button data-act="delete">Delete</button></div>`;
    }
    async function loadTodos() {
      const res = await api('/api/todos'); if (!res.ok) return;
      const items = await res.json();
      watchReminders(items);
      document.getElementById('todoList').innerHTML = items.filter(inView).map(row).join('');
    }
    async function addTodo(e) {
      e.preventDefault();
      const title = document.getElementById('todoInput'); const due = document.getElementById('dueInput');
      const body = {title: title.value, capability: 'postgres'};
      if (due.value) body.due_at = `${due.value}T12:00:00Z`;
      const res = await api('/api/todos', 'POST', body);
      if (res.ok) window.op?.('track', 'canary_todo_created_ui', { capability: 'postgres' });
      title.value = ''; due.value = ''; loadTodos();
    }
    async function attach(id, file) {
      const name = file.name.replace(/[^A-Za-z0-9._-]/g, '_').slice(-100) || 'quote.txt';
      const res = await fetch('/api/attachments/' + name, {method:'PUT', headers:{'Content-Type':'text/plain'}, body: file});
      if (!res.ok) return notify('Upload failed: text files up to 64 KiB only');
      await api('/api/todos/' + id, 'PATCH', {attachment_key: (await res.json()).key});
    }
    document.getElementById('todoList').addEventListener('change', async (e) => {
      const line = e.target.closest('[data-id]'); const act = e.target.dataset.act;
      if (act === 'toggle') await api('/api/todos/' + line.dataset.id, 'PATCH', {completed: e.target.checked});
      else if (act === 'attach' && e.target.files[0]) await attach(line.dataset.id, e.target.files[0]);
      else return;
      loadTodos();
    });
    document.getElementById('todoList').addEventListener('click', async (e) => {
      const line = e.target.closest('[data-id]'); const act = e.target.dataset.act;
      if (act === 'download') {
        const link = document.createElement('a');
        link.href = '/api/attachments/download?key=' + encodeURIComponent(e.target.dataset.key);
        link.download = '';  // a failed download must not leave the page
        link.click();
        return;
      }
      if (act === 'remind') {
        const res = await api(`/api/todos/${line.dataset.id}/remind`, 'POST', {seconds: 10});
        if (!res.ok) notify('Reminder not scheduled: ' + ((await res.json()).error || res.status));
      } else if (act === 'delete') {
        if (line.dataset.key) await api('/api/attachments?key=' + encodeURIComponent(line.dataset.key), 'DELETE');
        await api('/api/todos/' + line.dataset.id, 'DELETE');
      } else return;
      loadTodos();
    });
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
    loadSession().finally(loadTodos); runInfraProbe();
  </script>
</body>
</html>
"""
