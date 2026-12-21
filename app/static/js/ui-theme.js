/* ==========================================================================
   PGClockMG — Shared iOS UI Shell Helper (Theme, Language Dropdown,
   Restore Segmented Switch, Log Drawer Toggle, Backup Settings Hub)
   Non-invasive: preserves all existing DOM IDs and backend/wizard logic.
   ========================================================================== */
(function () {
  'use strict';

  var THEME_KEY = 'pgclockmg-theme';
  var UI_COPY = {
    fa: {
      uploadTab: 'آپلود فایل',
      streamTab: 'دریافت استریم',
      showLog: 'مشاهده جزئیات فنی (لاگ زنده)',
      hideLog: 'بستن جزئیات فنی',
      themeDark: 'تم تاریک',
      themeLight: 'تم روشن',
    },
    en: {
      uploadTab: 'Upload file',
      streamTab: 'Receive stream',
      showLog: 'Show technical logs',
      hideLog: 'Hide technical logs',
      themeDark: 'Dark theme',
      themeLight: 'Light theme',
    },
    ru: {
      uploadTab: 'Загрузить файл',
      streamTab: 'Принять поток',
      showLog: 'Показать технический лог',
      hideLog: 'Скрыть технический лог',
      themeDark: 'Тёмная тема',
      themeLight: 'Светлая тема',
    },
  };

  function getLangCode() {
    var l = (document.documentElement.lang || 'fa').toLowerCase().slice(0, 2);
    return UI_COPY[l] ? l : 'fa';
  }

  function applyTheme(theme) {
    var t = theme === 'light' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', t);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', t === 'light' ? '#f5f5f7' : '#09090b');
    try { localStorage.setItem(THEME_KEY, t); } catch (_) {}
  }

  function initTheme() {
    var saved = 'dark';
    try {
      var v = localStorage.getItem(THEME_KEY);
      if (v === 'light' || v === 'dark') saved = v;
    } catch (_) {}
    applyTheme(saved);

    var btn = document.getElementById('themeToggleBtn');
    if (btn && !btn.dataset.uiBound) {
      btn.dataset.uiBound = '1';
      btn.addEventListener('click', function () {
        var cur = document.documentElement.getAttribute('data-theme') || 'dark';
        applyTheme(cur === 'dark' ? 'light' : 'dark');
      });
    }
  }

  /* Wizard Language Dropdown (index.html only; backup.html manages its own #langMenu) */
  function initWizardLangDropdown() {
    var wrap = document.getElementById('langSwitch');
    var trigger = document.getElementById('langTrigger');
    var menu = document.getElementById('langMenu');
    if (!wrap || !trigger || !menu || wrap.classList.contains('backup-lang')) return;

    function closeMenu() {
      menu.classList.add('hidden');
      wrap.classList.remove('is-open');
      trigger.setAttribute('aria-expanded', 'false');
    }

    function openMenu() {
      menu.classList.remove('hidden');
      wrap.classList.add('is-open');
      trigger.setAttribute('aria-expanded', 'true');
    }

    function syncLabel(lang) {
      var code = String(lang || getLangCode()).toLowerCase();
      var lbl = document.getElementById('langCurrentLabel');
      if (lbl) lbl.textContent = code.toUpperCase();
      menu.querySelectorAll('.lang-btn').forEach(function (btn) {
        btn.setAttribute('aria-selected', btn.dataset.lang === code ? 'true' : 'false');
      });
    }

    trigger.addEventListener('click', function (e) {
      e.stopPropagation();
      if (menu.classList.contains('hidden')) openMenu();
      else closeMenu();
    });

    menu.addEventListener('click', function () {
      closeMenu();
    });

    document.addEventListener('click', function (e) {
      if (!wrap.contains(e.target)) closeMenu();
    });

    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') closeMenu();
    });

    if (typeof window.setLang === 'function' && !window.setLang.__uiWrapped) {
      var origSetLang = window.setLang;
      var wrapped = function (lang) {
        var res = origSetLang.apply(this, arguments);
        syncLabel(lang);
        syncUiCopy();
        closeMenu();
        return res;
      };
      wrapped.__uiWrapped = true;
      window.setLang = wrapped;
    }

    syncLabel(getLangCode());
  }

  /* Restore Segmented Switcher (Upload vs Stream) in index.html */
  function initRestoreModeTabs() {
    var tabs = document.getElementById('restoreModeTabs');
    var uploadZone = document.getElementById('restoreUploadZone');
    var dbTip = document.getElementById('restoreDbTip');
    var streamBox = document.getElementById('restoreStreamBox');
    if (!tabs || !uploadZone || !streamBox) return;

    function setMode(mode) {
      var isStream = mode === 'stream';
      tabs.querySelectorAll('.restore-mode-btn').forEach(function (btn) {
        var active = btn.dataset.restoreMode === mode;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
      uploadZone.classList.toggle('hidden', isStream);
      if (dbTip) dbTip.classList.toggle('hidden', isStream);
      streamBox.classList.toggle('hidden', !isStream);
    }

    tabs.querySelectorAll('.restore-mode-btn').forEach(function (btn) {
      btn.addEventListener('click', function () {
        setMode(btn.dataset.restoreMode || 'upload');
      });
    });

    if (typeof window.startStreamListen === 'function' && !window.startStreamListen.__uiWrapped) {
      var origStream = window.startStreamListen;
      var wrappedStream = function () {
        setMode('stream');
        return origStream.apply(this, arguments);
      };
      wrappedStream.__uiWrapped = true;
      window.startStreamListen = wrappedStream;
    }

    setMode('upload');
  }

  /* Collapsible Live Log Drawers on Wizard Running Steps */
  function initLogToggles() {
    var pairs = [
      { btnId: 'btnToggleMigrateLog', termId: 'logTerminal' },
      { btnId: 'btnToggleRestoreLog', termId: 'restoreLogTerminal' },
    ];
    pairs.forEach(function (p) {
      var btn = document.getElementById(p.btnId);
      var term = document.getElementById(p.termId);
      if (!btn || !term || btn.dataset.uiBound) return;
      btn.dataset.uiBound = '1';
      term.classList.add('is-collapsed');
      btn.setAttribute('aria-expanded', 'false');
      btn.addEventListener('click', function () {
        var collapsed = term.classList.toggle('is-collapsed');
        btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
        syncUiCopy();
      });
    });
  }

  function syncUiCopy() {
    var copy = UI_COPY[getLangCode()];
    var upBtn = document.getElementById('restoreModeUploadBtn');
    var stBtn = document.getElementById('restoreModeStreamBtn');
    if (upBtn) upBtn.textContent = copy.uploadTab;
    if (stBtn) stBtn.textContent = copy.streamTab;

    [
      { btnId: 'btnToggleMigrateLog', termId: 'logTerminal' },
      { btnId: 'btnToggleRestoreLog', termId: 'restoreLogTerminal' },
    ].forEach(function (p) {
      var btn = document.getElementById(p.btnId);
      var term = document.getElementById(p.termId);
      if (!btn || !term) return;
      var collapsed = term.classList.contains('is-collapsed');
      btn.textContent = collapsed ? copy.showLog : copy.hideLog;
    });
  }

  /* Backup Panel Collapsible iOS Settings Hub */
  function initBackupSettingsAccordion() {
    var stack = document.querySelector('#panel-settings .backup-settings-stack');
    if (!stack) return;

    var cards = Array.prototype.slice.call(stack.querySelectorAll('.backup-settings-card'));
    cards.forEach(function (card, idx) {
      var head = card.querySelector('.backup-settings-head');
      if (!head || card.dataset.accordionReady) return;
      card.dataset.accordionReady = '1';

      // Wrap all siblings after .backup-settings-head into .backup-settings-body
      var body = document.createElement('div');
      body.className = 'backup-settings-body';
      while (head.nextSibling) {
        body.appendChild(head.nextSibling);
      }
      card.appendChild(body);

      // Add subtle chevron to header
      var chev = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      chev.setAttribute('class', 'backup-settings-chevron');
      chev.setAttribute('viewBox', '0 0 24 24');
      chev.setAttribute('fill', 'none');
      chev.setAttribute('stroke', 'currentColor');
      chev.setAttribute('stroke-width', '2');
      chev.setAttribute('stroke-linecap', 'round');
      chev.setAttribute('aria-hidden', 'true');
      var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', 'M15 18l-6-6 6-6');
      chev.appendChild(path);
      head.appendChild(chev);

      head.setAttribute('role', 'button');
      head.setAttribute('tabindex', '0');

      if (idx === 0) {
        card.classList.add('is-open');
        head.setAttribute('aria-expanded', 'true');
      } else {
        head.setAttribute('aria-expanded', 'false');
      }

      function toggleCard() {
        var open = card.classList.toggle('is-open');
        head.setAttribute('aria-expanded', open ? 'true' : 'false');
      }

      head.addEventListener('click', toggleCard);
      head.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          toggleCard();
        }
      });
    });

    // Ensure goUpdateSettings() opens #setUpdateCard automatically
    if (typeof window.goUpdateSettings === 'function' && !window.goUpdateSettings.__uiWrapped) {
      var origGoUpdate = window.goUpdateSettings;
      var wrappedGoUpdate = function () {
        var res = origGoUpdate.apply(this, arguments);
        var upCard = document.getElementById('setUpdateCard');
        if (upCard) {
          upCard.classList.add('is-open');
          var h = upCard.querySelector('.backup-settings-head');
          if (h) h.setAttribute('aria-expanded', 'true');
          upCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
        return res;
      };
      wrappedGoUpdate.__uiWrapped = true;
      window.goUpdateSettings = wrappedGoUpdate;
    }
  }

  function boot() {
    initTheme();
    initWizardLangDropdown();
    initRestoreModeTabs();
    initLogToggles();
    syncUiCopy();
    initBackupSettingsAccordion();
  }

  // Apply saved theme immediately to avoid flash
  initTheme();

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
