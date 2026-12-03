package main

import "net/http"

const adminDashboardHTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>vault-notify-proxy Admin (127.0.0.1:8081)</title>
<style>
  body { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; background: #020617; color: #f8fafc; margin: 0; padding: 24px; line-height: 1.5; }
  .wrap { max-width: 960px; margin: 0 auto; }
  h1 { font-size: 18px; margin: 0 0 6px 0; }
  .sub { color: #94a3b8; font-size: 13px; margin-bottom: 18px; }
  .banner { padding: 12px 14px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; margin-bottom: 16px; display: flex; justify-content: space-between; align-items: center; gap: 12px; }
  .banner.ok { border-color: #065f46; background: #052e16; }
  .banner.err { border-color: #9f1239; background: #4c0519; }
  .msg { padding: 10px 14px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; margin-bottom: 16px; font-size: 13px; display: none; }
  .msg.show { display: block; }
  .msg.ok { border-color: #065f46; color: #86efac; }
  .msg.err { border-color: #9f1239; color: #fda4af; }
  .card { border: 1px solid #1e293b; border-radius: 8px; background: #0f172a; padding: 16px; margin-bottom: 12px; }
  .row-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
  .chan { font-size: 15px; font-weight: bold; }
  .badge { font-size: 11px; padding: 2px 8px; border-radius: 999px; border: 1px solid #334155; }
  .badge.yes { background: #064e3b; border-color: #10b981; color: #a7f3d0; }
  .badge.no { background: #334155; border-color: #64748b; color: #e2e8f0; }
  .meta { color: #94a3b8; font-size: 12px; margin-bottom: 10px; }
  .errline { color: #fda4af; font-size: 12px; margin-bottom: 10px; word-break: break-word; }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  input[type="password"] { flex: 1 1 340px; padding: 7px 10px; background: #020617; color: #f8fafc; border: 1px solid #334155; border-radius: 6px; font-family: inherit; font-size: 13px; }
  button { padding: 7px 12px; border-radius: 6px; border: 1px solid #334155; background: #1e293b; color: #f8fafc; font-family: inherit; font-size: 12px; cursor: pointer; }
  button:hover { background: #334155; }
  button.primary { background: #0f766e; border-color: #14b8a6; }
  button.primary:hover { background: #115e59; }
  button.danger { background: #881337; border-color: #e11d48; }
  button.danger:hover { background: #9f1239; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
</style>
</head>
<body>
<div class="wrap">
  <h1>vault-notify-proxy - Loopback Webhook Manager</h1>
  <div class="sub">Bound strictly to 127.0.0.1:8081. Webhooks stay in OpenBao (kv/notify/discord/&lt;channel&gt;) and proxy RAM.</div>
  <div id="vault-banner" class="banner">
    <div id="vault-text">Checking OpenBao Kubernetes auth...</div>
    <button id="refresh-btn" type="button">Refresh</button>
  </div>
  <div id="flash" class="msg"></div>
  <div id="channels"></div>
</div>
<script>
function showFlash(text, ok) {
  var el = document.getElementById('flash');
  el.textContent = text;
  el.className = 'msg show ' + (ok ? 'ok' : 'err');
}

async function callJson(url, opts) {
  var reqOpts = Object.assign({}, opts || {});
  var headers = Object.assign({ 'X-Requested-With': 'vault-notify-proxy-admin' }, reqOpts.headers || {});
  reqOpts.headers = headers;
  var res = await fetch(url, reqOpts);
  var data = {};
  try {
    data = await res.json();
  } catch (e) {
    data = {};
  }
  if (!res.ok) {
    var detail = data.detail ? (data.error + ': ' + data.detail) : (data.error || ('HTTP ' + res.status));
    throw new Error(detail);
  }
  return data;
}

function makeBadge(configured) {
  var b = document.createElement('span');
  b.className = 'badge ' + (configured ? 'yes' : 'no');
  b.textContent = configured ? 'Configured' : 'Not Set';
  return b;
}

function renderChannel(row) {
  var card = document.createElement('div');
  card.className = 'card';

  var head = document.createElement('div');
  head.className = 'row-head';

  var title = document.createElement('span');
  title.className = 'chan';
  title.textContent = row.channel;

  head.appendChild(title);
  head.appendChild(makeBadge(row.configured));
  card.appendChild(head);

  var meta = document.createElement('div');
  meta.className = 'meta';
  var callers = (row.grants && row.grants.length) ? row.grants.join(', ') : 'none';
  meta.textContent = 'Allowed callers: ' + callers + ' | Sent: ' + row.sent + ' | Failed: ' + row.failed;
  card.appendChild(meta);

  if (row.last_error) {
    var errEl = document.createElement('div');
    errEl.className = 'errline';
    errEl.textContent = 'Last error: ' + row.last_error;
    card.appendChild(errEl);
  }

  var controls = document.createElement('div');
  controls.className = 'controls';

  var input = document.createElement('input');
  input.type = 'password';
  input.autocomplete = 'off';
  input.placeholder = 'https://discord.com/api/webhooks/...';

  var saveBtn = document.createElement('button');
  saveBtn.type = 'button';
  saveBtn.className = 'primary';
  saveBtn.textContent = row.configured ? 'Update' : 'Register';
  saveBtn.addEventListener('click', async function () {
    var url = input.value.trim();
    if (!url) {
      showFlash('Enter a Discord webhook URL first.', false);
      return;
    }
    try {
      await callJson('/admin/set-webhook?channel=' + encodeURIComponent(row.channel), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: url })
      });
      input.value = '';
      showFlash('Webhook saved to OpenBao for "' + row.channel + '".', true);
      await refresh();
    } catch (e) {
      showFlash(e.message, false);
      await refresh();
    }
  });

  var testBtn = document.createElement('button');
  testBtn.type = 'button';
  testBtn.textContent = 'Test Ping';
  testBtn.disabled = !row.configured;
  testBtn.addEventListener('click', async function () {
    try {
      await callJson('/admin/test?channel=' + encodeURIComponent(row.channel), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' }
      });
      showFlash('Test ping delivered for "' + row.channel + '".', true);
      await refresh();
    } catch (e) {
      showFlash('Test ping failed for "' + row.channel + '": ' + e.message, false);
      await refresh();
    }
  });

  var delBtn = document.createElement('button');
  delBtn.type = 'button';
  delBtn.className = 'danger';
  delBtn.textContent = 'Unregister';
  delBtn.addEventListener('click', async function () {
    if (!window.confirm('Unregister webhook for "' + row.channel + '" from OpenBao and memory?')) {
      return;
    }
    try {
      await callJson('/admin/webhook?channel=' + encodeURIComponent(row.channel), {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' }
      });
      input.value = '';
      showFlash('Webhook unregistered for "' + row.channel + '".', true);
      await refresh();
    } catch (e) {
      showFlash(e.message, false);
      await refresh();
    }
  });

  controls.appendChild(input);
  controls.appendChild(saveBtn);
  controls.appendChild(testBtn);
  controls.appendChild(delBtn);
  card.appendChild(controls);
  return card;
}

async function refresh() {
  var banner = document.getElementById('vault-banner');
  var text = document.getElementById('vault-text');
  var container = document.getElementById('channels');
  try {
    var status = await callJson('/admin/status', { method: 'GET' });
    if (status.openbao_auth === 'ok') {
      banner.className = 'banner ok';
      text.textContent = 'OpenBao Kubernetes Auth: OK';
    } else if (status.openbao_auth === 'error') {
      banner.className = 'banner err';
      text.textContent = 'OpenBao Kubernetes Auth: ERROR (' + (status.openbao_error || 'unknown') + '). Run: terraform -chdir=infra/vault apply';
    } else {
      banner.className = 'banner';
      text.textContent = 'OpenBao Kubernetes Auth: ' + status.openbao_auth;
    }
    container.replaceChildren();
    var list = status.channels || [];
    for (var i = 0; i < list.length; i++) {
      container.appendChild(renderChannel(list[i]));
    }
  } catch (e) {
    banner.className = 'banner err';
    text.textContent = 'Failed to load status: ' + e.message;
  }
}

document.getElementById('refresh-btn').addEventListener('click', refresh);
refresh();
</script>
</body>
</html>
`

func (p *NotifyProxy) handleAdminDashboard(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write([]byte(adminDashboardHTML))
}
