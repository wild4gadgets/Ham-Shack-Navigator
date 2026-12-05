import { getToken } from '../../state.js';

const BASE = '/api/v1/backup';
const EXT = '.hsnbak';
const MIN_PW = 8;

function backupFilename() {
  const d = new Date();
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  const yy = String(d.getFullYear()).slice(-2);
  return `ham-shack-navigator-backup-${mm}${dd}${yy}${EXT}`;
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

async function backupFetch(path, init) {
  const resp = await fetch(BASE + path, {
    ...init,
    headers: { ...(init.headers || {}), Authorization: `Bearer ${getToken()}` },
  });
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try { detail = (await resp.json()).detail || detail; } catch {}
    throw new Error(detail);
  }
  return resp;
}

const TABLE_LABELS = {
  users: 'User accounts',
  settings: 'Settings (incl. API keys)',
  kasa_devices: 'Kasa devices',
  kasa_ports: 'Kasa ports',
  shelly_devices: 'Shelly devices',
  shelly_channels: 'Shelly channels',
  workflows: 'Workflows',
  workflow_steps: 'Workflow steps',
  scheduled_workflows: 'Scheduled workflows',
  shutdown_steps: 'Legacy shutdown steps',
};

export function renderBackupTab(container) {
  container.innerHTML = `
    <div class="card mb-3">
      <div class="card-header"><i class="bi bi-shield-lock me-2"></i>Create Encrypted Backup</div>
      <div class="card-body">
        <div id="bk-msg" class="alert" style="display:none"></div>
        <p style="font-size:0.875rem;color:#a0a8b8">
          Saves all configuration (station info, API keys, notification credentials, users,
          Kasa/Shelly devices, workflows, schedules and dashboard layouts) to a single file
          encrypted with AES-256. Event history is not included.
          <strong>Without the password the backup cannot be restored, so store it somewhere safe.</strong>
        </p>
        <div class="row g-2">
          <div class="col-md-4">
            <label class="form-label small">Backup password</label>
            <input type="password" class="form-control" id="bk-pw" autocomplete="new-password" />
          </div>
          <div class="col-md-4">
            <label class="form-label small">Confirm password</label>
            <input type="password" class="form-control" id="bk-pw2" autocomplete="new-password" />
          </div>
        </div>
        <div class="form-text mb-3">At least ${MIN_PW} characters. File name: <code id="bk-name"></code></div>
        <button class="btn btn-primary" id="bk-create"><i class="bi bi-download me-1"></i>Create Backup&hellip;</button>
      </div>
    </div>

    <div class="card">
      <div class="card-header"><i class="bi bi-upload me-2"></i>Restore From Backup</div>
      <div class="card-body">
        <div id="rs-msg" class="alert" style="display:none"></div>
        <p style="font-size:0.875rem;color:#a0a8b8">
          Restoring <strong>replaces all current configuration</strong> with the backup's contents.
          The server restarts afterwards. You'll be asked to confirm before anything is overwritten.
        </p>
        <div class="row g-2 mb-3">
          <div class="col-md-5">
            <label class="form-label small">Backup file</label>
            <input type="file" class="form-control" id="rs-file" accept="${EXT}" />
          </div>
          <div class="col-md-3">
            <label class="form-label small">Decryption password</label>
            <input type="password" class="form-control" id="rs-pw" autocomplete="off" />
          </div>
        </div>
        <button class="btn btn-warning" id="rs-verify"><i class="bi bi-search me-1"></i>Verify &amp; Restore&hellip;</button>
      </div>
    </div>

    <div class="modal fade" id="rs-modal" tabindex="-1" data-bs-backdrop="static">
      <div class="modal-dialog modal-lg">
        <div class="modal-content bg-dark text-light">
          <div class="modal-header">
            <h5 class="modal-title"><i class="bi bi-exclamation-triangle-fill text-warning me-2"></i>Confirm Restore</h5>
            <button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal"></button>
          </div>
          <div class="modal-body" id="rs-summary"></div>
          <div class="modal-footer">
            <button class="btn btn-secondary" data-bs-dismiss="modal">Cancel</button>
            <button class="btn btn-danger" id="rs-confirm" disabled>Overwrite &amp; Restore</button>
          </div>
        </div>
      </div>
    </div>
  `;

  const $ = id => container.querySelector('#' + id);
  $('bk-name').textContent = backupFilename();

  const show = (el, type, html) => {
    el.className = `alert alert-${type}`;
    el.innerHTML = html;
    el.style.display = '';
  };

  // ── Backup ──────────────────────────────────────────────────────────────
  $('bk-create').addEventListener('click', async () => {
    const msg = $('bk-msg');
    const pw = $('bk-pw').value;
    if (pw.length < MIN_PW) return show(msg, 'danger', `Password must be at least ${MIN_PW} characters.`);
    if (pw !== $('bk-pw2').value) return show(msg, 'danger', 'Passwords do not match.');

    const name = backupFilename();
    // Ask for the save location first: the picker needs the click's user activation.
    let handle = null;
    if (window.showSaveFilePicker) {
      try {
        handle = await window.showSaveFilePicker({
          id: 'hsn-backup',
          suggestedName: name,
          startIn: 'documents',
          types: [{ description: 'Ham Shack Navigator backup', accept: { 'application/octet-stream': [EXT] } }],
        });
      } catch (e) {
        if (e.name === 'AbortError') return;  // user cancelled
        handle = null;
      }
    }

    const btn = $('bk-create');
    btn.disabled = true;
    show(msg, 'info', '<span class="spinner-border spinner-border-sm me-2"></span>Encrypting backup&hellip;');
    try {
      const resp = await backupFetch('/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: pw }),
      });
      const blob = await resp.blob();
      if (handle) {
        const w = await handle.createWritable();
        await w.write(blob);
        await w.close();
        show(msg, 'success', `Backup saved as <code>${esc(handle.name)}</code>.`);
      } else {
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = name;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
        show(msg, 'success', `Backup downloaded as <code>${esc(name)}</code> (this browser saves to its download folder).`);
      }
      $('bk-pw').value = '';
      $('bk-pw2').value = '';
    } catch (e) {
      show(msg, 'danger', `Backup failed: ${esc(e.message)}`);
    } finally {
      btn.disabled = false;
    }
  });

  // ── Restore ─────────────────────────────────────────────────────────────
  const modalEl = $('rs-modal');
  const modal = new bootstrap.Modal(modalEl);
  let pending = null;  // { file, password }

  const formFor = (file, password, extra = {}) => {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('password', password);
    for (const [k, v] of Object.entries(extra)) fd.append(k, v);
    return fd;
  };

  $('rs-verify').addEventListener('click', async () => {
    const msg = $('rs-msg');
    const file = $('rs-file').files[0];
    const pw = $('rs-pw').value;
    if (!file) return show(msg, 'danger', 'Choose a backup file.');
    if (!pw) return show(msg, 'danger', 'Enter the backup password.');

    const btn = $('rs-verify');
    btn.disabled = true;
    show(msg, 'info', '<span class="spinner-border spinner-border-sm me-2"></span>Decrypting and checking backup&hellip;');
    try {
      const resp = await backupFetch('/inspect', { method: 'POST', body: formFor(file, pw) });
      const s = await resp.json();
      msg.style.display = 'none';
      pending = { file, password: pw };

      const created = s.created_at ? new Date(s.created_at).toLocaleString() : 'unknown';
      const rows = Object.entries(s.counts)
        .filter(([t]) => t !== 'shutdown_steps' || s.counts[t] > 0)
        .map(([t, n]) => `<tr><td>${esc(TABLE_LABELS[t] || t)}</td><td class="text-end">${n}</td></tr>`).join('');
      const users = s.users.map(u => `${esc(u.email)} <span class="text-secondary">(${esc(u.role)})</span>`).join('<br>');

      $('rs-summary').innerHTML = `
        <p class="mb-2">Backup <code>${esc(file.name)}</code> decrypted successfully.</p>
        <p class="small text-secondary mb-3">Created ${esc(created)}</p>
        <div class="row">
          <div class="col-md-6">
            <table class="table table-sm table-dark small mb-3"><tbody>${rows}</tbody></table>
          </div>
          <div class="col-md-6 small">
            <div class="fw-semibold mb-1">Users after restore:</div>
            <div class="mb-3">${users}</div>
          </div>
        </div>
        <div class="alert alert-danger small">
          This will <strong>permanently overwrite</strong> all current settings, API keys, users,
          devices, workflows and schedules on this server. Event history is kept.
          The server will restart, and you may need to sign in again with a password from the backup.
        </div>
        <div class="form-check">
          <input class="form-check-input" type="checkbox" id="rs-ack">
          <label class="form-check-label" for="rs-ack">I understand the current configuration will be replaced.</label>
        </div>`;
      const ack = $('rs-ack');
      const confirmBtn = $('rs-confirm');
      confirmBtn.disabled = true;
      ack.addEventListener('change', () => { confirmBtn.disabled = !ack.checked; });
      modal.show();
    } catch (e) {
      show(msg, 'danger', `Could not open backup: ${esc(e.message)}`);
    } finally {
      btn.disabled = false;
    }
  });

  modalEl.addEventListener('hidden.bs.modal', () => {
    if (!$('rs-confirm').dataset.busy) pending = null;
  });

  $('rs-confirm').addEventListener('click', async () => {
    if (!pending) return;
    const confirmBtn = $('rs-confirm');
    confirmBtn.disabled = true;
    confirmBtn.dataset.busy = '1';
    const msg = $('rs-msg');
    try {
      await backupFetch('/restore', {
        method: 'POST',
        body: formFor(pending.file, pending.password, { confirm: 'true' }),
      });
      modal.hide();
      show(msg, 'success', '<span class="spinner-border spinner-border-sm me-2"></span>Configuration restored. Waiting for the server to restart&hellip;');
      await waitForRestart();
      window.location.reload();
    } catch (e) {
      modal.hide();
      show(msg, 'danger', `Restore failed: ${esc(e.message)}. No changes were made.`);
    } finally {
      delete confirmBtn.dataset.busy;
      pending = null;
      $('rs-pw').value = '';
    }
  });
}

async function waitForRestart() {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  await sleep(4000);  // let the old process exit
  for (let i = 0; i < 60; i++) {
    try {
      const r = await fetch('/api/v1/health', { cache: 'no-store' });
      if (r.ok) return;
    } catch {}
    await sleep(2000);
  }
}
