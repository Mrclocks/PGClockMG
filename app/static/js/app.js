/* PG-Migrator Wizard */

function _safeStorageGet(key, fallback) {
  try {
    const value = localStorage.getItem(key);
    return value == null ? fallback : value;
  } catch (_) {
    return fallback;
  }
}

function _safeStorageSet(key, value) {
  try { localStorage.setItem(key, value); } catch (_) {}
}

const state = {
  lang: _safeStorageGet('pg-migrator-lang', 'fa') || 'fa',
  currentStep: 0,
  panels: [],
  subscriptionLabels: {},
  selectedPanel: null,
  sourceDb: null,
  targetDb: null,
  uploadId: null,
  uploadInfo: null,
  uploadBundleId: null,
  uploadMode: 'zip',
  uploadRequirements: null,
  bundleStatus: null,
  jobId: null,
  serverIp: '',
  detected: {},
  prereqData: null,
  sourceEnvSummary: null,
  pasarguardEnvSummary: null,
  systemCheck: null,
  sourcePasswordCandidates: [],
  targetPasswordCandidates: [],
  sourcePwdConfirmed: {},
  targetPwdConfirmed: {},
  sourcePwdValues: {},
  targetPwdValues: {},
  pwdHydrateGen: { source: 0, target: 0 },
  uploadLimits: null,
  allowLargeUploadOverride: false,
};

function panelLatinName(panel) {
  if (panel?.id === '3x-ui') return '3X-UI';
  return panel?.name?.en || panel?.id || '';
}


function dbNeedsPassword(db) {
  return ['mysql', 'mariadb', 'postgresql', 'timescaledb'].includes(db);
}

function defaultDbPort(db) {
  if (db === 'mysql' || db === 'mariadb') return '3306';
  if (db === 'postgresql' || db === 'timescaledb') return '6432';
  return '';
}

function togglePassword(inputId, btn) {
  const el = document.getElementById(inputId);
  if (!el) return;
  const show = el.type === 'password';
  el.type = show ? 'text' : 'password';
  if (typeof icon === 'function') {
    btn.innerHTML = show ? icon('eyeOff') : icon('eye');
  } else {
    btn.textContent = show ? 'hide' : 'show';
  }
}

function getSourceEnvSummary() {
  const analysis = state.bundleStatus?.analysis || state.uploadInfo?.analysis;
  // Uploaded backup env wins. Never fall back to live Marzban/PasarGuard when
  // an upload analysis exists (target Timescale must not become "source").
  if (analysis) return analysis.env_summary || null;
  return state.systemCheck?.marzban_env || null;
}

/** Marzban migrate source engines only — never PasarGuard target engines. */
const MARZBAN_SOURCE_DBS = ['sqlite', 'mysql', 'mariadb'];

function clampMarzbanSourceDb(db, analysis) {
  if (db && MARZBAN_SOURCE_DBS.includes(db)) return db;
  // timescaledb/postgresql here is almost always live PasarGuard contamination
  if (analysis?.paths?.sqlite || (analysis?.categories?.database_sqlite || 0) > 0) {
    if (!(analysis?.paths?.sql || (analysis?.categories?.database_sql || 0) > 0)) {
      return 'sqlite';
    }
  }
  if (analysis?.paths?.sql || (analysis?.categories?.database_sql || 0) > 0) {
    return 'mysql';
  }
  if (analysis?.paths?.sqlite || (analysis?.categories?.database_sqlite || 0) > 0) {
    return 'sqlite';
  }
  return null;
}

function defaultTargetDbUser(db) {
  if (db === 'mysql' || db === 'mariadb') return 'root';
  if (db === 'postgresql' || db === 'timescaledb') return 'postgres';
  return 'pasarguard';
}

function readDbCredentials(role) {
  const p = role === 'source' ? 'source' : 'target';
  const migrationPwd = getMigrationPassword(role);
  if (p === 'target') {
    const db = getDetectedTargetDb();
    const env = state.systemCheck?.pasarguard_env || state.pasarguardEnvSummary;
    const portRaw = env?.db_port || document.getElementById('targetDbPort')?.value?.trim();
    const port = portRaw ? parseInt(portRaw, 10) : null;
    return {
      target_db_user: env?.db_user || defaultTargetDbUser(db),
      target_db_name: env?.db_name || 'pasarguard',
      target_db_host: env?.db_host || '127.0.0.1',
      target_db_port: Number.isFinite(port) ? port : null,
      target_db_password: migrationPwd,
    };
  }
  const db = state.sourceDb;
  const env = getSourceEnvSummary();
  const portRaw = document.getElementById('sourceDbPort')?.value?.trim() || env?.db_port;
  const port = portRaw ? parseInt(portRaw, 10) : null;
  const user = document.getElementById('sourceDbUser')?.value?.trim()
    || env?.db_user
    || (db === 'mysql' || db === 'mariadb' ? 'root' : null);
  const name = document.getElementById('sourceDbName')?.value?.trim()
    || env?.db_name
    || (db === 'mysql' || db === 'mariadb' ? 'marzban' : null);
  return {
    source_db_user: user,
    source_db_name: name,
    source_db_host: document.getElementById('sourceDbHost')?.value?.trim() || env?.db_host || '127.0.0.1',
    source_db_port: Number.isFinite(port) ? port : null,
    source_db_password: migrationPwd,
  };
}

function pwdValuesMap(role) {
  return role === 'source' ? state.sourcePwdValues : state.targetPwdValues;
}

function pwdConfirmedMap(role) {
  return role === 'source' ? state.sourcePwdConfirmed : state.targetPwdConfirmed;
}

function getPasswordRows(role) {
  const db = role === 'source' ? state.sourceDb : getDetectedTargetDb();
  // SQLite (and unknown/empty) never need password rows — ignore stale candidates.
  if (!dbNeedsPassword(db)) return [];
  let rows = role === 'source' ? state.sourcePasswordCandidates : state.targetPasswordCandidates;
  if (!rows?.length) {
    const key = db === 'mysql' || db === 'mariadb'
      ? 'MYSQL_ROOT_PASSWORD'
      : db === 'postgresql' || db === 'timescaledb'
        ? 'POSTGRES_PASSWORD'
        : 'DB_PASSWORD';
    rows = [{ key, value: '', used_for_migration: true }];
  }
  return rows || [];
}

function getMigrationPassword(role) {
  const db = role === 'source' ? state.sourceDb : getDetectedTargetDb();
  const rows = getPasswordRows(role);
  const values = pwdValuesMap(role);
  const confirmed = pwdConfirmedMap(role);

  const migrationRow = rows.find(r => r.used_for_migration && confirmed[r.key]);
  if (migrationRow) {
    const val = (values[migrationRow.key] ?? migrationRow.value ?? '').trim();
    if (val) return val;
  }

  const order = db === 'mysql' || db === 'mariadb'
    ? ['MYSQL_ROOT_PASSWORD', 'MYSQL_PASSWORD', 'DB_PASSWORD']
    : db === 'postgresql' || db === 'timescaledb'
      ? ['POSTGRES_PASSWORD', 'DB_PASSWORD']
      : ['DB_PASSWORD', 'MYSQL_ROOT_PASSWORD', 'MYSQL_PASSWORD', 'POSTGRES_PASSWORD'];

  for (const key of order) {
    if (confirmed[key] && (values[key] ?? '').trim()) return values[key].trim();
  }
  // Null is OK when server_held — migrate/validate inject from the vault (autopass).
  return null;
}

function rowHasSecret(role, row) {
  const values = pwdValuesMap(role);
  const confirmed = pwdConfirmedMap(role);
  if (confirmed[row.key] && (values[row.key] ?? row.value ?? '').trim()) return true;
  // Phase-1 scrubbed APIs mark secrets the server still holds for autofill/autopass.
  return !!row.server_held;
}

function hasDbCredentials(role) {
  const db = role === 'source' ? state.sourceDb : state.targetDb;
  if (!dbNeedsPassword(db)) return true;
  if (!passwordCandidatesConfirmed(role)) return false;
  if (getMigrationPassword(role)) return true;
  const rows = getPasswordRows(role);
  return rows.some(r => r.used_for_migration && r.server_held)
    || rows.some(r => r.server_held);
}

function getSourcePasswordCandidates() {
  const analysis = state.bundleStatus?.analysis || state.uploadInfo?.analysis;
  const detected = (analysis
    ? clampMarzbanSourceDb(analysis.detected_source_db, analysis)
    : null) || state.sourceDb;
  // SQLite backups have no DB password — never surface live/stale .env secrets.
  if (!dbNeedsPassword(detected)) return [];
  // With an uploaded backup, only use that backup's candidates — never live
  // Marzban or PasarGuard Timescale secrets as "source" passwords.
  if (analysis) {
    return analysis.password_candidates?.length ? analysis.password_candidates : [];
  }
  if (state.systemCheck?.marzban_password_candidates?.length) {
    return state.systemCheck.marzban_password_candidates;
  }
  return [];
}

function getTargetPasswordCandidates() {
  if (state.systemCheck?.pasarguard_password_candidates?.length) {
    return state.systemCheck.pasarguard_password_candidates;
  }
  return [];
}

function passwordCandidatesConfirmed(role) {
  const rows = getPasswordRows(role);
  if (!rows.length) return true;
  return rows.every(r => rowHasSecret(role, r));
}

function pwdFieldId(role, key) {
  return `pwd-${role}-${key}`;
}

function resolveVaultScope(role) {
  if (role === 'target') return 'live:pasarguard';
  // Source vault: uploaded backup first. Never hydrate source fields from
  // live:pasarguard (that is the TARGET Timescale/MySQL install).
  if (state.uploadId) return `upload:${state.uploadId}`;
  if (state.uploadBundleId) return `bundle:${state.uploadBundleId}`;
  if (state.bundleStatus?.analysis || state.uploadInfo?.analysis) {
    // Upload present but no vault scope id — do not fall back to live Marzban.
    return null;
  }
  const panel = state.selectedPanel?.id;
  if (panel === 'marzban' || panel === 'marzneshin') return 'live:marzban';
  if (state.systemCheck?.marzban_password_candidates?.length) return 'live:marzban';
  return null;
}

async function hydratePasswordsFromVault(role) {
  const scope = resolveVaultScope(role);
  if (!scope) return;
  const gen = (state.pwdHydrateGen[role] = (state.pwdHydrateGen[role] || 0) + 1);
  try {
    const data = await fetchJson(
      `/api/credentials/candidates?scope=${encodeURIComponent(scope)}`,
      {},
      { retries: 1, timeoutMs: 12000 },
    );
    if (gen !== state.pwdHydrateGen[role]) return;
    const cands = data?.candidates || [];
    if (!cands.length) return;

    const values = pwdValuesMap(role);
    const confirmed = pwdConfirmedMap(role);
    let changed = false;

    // Seed candidate rows when scrubbed analysis had none (e.g. separate env slot).
    const existing = role === 'source' ? getSourcePasswordCandidates() : getTargetPasswordCandidates();
    if (!existing.length) {
      const scrubbed = cands.map(c => {
        const { value, ...rest } = c;
        return { ...rest, server_held: !!value || !!rest.server_held };
      });
      if (role === 'source') state.sourcePasswordCandidates = scrubbed;
      else state.targetPasswordCandidates = scrubbed;
      changed = true;
    } else {
      // Mark matching keys as server-held so step gates unlock before/without typing.
      for (const c of cands) {
        if (!c.value) continue;
        const row = (role === 'source' ? state.sourcePasswordCandidates : state.targetPasswordCandidates)
          ?.find(r => r.key === c.key);
        if (row && !row.server_held) {
          row.server_held = true;
          changed = true;
        }
      }
    }

    for (const c of cands) {
      const val = (c.value || '').trim();
      if (!val) continue;
      if (!(values[c.key] || '').trim()) {
        values[c.key] = val;
        confirmed[c.key] = true;
        changed = true;
      } else if (!confirmed[c.key]) {
        confirmed[c.key] = true;
        changed = true;
      }
    }

    if (changed) {
      renderPasswordCandidates(role, { skipHydrate: true });
      updateStepButtons();
    }
  } catch (_) {
    // Autofill is best-effort; migrate still uses server autopass when vault is warm.
  }
}

function clearSourcePasswordState() {
  state.sourcePasswordCandidates = [];
  state.sourcePwdConfirmed = {};
  state.sourcePwdValues = {};
}

function renderPasswordCandidates(role, { skipHydrate = false } = {}) {
  const isSource = role === 'source';
  const container = document.getElementById(isSource ? 'sourcePasswordCandidates' : 'targetPasswordCandidates');
  if (!container) return;

  const db = isSource ? state.sourceDb : getDetectedTargetDb();
  if (!dbNeedsPassword(db)) {
    if (isSource) clearSourcePasswordState();
    container.classList.add('hidden');
    container.innerHTML = '';
    return;
  }

  let candidates = isSource ? getSourcePasswordCandidates() : getTargetPasswordCandidates();
  // Prefer hydrated state rows when analysis is empty but vault seeded candidates.
  if (!candidates.length) {
    candidates = isSource ? state.sourcePasswordCandidates : state.targetPasswordCandidates;
  }
  if (!candidates.length) {
    const key = db === 'mysql' || db === 'mariadb'
      ? 'MYSQL_ROOT_PASSWORD'
      : db === 'postgresql' || db === 'timescaledb'
        ? 'POSTGRES_PASSWORD'
        : 'DB_PASSWORD';
    candidates = [{ key, value: '', used_for_migration: true }];
  }

  if (isSource) state.sourcePasswordCandidates = candidates;
  else state.targetPasswordCandidates = candidates;

  const values = pwdValuesMap(role);
  const confirmed = pwdConfirmedMap(role);

  container.innerHTML = `
    <div class="pwd-candidates-title">${t('dbCred.confirmTitle')}</div>
    ${candidates.map(c => {
      const fid = pwdFieldId(role, c.key);
      const isConfirmed = !!confirmed[c.key] || (!!(values[c.key] || '').trim() && !!c.server_held);
      return `
      <div class="pwd-field-row ${isConfirmed ? 'confirmed' : ''}" data-role="${role}" data-key="${c.key}">
        <div class="pwd-field-head">
          <span class="pwd-candidate-key">${c.key}</span>
          ${c.used_for_migration ? `<span class="pwd-migration-badge">${t('dbCred.usedForMigration')}</span>` : ''}
        </div>
        <div class="pwd-field-controls">
          <input type="text" class="pwd-field-input" id="${fid}" data-role="${role}" data-key="${c.key}"
            autocomplete="off" spellcheck="false" ${isConfirmed ? 'readonly' : ''}>
          <button type="button" class="btn btn-confirm-pwd ${isConfirmed ? 'is-confirmed' : ''}"
            data-role="${role}" data-key="${c.key}" onclick="confirmPasswordField('${role}', '${c.key}')">
            ${isConfirmed ? t('dbCred.confirmedBtn') : t('dbCred.confirmBtn')}
          </button>
        </div>
      </div>`;
    }).join('')}
    <p class="check-detail pwd-field-hint">${t('dbCred.confirmHint')}</p>`;

  candidates.forEach(c => {
    const input = document.getElementById(pwdFieldId(role, c.key));
    if (!input) return;
    // Broad APIs stay scrubbed; scoped vault hydrate fills values locally.
    const val = values[c.key] ?? '';
    input.value = val;
    if (c.masked && !input.placeholder) input.placeholder = c.masked;
    input.addEventListener('input', () => {
      values[c.key] = input.value;
      if (confirmed[c.key]) {
        confirmed[c.key] = false;
        renderPasswordCandidates(role, { skipHydrate: true });
      } else {
        updateStepButtons();
      }
    });
  });

  container.classList.remove('hidden');
  if (!skipHydrate) void hydratePasswordsFromVault(role);
}

function confirmPasswordField(role, key) {
  const values = pwdValuesMap(role);
  const confirmed = pwdConfirmedMap(role);
  const input = document.getElementById(pwdFieldId(role, key));
  const val = input?.value?.trim();
  if (!val) {
    input?.focus();
    return;
  }
  values[key] = val;
  confirmed[key] = true;
  renderPasswordCandidates(role, { skipHydrate: true });
  updateStepButtons();
}

function copyTextToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text);
  }
  return new Promise((resolve, reject) => {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand('copy');
      resolve();
    } catch (e) {
      reject(e);
    } finally {
      document.body.removeChild(ta);
    }
  });
}

function copyEnvCmd(role) {
  const cmdEl = document.getElementById(role === 'source' ? 'sourceEnvCmd' : 'targetEnvCmd');
  const btn = document.getElementById(role === 'source' ? 'btnCopySourceEnv' : 'btnCopyTargetEnv');
  const cmd = cmdEl?.textContent?.trim() || '';
  if (!cmd) return;
  copyTextToClipboard(cmd).then(() => {
    if (!btn) return;
    const orig = btn.textContent;
    btn.textContent = t('copied');
    btn.classList.add('copied');
    setTimeout(() => {
      btn.textContent = orig;
      btn.classList.remove('copied');
    }, 1600);
  }).catch(() => {
    if (btn) {
      btn.textContent = t('copyFailed');
      setTimeout(() => { btn.textContent = t('step3.copyCmd'); }, 2000);
    }
  });
}

function updateSourceCredentialsVisibility() {
  const box = document.getElementById('sourceDbCredentials');
  if (!box) return;
  // Hiddify JSON migrate does not read source MySQL — no password UI
  // SQLite never has a DB password — hide and clear any stale confirm state.
  const needs = dbNeedsPassword(state.sourceDb)
    && state.selectedPanel?.id !== 'hiddify';
  box.classList.toggle('hidden', !needs);
  if (needs) {
    const portEl = document.getElementById('sourceDbPort');
    if (portEl && !portEl.value) portEl.placeholder = defaultDbPort(state.sourceDb);
    applySourceEnvDefaults();
    renderPasswordCandidates('source');
  } else {
    clearSourcePasswordState();
    const pwdBox = document.getElementById('sourcePasswordCandidates');
    if (pwdBox) {
      pwdBox.classList.add('hidden');
      pwdBox.innerHTML = '';
    }
  }
}

function updateTargetCredentialsVisibility() {
  const box = document.getElementById('targetDbCredentials');
  if (!box) return;
  const db = getDetectedTargetDb();
  // Hiddify imports via panel container — no target DB password needed from user
  const needs = db
    && dbNeedsPassword(db)
    && !needsPasarguardInstall()
    && state.selectedPanel?.id !== 'hiddify';
  box.classList.toggle('hidden', !needs);
  if (needs) {
    applyTargetEnvDefaults();
    renderPasswordCandidates('target');
  }
}

function applySourceEnvDefaults() {
  const env = getSourceEnvSummary();
  const userEl = document.getElementById('sourceDbUser');
  const nameEl = document.getElementById('sourceDbName');
  const hostEl = document.getElementById('sourceDbHost');
  const portEl = document.getElementById('sourceDbPort');
  if (!env) {
    if (userEl && !userEl.value && (state.sourceDb === 'mysql' || state.sourceDb === 'mariadb')) {
      userEl.value = 'root';
    }
    if (nameEl && !nameEl.value && (state.sourceDb === 'mysql' || state.sourceDb === 'mariadb')) {
      nameEl.value = 'marzban';
    }
    return;
  }
  if (userEl && env.db_user && !userEl.value) userEl.value = env.db_user;
  else if (userEl && !userEl.value && (state.sourceDb === 'mysql' || state.sourceDb === 'mariadb')) {
    userEl.value = 'root';
  }
  if (nameEl && env.db_name && !nameEl.value) nameEl.value = env.db_name;
  else if (nameEl && !nameEl.value && (state.sourceDb === 'mysql' || state.sourceDb === 'mariadb')) {
    nameEl.value = 'marzban';
  }
  if (hostEl && env.db_host) hostEl.value = env.db_host;
  if (portEl && env.db_port) portEl.value = env.db_port;
}

function setupCredentialListeners() {
  ['sourceDbUser', 'sourceDbName', 'sourceDbHost', 'sourceDbPort'].forEach((id) => {
    const el = document.getElementById(id);
    if (!el || el.dataset.bound) return;
    el.dataset.bound = '1';
    el.addEventListener('input', () => updateStepButtons());
  });
}

function needsPasarguardInstall() {
  const panel = state.selectedPanel;
  if (!panel) return false;
  if (panel.id === 'marzban') return false;
  if (panel.id === 'pasarguard') return !state.detected?.pasarguard;
  if (panel.prerequisites?.pasarguard_required) return !state.detected?.pasarguard;
  return false;
}

function dbDisplayName(db) {
  const names = { sqlite: 'SQLite', mysql: 'MySQL', mariadb: 'MariaDB', postgresql: 'PostgreSQL', timescaledb: 'TimescaleDB' };
  return names[db] || db;
}

function fmtBytes(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value <= 0) return '—';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let size = value;
  let idx = 0;
  while (size >= 1024 && idx < units.length - 1) {
    size /= 1024;
    idx += 1;
  }
  const fixed = size >= 10 || idx === 0 ? 0 : 1;
  return `${size.toFixed(fixed)} ${units[idx]}`;
}

function resourceProfileLabel(profile) {
  if (profile === 'weak') return t('step2.resourceProfileWeak');
  if (profile === 'strong') return t('step2.resourceProfileStrong');
  return t('step2.resourceProfileNormal');
}

function resourceProfileTone(profile) {
  if (profile === 'weak') return 'warn';
  if (profile === 'strong') return 'ok';
  return 'neutral';
}

function resourceProfileHint(profile, limits) {
  const maxUpload = fmtBytes(limits?.max_upload_bytes);
  if (profile === 'weak') return fmtMsg(t('step2.resourceHintWeak'), { maxUpload });
  if (profile === 'strong') return fmtMsg(t('step2.resourceHintStrong'), { maxUpload });
  return fmtMsg(t('step2.resourceHintNormal'), { maxUpload });
}

function largeUploadOverrideEnabled() {
  return !!state.allowLargeUploadOverride;
}

function resourceProfileAction(profile, limits) {
  const maxUpload = fmtBytes(limits?.max_upload_bytes);
  if (profile === 'weak') return fmtMsg(t('step2.resourceActionWeak'), { maxUpload });
  if (profile === 'strong') return fmtMsg(t('step2.resourceActionStrong'), { maxUpload });
  return fmtMsg(t('step2.resourceActionNormal'), { maxUpload });
}

function renderResourceCardInto(card, kind) {
  if (!card) return;
  const resources = state.systemCheck?.resources;
  const limits = state.uploadLimits;
  if (!resources || !limits) {
    card.classList.add('hidden');
    card.innerHTML = '';
    return;
  }

  const profile = resources.profile || 'normal';
  const tone = resourceProfileTone(profile);
  card.classList.remove('tone-warn', 'tone-ok', 'tone-neutral');
  card.classList.add(`tone-${tone}`);

  const memory = resources.memory || {};
  const storage = resources.storage || {};
  const uploadDisk = storage.upload || {};
  const backupDisk = storage.backup || {};
  const loadRatio = Number.isFinite(resources.load_ratio_1m) ? resources.load_ratio_1m.toFixed(2) : '—';
  const cpuCount = resources.cpu_count || '—';
  const reasons = Array.isArray(resources.profile_reasons) ? resources.profile_reasons : [];
  const overrideEnabled = largeUploadOverrideEnabled();
  const overrideLimit = fmtBytes(limits.max_override_upload_bytes);
  const reasonList = reasons.length
    ? `<ul class="upload-resource-reasons-list">${reasons.map((r) => `<li>${t(`step2.resourceReason.${r}`)}</li>`).join('')}</ul>`
    : '';

  const overrideStatus = overrideEnabled
    ? t('step2.resourceOverrideEnabledNote')
    : t('step2.resourceOverrideDisabledNote');
  const checkboxId = `allowLargeUploadOverride-${kind}`;

  card.innerHTML = `
    <div class="upload-resource-head">
      <div>
        <h4>${t('step2.resourceTitle')}</h4>
        <p class="upload-resource-desc">${resourceProfileHint(profile, limits)}</p>
        <p class="upload-resource-action">${resourceProfileAction(profile, limits)}</p>
        ${reasonList}
      </div>
      <span class="upload-resource-badge tone-${tone}">${resourceProfileLabel(profile)}</span>
    </div>
    <div class="upload-resource-grid">
      <div class="upload-resource-item">
        <span class="upload-resource-label">${t('step2.resourceRam')}</span>
        <strong>${fmtBytes(memory.available_bytes)}</strong>
        <small>${fmtMsg(t('step2.resourceRamDetail'), { total: fmtBytes(memory.total_bytes) })}</small>
      </div>
      <div class="upload-resource-item">
        <span class="upload-resource-label">${t('step2.resourceUploadDisk')}</span>
        <strong>${fmtBytes(uploadDisk.free_bytes)}</strong>
        <small>${uploadDisk.path || '—'}</small>
      </div>
      <div class="upload-resource-item">
        <span class="upload-resource-label">${t('step2.resourceBackupDisk')}</span>
        <strong>${fmtBytes(backupDisk.free_bytes)}</strong>
        <small>${backupDisk.path || '—'}</small>
      </div>
      <div class="upload-resource-item">
        <span class="upload-resource-label">${t('step2.resourceCpuLoad')}</span>
        <strong>${cpuCount} / ${loadRatio}</strong>
        <small>${t('step2.resourceCpuLoadDetail')}</small>
      </div>
      <div class="upload-resource-item">
        <span class="upload-resource-label">${t('step2.resourceUploadLimit')}</span>
        <strong>${overrideEnabled ? overrideLimit : fmtBytes(limits.max_upload_bytes)}</strong>
        <small>
          ${fmtMsg(t('step2.resourceExtractLimit'), { size: fmtBytes(limits.max_zip_total_bytes) })}
          <span class="upload-resource-override-status"> • ${overrideStatus}</span>
        </small>
      </div>
      <div class="upload-resource-item">
        <span class="upload-resource-label">${t('step2.resourceZipPolicy')}</span>
        <strong>${limits.max_zip_files?.toLocaleString?.() || limits.max_zip_files} / ${limits.max_zip_ratio}:1</strong>
        <small>${fmtMsg(t('step2.resourceZipPolicyDetail'), { size: fmtBytes(limits.max_zip_entry_bytes) })}</small>
      </div>
    </div>
    <div class="upload-resource-override toggle-row">
      <label class="ios-toggle" for="${checkboxId}">
        <input type="checkbox" id="${checkboxId}" role="switch" ${overrideEnabled ? 'checked' : ''}>
        <span class="ios-toggle-track"><span class="ios-toggle-thumb"></span></span>
      </label>
      <div class="toggle-text">
        <span class="toggle-label">${t('step2.resourceOverrideTitle')}</span>
        <span class="toggle-hint">${fmtMsg(t('step2.resourceOverrideHint'), { size: overrideLimit })}</span>
      </div>
    </div>`;
  const checkbox = card.querySelector(`#${checkboxId}`);
  if (checkbox) {
    checkbox.addEventListener('change', () => {
      state.allowLargeUploadOverride = !!checkbox.checked;
      renderUploadResourceCard();
    });
  }

  card.classList.remove('hidden');
}

function renderUploadResourceCard() {
  renderResourceCardInto(document.getElementById('uploadResourceCard'), 'migrate');
  renderResourceCardInto(document.getElementById('restoreUploadResourceCard'), 'restore');
}

function detectMarzbanSourceDb() {
  const analysis = state.bundleStatus?.analysis || state.uploadInfo?.analysis;
  // Uploaded backup wins over live install — and never use pasarguard_db.
  if (analysis) {
    const clamped = clampMarzbanSourceDb(analysis.detected_source_db, analysis);
    if (clamped) return clamped;
  }
  const uploadDb = state.prereqData?.detected?.upload_source_db;
  if (uploadDb) {
    const clamped = clampMarzbanSourceDb(uploadDb, analysis);
    if (clamped) return clamped;
  }
  // No usable upload analysis — live Marzban only (never PasarGuard target).
  const live = state.detected?.marzban_db || state.systemCheck?.marzban_db || null;
  if (live && MARZBAN_SOURCE_DBS.includes(live)) return live;
  return null;
}

document.addEventListener('DOMContentLoaded', async () => {
  // Avoid leaking the one-time bootstrap token via history/Referer.
  try {
    const u = new URL(window.location.href);
    if (u.searchParams.has('token')) {
      u.searchParams.delete('token');
      const qs = u.searchParams.toString();
      history.replaceState({}, '', u.pathname + (qs ? '?' + qs : '') + u.hash);
    }
  } catch (_) {}

  // Paint UI text immediately — never wait on /api/* before i18n (mobile often
  // looks "empty" until a refresh when the first system-check is slow).
  setLang(state.lang);
  if (typeof bindFinishModal === 'function') bindFinishModal();
  if (typeof bindAppModal === 'function') bindAppModal();
  const drag = document.getElementById('uploadDragText');
  const sel = document.getElementById('uploadSelectText');
  if (drag) drag.textContent = t('step2.uploadDrag');
  if (sel) sel.textContent = t('step2.uploadSelect');
  const footerGithub = document.getElementById('footerGithubLabel');
  if (footerGithub) footerGithub.textContent = t('footer.star');
  if (typeof applySocialI18n === 'function') applySocialI18n();
  const statusMsg = document.getElementById('statusMsg');
  if (statusMsg) statusMsg.textContent = t('step5.preparing');
  setupUpload();
  setupCredentialListeners();
  updateStepButtons();
  if (typeof showPhase === 'function') showPhase('welcome');

  await loadInfo();
  if (!state.systemCheck) await loadSystemCheck();
  // Re-apply after API data arrives (IP, version, checks)
  setLang(state.lang);
  updateStepButtons();
  if (typeof showPhase === 'function' && state.phase) showPhase(state.phase);
});

async function fetchJson(url, opts = {}, { retries = 2, timeoutMs = 20000 } = {}) {
  let lastErr;
  for (let attempt = 0; attempt <= retries; attempt++) {
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
    try {
      const res = await fetch(url, { ...opts, signal: ctrl?.signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return await parseResponseJson(res);
    } catch (e) {
      lastErr = e;
      if (attempt < retries) await new Promise(r => setTimeout(r, 400 * (attempt + 1)));
    } finally {
      if (timer) clearTimeout(timer);
    }
  }
  throw lastErr || new Error('fetch failed');
}

/** Parse JSON body safely — empty/truncated responses become a clear Error. */
async function parseResponseJson(res) {
  const text = await res.text();
  if (!text || !String(text).trim()) {
    throw new Error(
      `Empty response from server (HTTP ${res.status}). `
      + 'Migration was not started — check pg-migrator is running, then retry once. '
      + `/ پاسخ خالی از سرور (HTTP ${res.status}). مهاجرت شروع نشده؛ سرویس را چک کنید و فقط یک‌بار دوباره بزنید.`,
    );
  }
  try {
    return JSON.parse(text);
  } catch (e) {
    const snippet = String(text).replace(/\s+/g, ' ').slice(0, 160);
    throw new Error(
      `Invalid JSON from server (HTTP ${res.status}): ${snippet}`,
    );
  }
}

function applySystemCheck(sys) {
  if (!sys) return;
  state.systemCheck = sys;
  state.pasarguardEnvSummary = null;
  state.detected = {
    ...state.detected,
    pasarguard: sys.pasarguard,
    marzban: sys.marzban,
    pasarguard_db: sys.pasarguard_db,
    marzban_db: sys.marzban_db,
  };
  if (typeof updateWelcomePgStatus === 'function') updateWelcomePgStatus();
  renderUploadResourceCard();
}

function renderIncompleteOperation(info) {
  const el = document.getElementById('welcomeIncompleteOp');
  if (!el) return;
  if (!info) {
    el.textContent = '';
    el.classList.add('hidden');
    return;
  }
  const path = info.pre_restore_path || info.pre_restore_backup_id || '';
  const pathBit = path
    ? String(t('welcome.incompleteOpPath') || '').replace('{path}', String(path))
    : '';
  el.textContent = String(t('welcome.incompleteOp') || '').replace('{path}', pathBit);
  el.classList.remove('hidden');
}

async function loadInfo() {
  try {
    const data = await fetchJson('/api/info');
    state.panels = data.panels;
    state.subscriptionLabels = data.subscription_labels || {};
    state.serverIp = data.server_ip;
    if (data.version) {
      const verEl = document.getElementById('appVersion');
      if (verEl) verEl.textContent = `v${data.version}`;
    }
    if (data.upload_limits) state.uploadLimits = data.upload_limits;
    if (data.pasarguard_install_guide) state.installGuide = data.pasarguard_install_guide;
    if (data.system) applySystemCheck(data.system);
    if (data.panel_access) state.panelAccess = data.panel_access;
    renderIncompleteOperation(data.incomplete_operation || null);
    renderUploadResourceCard();
  } catch (e) {
    console.error(e);
  }
}

async function loadSystemCheck() {
  try {
    const data = await fetchJson('/api/system-check', {}, { retries: 2, timeoutMs: 45000 });
    applySystemCheck(data);
    if (state.currentStep === 3) renderDetectedTargetDb();
    updateStepButtons();
  } catch (e) {
    console.error(e);
  }
}

function showStepBlock(step, msg) {
  const el = document.getElementById(`step${step}Block`);
  if (!el) return;
  if (msg) {
    el.textContent = msg;
    el.classList.remove('hidden');
  } else {
    el.textContent = '';
    el.classList.add('hidden');
  }
}


function canProceedStep1() {
  if (!state.selectedPanel) return t('block.noPanel');
  if (!state.prereqData?.ok) return t('block.prereqFailed');
  return null;
}

function canProceedStep2() {
  const panel = state.selectedPanel;
  if (panel?.id === 'marzban') {
    const zipProblem = bundleZipProblem();
    if (zipProblem && state.uploadMode !== 'separate') return zipProblem;
    const db = detectMarzbanSourceDb();
    if (!db) return t('block.detectSourceDb');
    state.sourceDb = db;
  } else if (panel?.id === 'hiddify') {
    // JSON export — source engine is implicit; no manual DB/password
    const detected = state.bundleStatus?.analysis?.detected_source_db
      || state.uploadInfo?.analysis?.detected_source_db
      || 'mysql';
    state.sourceDb = detected;
  } else if (!state.sourceDb) {
    return t('block.noSourceDb');
  }
  // Prefer upload analysis for Marzban — never let PasarGuard target contaminate source.
  const analysis = state.bundleStatus?.analysis || state.uploadInfo?.analysis;
  if (panel?.id === 'marzban' && analysis) {
    const clamped = clampMarzbanSourceDb(analysis.detected_source_db, analysis);
    if (clamped) state.sourceDb = clamped;
  } else if (analysis?.detected_source_db === 'sqlite') {
    state.sourceDb = 'sqlite';
  }
  const needsPwd = dbNeedsPassword(state.sourceDb);
  if (!needsPwd) {
    // SQLite / no-password engines: drop any leftover confirm gate state.
    clearSourcePasswordState();
  }
  if (
    needsPwd
    && panel?.id !== 'hiddify'
    && !hasDbCredentials('source')
  ) {
    if (!passwordCandidatesConfirmed('source')) {
      return t('block.passwordNotConfirmed');
    }
    return t('block.sourceCredsIncomplete');
  }
  if (!uploadSatisfied()) {
    if (panel?.id === '3x-ui') return t('block.xuiDb');
    const zp = bundleZipProblem();
    if (zp && state.uploadMode !== 'separate') return zp;
    return t('block.uploadsIncomplete');
  }
  if (
    panel?.id !== 'hiddify'
    && analysis?.detected_source_db
    && state.sourceDb !== analysis.detected_source_db
  ) {
    return t('block.dbMismatch');
  }
  return null;
}

function uploadSatisfied() {
  const reqs = state.uploadRequirements;
  if (!reqs || reqs.upload_mode === 'none') return true;
  if (reqs.upload_mode === 'optional' && !state.uploadBundleId) return true;
  return !!state.bundleStatus?.complete;
}

function bundleHasEnvPassword() {
  const slots = state.bundleStatus?.slots || [];
  return slots.some(s => s.id === 'env' && s.ok);
}

function canProceedStep3() {
  const db = getDetectedTargetDb();
  if (!db) return t('block.noTargetDbDetected');
  state.targetDb = db;
  if (needsPasarguardInstall()) return t('block.pasarguardMissing');
  if (
    state.selectedPanel?.id !== 'hiddify'
    && dbNeedsPassword(db)
    && !hasDbCredentials('target')
  ) {
    if (!passwordCandidatesConfirmed('target')) {
      return t('block.passwordNotConfirmed');
    }
    return t('block.targetCredsIncomplete');
  }
  return null;
}

function getDetectedTargetDb() {
  return state.systemCheck?.pasarguard_db
    || state.detected?.pasarguard_db
    || null;
}

function applyTargetEnvDefaults() {
  const env = state.systemCheck?.pasarguard_env;
  if (!env) return;
  const hostEl = document.getElementById('targetDbHost');
  const portEl = document.getElementById('targetDbPort');
  if (hostEl && env.db_host) hostEl.value = env.db_host;
  if (portEl && env.db_port) portEl.value = env.db_port;
}

function renderDetectedTargetDb() {
  const card = document.getElementById('detectedTargetDb');
  if (!card) return;

  const db = getDetectedTargetDb();
  const env = state.systemCheck?.pasarguard_env;
  const s = t('step3.detected');

  if (!db) {
    card.classList.add('hidden');
    card.innerHTML = '';
    return;
  }

  state.targetDb = db;
  applyTargetEnvDefaults();

  const host = env?.db_host || '127.0.0.1';
  const port = env?.db_port || defaultDbPort(db) || '—';
  const user = env?.db_user || defaultTargetDbUser(db);
  const dbName = env?.db_name || 'pasarguard';

  card.innerHTML = `
    <h3>${s.title}</h3>
    <div class="detected-db-type">${dbDisplayName(db)}</div>
    <div class="detected-db-row"><span class="label">${s.user}</span><span class="value">${user}</span></div>
    <div class="detected-db-row"><span class="label">${s.dbName}</span><span class="value">${dbName}</span></div>
    <div class="detected-db-row"><span class="label">${s.host}</span><span class="value">${host}</span></div>
    <div class="detected-db-row"><span class="label">${s.port}</span><span class="value">${port}</span></div>
  `;
  card.classList.remove('hidden');
  renderPasswordCandidates('target');
}

function updateStepButtons() {
  try {
    const b1 = document.getElementById('btnStep1');
    const b2 = document.getElementById('btnStep2');
    const b3 = document.getElementById('btnStep3');
    const b4 = document.getElementById('btnStep4');
    if (b1) b1.disabled = !!canProceedStep1();
    if (b2) b2.disabled = !!canProceedStep2();
    if (b3) b3.disabled = !!canProceedStep3();
    if (b4) b4.disabled = !!state._migrateStarting;
    if (state.phase === 'migrate' || state.currentStep >= 1) {
      if (state.currentStep === 1) showStepBlock(1, canProceedStep1());
      if (state.currentStep === 2) showStepBlock(2, canProceedStep2());
      if (state.currentStep === 3) showStepBlock(3, canProceedStep3());
    }
  } catch (e) {
    console.error('updateStepButtons failed:', e);
  }
}

async function goStep(n, opts = {}) {
  state.phase = 'migrate';
  const force = !!(opts && opts.force);
  // Gate forward navigation — but NEVER re-validate when opening the result
  // step (6). Post-migrate .env/DB state often fails validate-migration and
  // previously trapped the UI on step 5 at 100% "Migration completed".
  if (!force && n > state.currentStep && n < 6) {
    let block = null;
    if (n >= 2) block = canProceedStep1();
    if (!block && n >= 3) block = canProceedStep2();
    if (!block && n >= 4) block = canProceedStep2() || canProceedStep3();
    if (!block && n === 5) {
      const v = await validateMigrationRequest();
      if (!v.ok) block = tr(v.errors[0], state.lang) || t('block.validationFailed');
    }
    if (block) {
      showStepBlock(state.currentStep, block);
      updateStepButtons();
      return false;
    }
  }

  if (n === 1) renderPanels();
  if (n === 2) renderSourceDbs();
  if (n === 3) renderTargetDbs();
  if (n === 4) renderSummary();

  state.currentStep = n;
  document.querySelectorAll('main.main > .panel').forEach(p => p.classList.remove('active'));
  const panel = document.getElementById(`step${n}`);
  if (panel) panel.classList.add('active');
  if (typeof renderFlowSteps === 'function') renderFlowSteps();
  showStepBlock(n, null);
  updateStepButtons();
  return true;
}

async function validateMigrationRequest() {
  const body = buildMigrationBody();
  try {
    const res = await fetch('/api/validate-migration', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await parseResponseJson(res);
    if (!res.ok) {
      return {
        ok: false,
        errors: data?.detail?.errors || data?.errors || [
          { en: data?.detail || `HTTP ${res.status}`, fa: data?.detail || `HTTP ${res.status}`, ru: data?.detail || `HTTP ${res.status}` },
        ],
      };
    }
    return data;
  } catch (e) {
    return { ok: false, errors: [{ en: e.message, fa: e.message, ru: e.message }] };
  }
}

function buildMigrationBody() {
  const src = readDbCredentials('source');
  const tgt = readDbCredentials('target');
  const installRedirect = document.getElementById('installRedirect')?.checked ?? true;
  const body = {
    source_panel: state.selectedPanel?.id,
    source_db: state.sourceDb,
    target_db: state.targetDb,
    ...src,
    ...tgt,
    upload_id: state.uploadId,
    upload_bundle_id: state.uploadBundleId,
    install_redirect: installRedirect,
    relocate_inbound_certs: document.getElementById('chkRelocateInboundCerts')?.checked ?? false,
    skip_bad_user_rows: document.getElementById('chkSkipBadUserRows')?.checked ?? true,
    disable_nodes_after_migrate: document.getElementById('chkMigrateDisableNodes')?.checked ?? true,
    marzban_mode: 'fresh',
  };
  if (installRedirect && (state.selectedPanel?.id === '3x-ui' || state.selectedPanel?.id === 'hiddify')) {
    const domain = document.getElementById('redirectDomain')?.value?.trim() || '';
    const portRaw = document.getElementById('redirectPort')?.value?.trim();
    const panelDomain = document.getElementById('panelDomain')?.value?.trim() || '';
    const port = portRaw ? parseInt(portRaw, 10) : null;
    body.redirect_domain = domain || null;
    body.redirect_port = Number.isFinite(port) ? port : null;
    body.redirect_scheme = 'https';
    body.panel_domain = panelDomain || null;
    body.enable_certbot = document.getElementById('enableCertbot')?.checked ?? false;
  }
  return body;
}

function syncRedirectFormUi() {
  const box = document.getElementById('redirectOption');
  const adv = document.getElementById('redirectAdvanced');
  const on = document.getElementById('installRedirect')?.checked ?? true;
  const panelOk = state.selectedPanel?.id === '3x-ui' || state.selectedPanel?.id === 'hiddify';
  if (box) box.classList.toggle('hidden', !panelOk);
  if (adv) adv.classList.toggle('hidden', !on || !panelOk);
  const warn = document.getElementById('certbotPrereqWarn');
  const certOn = document.getElementById('enableCertbot')?.checked ?? false;
  if (warn) {
    if (certOn && on && panelOk) {
      warn.classList.remove('hidden');
      warn.innerHTML = `
        <h4>${t('step4.certbotPrereqTitle')}</h4>
        <ul>
          <li>${t('step4.certbotPrereqDns')}</li>
          <li>${t('step4.certbotPrereqPort')}</li>
          <li>${t('step4.certbotPrereqFailSoft')}</li>
        </ul>`;
    } else {
      warn.classList.add('hidden');
      warn.innerHTML = '';
    }
  }
}

async function loadRedirectDefaults() {
  const domainEl = document.getElementById('redirectDomain');
  const portEl = document.getElementById('redirectPort');
  if (!domainEl || !portEl) return;
  // Keep user edits if they already typed something this session.
  if (domainEl.dataset.userEdited === '1' || portEl.dataset.userEdited === '1') {
    syncRedirectFormUi();
    return;
  }
  try {
    const res = await fetch('/api/redirect-defaults');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (domainEl && !domainEl.value) domainEl.value = data.domain || '';
    if (portEl && !portEl.value) portEl.value = String(data.port || 8000);
    const hint = document.getElementById('redirectDefaultHint');
    if (hint && data.base) {
      hint.textContent = `${t('step4.redirectDefaultHint')} (${data.base})`;
    }
  } catch (_) {
    if (portEl && !portEl.value) portEl.value = '8000';
  }
  syncRedirectFormUi();
}

function bindRedirectFormOnce() {
  if (state._redirectFormBound) return;
  state._redirectFormBound = true;
  const install = document.getElementById('installRedirect');
  const cert = document.getElementById('enableCertbot');
  const domainEl = document.getElementById('redirectDomain');
  const portEl = document.getElementById('redirectPort');
  install?.addEventListener('change', () => syncRedirectFormUi());
  cert?.addEventListener('change', () => syncRedirectFormUi());
  domainEl?.addEventListener('input', () => { domainEl.dataset.userEdited = '1'; });
  portEl?.addEventListener('input', () => { portEl.dataset.userEdited = '1'; });
}


function renderPanels() {
  const grid = document.getElementById('panelGrid');
  const lang = state.lang;
  grid.innerHTML = state.panels.filter(p => p.show_in_migrate !== false).map(p => {
    const disabled = p.enabled === false || p.coming_soon;
    const badge = disabled
      ? `<span class="support-badge support-soon">${t('support.comingSoon')}</span>`
      : `<span class="support-badge support-${p.support_level}">${t(`support.${p.support_level}`) || p.support_level}</span>`;
    const subText = disabled
      ? t('support.comingSoon')
      : (t(`sub.${p.subscription_mode}`) || p.subscription_mode);
    const subClass = disabled
      ? 'sub-soon'
      : (p.subscription_mode === 'changed' ? 'sub-no' : 'sub-yes');
    const click = disabled ? '' : `onclick="selectPanel('${p.id}')"`;
    return `
      <div class="panel-card${disabled ? ' panel-card-disabled' : ''}" data-id="${p.id}" ${click}
           aria-disabled="${disabled ? 'true' : 'false'}">
        <div class="panel-card-top">
          <h3>${panelLatinName(p)}</h3>
          ${badge}
        </div>
        <p class="panel-caption">${tr(p.description, lang)}</p>
        <div class="panel-card-footer sub-preserve ${subClass}">${subText}</div>
      </div>`;
  }).join('');
}

async function selectPanel(id) {
  const panelMeta = state.panels.find(p => p.id === id);
  if (!panelMeta || panelMeta.enabled === false || panelMeta.coming_soon) return;

  state.selectedPanel = panelMeta;
  document.querySelectorAll('.panel-card').forEach(c => {
    c.classList.toggle('selected', c.dataset.id === id);
  });

  const panel = state.selectedPanel;
  const lang = state.lang;

  const notesEl = document.getElementById('panelInstallNotes');
  if (panel.prerequisites?.install_notes) {
    notesEl.classList.remove('hidden');
    notesEl.innerHTML = `<strong class="status-inline">${icon('list')} <span>${t('step1.prereqTitle')}</span></strong><p style="margin-top:8px;font-size:0.9rem">${tr(panel.prerequisites.install_notes, lang)}</p>`;
  } else notesEl.classList.add('hidden');

  const warnEl = document.getElementById('panelWarnings');
  const warnings = tr(panel.warnings, lang);
  if (Array.isArray(warnings) && warnings.length) {
    warnEl.classList.remove('hidden');
    warnEl.innerHTML = warnings.map(w => `<p class="warn-line">${statusIcon('warn')}<span>${w}</span></p>`).join('');
  } else warnEl.classList.add('hidden');

  await renderPanelPrereqs(id);
}

async function renderPanelPrereqs(id) {
  const prereqEl = document.getElementById('panelPrereqs');
  prereqEl.classList.remove('hidden');
  prereqEl.innerHTML = '<div style="text-align:center;padding:12px;color:var(--text-dim)">...</div>';

  try {
    const params = new URLSearchParams();
    if (state.uploadId) params.set('upload_id', state.uploadId);
    if (state.uploadBundleId) params.set('upload_bundle_id', state.uploadBundleId);
    const qs = params.toString() ? `?${params}` : '';
    const res = await fetch(`/api/prerequisites/${id}${qs}`);
    const data = await res.json();
    state.prereqData = data;
    state.detected = data.detected || {};
    const lang = state.lang;

    prereqEl.innerHTML = data.checks.map(c => `
      <div class="check-item">
        <span class="check-icon">${statusIcon(c.ok ? 'ok' : (c.optional ? 'warn' : false))}</span>
        <div>
          <div>${tr(c.label, lang)}</div>
          <div class="check-detail">${tr(c.detail, lang)}</div>
        </div>
      </div>`).join('');

    if (!data.ok) {
      prereqEl.innerHTML += `<div class="info-box" style="margin-top:12px"><span class="status-inline">${icon('info')} <span>${t('step1.uploadHint')}</span></span></div>`;
    }

    document.getElementById('btnStep1').disabled = !!canProceedStep1();
    updateStepButtons();
  } catch (e) {
    prereqEl.innerHTML = `<div class="check-item"><span class="check-icon">${statusIcon(false)}</span><div>Error</div></div>`;
  }
}

function renderMarzbanDetectedSource() {
  const section = document.getElementById('marzbanSourceSection');
  const grid = document.getElementById('sourceDbGrid');
  if (!section || !grid) return;

  section.classList.remove('hidden');
  grid.classList.add('hidden');

  const labelEl = document.getElementById('marzbanDetectedDbLabel');
  if (labelEl) labelEl.textContent = t('step2.marzbanDetectedLabel');

  const db = detectMarzbanSourceDb();
  const valueEl = document.getElementById('marzbanDetectedDbValue');
  const hintEl = document.getElementById('marzbanDetectedDbHint');
  if (valueEl) {
    valueEl.textContent = db ? dbDisplayName(db) : '—';
    valueEl.classList.toggle('pending', !db);
  }
  if (hintEl) {
    hintEl.textContent = db ? t('step2.marzbanDetectedOk') : t('step2.marzbanDetectedWait');
  }
  if (db) state.sourceDb = db;

  const needsPwd = dbNeedsPassword(db);
  updateSourceCredentialsVisibility();
}

function renderSourceDbs() {
  const panel = state.selectedPanel;
  if (!panel) return goStep(1);

  if (panel.id === 'marzban') {
    const h2 = document.querySelector('#step2 h2');
    const desc = document.querySelector('#step2 .desc');
    if (h2) h2.textContent = t('step2.marzbanH2');
    if (desc) desc.textContent = t('step2.marzbanDesc');
    renderMarzbanDetectedSource();
    renderUploadSection();
    return;
  }

  if (panel.id === 'hiddify') {
    const h2 = document.querySelector('#step2 h2');
    const desc = document.querySelector('#step2 .desc');
    if (h2) h2.textContent = t('step2.hiddifyH2') || t('step2.h2');
    if (desc) desc.textContent = t('step2.hiddifyDesc') || t('step2.uploadDesc');
    document.getElementById('marzbanSourceSection')?.classList.add('hidden');
    const grid = document.getElementById('sourceDbGrid');
    grid?.classList.add('hidden');
    grid && (grid.innerHTML = '');
    // Implicit source — Hiddify JSON export (no engine picker / password)
    state.sourceDb = state.bundleStatus?.analysis?.detected_source_db || 'mysql';
    updateSourceCredentialsVisibility();
    renderUploadSection();
    updateStepButtons();
    return;
  }

  document.getElementById('marzbanSourceSection')?.classList.add('hidden');
  const grid = document.getElementById('sourceDbGrid');
  grid.classList.remove('hidden');

  const lang = state.lang;
  grid.innerHTML = panel.supported_source_dbs.map(db => {
    // Never badge PasarGuard target engine onto a source-panel picker.
    const auto = panel.id === 'pasarguard'
      ? state.detected?.pasarguard_db === db
      : state.detected?.marzban_db === db;
    return `
      <div class="db-card ${auto ? 'has-badge' : ''}" data-db="${db}" onclick="selectSourceDb('${db}')">
        <h4>${dbDisplayName(db)}</h4>
        ${auto ? `<span class="db-badge">${lang === 'fa' ? 'شناسایی‌شده' : lang === 'ru' ? 'Обнаружено' : 'Detected'}</span>` : ''}
      </div>`;
  }).join('');

  if (panel.id === 'pasarguard' && state.detected?.pasarguard_db) {
    selectSourceDb(state.detected.pasarguard_db);
  } else if (
    state.detected?.marzban_db
    && panel.supported_source_dbs.includes(state.detected.marzban_db)
  ) {
    selectSourceDb(state.detected.marzban_db);
  } else if (panel.supported_source_dbs.length === 1) {
    selectSourceDb(panel.supported_source_dbs[0]);
  } else {
    renderUploadSection();
  }
}

function selectSourceDb(db) {
  state.sourceDb = db;
  if (!dbNeedsPassword(db)) clearSourcePasswordState();
  document.querySelectorAll('#sourceDbGrid .db-card').forEach(c => {
    c.classList.toggle('selected', c.dataset.db === db);
  });
  updateSourceCredentialsVisibility();
  renderUploadSection();
  updateStepButtons();
}

async function renderTargetDbs() {
  const panel = state.selectedPanel;
  if (!panel || !state.sourceDb) return goStep(2);

  const h2 = document.querySelector('#step3 h2');
  const desc = document.querySelector('#step3 .desc');

  if (panel.id === 'marzban') {
    if (h2) h2.textContent = t('step3.marzbanH2');
    if (desc) desc.textContent = t('step3.marzbanDescAuto');
  } else {
    if (h2) h2.textContent = t('step3.h2');
    if (desc) desc.textContent = t('step3.descAuto');
  }

  renderDetectedTargetDb();

  const needsPg = needsPasarguardInstall();
  const installSection = document.getElementById('installPgSection');
  installSection?.classList.toggle('hidden', !needsPg);
  if (needsPg) {
    const title = document.getElementById('installPgMissingTitle');
    const desc = document.getElementById('installPgMissingDesc');
    const goBtn = document.getElementById('btnGoInstallTab');
    if (title) title.textContent = t('step3.pgMissing');
    if (desc) desc.textContent = t('step3.pgMissingDesc');
    if (goBtn) goBtn.textContent = t('needPg.goInstall');
  }

  updateTargetCredentialsVisibility();
  updateStepButtons();
}



async function recheckPasarguard() {
  const btn = document.getElementById('btnRecheckPg');
  if (btn) btn.disabled = true;
  await loadSystemCheck();
  if (state.selectedPanel) {
    await renderPanelPrereqs(state.selectedPanel.id);
  }
  if (state.currentStep === 3) {
    await renderTargetDbs();
  } else {
    updateStepButtons();
  }
  if (btn) btn.disabled = false;
}

function renderSummary() {
  const panel = state.selectedPanel;
  const lang = state.lang;
  const s = t('step4.summary');
  const names = { sqlite: 'SQLite', mysql: 'MySQL', mariadb: 'MariaDB', postgresql: 'PostgreSQL', timescaledb: 'TimescaleDB' };

  const linkLabel = t(`sub.${panel.subscription_mode}`);
  const analysis = state.bundleStatus?.analysis || state.uploadInfo?.analysis;
  let xuiSchemaRow = '';
  if (panel.id === '3x-ui' && analysis?.xui_schema) {
    const modern = !!(analysis.xui_schema_modern || analysis.xui_schema.modern);
    const schemaLabel = modern ? t('step6.xuiSchemaModern') : t('step6.xuiSchemaLegacy');
    xuiSchemaRow = `<div class="summary-row"><span class="summary-label">${s.xuiVersion || '3X-UI'}</span><span>${schemaLabel}</span></div>`;
  }

  document.getElementById('migrationSummary').innerHTML = `
    <div class="summary-row"><span class="summary-label">${s.source}</span><span>${panelLatinName(panel)}</span></div>
    <div class="summary-row"><span class="summary-label">${s.sourceDb}</span><span>${names[state.sourceDb] || '—'}</span></div>
    ${xuiSchemaRow}
    <div class="summary-row"><span class="summary-label">${panel.id === 'marzban' ? s.pgInstallDb : s.targetDb}</span><span>${names[state.targetDb] || '—'}</span></div>
    <div class="summary-row"><span class="summary-label">${s.links}</span><span>${linkLabel}</span></div>
    <div class="summary-row"><span class="summary-label">${s.backup}</span><span>${state.uploadInfo?.filename || state.bundleStatus?.mode === 'zip' ? t('upload.fullZip') : state.bundleStatus?.mode === 'separate' ? t('upload.separateFiles') : s.server}</span></div>`;

  document.getElementById('redirectOption').classList.toggle(
    'hidden',
    panel.id !== '3x-ui' && panel.id !== 'hiddify',
  );
  bindRedirectFormOnce();
  loadRedirectDefaults();

  const optBox = document.getElementById('migrateOptimizeOptions');
  const isMarzban = panel.id === 'marzban';
  // Soft-skip is global for every migrate panel; cert relocate + disable nodes stay Marzban-only.
  if (optBox) optBox.classList.remove('hidden');
  const relocateRow = document.getElementById('migrateRelocateCertsRow');
  if (relocateRow) relocateRow.classList.toggle('hidden', !isMarzban);
  const disableNodesRow = document.getElementById('migrateDisableNodesRow');
  if (disableNodesRow) disableNodesRow.classList.toggle('hidden', !isMarzban);
  {
    const lang = state.lang;
    const s4 = (I18N[lang] || I18N.fa).step4 || {};
    const title = document.getElementById('migrateOptimizeTitle');
    const lbl = document.getElementById('chkRelocateInboundCertsLabel');
    const hint = document.getElementById('chkRelocateInboundCertsHint');
    const skipLbl = document.getElementById('chkSkipBadUserRowsLabel');
    const skipHint = document.getElementById('chkSkipBadUserRowsHint');
    const disLbl = document.getElementById('chkMigrateDisableNodesLabel');
    const disHint = document.getElementById('chkMigrateDisableNodesHint');
    if (title) title.textContent = s4.optimizeTitle || '';
    if (lbl) lbl.textContent = s4.relocateInboundCerts || '';
    if (hint) hint.textContent = s4.relocateInboundCertsHint || '';
    if (skipLbl) skipLbl.textContent = s4.skipBadUserRows || '';
    if (skipHint) skipHint.textContent = s4.skipBadUserRowsHint || '';
    if (disLbl) disLbl.textContent = s4.disableNodes || '';
    if (disHint) disHint.textContent = s4.disableNodesHint || '';
    const redirLbl = document.getElementById('installRedirectLabel');
    const redirHint = document.getElementById('installRedirectHint');
    if (redirLbl) redirLbl.textContent = s4.redirect || '';
    if (redirHint) redirHint.textContent = s4.redirectHint || '';
    syncRedirectFormUi();
  }

  const warnEl = document.getElementById('finalWarnings');
  const warnings = tr(panel.warnings, lang);
  if (Array.isArray(warnings) && warnings.length) {
    warnEl.innerHTML = warnings.map(w => `<p class="warn-line">${statusIcon('warn')}<span>${w}</span></p>`).join('');
    warnEl.classList.remove('hidden');
  } else warnEl.classList.add('hidden');
}

async function startMigration() {
  const btn = document.getElementById('btnStep4');
  if (state._migrateStarting) return;
  state._migrateStarting = true;
  if (btn) btn.disabled = true;

  try {
    const v = await validateMigrationRequest();
    if (!v.ok) {
      showStepBlock(4, tr(v.errors[0], state.lang) || t('block.validationFailed'));
      return;
    }

    await goStep(5);
    const terminal = document.getElementById('logTerminal');
    terminal.textContent = '';
    if (typeof resetUiProgress === 'function') resetUiProgress('_migrateUiProgress');
    const fill = document.getElementById('progressFill');
    const text = document.getElementById('progressText');
    if (fill) fill.style.width = '0%';
    if (text) text.textContent = '0%';

    const body = buildMigrationBody();

    const res = await fetch('/api/migrate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data;
    try {
      data = await parseResponseJson(res);
    } catch (e) {
      // Still on step 5 — show clear message; job was not started without job_id
      showError(e.message);
      return;
    }
    if (!res.ok) {
      const d = data?.detail;
      let msg;
      if (d?.errors?.[0]) msg = tr(d.errors[0], state.lang);
      else if (d && typeof d === 'object' && (d.fa || d.en)) msg = tr(d, state.lang) || d.en || d.fa;
      else if (typeof d === 'string') msg = d;
      else msg = res.statusText;
      showError(typeof msg === 'string' ? msg : JSON.stringify(msg));
      return;
    }
    state.jobId = data.job_id;
    connectWebSocket(data.job_id);
  } catch (e) {
    showError(e.message);
  } finally {
    state._migrateStarting = false;
    // Re-enable only if we never left confirmation (validation failed)
    if (btn && state.currentStep === 4) btn.disabled = false;
  }
}

function connectWebSocket(jobId) {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/ws/migrate/${jobId}`);
  state._migrateWs = ws;
  let finished = false;
  const terminal = document.getElementById('logTerminal');

  const finishOnce = (ok, payload, errMsg) => {
    if (finished) return;
    finished = true;
    state._migrateWs = null;
    try {
      if (ok) void showSuccess(payload);
      else void showError(errMsg || payload?.error || 'Error', terminal?.textContent || '');
    } catch (e) {
      console.error('migrate finish handler failed:', e);
      void showError(e.message || 'Error', terminal?.textContent || '');
    }
  };

  ws.onmessage = (ev) => {
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch (e) {
      console.error('migrate ws bad json:', e);
      return;
    }
    if (msg.type === 'log') {
      terminal.textContent += msg.message + '\n';
      terminal.scrollTop = terminal.scrollHeight;
    }
    if (msg.type === 'status') {
      if (typeof applyUiProgress === 'function') {
        applyUiProgress(
          document.getElementById('progressFill'),
          document.getElementById('progressText'),
          msg.progress,
          '_migrateUiProgress',
        );
      } else {
        document.getElementById('progressFill').style.width = msg.progress + '%';
        document.getElementById('progressText').textContent = msg.progress + '%';
      }
      if (msg.message) document.getElementById('statusMsg').textContent = msg.message;
      maybePromptJobChoice(jobId, msg.pending_choice);
      // Safety net: terminal status without a following `done` frame.
      if (msg.status === 'success' && !msg.result?.error) finishOnce(true, msg.result);
      else if (msg.status === 'error' || msg.result?.error) {
        finishOnce(false, msg.result, msg.result?.error || msg.message || 'Error');
      }
    }
    if (msg.type === 'done') {
      if (msg.status === 'success' && !msg.result?.error) finishOnce(true, msg.result);
      else finishOnce(false, msg.result, msg.result?.error || msg.message || 'Error');
    }
  };
  ws.onerror = () => { if (!finished) pollStatus(jobId); };
  ws.onclose = () => { if (!finished) pollStatus(jobId); };
}

// Interactive question from the running job (e.g. which backup DB to restore).
function maybePromptJobChoice(jobId, pc, base = '/api/migrate') {
  if (!pc || !pc.key || state._choiceShown === `${jobId}:${pc.key}`) return;
  state._choiceShown = `${jobId}:${pc.key}`;
  const lang = state.lang || 'fa';
  const pick = (o) => (o && (o[lang] || o.en || o.fa)) || '';
  const overlay = document.createElement('div');
  overlay.style.cssText = 'position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.65);display:flex;align-items:center;justify-content:center;padding:16px';
  const box = document.createElement('div');
  box.dir = lang === 'fa' ? 'rtl' : 'ltr';
  box.style.cssText = 'max-width:460px;width:100%;background:var(--surface);border:1px solid var(--line-strong);border-radius:var(--radius);padding:20px;color:var(--fg);box-shadow:var(--pop-shadow);font-family:inherit';
  const h = document.createElement('div');
  h.textContent = pick(pc.title);
  h.style.cssText = 'font-weight:700;margin-bottom:14px;line-height:1.7';
  box.appendChild(h);
  (pc.options || []).forEach((o) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = pick(o.label) || o.value;
    b.style.cssText = 'display:block;width:100%;margin:8px 0;padding:12px;border-radius:var(--inner-radius);border:1.5px solid var(--brand-line);background:var(--brand-soft);color:var(--brand-fg);font-family:inherit;font-weight:600;font-size:15px;cursor:pointer';
    b.onclick = async () => {
      box.querySelectorAll('button').forEach((x) => { x.disabled = true; });
      try {
        await fetch(`${base}/${jobId}/choice`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ key: pc.key, value: o.value }),
        });
      } catch (e) { /* job falls back to default on timeout */ }
      overlay.remove();
    };
    box.appendChild(b);
  });
  overlay.appendChild(box);
  document.body.appendChild(overlay);
}

function stopMigrationPoll() {
  try { state._migrateWs?.close(); } catch (e) { /* ignore */ }
  state._migrateWs = null;
  if (state._migratePollInterval) {
    clearInterval(state._migratePollInterval);
    state._migratePollInterval = null;
  }
}
window.stopMigrationPoll = stopMigrationPoll;

async function pollStatus(jobId) {
  const terminal = document.getElementById('logTerminal');
  const cursor = { lastLen: 0 };
  if (terminal) terminal.textContent = '';
  if (state._migratePollInterval) clearInterval(state._migratePollInterval);
  const interval = setInterval(async () => {
    try {
      const res = await fetch(`/api/migrate/${jobId}?since=${cursor.lastLen}`);
      const data = await res.json();
      if (typeof applyUiProgress === 'function') {
        applyUiProgress(
          document.getElementById('progressFill'),
          document.getElementById('progressText'),
          data.progress,
          '_migrateUiProgress',
        );
      } else {
        document.getElementById('progressFill').style.width = data.progress + '%';
        document.getElementById('progressText').textContent = data.progress + '%';
      }
      if (data.message) document.getElementById('statusMsg').textContent = data.message;
      maybePromptJobChoice(jobId, data.pending_choice);
      appendMigrateLogs(terminal, data.logs, cursor, data);
      if (data.status === 'success' && !data.result?.error) {
        clearInterval(interval);
        state._migratePollInterval = null;
        void showSuccess(data.result);
      }
      if (data.status === 'error' || data.result?.error) {
        clearInterval(interval);
        state._migratePollInterval = null;
        const explain = data.result?.error_explain;
        const lang = state.lang || 'fa';
        const msg = explain
          ? ((lang === 'fa' ? explain.fa : lang === 'ru' ? explain.ru : explain.en)
            || explain.fa || explain.en || data.message)
          : (data.result?.error || data.message);
        const causes = explain
          ? (lang === 'fa' ? explain.causes_fa : lang === 'ru' ? (explain.causes_ru || explain.causes_en) : explain.causes_en)
            || explain.causes_fa || []
          : [];
        const causeText = causes.length
          ? `\n\n${causes.map((c) => `• ${c}`).join('\n')}`
          : '';
        const tech = explain?.detail || '';
        const errLogs = (data.logs || [])
          .filter((l) => /error|fail|denied|fatal|panic/i.test(String(l)))
          .slice(-40)
          .join('\n');
        void showError(`${msg}${causeText}`, tech || errLogs);
      }
    } catch (e) { /* retry */ }
  }, 1500);
  state._migratePollInterval = interval;
}

function appendMigrateLogs(terminal, logs, cursor, data) {
  if (!terminal || !Array.isArray(logs) || !logs.length) return;
  const start = Number.isInteger(data?.log_start) ? data.log_start : 0;
  const total = Number.isInteger(data?.log_total) ? data.log_total : start + logs.length;
  if (total <= cursor.lastLen) return;
  const skip = Math.max(0, cursor.lastLen - start);
  if (skip >= logs.length) {
    cursor.lastLen = total;
    return;
  }
  const chunk = logs.slice(skip).join('\n');
  const prefix = terminal.textContent ? '\n' : '';
  terminal.appendChild(document.createTextNode(prefix + chunk));
  cursor.lastLen = total;
  terminal.scrollTop = terminal.scrollHeight;
}

function transferTableLabel(tableId) {
  const key = `step6.transferTables.${tableId}`;
  const lbl = t(key);
  return lbl !== key ? lbl : tableId;
}

function fmtMsg(template, vars) {
  let s = template;
  Object.entries(vars).forEach(([k, v]) => {
    s = s.replace(new RegExp(`\\{${k}\\}`, 'g'), String(v));
  });
  return s;
}

function renderPostMigrateSection(result) {
  const section = document.getElementById('postMigrateSection');
  const tipEl = document.getElementById('groupBulkTip');
  const titleEl = document.getElementById('incompleteTransferTitle');
  const grid = document.getElementById('incompleteTransferGrid');
  if (!section || !tipEl || !grid) return;

  const panelId = state.selectedPanel?.id;
  const showGroupTip = panelId === 'marzban' || panelId === 'pasarguard';
  const report = result?.copy_report;
  const incomplete = report?.incomplete || [];
  const rowSkips = report?.row_skips || result?.skip_report || {};

  if (!showGroupTip && !incomplete.length && !Object.keys(rowSkips).length) {
    section.classList.add('hidden');
    return;
  }

  section.classList.remove('hidden');
  tipEl.textContent = showGroupTip ? t('step6.groupBulkTip') : '';
  tipEl.classList.toggle('hidden', !showGroupTip);

  if (!incomplete.length && !Object.keys(rowSkips).length) {
    titleEl.classList.add('hidden');
    grid.innerHTML = '';
    return;
  }

  titleEl.classList.remove('hidden');
  titleEl.textContent = t('step6.incompleteTitle');
  const incompleteHtml = incomplete.map((item) => {
    const name = transferTableLabel(item.table);
    const copied = fmtMsg(t('step6.incompleteCopied'), {
      copied: item.copied,
      source: item.source,
    });
    const missing = fmtMsg(t('step6.incompleteMissing'), { missing: item.missing });
    return `
      <div class="incomplete-transfer-card">
        <div class="itc-name">${name}</div>
        <div class="itc-stat">${copied}</div>
        <div class="itc-stat itc-missing">${missing}</div>
      </div>`;
  }).join('');
  const skipHtml = Object.entries(rowSkips).map(([table, info]) => {
    const name = transferTableLabel(table);
    const skipped = Number(info?.skipped || 0);
    if (!skipped) return '';
    const samples = (info?.samples || []).slice(0, 3).map((s) => {
      const who = s.username || s.id || '';
      const err = s.error || '';
      return `<div class="itc-stat">${who ? `${who}: ` : ''}${err}</div>`;
    }).join('');
    return `
      <div class="incomplete-transfer-card">
        <div class="itc-name">${name}</div>
        <div class="itc-stat itc-missing">${fmtMsg(t('step6.skippedRows'), { skipped })}</div>
        ${samples}
      </div>`;
  }).join('');
  grid.innerHTML = incompleteHtml + skipHtml;
}

async function showSuccess(result) {
  await goStep(6, { force: true });
  document.getElementById('resultSuccess').classList.remove('hidden');
  document.getElementById('resultError').classList.add('hidden');
  document.querySelector('#resultSuccess h2').textContent = t('step6.success');

  const dashRaw = result?.panel_dashboard_path
    || result?.dashboard_path
    || state.pasarguardEnvSummary?.panel_dashboard_path
    || state.systemCheck?.pasarguard_env?.panel_dashboard_path
    || state.panelAccess?.dashboard_path
    || '';
  const rootRaw = result?.panel_root_path
    || state.pasarguardEnvSummary?.panel_root_path
    || state.systemCheck?.pasarguard_env?.panel_root_path
    || '';
  let dash = (dashRaw && String(dashRaw).trim()) || '';
  if (!dash) {
    const root = (rootRaw && rootRaw !== '/' ? String(rootRaw).replace(/\/$/, '') : '');
    dash = root ? `${root}/dashboard/` : '/dashboard/';
  }
  if (!dash.startsWith('/')) dash = `/${dash}`;
  if (!dash.endsWith('/')) dash = `${dash}/`;
  dash = dash.replace(/\/{2,}/g, '/');
  const port = result?.panel_port || state.pasarguardEnvSummary?.panel_port || state.systemCheck?.pasarguard_env?.panel_port || '8000';
  const accessUrl = (typeof resolveLoginUrl === 'function')
    ? resolveLoginUrl(state.panelAccess || state.systemCheck?.panel_access)
    : (state.panelAccess?.login_url || state.systemCheck?.panel_access?.login_url || '');
  const hostFallback = (state.serverIp && String(state.serverIp).split(':')[0]) || '127.0.0.1';
  const panelUrl = result?.panel_url
    || accessUrl
    || `https://${hostFallback}:${port}${dash}`.replace(/([^:]\/)\/+/g, '$1');
  document.getElementById('panelLink').href = panelUrl;

  const mode = result?.subscription_mode || state.selectedPanel?.subscription_mode;
  // Redirect mode only claims "old links work" when pg-redirect actually installed.
  let msgKey = 'successChanged';
  if (mode === 'native') {
    msgKey = 'successLinks';
  } else if (mode === 'redirect' && result?.redirect_installed !== false) {
    msgKey = 'successRedirect';
  }
  document.getElementById('resultMessage').textContent = t(`step6.${msgKey}`);

  if (typeof renderTransferSummaryGrid === 'function') {
    const enriched = { ...(result || {}) };
    if (!enriched.transfer_summary && enriched.users_migrated != null) {
      enriched.transfer_summary = [
        { table: 'users', count: Number(enriched.users_migrated) || 0 },
      ];
    }
    renderTransferSummaryGrid(
      document.getElementById('migrateTransferGrid'),
      document.getElementById('migrateTransferTitle'),
      document.getElementById('migrateTransferSection'),
      enriched,
      'step6.transferTitle',
    );
  }

  const tipsEl = document.getElementById('resultPostSuccessTips');
  if (tipsEl) {
    const tips = [`<p class="warn-line">${statusIcon('warn')}<span>${t('step6.disableOldPanelTip')}</span></p>`];
    if (result?.nodes_disabled) {
      tips.push(`<p class="info-note">${t('step6.nodesDisabledNote')}</p>`);
    }
    const usageCleared = Number(result?.usage_rows_cleared || 0);
    if (usageCleared > 0 || Number(result?.usage_tables_truncated || 0) > 0) {
      const note = String(t('step6.usageTruncatedNote') || '')
        .replace('{rows}', usageCleared.toLocaleString());
      tips.push(`<p class="info-note">${statusIcon('warn')}<span>${note}</span></p>`);
    }
    const clears = result?.value_clears || result?.copy_report?.value_clears || [];
    if (Array.isArray(clears) && clears.length) {
      tips.push(`<p class="info-note">${statusIcon('warn')}<span>${t('step6.valueClearsNote')}: ${clears.length}</span></p>`);
    }
    if (state.selectedPanel?.id === 'hiddify' || result?.scope === 'users_redirect_only') {
      tips.push(`<p class="info-note">${statusIcon('warn')}<span>${t('step6.hiddifyScopeNote')}</span></p>`);
      const derived = Number(result?.trojan_password_derived_count || 0);
      if (derived > 0) {
        tips.push(
          `<p class="info-note">${statusIcon('warn')}<span>${String(t('step6.hiddifyTrojanDerived') || '').replace('{count}', String(derived))}</span></p>`,
        );
      }
    }
    tipsEl.innerHTML = tips.join('');
    tipsEl.classList.remove('hidden');
  }

  let details = '';
  // 3X-UI: show detected DB generation (modern vs legacy) on final confirm
  if (state.selectedPanel?.id === '3x-ui' || result?.xui_schema) {
    const modern = !!(result?.xui_schema_modern || result?.xui_schema === 'modern');
    const schemaLabel = modern ? t('step6.xuiSchemaModern') : t('step6.xuiSchemaLegacy');
    details += `<p class="status-inline">${statusIcon('ok')} <span>${schemaLabel}</span></p>`;
    details += `<p class="warn-line">${statusIcon('warn')}<span>${t('step6.xuiOldSubPortWarn')}</span></p>`;
    details += `<p class="warn-line">${statusIcon('warn')}<span>${t('step6.xuiTlsStripNote')}</span></p>`;
    const seeded = Number(result?.hosts_seeded || 0);
    if (seeded > 0) {
      details += `<p class="status-inline">${statusIcon('ok')} <span>${String(t('step6.xuiHostsSeeded') || '').replace('{count}', String(seeded))}</span></p>`;
    }
    if (result?.admin_skipped_reason === 'no-xui-admin-password') {
      details += `<p class="warn-line">${statusIcon('warn')}<span>${t('step6.xuiAdminSkipped')}</span></p>`;
    }
  }
  const warnings = result?.warnings;
  if (warnings) {
    const w = tr(warnings, state.lang);
    if (Array.isArray(w) && w.length) {
      details += '<ul>' + w.map(x => `<li class="warn-line">${statusIcon('warn')}<span>${x}</span></li>`).join('') + '</ul>';
    }
  }
  const panelBootWarn = result?.panel_boot_warning;
  if (panelBootWarn && typeof panelBootWarn === 'object') {
    const lang = state.lang || 'fa';
    const body = (lang === 'fa' ? panelBootWarn.fa : lang === 'ru' ? panelBootWarn.ru : panelBootWarn.en)
      || panelBootWarn.en || panelBootWarn.fa || '';
    const causes = (
      lang === 'fa' ? (panelBootWarn.causes_fa || [])
        : lang === 'ru' ? (panelBootWarn.causes_ru || panelBootWarn.causes_en || [])
          : (panelBootWarn.causes_en || panelBootWarn.causes_fa || [])
    );
    details += `<div class="warnings-box restore-panel-boot-warn"><h4>${escapeHtmlApp(t('restore.panelBootWarnTitle'))}</h4>`;
    details += `<p class="warn-line">${statusIcon('warn')}<span>${escapeHtmlApp(body)}</span></p>`;
    if (causes.length) {
      details += `<ul>${causes.map((c) => `<li>${escapeHtmlApp(c)}</li>`).join('')}</ul>`;
    }
    details += '</div>';
  }
  if (result?.redirect_installed) {
    details += `<p class="status-inline">${statusIcon('ok')} <span>${t('step6.redirectInstalled')}</span></p>`;
  }
  const selftestLines = tr(result?.redirect_selftest?.summary, state.lang);
  if (Array.isArray(selftestLines) && selftestLines.length) {
    const okIcon = statusIcon(result?.redirect_selftest?.ok ? 'ok' : 'warn');
    details += selftestLines
      .map((x) => `<p class="status-inline">${okIcon} <span>${escapeHtmlApp(x)}</span></p>`)
      .join('');
  }
  if (result?.certbot_ok) {
    details += `<p class="status-inline">${statusIcon('ok')} <span>${t('step6.certbotOk')}</span></p>`;
  } else if (result?.certbot_attempted) {
    details += `<p class="warn-line">${statusIcon('warn')}<span>${t('step6.certbotFailed')}</span></p>`;
    const guide = result?.certbot_manual_guide;
    const lines = tr(guide, state.lang);
    if (Array.isArray(lines) && lines.length) {
      details += `<h4 class="post-migrate-title">${t('step6.certbotManualTitle')}</h4><ul>`
        + lines.map(x => `<li>${x}</li>`).join('')
        + '</ul>';
    }
  }
  document.getElementById('resultDetails').innerHTML = details;
  renderOwnerGuideBox(result);
  renderRedirectVerifyBox(result);
  renderPostMigrateSection(result);
}

function resolveOwnerTempKeyCmd(result) {
  return (
    (result && result.owner_cmd)
    || state.installGuide?.owner_temp_key_cmd
    || 'pasarguard cli generate-temp-key'
  );
}

function renderOwnerGuideBox(result) {
  const box = document.getElementById('ownerGuideBox');
  if (!box) return;
  const show = !!(
    result?.show_owner_guide
    || state.selectedPanel?.id === 'hiddify'
  );
  if (!show) {
    box.classList.add('hidden');
    box.innerHTML = '';
    return;
  }
  const cmd = resolveOwnerTempKeyCmd(result);
  box.classList.remove('hidden');
  box.innerHTML = `
    <h3 class="post-migrate-title">${t('step6.ownerGuideTitle')}</h3>
    <p class="desc-sm">${t('step6.ownerGuideHint')}</p>
    <ol class="guide-steps owner-guide-steps">
      <li>${t('step6.ownerGuideStep1')}</li>
      <li>${t('step6.ownerGuideStep2')}</li>
      <li>${t('step6.ownerGuideStep3')}</li>
    </ol>
    <div class="install-cmd-row">
      <div class="install-cmd-box"><code id="postMigrateOwnerCmd">${escapeHtmlApp(cmd)}</code></div>
      <button type="button" class="btn btn-copy" id="btnCopyPostMigrateOwner">${t('step6.ownerGuideCopy')}</button>
    </div>`;
  document.getElementById('btnCopyPostMigrateOwner')?.addEventListener('click', () => {
    if (typeof copyText === 'function') copyText('postMigrateOwnerCmd');
    else copyTextToClipboard(cmd);
  });
}

function renderRedirectVerifyBox(result) {
  const box = document.getElementById('redirectVerifyBox');
  if (!box) return;
  const show = !!(
    result?.redirect_installed
    || result?.subscription_mode === 'redirect'
    || state.selectedPanel?.id === '3x-ui'
    || state.selectedPanel?.id === 'hiddify'
  );
  if (!show) {
    box.classList.add('hidden');
    box.innerHTML = '';
    return;
  }
  const redirPort = result?.redirect_port || (state.selectedPanel?.id === 'hiddify' ? 443 : 2096);
  const redirPath = String(result?.redirect_path || 'sub').replace(/^\/+|\/+$/g, '') || 'sub';
  const sampleOld = String(result?.redirect_sample_old || '').trim();
  const isHiddify = state.selectedPanel?.id === 'hiddify' || result?.summary?.panel === 'hiddify';
  const probePath = sampleOld
    || (isHiddify
      ? `/${redirPath}/YOUR_USER_UUID`
      : `/${redirPath}/YOUR_OLD_SUB_ID`);
  const extraPorts = Array.isArray(result?.redirect_extra_ports)
    ? result.redirect_extra_ports.filter((p) => Number(p) && Number(p) !== Number(redirPort))
    : [];
  const cmds = [
    'systemctl status pg-redirect --no-pager',
    `curl -kI https://127.0.0.1:${redirPort}/healthz`,
    `curl -I http://127.0.0.1:${redirPort}/healthz`,
    `curl -kI https://127.0.0.1:${redirPort}${probePath.startsWith('/') ? probePath : '/' + probePath}`,
  ];
  if (extraPorts.length) {
    cmds.push(`# also listening on: ${extraPorts.join(', ')}`);
  }
  const cmdText = cmds.join('\n');
  box.classList.remove('hidden');
  box.innerHTML = `
    <h3 class="post-migrate-title">${t('step6.redirectVerifyTitle')}</h3>
    <p class="desc-sm">${t('step6.redirectVerifyHint')}</p>
    <div class="install-cmd-box"><code id="redirectVerifyCmds">${escapeHtmlApp(cmdText)}</code></div>
    <button type="button" class="btn btn-copy redirect-verify-copy" id="btnCopyRedirectVerify">${t('step6.redirectVerifyCopyAll')}</button>`;
  document.getElementById('btnCopyRedirectVerify')?.addEventListener('click', () => {
    if (typeof copyText === 'function') copyText('redirectVerifyCmds');
    else copyTextToClipboard(cmdText);
  });
}

async function showError(msg, logs) {
  await goStep(6, { force: true });
  document.getElementById('resultError').classList.remove('hidden');
  document.getElementById('resultSuccess').classList.add('hidden');
  document.getElementById('errorMessage').textContent = msg;
  if (logs) document.getElementById('errorLog').textContent = logs;
  const tipsEl = document.getElementById('resultPostSuccessTips');
  if (tipsEl) {
    tipsEl.classList.add('hidden');
    tipsEl.innerHTML = '';
  }
}

function setupUpload() {
  document.getElementById('uploadModeZip')?.addEventListener('click', () => setUploadMode('zip'));
  document.getElementById('uploadModeSeparate')?.addEventListener('click', () => setUploadMode('separate'));

  bindZipUploadZone();
}

/** POST FormData with real upload % (fetch cannot report upload progress). */
function uploadFormWithProgress(url, formData, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    xhr.upload.onprogress = (e) => {
      if (!onProgress) return;
      if (e.lengthComputable && e.total > 0) {
        onProgress(Math.min(99, Math.round((e.loaded / e.total) * 100)));
      } else {
        onProgress(null);
      }
    };
    xhr.onload = () => {
      let data = null;
      try {
        data = JSON.parse(xhr.responseText || 'null');
      } catch (_) {
        data = null;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        onProgress?.(100);
        resolve(data || {});
        return;
      }
      let detail = (data && (data.detail || data.message)) || xhr.statusText || 'upload failed';
      if (Array.isArray(detail)) detail = detail.map((x) => x.msg || JSON.stringify(x)).join('; ');
      reject(new Error(typeof detail === 'string' ? detail : JSON.stringify(detail)));
    };
    xhr.onerror = () => reject(new Error(t('uploadErr') || 'Network error'));
    xhr.send(formData);
  });
}

function escapeHtmlApp(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function renderUploadSuccessHtml({ ok = true, message, fileName = '', replaceId }) {
  const tone = ok ? 'ok' : 'warn';
  const file = fileName
    ? `<span class="upload-status-file">(${escapeHtmlApp(fileName)})</span>`
    : '';
  const replace = replaceId
    ? `<button type="button" class="link upload-replace-btn" id="${replaceId}">${t('uploadReplace')}</button>`
    : '';
  return `<span class="status-inline">${statusIcon(tone)}<span class="upload-status-msg">${message}</span></span>${file}${replace}`;
}

function applyUploadSuccessStatus(statusEl, opts) {
  if (!statusEl) return;
  statusEl.classList.remove('hidden', 'is-warn', 'is-error', 'is-ok');
  if (opts.error) statusEl.classList.add('is-error');
  else if (opts.ok) statusEl.classList.add('is-ok');
  else statusEl.classList.add('is-warn');
  statusEl.style.background = '';
  statusEl.style.color = '';
  statusEl.innerHTML = renderUploadSuccessHtml(opts);
  if (opts.replaceId && opts.onReplace) {
    const btn = document.getElementById(opts.replaceId);
    if (btn) btn.onclick = (e) => { e.preventDefault(); opts.onReplace(); };
  }
}

function setUploadProgressUi(ids, { phase, pct = 0, message = '', fileName = '' } = {}) {
  const zone = document.getElementById(ids.zone);
  const panel = document.getElementById(ids.panel);
  const fill = document.getElementById(ids.fill);
  const pctEl = document.getElementById(ids.pct);
  const msgEl = document.getElementById(ids.msg);
  const status = document.getElementById(ids.status);

  if (phase === 'uploading') {
    zone?.classList.add('hidden');
    panel?.classList.remove('hidden');
    status?.classList.add('hidden');
    if (fill) fill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
    if (pctEl) pctEl.textContent = pct == null ? '…' : `${pct}%`;
    if (msgEl) msgEl.textContent = message || t('uploadProgress');
    return;
  }

  panel?.classList.add('hidden');
  if (fill) fill.style.width = '0%';
  if (pctEl) pctEl.textContent = '0%';

  if (phase === 'success') {
    zone?.classList.add('hidden');
    applyUploadSuccessStatus(status, {
      ok: true,
      message: t('uploadSuccess'),
      fileName,
      replaceId: ids.replaceBtn,
      onReplace: ids.onReplace,
    });
    return;
  }

  if (phase === 'error') {
    zone?.classList.remove('hidden');
    if (status) {
      applyUploadSuccessStatus(status, {
        ok: false,
        error: true,
        message: `${t('uploadErr')}: ${escapeHtmlApp(message)}`,
      });
      // message already escaped in text content path — use plain for error helper
      status.innerHTML = `<span class="status-inline">${statusIcon(false)}<span class="upload-status-msg">${t('uploadErr')}: ${escapeHtmlApp(message)}</span></span>`;
      status.classList.remove('is-ok', 'is-warn');
      status.classList.add('is-error');
    }
    return;
  }

  // idle
  zone?.classList.remove('hidden');
  if (status) {
    status.classList.add('hidden');
    status.innerHTML = '';
  }
}

function primaryUploadSlot() {
  return state.uploadPrimarySlot || 'bundle_zip';
}

function bindZipUploadZone() {
  const zone = document.getElementById('uploadZone');
  const input = document.getElementById('fileInputZip');
  const link = document.getElementById('uploadSelectText');
  if (!zone || !input) return;

  const slot = () => primaryUploadSlot();
  zone.onclick = () => input.click();
  if (link) {
    link.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      input.click();
    };
  }
  input.multiple = slot() === 'bundle_zip';
  input.onchange = () => {
    if (input.files.length) uploadPrimaryFiles(slot(), Array.from(input.files));
    input.value = '';
  };

  zone.ondragover = (e) => { e.preventDefault(); zone.classList.add('dragover'); };
  zone.ondragleave = () => zone.classList.remove('dragover');
  zone.ondrop = (e) => {
    e.preventDefault();
    zone.classList.remove('dragover');
    if (e.dataTransfer.files.length) uploadPrimaryFiles(slot(), Array.from(e.dataTransfer.files));
  };
}

/** Several files or a split-part name (backup_part_aa.zip, x-1-3.zip …) → server assembles. */
function uploadPrimaryFiles(slot, files) {
  if (!files.length) return;
  const isPart = typeof looksLikeBackupPartName === 'function' && looksLikeBackupPartName(files[0].name);
  if (slot === 'bundle_zip' && (files.length > 1 || isPart)) {
    return uploadSlotFile(slot, files[0], files);
  }
  return uploadSlotFile(slot, files[0]);
}

/** Why the uploaded backup zip is unusable (localized), or ''. */
function bundleZipProblem() {
  const bs = state.bundleStatus;
  if (!bs || bs.complete) return '';
  const msg = tr(bs.zip_error || state.uploadInfo?.error_i18n, state.lang);
  return typeof msg === 'string' ? msg : '';
}

function setUploadMode(mode) {
  state.uploadMode = mode;
  document.querySelectorAll('.upload-mode-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.mode === mode);
  });
  document.getElementById('uploadZipPanel')?.classList.toggle('hidden', mode !== 'zip');
  document.getElementById('uploadSeparatePanel')?.classList.toggle('hidden', mode !== 'separate');
}

async function renderUploadSection() {
  const panel = state.selectedPanel;
  const section = document.getElementById('uploadSection');
  const notNeeded = document.getElementById('uploadNotNeeded');
  if (!panel || !section) return;

  const params = new URLSearchParams({
    panel_id: panel.id,
    source_db: state.sourceDb || '',
    marzban_mode: 'fresh',
  });
  try {
    const res = await fetch(`/api/upload-requirements?${params}`);
    state.uploadRequirements = await res.json();
  } catch (e) {
    state.uploadRequirements = { upload_mode: 'none', slots: [] };
  }

  const reqs = state.uploadRequirements;
  const uploadWarnClear = document.getElementById('uploadPanelWarn');
  if (reqs.upload_mode === 'none') {
    section.classList.add('hidden');
    notNeeded?.classList.remove('hidden');
    if (notNeeded) notNeeded.textContent = tr(reqs.reason, state.lang);
    if (uploadWarnClear) {
      uploadWarnClear.classList.add('hidden');
      uploadWarnClear.innerHTML = '';
    }
    state.bundleStatus = { complete: true, ok: true };
    updateStepButtons();
    return;
  }

  section.classList.remove('hidden');
  notNeeded?.classList.add('hidden');
  document.getElementById('uploadSectionTitle').textContent = t('step2.uploadH3');
  const uploadDesc = tr(reqs.reason, state.lang) || t('step2.uploadDesc');
  document.getElementById('uploadSectionDesc').textContent = uploadDesc;
  renderUploadResourceCard();

  const uploadWarn = document.getElementById('uploadPanelWarn');
  if (uploadWarn) {
    if (panel.id === '3x-ui') {
      uploadWarn.classList.remove('hidden');
      uploadWarn.innerHTML = `<p class="warn-line">${statusIcon('warn')}<span>${t('step2.xuiCertWarn')}</span></p>`;
    } else {
      uploadWarn.classList.add('hidden');
      uploadWarn.innerHTML = '';
    }
  }

  document.getElementById('uploadDragText').textContent = t('step2.uploadDrag');
  document.getElementById('uploadSelectText').textContent = t('step2.uploadSelect');
  document.getElementById('uploadModeZip').textContent = t('upload.modeZip');
  document.getElementById('uploadModeSeparate').textContent = t('upload.modeSeparate');

  const isXuiDbOnly = panel.id === '3x-ui';
  const isHiddifyJsonOnly = panel.id === 'hiddify';
  const isSingleFileUpload = isXuiDbOnly || isHiddifyJsonOnly;
  const modeTabs = document.getElementById('uploadModeTabs');
  const zipInput = document.getElementById('fileInputZip');
  if (isSingleFileUpload) {
    state.uploadPrimarySlot = 'database';
    state.uploadMode = 'zip'; // reuse single dropzone panel
    modeTabs?.classList.add('hidden');
    document.getElementById('uploadZipPanel')?.classList.remove('hidden');
    document.getElementById('uploadSeparatePanel')?.classList.add('hidden');
    if (zipInput) {
      zipInput.accept = isHiddifyJsonOnly ? '.json,application/json' : '.db,.sqlite3';
    }
  } else {
    state.uploadPrimarySlot = 'bundle_zip';
    modeTabs?.classList.remove('hidden');
    if (zipInput) zipInput.accept = '.zip,.tar.gz,.tgz,.gz,.tar';
    setUploadMode(state.uploadMode);
  }
  bindZipUploadZone();

  const slotsEl = document.getElementById('uploadSlots');
  if (slotsEl) {
    const separateSlots = isSingleFileUpload
      ? []
      : (reqs.slots || []).filter(s => s.id !== 'bundle_zip');
    slotsEl.innerHTML = separateSlots.map(s => {
      const accept = (s.accept || ['.zip']).join(',');
      const reqLabel = s.required ? t('upload.required') : t('upload.optional');
      const st = (state.bundleStatus?.slots || []).find(x => x.id === s.id);
      const done = statusIcon(st?.ok ? 'ok' : (s.required ? 'wait' : 'empty'));
      return `
        <div class="upload-slot ${st?.ok ? 'done' : ''}" data-slot="${s.id}">
          <div class="upload-slot-head">
            <span class="upload-slot-icon">${done}</span>
            <div>
              <strong>${tr(s.label, state.lang)}</strong>
              <span class="upload-slot-badge">${reqLabel}</span>
              <p class="check-detail">${tr(s.hint, state.lang)}</p>
            </div>
          </div>
          <div class="upload-slot-zone" data-slot="${s.id}">
            <input type="file" id="slot-${s.id}" accept="${accept}" hidden>
            <button type="button" class="btn btn-secondary btn-sm slot-browse-btn" data-slot="${s.id}">${t('upload.browse')}</button>
            <span class="upload-slot-file">${st?.filename || ''}</span>
          </div>
        </div>`;
    }).join('');

    separateSlots.forEach(s => {
      const inp = document.getElementById(`slot-${s.id}`);
      const btn = slotsEl.querySelector(`.slot-browse-btn[data-slot="${s.id}"]`);
      if (btn && inp) {
        btn.onclick = (e) => {
          e.preventDefault();
          inp.click();
        };
      }
      if (inp) {
        inp.onchange = () => {
          if (inp.files.length) uploadSlotFile(s.id, inp.files[0]);
          inp.value = '';
        };
      }
    });
  }
  updateStepButtons();
}

async function uploadSlotFile(slot, file, parts = null) {
  const status = document.getElementById('uploadStatus');
  // Primary dropzone (zip OR single 3X-UI db) uses the same progress UI
  const isPrimaryZone = slot === 'bundle_zip' || slot === primaryUploadSlot();
  const progressIds = {
    zone: 'uploadZone',
    panel: 'uploadZipProgress',
    fill: 'uploadZipProgressFill',
    pct: 'uploadZipProgressPct',
    msg: 'uploadZipProgressMsg',
    status: 'uploadStatus',
    replaceBtn: 'uploadZipReplaceBtn',
    onReplace: () => {
      setUploadProgressUi(progressIds, { phase: 'idle' });
      document.getElementById('fileInputZip')?.click();
    },
  };

  const progressLabel = parts && parts.length > 1
    ? `${file.name} +${parts.length - 1}`
    : file.name;
  if (isPrimaryZone) {
    setUploadProgressUi(progressIds, {
      phase: 'uploading',
      pct: 0,
      message: `${t('uploadProgress')} (${progressLabel})`,
    });
  } else {
    status.classList.remove('hidden');
    status.textContent = `${t('uploading')} ${file.name}...`;
  }

  const form = new FormData();
  if (parts) parts.forEach(f => form.append('files', f));
  else form.append('file', file);
  form.append('slot', slot);
  if (state.uploadBundleId) form.append('bundle_id', state.uploadBundleId);
  if (state.selectedPanel) form.append('panel_id', state.selectedPanel.id);
  if (state.sourceDb) form.append('source_db', state.sourceDb);
  form.append('marzban_mode', 'fresh');
  if (largeUploadOverrideEnabled()) form.append('allow_large_upload', '1');

  try {
    const data = await uploadFormWithProgress(parts ? '/api/upload-parts' : '/api/upload', form, (pct) => {
      if (!isPrimaryZone) return;
      setUploadProgressUi(progressIds, {
        phase: 'uploading',
        pct: pct == null ? 0 : pct,
        message: `${t('uploadProgress')} (${progressLabel})`,
      });
    });
    state.uploadBundleId = data.bundle_id;
    state.bundleStatus = data.bundle_status;
    state.uploadInfo = data.slot_meta;

    const bs = data.bundle_status || {};
    const ok = !!bs.complete;

    applyBundleAnalysis(bs);
    renderUploadSection();
    renderBundleStatus(bs);

    if (isPrimaryZone) {
      document.getElementById('uploadZone')?.classList.add('hidden');
      document.getElementById('uploadZipProgress')?.classList.add('hidden');
      const problem = ok ? '' : bundleZipProblem();
      applyUploadSuccessStatus(status, {
        ok,
        error: !!problem,
        message: ok ? t('upload.allReady') : (problem ? escapeHtmlApp(problem) : t('uploadSuccess')),
        fileName: data.merged_filename || progressLabel,
        replaceId: 'uploadZipReplaceBtn',
        onReplace: progressIds.onReplace,
      });
    } else {
      applyUploadSuccessStatus(status, {
        ok,
        message: `${escapeHtmlApp(file.name)} ${t('uploaded')}`,
      });
    }

    if (state.selectedPanel) await renderPanelPrereqs(state.selectedPanel.id);
    updateStepButtons();
  } catch (e) {
    if (isPrimaryZone) {
      setUploadProgressUi(progressIds, { phase: 'error', message: e.message });
    } else {
      status.innerHTML = `<span class="status-inline">${statusIcon(false)} <span>${t('uploadErr')}: ${escapeHtmlApp(e.message)}</span></span>`;
      status.style.background = 'var(--error-bg)';
      status.style.color = 'var(--error)';
    }
  }
}

function applyBundleAnalysis(bs) {
  const a = bs?.analysis;
  if (!a) return;
  if (state.selectedPanel?.id === 'marzban') {
    const clamped = clampMarzbanSourceDb(a.detected_source_db, a);
    if (clamped) {
      state.sourceDb = clamped;
      if (clamped === 'sqlite') clearSourcePasswordState();
    }
    renderMarzbanDetectedSource();
    updateSourceCredentialsVisibility();
  } else if (a.detected_source_db === 'sqlite') {
    state.sourceDb = 'sqlite';
    clearSourcePasswordState();
    if (state.selectedPanel?.id === 'hiddify') {
      updateSourceCredentialsVisibility();
    } else if (document.querySelector('#sourceDbGrid .db-card')) {
      selectSourceDb('sqlite');
    }
  } else if (state.selectedPanel?.id === 'hiddify') {
    state.sourceDb = a.detected_source_db || 'mysql';
    updateSourceCredentialsVisibility();
  } else if (a.detected_source_db && document.querySelector('#sourceDbGrid .db-card')) {
    selectSourceDb(a.detected_source_db);
  }
  updateSourceCredentialsVisibility();
}

function renderBundleStatus(bs) {
  const el = document.getElementById('uploadBundleStatus');
  if (!el) return;
  // Slot checklist boxes removed — uploadStatus already shows success/waiting.
  el.innerHTML = '';
  el.classList.add('hidden');
}

async function uploadFile(file) {
  return uploadSlotFile('bundle_zip', file);
}

