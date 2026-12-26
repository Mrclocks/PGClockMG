/* Start screen, one-step automatic flow, database switch, and the watcher every job shares. */

Object.assign(state, {
  smart: null, // {uploadId, filename, analysis} | {live} : the wizard found out everything itself
  job: null, // {kind, id} while the progress of a job is on screen
  jobKind: 'restore', // restore | database : which texts the progress/result screens use
  activeJob: null, // job still running on the server while the start screen is open
  installedPanels: [],
  incompleteOperation: null,
  dbSwitch: null,
  dbSwitchTarget: null,
});

const JOB_URLS = {
  migrate: '/api/migrate',
  restore: '/api/pasarguard/restore',
  database: '/api/pasarguard/database',
};
const JOB_KEY = 'pgclockmg-job';

/* ---------- start screen ---------- */

function applyHomeI18n() {
  const texts = {
    welcomeH2: 'welcome.h2', welcomeDesc: 'welcome.desc', welcomeNote: 'welcome.note',
    homeDropTitle: 'home.dropTitle', homeDropText: 'home.dropText', homeDropTypes: 'home.dropTypes',
    homeOr: 'home.or',
    homeMigrate: 'home.migrate', homeMigrateDesc: 'home.migrateDesc',
    homeRestore: 'home.restore', homeRestoreDesc: 'home.restoreDesc',
    homeDatabase: 'home.database', homeDatabaseDesc: 'home.databaseDesc',
    homeGuide: 'home.guide', homeGuideDesc: 'home.guideDesc',
    databaseH2: 'database.h2', databaseDesc: 'database.desc', databaseGuiLabel: 'database.gui',
    databaseGuiHint: 'database.guiHint', databaseNote: 'database.note',
    btnDatabaseBack: 'restore.back', btnDatabaseStart: 'database.start',
    btnStep4Manual: 'smart.manual', btnErrorHome: 'job.home', btnRestoreDoneHome: 'job.home', btnSuccessHome: 'job.home',
  };
  Object.entries(texts).forEach(([id, key]) => {
    const el = document.getElementById(id);
    if (el) el.textContent = t(key);
  });
  renderInstalledPanels();
  renderHomeBanner();
  if (state.phase === 'database') renderDatabaseChoices();
}

function refreshHome() {
  renderInstalledPanels();
  renderHomeBanner();
}

/** Panels found on this server can be moved without an upload. */
function renderInstalledPanels() {
  const box = document.getElementById('homeInstalled');
  if (!box) return;
  const rows = state.installedPanels
    .map((item) => ({ ...item, panel: state.panels.find((p) => p.id === item.id) }))
    .filter((item) => item.panel);
  box.classList.toggle('hidden', !rows.length);
  box.innerHTML = rows.map((item) => `
    <button type="button" class="choice-card choice-card-lg" data-live="${item.id}">
      <span class="choice-icon icon-tone-purple" aria-hidden="true">${icon('server')}</span>
      <span class="choice-copy">
        <strong>${escapeHtml(fmtMsg(t('home.live'), { panel: panelLatinName(item.panel) }))}</strong>
        <span>${escapeHtml(t('home.liveDesc'))}</span>
      </span>
      <svg class="choice-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg>
    </button>`).join('');
  box.querySelectorAll('[data-live]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const live = state.installedPanels.find((p) => p.id === btn.dataset.live);
      state.smart = { live };
      startWizardGoal('smart');
    });
  });
}

/** A job that still runs, or one that was cut off, is the first thing to know. */
function renderHomeBanner() {
  const el = document.getElementById('welcomeIncompleteOp');
  if (!el) return;
  const info = state.incompleteOperation;
  el.classList.toggle('hidden', !state.activeJob && !info);
  if (state.activeJob) {
    el.innerHTML = `<span class="status-inline">${statusIcon('wait')}<span>${escapeHtml(t('job.stillRunning'))}</span></span>
      <button type="button" class="btn btn-primary btn-sm" id="btnShowRunning">${escapeHtml(t('job.show'))}</button>`;
    document.getElementById('btnShowRunning').onclick = () => resumeJob(state.activeJob);
    return;
  }
  if (!info) return;
  const path = info.pre_restore_path || info.pre_restore_backup_id || '';
  const text = info.recovering ? t('job.recovering')
    : fmtMsg(t('welcome.incompleteOp'), { path: path ? fmtMsg(t('welcome.incompleteOpPath'), { path }) : '' });
  el.innerHTML = `<span class="status-inline">${statusIcon(info.recovering ? 'wait' : 'warn')}<span>${escapeHtml(text)}</span></span>`;
}

function bindHomeDrop() {
  const zone = document.getElementById('homeDrop');
  const input = document.getElementById('homeFile');
  if (!zone || zone.dataset.ready) return;
  zone.dataset.ready = '1';
  zone.addEventListener('click', () => input.click());
  zone.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    e.preventDefault();
    input.click();
  });
  zone.addEventListener('dragover', (e) => { e.preventDefault(); zone.classList.add('dragover'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('dragover'));
  zone.addEventListener('drop', (e) => {
    e.preventDefault();
    zone.classList.remove('dragover');
    homeUpload(e.dataTransfer.files);
  });
  input.addEventListener('change', () => {
    homeUpload(input.files);
    input.value = '';
  });
}

const HOME_PROGRESS = {
  zone: 'homeDrop', panel: 'homeProgress', fill: 'homeProgressFill', pct: 'homeProgressPct',
  msg: 'homeProgressMsg', status: 'homeStatus',
};

/** One upload, whatever it is; the server says what the file holds. */
async function homeUpload(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const parts = files.length > 1 || looksLikeBackupPartName(files[0].name);
  const name = files.length > 1 ? `${files[0].name} +${files.length - 1}` : files[0].name;
  const show = (pct) => setUploadProgressUi(HOME_PROGRESS, {
    phase: 'uploading', pct: pct ?? 0, message: pct === 99 || pct === 100 ? t('home.reading') : `${t('uploadProgress')} (${name})`,
  });
  show(0);
  const form = new FormData();
  files.forEach((f) => form.append(parts ? 'files' : 'file', f));
  if (largeUploadOverrideEnabled()) form.append('allow_large_upload', '1');
  try {
    let data = await uploadFormWithProgress(parts ? '/api/upload-parts' : '/api/upload', form, show);
    if (!data?.upload_id) throw new Error(t('uploadErr'));
    if (data.needs_password) data = await unlockUpload(data);
    setUploadProgressUi(HOME_PROGRESS, { phase: 'idle' });
    state.smart = {
      uploadId: data.upload_id, filename: data.merged_filename || data.filename || name, analysis: data.analysis || {},
    };
    await startWizardGoal('smart');
  } catch (e) {
    setUploadProgressUi(HOME_PROGRESS, { phase: 'error', message: e.message });
  }
}

/** A backup that was sent with a password opens here, without a second upload. */
async function unlockUpload(data) {
  let body = t('unlock.body');
  for (;;) {
    const password = await askPassword({ title: t('unlock.title'), body });
    if (password === null) throw new Error(t('unlock.cancelled'));
    try {
      return await postJson(`/api/upload/${data.upload_id}/unlock`, { password });
    } catch (e) {
      if (e.message !== 'wrong_password') throw e;
      body = t('unlock.wrong');
    }
  }
}

/** Backups the backup panel keeps on this server need no upload. */
async function renderLocalBackups() {
  const box = document.getElementById('restoreLocal');
  let items = [];
  try {
    items = (await fetchJson('/api/local-backups')).items;
  } catch (_) { /* the upload still works */ }
  box.classList.toggle('hidden', !items.length);
  box.innerHTML = `<p class="section-title">${escapeHtml(t('local.title'))}</p>` + items.map((b) => `
    <button type="button" class="choice-card choice-card-lg" data-backup="${escapeHtml(b.id)}">
      <span class="choice-icon icon-tone-blue" aria-hidden="true">${icon('disk')}</span>
      <span class="choice-copy">
        <strong dir="auto">${escapeHtml(new Date(b.mtime).toLocaleString({ fa: 'fa-IR', ru: 'ru-RU' }[state.lang] || 'en-GB', { dateStyle: 'medium', timeStyle: 'short' }))}</strong>
        <span>${escapeHtml([dbLabel(b.db_type), b.users == null ? '' : fmtMsg(t('local.users'), { n: b.users.toLocaleString(state.lang === 'fa' ? 'fa-IR' : 'en-US') }), formatBytesShort(b.size_bytes), b.tested ? t('local.tested') : ''].filter(Boolean).join(' · '))}</span>
      </span>
    </button>`).join('');
  box.querySelectorAll('[data-backup]').forEach((btn) => btn.addEventListener('click', () => useLocalBackup(btn.dataset.backup)));
}

async function useLocalBackup(id) {
  showPhase('restore');
  try {
    const data = await postJson(`/api/local-backups/${encodeURIComponent(id)}/use`, {});
    await openRestoreBackup(data.upload_id, data.filename, t('local.chosen'));
  } catch (e) {
    applyUploadSuccessStatus(document.getElementById('restoreUploadStatus'), { ok: false, message: escapeHtml(e.message), fileName: id });
  }
}

/** The backup panel opens the wizard with ``#restore=<id>``. */
function openLinkedBackup() {
  const id = decodeURIComponent((window.location.hash.match(/^#restore=(.+)$/) || [])[1] || '');
  if (!id) return false;
  history.replaceState(null, '', window.location.pathname);
  startWizardGoal('restore');
  useLocalBackup(id);
  return true;
}

/* ---------- one-step flow ---------- */

function smartNotice(message) {
  const status = document.getElementById('homeStatus');
  showPhase('welcome');
  applyUploadSuccessStatus(status, { ok: false, message: escapeHtml(message), fileName: state.smart?.filename || '' });
  status.insertAdjacentHTML('beforeend', `<button type="button" class="btn btn-secondary btn-sm" id="btnSmartManual">${escapeHtml(t('smart.manual'))}</button>`);
  document.getElementById('btnSmartManual').onclick = () => startManualMigration({ keepUpload: true });
}

/** Go straight to the last confirmation; the steps show only when something is unknown. */
async function openSmart() {
  const smart = state.smart;
  if (!smart) return showPhase('welcome');
  const analysis = smart.analysis || {};
  const panelId = smart.live?.id || analysis.panel_hint;
  if (panelId === 'pasarguard') {
    showPhase('restore');
    try {
      await openRestoreBackup(smart.uploadId, smart.filename);
    } catch (e) {
      smartNotice(e.message);
    }
    return;
  }
  const panel = state.panels.find((p) => p.id === panelId && p.enabled !== false);
  if (!panel) return smartNotice(t('smart.unknown'));
  const missing = (analysis.missing || []).map((m) => tr(m, state.lang)).filter(Boolean);
  if (smart.uploadId && !analysis.backup_ok) {
    return smartNotice(missing[0] || t('smart.unusable'));
  }
  useUpload(smart);
  state.selectedPanel = panel;
  state.sourceDb = smart.live?.engine || analysis.detected_source_db || null;
  state.targetDb = getDetectedTargetDb();
  if (!state.sourceDb || !state.targetDb) return smartNotice(t('smart.unknown'));
  await goStep(4, { force: true });
}

function useUpload(smart) {
  state.uploadId = smart?.uploadId || null;
  state.uploadBundleId = null;
  state.uploadInfo = smart?.uploadId ? { filename: smart.filename, analysis: smart.analysis } : null;
  state.bundleStatus = smart?.uploadId ? { complete: !!smart.analysis?.backup_ok, ok: true, analysis: smart.analysis } : null;
}

/** The numbered steps, for whoever wants to choose everything. */
function startManualMigration({ keepUpload = false } = {}) {
  useUpload(keepUpload ? state.smart : null);
  const known = keepUpload ? (state.selectedPanel?.id || state.smart?.analysis?.panel_hint) : null;
  state.smart = null;
  state.selectedPanel = null;
  state.sourceDb = null;
  state.prereqData = null;
  state.currentStep = 0;
  ['panelInstallNotes', 'panelPrereqs', 'panelWarnings', 'uploadStatus'].forEach((id) => document.getElementById(id)?.classList.add('hidden'));
  document.getElementById('uploadZone')?.classList.remove('hidden');
  goStep(1, { force: true });
  if (known) selectPanel(known);
}

function backFromConfirm() {
  if (state.smart) showPhase('welcome');
  else goStep(3);
}

/* ---------- change the database of this server ---------- */

async function renderDatabasePhase() {
  state.dbSwitchTarget = null;
  renderDatabaseChoices();
  try {
    state.dbSwitch = await fetchJson('/api/pasarguard/database');
  } catch (e) {
    state.dbSwitch = { available: false, reason: 'compose', detail: e.message, targets: [] };
  }
  renderDatabaseChoices();
}

function renderDatabaseChoices() {
  const info = state.dbSwitch;
  const grid = document.getElementById('databaseGrid');
  const block = document.getElementById('databaseBlock');
  if (!grid || !block) return;
  document.getElementById('databaseCurrent').textContent = info?.current
    ? fmtMsg(t('database.current'), { db: dbLabel(info.current) }) : t('restore.analyzing');
  document.getElementById('databaseCurrent').classList.toggle('hidden', !!info && !info.current);
  grid.innerHTML = (info?.targets || []).map((db) => `
    <button type="button" class="db-card${db === state.dbSwitchTarget ? ' selected' : ''}" data-db="${db}" aria-pressed="${db === state.dbSwitchTarget}">
      <strong dir="ltr">${dbLabel(db)}</strong>
      ${db === 'timescaledb' ? `<span class="db-badge">${escapeHtml(t('dbRecommended'))}</span>` : ''}
    </button>`).join('');
  grid.querySelectorAll('[data-db]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.dbSwitchTarget = btn.dataset.db;
      renderDatabaseChoices();
    });
  });
  const blocked = !!info && !info.available;
  block.classList.toggle('hidden', !blocked);
  block.textContent = blocked ? `${t(`database.blocked.${info.reason}`)}${info.detail ? ` (${info.detail})` : ''}` : '';
  document.getElementById('databaseOptions').classList.toggle('hidden', blocked || !info || state.dbSwitchTarget === 'sqlite');
  document.getElementById('databaseNote').classList.toggle('hidden', blocked);
  document.getElementById('btnDatabaseStart').disabled = blocked || !state.dbSwitchTarget;
}

async function startDatabaseSwitch() {
  const target = state.dbSwitchTarget;
  if (!target) return;
  const ok = await showAppModal({
    title: t('database.h2'),
    body: fmtMsg(t('database.confirm'), { from: dbLabel(state.dbSwitch.current), to: dbLabel(target) }),
    okText: t('database.start'), showCancel: true,
  });
  if (!ok) return;
  showJobRunning('database');
  try {
    const data = await postJson('/api/pasarguard/database', {
      target_db: target, confirmed: true, admin_gui: document.getElementById('chkDatabaseGui').checked,
    });
    watchRestoreJob('database', data.job_id);
  } catch (e) {
    showRestoreError({ fa: e.message, en: e.message, ru: e.message, detail: e.message });
  }
}

async function postJson(url, body) {
  const res = await fetch(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  const data = await parseResponseJson(res);
  if (res.ok) return data;
  const detail = data?.detail;
  throw new Error(typeof detail === 'string' ? detail : (tr(detail, state.lang) || JSON.stringify(detail || data)));
}

/* ---------- jobs ---------- */

/** Restore and database switch share their screens; only the words differ. */
function jobText(name) {
  return `${state.jobKind === 'database' ? 'database' : 'restore'}.${name}`;
}

function showJobRunning(kind) {
  state.jobKind = kind;
  if (state.phase !== 'restore') showPhase('restore');
  setRestoreStage('running');
  applyPhaseI18n();
  document.getElementById('restoreLogTerminal').textContent = '';
  document.getElementById('restoreStatusMsg').textContent = t('step5.preparing');
  resetJobProgress('restoreProgressFill', 'restoreProgressText', '_restoreUiProgress');
}

function resetJobProgress(fill, text, key) {
  state[key] = 0;
  applyUiProgress(document.getElementById(fill), document.getElementById(text), 0, key);
}

function watchRestoreJob(kind, id) {
  watchJob(kind, id, {
    fill: 'restoreProgressFill', text: 'restoreProgressText', key: '_restoreUiProgress',
    message: 'restoreStatusMsg', terminal: 'restoreLogTerminal',
    success: (job) => showRestoreDone(job.result || {}),
    error: (job) => showRestoreError(
      job.result?.error_explain || { fa: job.message, en: job.message, ru: job.message, detail: job.result?.error },
      state.jobLogs, job.result,
    ),
  });
}

function watchMigration(id) {
  resetJobProgress('progressFill', 'progressText', '_migrateUiProgress');
  watchJob('migrate', id, {
    fill: 'progressFill', text: 'progressText', key: '_migrateUiProgress',
    message: 'statusMsg', terminal: 'logTerminal',
    success: (job) => showSuccess(job.result || {}),
    error: (job) => showError(
      tr(job.result?.error_explain, state.lang) || job.message || t('step6.error'),
      state.jobLogs.slice(-200).join('\n'), job.result,
    ),
  });
}

/** What the server says it is doing, in the words of the page. The log has the details. */
const JOB_STAGES = [
  ['retry', /retrying/i],
  ['safety', /safety backup|backing up/i],
  ['keepLinks', /links/i],
  ['download', /pulling|downloading|recreating timescale/i],
  ['schema', /schema|alembic|revision/i],
  ['convert', /convert|phase \d|cross-db/i],
  ['restore', /restoring|replacing|copying|importing|writing the new|refreshing/i],
  ['read', /extract|reading|locating|looking for|detected|checking|collecting/i],
  ['stop', /stopping/i],
  ['settings', /merging|\.env|finaliz|certificate/i],
  ['prepare', /preparing|waiting for|starting .*migration/i],
  ['start', /starting pasarguard|starting the panel|switching|verifying|health/i],
];

function jobStage(message) {
  return (JOB_STAGES.find(([, words]) => words.test(message || '')) || [''])[0];
}

function clockTime(seconds) {
  const s = Math.floor(seconds || 0);
  return s ? `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}` : '';
}

let _jobTimer = null;

function stopWatchingJob() {
  clearTimeout(_jobTimer);
  _jobTimer = null;
  if (state.job) state.activeJob = { kind: state.job.kind, job_id: state.job.id, panel: state.selectedPanel?.id };
  state.job = null;
}

/**
 * Follow one job until it ends. Short network cuts and a restarting service only
 * delay the next look; a job the server no longer knows ends with a clear message.
 */
function watchJob(kind, id, ui) {
  stopWatchingJob();
  const watched = { kind, id };
  state.job = watched;
  state.activeJob = null;
  state.jobLogs = [];
  _safeStorageSet(JOB_KEY, JSON.stringify({ kind, job_id: id, panel: state.selectedPanel?.id }));
  let next = 0;
  let lost = 0;
  let stage = '';
  const finish = (show, job) => {
    state.job = null;
    _safeStorageSet(JOB_KEY, '');
    show(job);
    loadInfo();
  };
  const look = async () => {
    let job = null;
    try {
      const res = await fetch(`${JOB_URLS[kind]}/${id}?since=${next}`);
      if (state.job !== watched) return;
      if (res.status === 404) {
        finish(ui.error, { message: t('job.lost') });
        return;
      }
      if (res.ok) job = await res.json();
    } catch (_) { /* tried again below */ }
    if (state.job !== watched) return;
    if (!job) {
      lost += 1;
      if (lost > 3) document.getElementById(ui.message).textContent = t('job.reconnecting');
      _jobTimer = setTimeout(look, Math.min(1000 * lost, 5000));
      return;
    }
    lost = 0;
    next = job.log_total ?? next;
    const lines = job.logs || [];
    if (lines.length) {
      state.jobLogs.push(...lines);
      const term = document.getElementById(ui.terminal);
      const atEnd = term.scrollHeight - term.scrollTop - term.clientHeight < 40;
      term.append(`${lines.join('\n')}\n`);
      if (atEnd) term.scrollTop = term.scrollHeight;
    }
    applyUiProgress(document.getElementById(ui.fill), document.getElementById(ui.text), job.progress, ui.key);
    stage = jobStage(job.message) || stage;
    document.getElementById(ui.message).textContent = [
      stage && t(`stage.${stage}`), clockTime(job.elapsed),
    ].filter(Boolean).join(' · ') || t('step5.preparing');
    if (job.pending_choice) maybePromptJobChoice(id, job.pending_choice, JOB_URLS[kind]);
    if (job.status === 'success') finish(ui.success, job);
    else if (job.status === 'error') finish(ui.error, job);
    else _jobTimer = setTimeout(look, 1000);
  };
  look();
}

/** Back to a job after a reload, or after its progress was hidden. */
function resumeJob({ kind, job_id: id, panel }) {
  if (kind === 'migrate') {
    state.smart = state.smart || {};
    state.selectedPanel = state.panels.find((p) => p.id === panel) || state.selectedPanel;
    goStep(5, { force: true });
    document.getElementById('logTerminal').textContent = '';
    watchMigration(id);
  } else {
    showJobRunning(kind);
    watchRestoreJob(kind, id);
  }
}

function resumeLastJob() {
  let last = state.activeJob;
  if (!last) {
    try { last = JSON.parse(_safeStorageGet(JOB_KEY, '') || 'null'); } catch (_) { /* unreadable: nothing to resume */ }
  }
  if (last?.job_id && JOB_URLS[last.kind]) resumeJob(last);
}

function confirmLeaveJob() {
  return showAppModal({
    title: t('restore.hideProgress'), body: t('job.leaveHint'), okText: t('restore.hideProgress'), showCancel: true,
  });
}

async function leaveMigration() {
  if (state.job && !(await confirmLeaveJob())) return;
  stopWatchingJob();
  showPhase('welcome');
}

/** Certificates that were not on this server; the panel runs, these inbounds need the real files. */
function certificateNotes(result) {
  return (result?.core_certs?.placeholder || []).map((c) => `<p class="warn-line">${statusIcon('warn')}<span>${escapeHtml(
    fmtMsg(t('job.certMissing'), { inbound: c.inbound || '?', path: c.path }))}</span></p>`);
}

/** After a failure: say whether the panel is back as it was. */
function renderRollback(elId, result) {
  const el = document.getElementById(elId);
  if (!el) return;
  const outcome = result?.rollback;
  el.classList.toggle('hidden', !outcome);
  if (!outcome) return;
  const kind = outcome.ok ? 'ok' : 'warn';
  const where = outcome.path || result?.pre_restore_backup || '';
  el.className = outcome.ok ? 'success-card' : 'warning-card';
  el.innerHTML = `<span class="status-inline">${statusIcon(kind)}<span>${escapeHtml(t(outcome.ok ? 'job.rolledBack' : 'job.notRolledBack'))}${where && !outcome.ok ? ` <code dir="ltr">${escapeHtml(where)}</code>` : ''}</span></span>`;
}
