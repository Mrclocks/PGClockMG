/* PGClockMG Backup panel client */

const ICONS = {
  shield: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M12 3l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V7l8-4z"/></svg>',
  db: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><ellipse cx="12" cy="6" rx="7" ry="3"/><path d="M5 6v6c0 1.7 3.1 3 7 3s7-1.3 7-3V6"/><path d="M5 12v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/></svg>',
  docker: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><rect x="3" y="10" width="4" height="4" rx="0.5"/><rect x="8" y="10" width="4" height="4" rx="0.5"/><rect x="13" y="10" width="4" height="4" rx="0.5"/><rect x="8" y="5" width="4" height="4" rx="0.5"/><path d="M3 16h14a4 4 0 0 0 4-4"/></svg>',
  disk: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><rect x="4" y="4" width="16" height="16" rx="2"/><circle cx="12" cy="12" r="3"/><path d="M4 9h16"/></svg>',
  cpu: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><rect x="7" y="7" width="10" height="10" rx="1.5"/><path d="M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4"/></svg>',
  archive: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M4 7h16v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7z"/><path d="M3 7l1.5-3h15L21 7"/><path d="M10 12h4"/></svg>',
  users: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M16 21v-2a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4v2"/><circle cx="9.5" cy="7" r="3.5"/><path d="M22 21v-2a3.5 3.5 0 0 0-2.5-3.3"/><path d="M16.5 3.7a3.5 3.5 0 0 1 0 6.6"/></svg>',
  nodes: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="12" cy="18" r="2.5"/><path d="M8 7.5l3.2 8M16 7.5l-3.2 8"/></svg>',
  admins: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M12 3l7 4v5c0 4.2-2.8 7.2-7 8.8C7.8 19.2 5 16.2 5 12V7l7-4z"/><path d="M9.5 12l1.8 1.8L15 10"/></svg>',
  inbounds: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M4 12h12"/><path d="M12 6l6 6-6 6"/><path d="M20 5v14"/></svg>',
  hosts: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><rect x="3" y="4" width="18" height="8" rx="1.5"/><rect x="3" y="14" width="18" height="6" rx="1.5"/><path d="M7 8h.01M7 17h.01"/></svg>',
  groups: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M8 10h8v10H8z"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/></svg>',
  clock: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
  send: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M22 3L11 14"/><path d="M22 3l-7 19-3-8-8-3 18-8z"/></svg>',
  stream: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><rect x="2" y="4" width="6" height="16" rx="1.5"/><rect x="16" y="4" width="6" height="16" rx="1.5"/><path d="M10 12h4"/><path d="M12 9.5L14.5 12 12 14.5"/></svg>',
  download: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M5 19h14"/></svg>',
  refresh: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M4 12a8 8 0 1 0 2.5-5.8"/><path d="M4 4v5h5"/></svg>',
  trash: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M4 7h16"/><path d="M9 7V5h6v2"/><path d="M7 7l1 12h8l1-12"/></svg>',
  warn: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M12 3l9 16H3L12 3z"/><path d="M12 10v4"/><path d="M12 17h.01"/></svg>',
  empty: '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path d="M4 7h16v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7z"/><path d="M3 7l1.5-3h15L21 7"/></svg>',
};

const I18N = {
  fa: {
    logout: "خروج",
    tabDash: "داشبورد",
    tabList: "بکاپ‌ها",
    tabSettings: "تنظیمات",
    authSetupTitle: "رمز پنل بکاپ",
    authSetupDesc: "اولین ورود است؛ یک رمز قوی برای این پنل تنظیم کنید.",
    lblSetupToken: "توکن نصب (یک‌بارمصرف)",
    authSetupTokenHint: "همان توکنی که در پایان نصب چاپ شد را اینجا بگذارید.",
    lblCurrentPass: "رمز فعلی",
    errSetupToken: "توکن نصب اشتباه است. توکن چاپ‌شده را بدون فاصله کپی کنید.",
    errPassMismatch: "رمز و تکرار آن یکی نیست.",
    errPassSet: "رمز قبلاً تنظیم شده؛ از ورود استفاده کنید.",
    errWeakPass: "رمز ضعیف است. حداقل ۱۲ کاراکتر با حرف بزرگ، کوچک، عدد و نماد بگذارید.",
    errBadPass: "رمز اشتباه است.",
    errThrottle: "تلاش‌های زیاد — چند دقیقه صبر کنید و دوباره امتحان کنید.",
    errServer: "خطای سرور. لاگ را ببینید: journalctl -u pg-backup -n 50",
    errNetwork: "قطع لحظه‌ای ارتباط — در حال تلاش مجدد…",
    errUnauthorized: "نشست منقضی شده — دوباره وارد شوید.",
    errSetupRequired: "اول باید رمز پنل بکاپ را تنظیم کنید.",
    errPassWrite: "ذخیره رمز انجام نشد. دسترسی فایل یا دیسک را بررسی کنید.",
    errJobNotFound: "عملیات پیدا نشد یا منقضی شده است.",
    errBackupNotFound: "فایل بکاپ پیدا نشد.",
    errTokenMissing: "توکن استریم خالی است.",
    errTelegramFailed: "ارسال به تلگرام انجام نشد.",
    errTelegramTestFailed: "تست تلگرام ناموفق بود. توکن و چت را بررسی کنید.",
    errWebhookUnsafe: "آدرس وب‌هوک مجاز نیست.",
    errValidation: "ورودی نامعتبر است. فیلدها را بررسی کنید.",
    errUnknown: "خطایی رخ داد. دوباره تلاش کنید.",
    authLoginTitle: "ورود به پنل بکاپ",
    authLoginDesc: "با رمز همین پنل وارد شوید.",
    lblPassword: "رمز عبور",
    lblPasswordConfirm: "تکرار رمز",
    authPolicy: "حداقل ۱۲ کاراکتر؛ شامل حرف بزرگ، کوچک، عدد و نماد.",
    btnSetup: "ذخیره و ورود",
    btnLogin: "ورود",
    dashH2: "داشبورد",
    dashDesc: "وضعیت سرور، پنل و آخرین بکاپ را یکجا ببینید.",
    dashPgTitle: "وضعیت PasarGuard",
    dashPgSubOk: "پنل روی این سرور نصب است و آماده بکاپ‌گیری است.",
    dashPgSubMissing: "PasarGuard پیدا نشد. اول پنل را روی سرور نصب کنید.",
    btnOpenPanel: "ورود به پنل PasarGuard",
    updateBannerTitle: "نسخه جدید آماده است",
    updateBannerSub: "نسخه {latest} منتشر شده. از تنظیمات می‌توانید به‌روزرسانی کنید.",
    btnUpdateGo: "رفتن به آپدیت",
    setUpdateTitle: "به‌روزرسانی پنل بکاپ",
    setUpdateHint: "از GitHub نسخه جدید را بررسی و روی همین سرور نصب کنید. تنظیمات و بکاپ‌ها حفظ می‌شوند.",
    lblUpdateCurrent: "نسخه فعلی",
    lblUpdateLatest: "آخرین نسخه",
    lblUpdateChangelog: "تغییرات این نسخه",
    btnUpdateCheck: "بررسی آپدیت",
    btnUpdateApply: "نصب به‌روزرسانی",
    updateAvailable: "نسخه جدید در دسترس است.",
    updateUpToDate: "پنل به‌روز است.",
    updateChecking: "در حال بررسی…",
    updateApplying: "در حال نصب به‌روزرسانی…",
    updateDone: "به‌روزرسانی نصب شد. سرویس در حال راه‌اندازی دوباره است.",
    updateFail: "به‌روزرسانی انجام نشد",
    updateNoAnswer: "پنل بعد از به‌روزرسانی پاسخ نداد؛ وضعیت سرویس pg-backup را بررسی کنید",
    updateCheckFail: "بررسی آپدیت انجام نشد",
    errorCleared: "خطا پاک شد",
    secHealthTitle: "سلامت سرور و بکاپ",
    secPgTitle: "جزئیات پنل",
    secStatsTitle: "آمار زنده پنل",
    secBackupStatusTitle: "وضعیت بکاپ و ارسال",
    btnBackupNow: "بکاپ کامل همین حالا",
    backupRunning: "در حال ساخت بکاپ…",
    backupDone: "بکاپ آماده شد",
    backupFail: "بکاپ انجام نشد",
    listH2: "فایل‌های بکاپ",
    listDesc: "دانلود کنید، به تلگرام بفرستید، یا به سرور مقصد استریم کنید.",
    emptyList: "هنوز بکاپی ندارید. با دکمه بالا یک بکاپ کامل بگیرید.",
    download: "دانلود",
    sendTg: "تلگرام",
    sendStream: "استریم",
    createAndStream: "بکاپ بساز و بفرست",
    createAndStreamCreating: "در حال ساخت بکاپ…",
    createAndStreamDone: "بکاپ ساخته و ارسال شد",
    remove: "حذف",
    latestBackupTag: "آخرین بکاپ",
    backupsPath: "مسیر ذخیره",
    modalOk: "باشه",
    modalCancel: "انصراف",
    modalConfirm: "تأیید",
    modalNotice: "پیام",
    confirmDeleteTitle: "حذف بکاپ",
    tgTestOkTitle: "تست تلگرام",
    tgTestFailTitle: "خطای تلگرام",
    tgTestOkBody: "اتصال برقرار شد و فایل بکاپ به تلگرام ارسال شد",
    tgSending: "در حال ارسال به تلگرام…",
    tgTesting: "در حال اتصال و ارسال بکاپ تست…",
    tgSendOk: "فایل بکاپ به تلگرام ارسال شد",
    tgSendFail: "ارسال به تلگرام انجام نشد",
    tgAutoSent: "بکاپ به تلگرام هم ارسال شد",
    tgAutoFail: "بکاپ ساخته شد، ولی ارسال تلگرام انجام نشد",
    streamFailTitle: "خطای استریم",
    clearErrorFailTitle: "خطا",
    confirmDelete: "این بکاپ حذف شود؟",
    setH2: "تنظیمات",
    setDesc: "هر بخش جداست؛ فقط همان چیزی که لازم دارید را تغییر دهید.",
    setSchedTitle: "زمان‌بندی خودکار",
    setSchedHint: "بازه و منطقهٔ زمانی بکاپ خودکار را تنظیم کنید.",
    lblEnable: "فعالسازی",
    lblSchedEnabled: "فعالسازی",
    lblSchedInterval: "بازهٔ زمانی",
    lblSchedTimezone: "منطقهٔ زمانی",
    lblSchedRunAt: "ساعت ثابت اجرا (اختیاری)",
    schedRunAtHint: "فقط با بازهٔ «هر ۲۴ ساعت» اعمال می‌شود (با بازهٔ کوتاه‌تر نادیده گرفته می‌شود). هر روز در این ساعت (به وقت منطقهٔ بالا) بکاپ گرفته می‌شود؛ اگر ساعت امروز گذشته و بعد از آن بکاپی نگرفته شده باشد، بکاپ همان لحظه اجرا می‌شود. خالی = فاصلهٔ ثابت از آخرین بکاپ موفق.",
    tzTehran: "تهران",
    tzMoscow: "مسکو",
    tzUtc: "ساعت جهانی (UTC)",
    schedInterval30m: "هر ۳۰ دقیقه",
    schedInterval0_5: "هر ۳۰ دقیقه",
    schedInterval1: "هر ۱ ساعت",
    schedInterval2: "هر ۲ ساعت",
    schedInterval3: "هر ۳ ساعت",
    schedInterval6: "هر ۶ ساعت",
    schedInterval8: "هر ۸ ساعت",
    schedInterval12: "هر ۱۲ ساعت",
    schedInterval24: "هر ۲۴ ساعت",
    btnSaveSection: "ذخیره",
    btnGoBackups: "بکاپ‌ها",
    btnGoSettings: "تنظیمات",
    saveFail: "ذخیره نشد",
    lblRetention: "تعداد نگه‌داری",
    lblRetentionDays: "حداکثر سن (روز)",
    retentionDaysHint: "۰ = فقط بر اساس تعداد. مثلاً ۷ یعنی فایل‌های قدیمی‌تر از ۷ روز حذف شوند.",
    lblSchedTelegram: "بعد از بکاپ خودکار، به تلگرام هم بفرست",
    lblSchedNotifyFail: "اعلان شکست زمان‌بندی (تلگرام)",
    lblRestoreTest: "ریستور آزمایشی هر بکاپ تازه در یک دیتابیس موقت",
    btnBackupUpload: "افزودن بکاپ",
    restoreHere: "ریستور",
    testRestore: "تست ریستور",
    testRunning: "بکاپ در یک دیتابیس موقت برگردانده می‌شود. به پنل دست نمی‌خورد…",
    testOk: "ریستور آزمایشی موفق بود ({s} ثانیه)",
    testBad: "این بکاپ برنمی‌گردد",
    testNone: "تست اجرا نشد",
    testedTag: "ریستور تست شد",
    testedBadTag: "ریستور نمی‌شود",
    uploadingBackup: "در حال آپلود بکاپ…",
    uploadedBackup: "بکاپ به فهرست اضافه شد",
    lblTgEncrypt: "رمز فایل ارسالی",
    tgEncryptHint: "اگر رمز بگذارید، فایل با AES-256 قفل می‌شود و ویزارد هنگام ریستور آن را می‌پرسد. اگر رمز را گم کنید، فایل دیگر باز نمی‌شود.",
    tgEncryptOn: "فعال است. برای تغییر، رمز تازه بنویسید.",
    btnTgEncryptOff: "برداشتن رمز",
    schedNextHintEmpty: "با روشن کردن زمان‌بندی، زمان اجرای بعدی اینجا دیده می‌شود.",
    schedNextHint: "اجرای بعدی: {time}",
    setTgTitle: "تلگرام",
    setTgHint: "اختیاری است. فایل روی سرور یک‌تکه می‌ماند و فقط هنگام ارسال به تلگرام در صورت نیاز تکه‌تکه می‌شود.",
    lblTgEnabled: "فعالسازی",
    lblTgToken: "Bot Token",
    lblTgChat: "Admin ID / Chat ID",
    lblTgTopic: "Topic ID (اختیاری)",
    tgTopicHint: "برای گروه فوروم تلگرام؛ خالی بگذارید اگر تاپیک ندارید.",
    lblTgChat2: "مقصد دوم (Chat ID)",
    lblTgTopic2: "Topic مقصد دوم",
    tgDestHint: "می‌توانید یک چت/تاپیک دوم برای بکاپ بگذارید؛ هر دو مقصد فایل را می‌گیرند.",
    lblTgCaption: "متن پیام",
    tgCaptionHint: "متغیرها: {date} {size} {db_type} {users} {nodes} {status} {filename} {parts}",
    btnTgTest: "اتصال و ارسال بکاپ",
    setWebhookTitle: "وب‌هوک اعلان شکست",
    setWebhookHint: "در صورت شکست بکاپ زمان‌بندی‌شده، یک JSON به این آدرس POST می‌شود.",
    lblWebhookUrl: "آدرس وب‌هوک (HTTPS/HTTP عمومی)",
    lblWebhookEnabled: "فعالسازی",
    setProxyTitle: "پروکسی تلگرام",
    setProxyHint: "اگر تلگرام مستقیم در دسترس نیست، پروکسی بگذارید.",
    lblProxyEnabled: "فعالسازی",
    lblProxyType: "نوع",
    lblTgApiBase: "آدرس API تلگرام (اختیاری)",
    tgApiBaseHint: "اگر api.telegram.org بسته است، آدرس یک reverse-proxy یا Cloudflare Worker را بگذارید. خالی = پیش‌فرض.",
    lblProxyHost: "هاست",
    lblProxyPort: "پورت",
    lblProxyUser: "کاربر",
    lblProxyPass: "رمز پروکسی",
    setPassTitle: "تغییر رمز پنل",
    setPassHint: "اگر نمی‌خواهید رمز عوض شود، این بخش را خالی بگذارید.",
    lblNewPass: "رمز جدید",
    lblNewPassConfirm: "تکرار رمز جدید",
    btnSaveSettings: "ذخیره",
    saved: "ذخیره شد",
    streamH2: "ارسال استریم به ویزارد",
    streamDesc: "فایل بکاپ روی همین سرور می‌ماند؛ فقط یک کپی به ویزارد مقصد فرستاده می‌شود. اول مقصد را در حالت دریافت بگذارید، بعد از اینجا ارسال کنید.",
    streamStep1: "روی سرور مقصد: ویزارد → ریستور → آماده‌سازی دریافت استریم",
    streamStep2: "توکن یک‌بارمصرف را کپی کنید (حدود ۳۰ دقیقه اعتبار دارد)",
    streamStep3: "اینجا آدرس ویزارد مقصد و توکن را وارد کنید و ارسال را بزنید",
    streamConnTitle: "وضعیت ارسال",
    streamUrlHint: "مثال: http://203.0.113.10:7000 — همان پورتی که ویزارد مقصد روی آن گوش می‌دهد.",
    streamTokenHint: "توکنی که بعد از «آماده‌سازی دریافت استریم» روی ویزارد مقصد نمایش داده می‌شود.",
    streamIdle: "آماده",
    streamConnecting: "در حال اتصال به مقصد…",
    streamSending: "در حال ارسال…",
    streamSuccess: "ارسال کامل شد",
    streamFail: "ارسال انجام نشد",
    lblStreamUrl: "آدرس ویزارد مقصد",
    lblStreamToken: "توکن دریافت از ویزارد مقصد",
    btnStreamSend: "شروع ارسال",
    btnCreateAndStream: "بکاپ بساز و بفرست",
    btnStreamBack: "بازگشت",
    users: "کاربر",
    nodes: "نود",
    admins: "ادمین",
    inbounds: "اینباند",
    hosts: "هاست",
    groups: "گروه",
    db: "دیتابیس",
    lastBackup: "آخرین بکاپ",
    noLast: "هنوز بکاپی گرفته نشده",
    size: "حجم",
    time: "زمان",
    healthPg: "PasarGuard",
    healthDocker: "Docker",
    healthDisk: "فضای بکاپ",
    healthMem: "رم آزاد",
    healthCpu: "CPU / Load",
    healthArchives: "آرشیو بکاپ",
    healthSchedule: "زمان‌بندی",
    healthOk: "آماده",
    healthMissing: "یافت نشد",
    healthOff: "خاموش",
    freeOf: "آزاد از",
    totalSize: "حجم کل",
    keepLast: "نگه‌داری",
    scheduleOn: "زمان‌بندی روشن",
    scheduleOff: "زمان‌بندی خاموش",
    telegramOn: "تلگرام فعال",
    telegramOff: "تلگرام خاموش",
    telegramReady: "پیکربندی کامل",
    telegramNeedConfig: "نیاز به تنظیم",
    tgConnected: "متصل",
    tgDisconnected: "قطع",
    tgChecking: "در حال بررسی…",
    proxyOn: "پروکسی روشن",
    panelUrl: "آدرس پنل",
    ssl: "SSL",
    port: "پورت",
    yes: "بله",
    no: "خیر",
    lastError: "آخرین خطا",
    clearError: "حذف",
    deliveryTitle: "ارسال و زمان‌بندی",
    profile: "پروفایل منابع",
  },
  en: {
    logout: "Log out",
    tabDash: "Dashboard",
    tabList: "Backups",
    tabSettings: "Settings",
    authSetupTitle: "Backup panel password",
    authSetupDesc: "First login: choose a strong password for this panel.",
    lblSetupToken: "Setup token (one-time)",
    authSetupTokenHint: "Paste the token printed at the end of installation.",
    lblCurrentPass: "Current password",
    errSetupToken: "Invalid setup token. Copy the installer token exactly, with no spaces.",
    errPassMismatch: "Password and confirmation do not match.",
    errPassSet: "Password is already set — use login instead.",
    errWeakPass: "Weak password. Use at least 12 characters with upper, lower, digit, and symbol.",
    errBadPass: "Wrong password.",
    errThrottle: "Too many attempts — wait a few minutes and try again.",
    errServer: "Server error. Check logs: journalctl -u pg-backup -n 50",
    errNetwork: "Brief connection drop — retrying…",
    errUnauthorized: "Session expired — sign in again.",
    errSetupRequired: "Set the backup panel password first.",
    errPassWrite: "Could not save the password. Check file permissions or disk space.",
    errJobNotFound: "Job not found or expired.",
    errBackupNotFound: "Backup file not found.",
    errTokenMissing: "Stream token is missing.",
    errTelegramFailed: "Could not send to Telegram.",
    errTelegramTestFailed: "Telegram test failed. Check bot token and chat.",
    errWebhookUnsafe: "Webhook URL is not allowed.",
    errValidation: "Invalid input. Check the fields and try again.",
    errUnknown: "Something went wrong. Please try again.",
    authLoginTitle: "Backup panel login",
    authLoginDesc: "Sign in with this panel’s password.",
    lblPassword: "Password",
    lblPasswordConfirm: "Confirm password",
    authPolicy: "At least 12 characters, including upper, lower, digit, and symbol.",
    btnSetup: "Save & enter",
    btnLogin: "Sign in",
    dashH2: "Dashboard",
    dashDesc: "See server health, panel status, and the latest backup in one place.",
    dashPgTitle: "PasarGuard status",
    dashPgSubOk: "The panel is installed on this server and ready for backups.",
    dashPgSubMissing: "PasarGuard was not found. Install the panel on this server first.",
    btnOpenPanel: "Open PasarGuard panel",
    updateBannerTitle: "Update available",
    updateBannerSub: "Version {latest} is available. You can update from Settings.",
    btnUpdateGo: "Go to update",
    setUpdateTitle: "Backup panel updates",
    setUpdateHint: "Check GitHub for a newer release and install it on this server. Settings and backups are kept.",
    lblUpdateCurrent: "Current version",
    lblUpdateLatest: "Latest version",
    lblUpdateChangelog: "What’s new",
    btnUpdateCheck: "Check for updates",
    btnUpdateApply: "Install update",
    updateAvailable: "A newer version is available.",
    updateUpToDate: "You’re up to date.",
    updateChecking: "Checking…",
    updateApplying: "Installing update…",
    updateDone: "Update installed. The service is restarting.",
    updateFail: "Update failed",
    updateNoAnswer: "the panel did not answer after the update; check the pg-backup service",
    updateCheckFail: "Could not check for updates",
    errorCleared: "Error cleared",
    secHealthTitle: "Server & backup health",
    secPgTitle: "Panel details",
    secStatsTitle: "Live panel stats",
    secBackupStatusTitle: "Backup & delivery",
    btnBackupNow: "Create full backup now",
    backupRunning: "Creating backup…",
    backupDone: "Backup ready",
    backupFail: "Backup failed",
    listH2: "Backup files",
    listDesc: "Download a file, send it to Telegram, or stream it to another server.",
    emptyList: "No backups yet. Create a full backup with the button above.",
    download: "Download",
    sendTg: "Telegram",
    sendStream: "Stream",
    createAndStream: "Create & stream",
    createAndStreamCreating: "Creating backup…",
    createAndStreamDone: "Backup created and streamed",
    remove: "Delete",
    latestBackupTag: "Latest",
    backupsPath: "Storage path",
    modalOk: "OK",
    modalCancel: "Cancel",
    modalConfirm: "Confirm",
    modalNotice: "Notice",
    confirmDeleteTitle: "Delete backup",
    tgTestOkTitle: "Telegram test",
    tgTestFailTitle: "Telegram error",
    tgTestOkBody: "Connected — the backup file was sent to Telegram",
    tgSending: "Sending to Telegram…",
    tgTesting: "Connecting and sending a test backup…",
    tgSendOk: "Backup file sent to Telegram",
    tgSendFail: "Could not send to Telegram",
    tgAutoSent: "Backup was also sent to Telegram",
    tgAutoFail: "Backup was created, but Telegram send failed",
    streamFailTitle: "Stream error",
    clearErrorFailTitle: "Error",
    confirmDelete: "Delete this backup?",
    setH2: "Settings",
    setDesc: "Each section stands alone — change only what you need.",
    setSchedTitle: "Automatic schedule",
    setSchedHint: "Choose interval and timezone for automatic backups.",
    lblEnable: "Enable",
    lblSchedEnabled: "Enable",
    lblSchedInterval: "Interval",
    lblSchedTimezone: "Timezone",
    lblSchedRunAt: "Fixed daily time (optional)",
    schedRunAtHint: "Applies only with the \"every 24 hours\" interval (ignored for shorter intervals). Runs every day at this time (timezone above); if today's time has already passed and no backup ran since, one runs right away. Empty = rolling interval from the last success.",
    tzTehran: "Tehran",
    tzMoscow: "Moscow",
    tzUtc: "UTC (Universal)",
    schedInterval30m: "Every 30 minutes",
    schedInterval0_5: "Every 30 minutes",
    schedInterval1: "Every 1 hour",
    schedInterval2: "Every 2 hours",
    schedInterval3: "Every 3 hours",
    schedInterval6: "Every 6 hours",
    schedInterval8: "Every 8 hours",
    schedInterval12: "Every 12 hours",
    schedInterval24: "Every 24 hours",
    btnSaveSection: "Save",
    btnGoBackups: "Backups",
    btnGoSettings: "Settings",
    saveFail: "Save failed",
    lblRetention: "Keep last N backups",
    lblRetentionDays: "Max age (days)",
    retentionDaysHint: "0 = count only. Example: 7 deletes archives older than 7 days.",
    lblSchedTelegram: "Also send scheduled backups to Telegram",
    lblSchedNotifyFail: "Notify on schedule failure (Telegram)",
    lblRestoreTest: "Test-restore every new backup into a temporary database",
    btnBackupUpload: "Add a backup",
    restoreHere: "Restore",
    testRestore: "Test restore",
    testRunning: "Restoring into a temporary database. The panel is not touched…",
    testOk: "The test restore worked ({s} s)",
    testBad: "This backup cannot be restored",
    testNone: "The test could not run",
    testedTag: "Restore tested",
    testedBadTag: "Not restorable",
    uploadingBackup: "Uploading the backup…",
    uploadedBackup: "Backup added to the list",
    lblTgEncrypt: "Password for sent files",
    tgEncryptHint: "With a password the file is locked with AES-256, and the wizard asks for it when restoring. A lost password cannot be recovered.",
    tgEncryptOn: "On. Type a new password to change it.",
    btnTgEncryptOff: "Remove password",
    schedNextHintEmpty: "Turn on the schedule to see the next run time here.",
    schedNextHint: "Next run: {time}",
    setTgTitle: "Telegram",
    setTgHint: "Optional. The file stays whole on disk and is split only when Telegram needs smaller parts.",
    lblTgEnabled: "Enable",
    lblTgToken: "Bot Token",
    lblTgChat: "Admin ID / Chat ID",
    lblTgTopic: "Topic ID (optional)",
    tgTopicHint: "For Telegram forum groups; leave empty if unused.",
    lblTgChat2: "Second destination (Chat ID)",
    lblTgTopic2: "Second topic ID",
    tgDestHint: "Optional second chat/topic — both destinations receive the file.",
    lblTgCaption: "Message text",
    tgCaptionHint: "Variables: {date} {size} {db_type} {users} {nodes} {status} {filename} {parts}",
    btnTgTest: "Connect & send backup",
    setWebhookTitle: "Failure webhook",
    setWebhookHint: "On scheduled backup failure, POST a small JSON payload to this URL.",
    lblWebhookUrl: "Webhook URL (public HTTPS/HTTP)",
    lblWebhookEnabled: "Enable",
    setProxyTitle: "Telegram proxy",
    setProxyHint: "Use a proxy when Telegram is blocked directly.",
    lblProxyEnabled: "Enable",
    lblProxyType: "Type",
    lblTgApiBase: "Telegram API URL (optional)",
    tgApiBaseHint: "If api.telegram.org is blocked, set a reverse-proxy or Cloudflare Worker URL. Empty = default.",
    lblProxyHost: "Host",
    lblProxyPort: "Port",
    lblProxyUser: "Username",
    lblProxyPass: "Proxy password",
    setPassTitle: "Change panel password",
    setPassHint: "Leave blank if you don’t want to change the password.",
    lblNewPass: "New password",
    lblNewPassConfirm: "Confirm new password",
    btnSaveSettings: "Save",
    saved: "Saved",
    streamH2: "Stream to wizard",
    streamDesc: "The zip stays on this server; only a copy is sent to the destination wizard. Put the destination in receive mode first, then send from here.",
    streamStep1: "On destination: Wizard → Restore → Ready to receive stream",
    streamStep2: "Copy the one-time token (valid about 30 minutes)",
    streamStep3: "Paste the destination wizard URL and token here, then start sending",
    streamConnTitle: "Send status",
    streamUrlHint: "Example: http://203.0.113.10:7000 — the port where the destination wizard listens.",
    streamTokenHint: "The token shown after Ready to receive stream on the destination wizard.",
    streamIdle: "Ready",
    streamConnecting: "Connecting to destination…",
    streamSending: "Sending…",
    streamSuccess: "Send complete",
    streamFail: "Send failed",
    lblStreamUrl: "Destination wizard URL",
    lblStreamToken: "Receive token from destination wizard",
    btnStreamSend: "Start send",
    btnCreateAndStream: "Create & stream",
    btnStreamBack: "Back",
    users: "Users",
    nodes: "Nodes",
    admins: "Admins",
    inbounds: "Inbounds",
    hosts: "Hosts",
    groups: "Groups",
    db: "Database",
    lastBackup: "Last backup",
    noLast: "No backup yet",
    size: "Size",
    time: "Time",
    healthPg: "PasarGuard",
    healthDocker: "Docker",
    healthDisk: "Backup disk",
    healthMem: "Free RAM",
    healthCpu: "CPU / Load",
    healthArchives: "Backup archives",
    healthSchedule: "Schedule",
    healthOk: "Ready",
    healthMissing: "Not found",
    healthOff: "Off",
    freeOf: "free of",
    totalSize: "Total size",
    keepLast: "Retention",
    scheduleOn: "Schedule on",
    scheduleOff: "Schedule off",
    telegramOn: "Telegram on",
    telegramOff: "Telegram off",
    telegramReady: "Configured",
    telegramNeedConfig: "Needs setup",
    tgConnected: "Connected",
    tgDisconnected: "Disconnected",
    tgChecking: "Checking…",
    proxyOn: "Proxy on",
    panelUrl: "Panel URL",
    ssl: "SSL",
    port: "Port",
    yes: "Yes",
    no: "No",
    lastError: "Last error",
    clearError: "Clear",
    deliveryTitle: "Delivery & schedule",
    profile: "Resource profile",
  },
  ru: {
    logout: "Выход",
    tabDash: "Обзор",
    tabList: "Бэкапы",
    tabSettings: "Настройки",
    authSetupTitle: "Пароль панели бэкапа",
    authSetupDesc: "Первый вход: задайте надёжный пароль для этой панели.",
    lblSetupToken: "Токен установки (одноразовый)",
    authSetupTokenHint: "Вставьте токен, который установщик напечатал в конце.",
    lblCurrentPass: "Текущий пароль",
    errSetupToken: "Неверный токен установки. Скопируйте токен без пробелов.",
    errPassMismatch: "Пароль и подтверждение не совпадают.",
    errPassSet: "Пароль уже задан — используйте вход.",
    errWeakPass: "Слабый пароль. Минимум 12 символов: заглавные, строчные, цифра и спецсимвол.",
    errBadPass: "Неверный пароль.",
    errThrottle: "Слишком много попыток — подождите несколько минут.",
    errServer: "Ошибка сервера. Смотрите: journalctl -u pg-backup -n 50",
    errNetwork: "Краткий обрыв связи — повтор…",
    errUnauthorized: "Сессия истекла — войдите снова.",
    errSetupRequired: "Сначала задайте пароль панели бэкапа.",
    errPassWrite: "Не удалось сохранить пароль. Проверьте права файла или диск.",
    errJobNotFound: "Задача не найдена или устарела.",
    errBackupNotFound: "Файл бэкапа не найден.",
    errTokenMissing: "Токен стрима пуст.",
    errTelegramFailed: "Не удалось отправить в Telegram.",
    errTelegramTestFailed: "Тест Telegram не удался. Проверьте токен и чат.",
    errWebhookUnsafe: "URL вебхука не разрешён.",
    errValidation: "Некорректный ввод. Проверьте поля.",
    errUnknown: "Произошла ошибка. Попробуйте ещё раз.",
    authLoginTitle: "Вход в панель бэкапа",
    authLoginDesc: "Войдите с паролем этой панели.",
    lblPassword: "Пароль",
    lblPasswordConfirm: "Повтор пароля",
    authPolicy: "Минимум 12 символов: заглавные, строчные, цифра и спецсимвол.",
    btnSetup: "Сохранить и войти",
    btnLogin: "Войти",
    dashH2: "Панель",
    dashDesc: "Статус сервера, панели и последнего бэкапа в одном месте.",
    dashPgTitle: "Статус PasarGuard",
    dashPgSubOk: "Панель установлена на этом сервере и готова к бэкапу.",
    dashPgSubMissing: "PasarGuard не найден. Сначала установите панель на сервере.",
    btnOpenPanel: "Открыть панель PasarGuard",
    updateBannerTitle: "Доступно обновление",
    updateBannerSub: "Вышла версия {latest}. Обновить можно в Настройках.",
    btnUpdateGo: "К обновлению",
    setUpdateTitle: "Обновление панели бэкапа",
    setUpdateHint: "Проверьте GitHub и установите новую версию на этом сервере. Настройки и бэкапы сохраняются.",
    lblUpdateCurrent: "Текущая версия",
    lblUpdateLatest: "Последняя версия",
    lblUpdateChangelog: "Что нового",
    btnUpdateCheck: "Проверить обновления",
    btnUpdateApply: "Установить обновление",
    updateAvailable: "Доступна новая версия.",
    updateUpToDate: "У вас актуальная версия.",
    updateChecking: "Проверка…",
    updateApplying: "Установка обновления…",
    updateDone: "Обновление установлено. Сервис перезапускается.",
    updateFail: "Обновление не удалось",
    updateNoAnswer: "панель не ответила после обновления; проверьте службу pg-backup",
    updateCheckFail: "Не удалось проверить обновление",
    errorCleared: "Ошибка удалена",
    secHealthTitle: "Здоровье сервера и бэкапа",
    secPgTitle: "Детали панели",
    secStatsTitle: "Живая статистика",
    secBackupStatusTitle: "Бэкап и доставка",
    btnBackupNow: "Сделать полный бэкап сейчас",
    backupRunning: "Создание бэкапа…",
    backupDone: "Бэкап готов",
    backupFail: "Бэкап не удался",
    listH2: "Файлы бэкапов",
    listDesc: "Скачайте файл, отправьте в Telegram или стримом на другой сервер.",
    emptyList: "Бэкапов пока нет. Создайте полный бэкап кнопкой выше.",
    download: "Скачать",
    sendTg: "Telegram",
    sendStream: "Стрим",
    createAndStream: "Создать и отправить",
    createAndStreamCreating: "Создание бэкапа…",
    createAndStreamDone: "Бэкап создан и отправлен",
    remove: "Удалить",
    latestBackupTag: "Последний",
    backupsPath: "Путь хранения",
    modalOk: "OK",
    modalCancel: "Отмена",
    modalConfirm: "Подтвердить",
    modalNotice: "Сообщение",
    confirmDeleteTitle: "Удалить бэкап",
    tgTestOkTitle: "Тест Telegram",
    tgTestFailTitle: "Ошибка Telegram",
    tgTestOkBody: "Подключено — файл бэкапа отправлен в Telegram",
    tgSending: "Отправка в Telegram…",
    tgTesting: "Подключение и отправка тестового бэкапа…",
    tgSendOk: "Файл бэкапа отправлен в Telegram",
    tgSendFail: "Не удалось отправить в Telegram",
    tgAutoSent: "Бэкап также отправлен в Telegram",
    tgAutoFail: "Бэкап создан, но отправка в Telegram не удалась",
    streamFailTitle: "Ошибка стрима",
    clearErrorFailTitle: "Ошибка",
    confirmDelete: "Удалить этот бэкап?",
    setH2: "Настройки",
    setDesc: "Каждый блок отдельный — меняйте только то, что нужно.",
    setSchedTitle: "Авторасписание",
    setSchedHint: "Интервал и часовой пояс автоматического бэкапа.",
    lblEnable: "Включение",
    lblSchedEnabled: "Включение",
    lblSchedInterval: "Интервал",
    lblSchedTimezone: "Часовой пояс",
    lblSchedRunAt: "Фиксированное время (необязательно)",
    schedRunAtHint: "Работает только с интервалом «каждые 24 часа» (для коротких интервалов игнорируется). Ежедневно в это время (часовой пояс выше); если время сегодня уже прошло и бэкапа после него не было, он запустится сразу. Пусто = скользящий интервал.",
    tzTehran: "Тегеран",
    tzMoscow: "Москва",
    tzUtc: "UTC (мировое)",
    schedInterval30m: "Каждые 30 минут",
    schedInterval0_5: "Каждые 30 минут",
    schedInterval1: "Каждый 1 час",
    schedInterval2: "Каждые 2 часа",
    schedInterval3: "Каждые 3 часа",
    schedInterval6: "Каждые 6 часов",
    schedInterval8: "Каждые 8 часов",
    schedInterval12: "Каждые 12 часов",
    schedInterval24: "Каждые 24 часа",
    btnSaveSection: "Сохранить",
    btnGoBackups: "Бэкапы",
    btnGoSettings: "Настройки",
    saveFail: "Не сохранено",
    lblRetention: "Хранить последние N",
    lblRetentionDays: "Макс. возраст (дни)",
    retentionDaysHint: "0 = только по количеству. Например 7 — удалять старше 7 дней.",
    lblSchedTelegram: "Также отправлять автобэкап в Telegram",
    lblSchedNotifyFail: "Уведомлять при сбое расписания (Telegram)",
    lblRestoreTest: "Проверять каждый новый бэкап восстановлением во временную базу",
    btnBackupUpload: "Добавить бэкап",
    restoreHere: "Восстановить",
    testRestore: "Проверить",
    testRunning: "Восстановление во временную базу. Панель не затрагивается…",
    testOk: "Проверка прошла успешно ({s} с)",
    testBad: "Этот бэкап не восстанавливается",
    testNone: "Проверку не удалось запустить",
    testedTag: "Проверен",
    testedBadTag: "Не восстановить",
    uploadingBackup: "Загрузка бэкапа…",
    uploadedBackup: "Бэкап добавлен в список",
    lblTgEncrypt: "Пароль отправляемых файлов",
    tgEncryptHint: "С паролем файл закрывается AES-256, мастер спросит его при восстановлении. Забытый пароль восстановить нельзя.",
    tgEncryptOn: "Включено. Введите новый пароль, чтобы изменить.",
    btnTgEncryptOff: "Убрать пароль",
    schedNextHintEmpty: "Включите расписание, чтобы увидеть следующий запуск.",
    schedNextHint: "Следующий запуск: {time}",
    setTgTitle: "Telegram",
    setTgHint: "По желанию. На диске файл остаётся целым; дробится только при отправке в Telegram, если нужно.",
    lblTgEnabled: "Включение",
    lblTgToken: "Bot Token",
    lblTgChat: "Admin ID / Chat ID",
    lblTgTopic: "Topic ID (опционально)",
    tgTopicHint: "Для форум-групп Telegram; оставьте пустым, если не нужно.",
    lblTgChat2: "Второе назначение (Chat ID)",
    lblTgTopic2: "Topic второго назначения",
    tgDestHint: "Можно указать второй чат/топик — оба получат файл.",
    lblTgCaption: "Текст сообщения",
    tgCaptionHint: "Переменные: {date} {size} {db_type} {users} {nodes} {status} {filename} {parts}",
    btnTgTest: "Подключить и отправить бэкап",
    setWebhookTitle: "Webhook при сбое",
    setWebhookHint: "При сбое автобэкапа отправится JSON POST на этот URL.",
    lblWebhookUrl: "URL webhook (публичный HTTPS/HTTP)",
    lblWebhookEnabled: "Включение",
    setProxyTitle: "Прокси Telegram",
    setProxyHint: "Если Telegram недоступен напрямую, укажите прокси.",
    lblProxyEnabled: "Включение",
    lblProxyType: "Тип",
    lblTgApiBase: "URL API Telegram (необязательно)",
    tgApiBaseHint: "Если api.telegram.org заблокирован, укажите reverse-proxy или Cloudflare Worker. Пусто = по умолчанию.",
    lblProxyHost: "Хост",
    lblProxyPort: "Порт",
    lblProxyUser: "Пользователь",
    lblProxyPass: "Пароль прокси",
    setPassTitle: "Смена пароля панели",
    setPassHint: "Оставьте пустым, если пароль менять не нужно.",
    lblNewPass: "Новый пароль",
    lblNewPassConfirm: "Повтор нового пароля",
    btnSaveSettings: "Сохранить",
    saved: "Сохранено",
    streamH2: "Стрим в мастер",
    streamDesc: "ZIP остаётся на этом сервере; на мастер назначения уходит только копия. Сначала включите приём на назначении, потом отправляйте отсюда.",
    streamStep1: "На назначении: Мастер → Restore → Готов принимать стрим",
    streamStep2: "Скопируйте одноразовый токен (действует около 30 минут)",
    streamStep3: "Вставьте URL мастера и токен здесь и начните отправку",
    streamConnTitle: "Статус отправки",
    streamUrlHint: "Пример: http://203.0.113.10:7000 — порт, на котором слушает мастер назначения.",
    streamTokenHint: "Токен после кнопки «Готов принимать стрим» на мастере назначения.",
    streamIdle: "Готово",
    streamConnecting: "Подключение к назначению…",
    streamSending: "Отправка…",
    streamSuccess: "Отправка завершена",
    streamFail: "Отправка не удалась",
    lblStreamUrl: "URL мастера назначения",
    lblStreamToken: "Токен приёма с мастера назначения",
    btnStreamSend: "Начать отправку",
    btnCreateAndStream: "Создать и отправить",
    btnStreamBack: "Назад",
    users: "Пользователи",
    nodes: "Ноды",
    admins: "Админы",
    inbounds: "Inbounds",
    hosts: "Hosts",
    groups: "Groups",
    db: "БД",
    lastBackup: "Последний бэкап",
    noLast: "Пока нет бэкапа",
    size: "Размер",
    time: "Время",
    healthPg: "PasarGuard",
    healthDocker: "Docker",
    healthDisk: "Диск бэкапа",
    healthMem: "Свободная RAM",
    healthCpu: "CPU / Load",
    healthArchives: "Архивы бэкапа",
    healthSchedule: "Расписание",
    healthOk: "Готово",
    healthMissing: "Не найден",
    healthOff: "Выкл",
    freeOf: "свободно из",
    totalSize: "Общий размер",
    keepLast: "Хранение",
    scheduleOn: "Расписание вкл.",
    scheduleOff: "Расписание выкл.",
    telegramOn: "Telegram вкл.",
    telegramOff: "Telegram выкл.",
    telegramReady: "Настроено",
    telegramNeedConfig: "Нужна настройка",
    tgConnected: "Подключено",
    tgDisconnected: "Нет связи",
    tgChecking: "Проверка…",
    proxyOn: "Прокси вкл.",
    panelUrl: "URL панели",
    ssl: "SSL",
    port: "Порт",
    yes: "Да",
    no: "Нет",
    lastError: "Последняя ошибка",
    clearError: "Удалить",
    deliveryTitle: "Доставка и расписание",
    profile: "Профиль ресурсов",
  },
};

/** localStorage can throw in private/restricted browsers — never kill the panel script. */
function storageGet(key, fallback) {
  try {
    const value = localStorage.getItem(key);
    return value == null ? fallback : value;
  } catch (_) {
    return fallback;
  }
}

function storageSet(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (_) {
    /* ignore quota / privacy mode */
  }
}

let lang = storageGet("pg_backup_lang", "fa") || "fa";
let setupMode = false;
let pollTimer = null;
let backupProgressFadeTimer = null;
let backupProgressHideTimer = null;
let _modalResolver = null;
let _toastSeq = 0;

function showToast(message, type = "success", opts = {}) {
  const host = document.getElementById("backupToastHost");
  if (!host || !message) return;
  const kind = ["success", "error", "warning"].includes(type) ? type : "success";
  const el = document.createElement("div");
  el.className = `backup-toast is-${kind}`;
  el.setAttribute("role", kind === "error" ? "alert" : "status");
  el.dataset.toastId = String(++_toastSeq);
  const msg = document.createElement("div");
  msg.className = "backup-toast-msg";
  msg.textContent = message;
  const close = document.createElement("button");
  close.type = "button";
  close.className = "backup-toast-close";
  close.setAttribute("aria-label", "Close");
  close.textContent = "×";
  const remove = () => {
    if (!el.isConnected) return;
    el.classList.add("is-leaving");
    setTimeout(() => el.remove(), 280);
  };
  close.addEventListener("click", remove);
  el.appendChild(msg);
  el.appendChild(close);
  host.prepend(el);
  const ttl = typeof opts.ttl === "number" ? opts.ttl : (kind === "error" ? 9000 : 5200);
  if (ttl > 0) setTimeout(remove, ttl);
  // Keep sticky host from stacking forever
  while (host.children.length > 4) host.lastElementChild?.remove();
  if (opts.scroll !== false) {
    requestAnimationFrame(() => {
      try { window.scrollTo({ top: 0, behavior: "smooth" }); } catch (_) { window.scrollTo(0, 0); }
      try { host.scrollIntoView({ behavior: "smooth", block: "start" }); } catch (_) { host.scrollIntoView(true); }
    });
  }
}

function showBackupModal({ title, body, okText, cancelText, danger = false, showCancel = false }) {
  return new Promise((resolve) => {
    const overlay = document.getElementById("backupModal");
    const titleEl = document.getElementById("backupModalTitle");
    const bodyEl = document.getElementById("backupModalBody");
    const okBtn = document.getElementById("backupModalOk");
    const cancelBtn = document.getElementById("backupModalCancel");
    if (!overlay || !okBtn) {
      resolve(true);
      return;
    }
    if (_modalResolver) {
      _modalResolver(false);
      _modalResolver = null;
    }
    _modalResolver = resolve;
    titleEl.textContent = title || t("modalNotice");
    bodyEl.textContent = body || "";
    okBtn.textContent = okText || t("modalOk");
    okBtn.className = danger ? "btn btn-danger" : "btn btn-primary";
    if (showCancel) {
      cancelBtn.classList.remove("hidden");
      cancelBtn.textContent = cancelText || t("modalCancel");
    } else {
      cancelBtn.classList.add("hidden");
    }
    overlay.classList.remove("hidden");
    okBtn.focus();
  });
}

function closeBackupModal(result) {
  const overlay = document.getElementById("backupModal");
  if (overlay) overlay.classList.add("hidden");
  if (_modalResolver) {
    const r = _modalResolver;
    _modalResolver = null;
    r(!!result);
  }
}

function initBackupModal() {
  const overlay = document.getElementById("backupModal");
  const okBtn = document.getElementById("backupModalOk");
  const cancelBtn = document.getElementById("backupModalCancel");
  if (!overlay || overlay.dataset.ready) return;
  overlay.dataset.ready = "1";
  okBtn?.addEventListener("click", () => closeBackupModal(true));
  cancelBtn?.addEventListener("click", () => closeBackupModal(false));
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) closeBackupModal(false);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.classList.contains("hidden")) {
      closeBackupModal(false);
    }
  });
}

function t(key) {
  return (I18N[lang] && I18N[lang][key]) || (I18N.en[key] || key);
}

function setBackupLang(next) {
  lang = next;
  storageSet("pg_backup_lang", next);
  document.documentElement.lang = next;
  document.documentElement.dir = next === "fa" ? "rtl" : "ltr";
  syncLangMenu(next);
  applyI18n();
  // Skip dashboard refresh while panels are still hidden for boot.
  if (document.documentElement.classList.contains("is-booting")) return;
  if (!document.getElementById("panel-auth")?.classList.contains("active")) {
    refreshDashboard().catch(() => {});
    if (document.getElementById("panel-list")?.classList.contains("active")) {
      refreshList().catch(() => {});
    }
  }
}

const LANG_SHORT = { fa: "FA", en: "EN", ru: "RU" };

function syncLangMenu(code) {
  const current = LANG_SHORT[code] || String(code).toUpperCase();
  const label = document.getElementById("langCurrentLabel");
  if (label) label.textContent = current;
  const menu = document.getElementById("langMenu");
  if (menu) {
    menu.querySelectorAll("[data-lang]").forEach((li) => {
      const on = li.getAttribute("data-lang") === code;
      li.setAttribute("aria-selected", on ? "true" : "false");
      li.classList.toggle("is-active", on);
    });
  }
  const trigger = document.getElementById("langTrigger");
  if (trigger) trigger.setAttribute("aria-expanded", "false");
  document.getElementById("langSwitch")?.classList.remove("is-open");
  menu?.classList.add("hidden");
}

function initLangMenu() {
  const root = document.getElementById("langSwitch");
  const trigger = document.getElementById("langTrigger");
  const menu = document.getElementById("langMenu");
  if (!root || !trigger || !menu || root.dataset.ready) return;
  root.dataset.ready = "1";

  const close = () => {
    root.classList.remove("is-open");
    menu.classList.add("hidden");
    trigger.setAttribute("aria-expanded", "false");
  };

  trigger.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = root.classList.toggle("is-open");
    menu.classList.toggle("hidden", !open);
    trigger.setAttribute("aria-expanded", open ? "true" : "false");
  });

  menu.querySelectorAll("[data-lang]").forEach((li) => {
    li.addEventListener("click", (e) => {
      e.stopPropagation();
      const code = li.getAttribute("data-lang");
      close();
      if (code) setBackupLang(code);
    });
  });

  document.addEventListener("click", (e) => {
    if (!root.contains(e.target)) close();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") close();
  });
}

function applyI18n() {
  const map = [
    ["tabDash", "tabDash"], ["tabList", "tabList"], ["tabSettings", "tabSettings"],
    ["btnLogout", "logout"], ["lblPassword", "lblPassword"], ["lblPasswordConfirm", "lblPasswordConfirm"],
    ["authPolicy", "authPolicy"], ["dashPgTitle", "dashPgTitle"],
    ["dashH2", "dashH2"], ["dashDesc", "dashDesc"],
    ["btnBackupNowList", "btnBackupNow"],
    ["listH2", "listH2"], ["listDesc", "listDesc"],
    ["setH2", "setH2"], ["setDesc", "setDesc"], ["setSchedTitle", "setSchedTitle"], ["setSchedHint", "setSchedHint"],
    ["lblSchedInterval", "lblSchedInterval"], ["lblSchedTimezone", "lblSchedTimezone"], ["lblSchedRunAt", "lblSchedRunAt"], ["schedRunAtHint", "schedRunAtHint"],
    ["lblRetention", "lblRetention"], ["lblRetentionDays", "lblRetentionDays"], ["retentionDaysHint", "retentionDaysHint"],
    ["lblSchedTelegram", "lblSchedTelegram"], ["lblSchedNotifyFail", "lblSchedNotifyFail"],
    ["lblRestoreTest", "lblRestoreTest"],
    ["btnBackupUpload", "btnBackupUpload"],
    ["lblTgEncrypt", "lblTgEncrypt"],
    ["btnTgEncryptOff", "btnTgEncryptOff"],
    ["setTgTitle", "setTgTitle"], ["setTgHint", "setTgHint"], ["lblTgToken", "lblTgToken"],
    ["lblTgChat", "lblTgChat"], ["lblTgTopic", "lblTgTopic"], ["tgTopicHint", "tgTopicHint"],
    ["lblTgChat2", "lblTgChat2"], ["lblTgTopic2", "lblTgTopic2"], ["tgDestHint", "tgDestHint"],
    ["lblTgCaption", "lblTgCaption"], ["tgCaptionHint", "tgCaptionHint"],
    ["btnTgTest", "btnTgTest"],
    ["setWebhookTitle", "setWebhookTitle"], ["setWebhookHint", "setWebhookHint"], ["lblWebhookUrl", "lblWebhookUrl"],
    ["setProxyTitle", "setProxyTitle"], ["setProxyHint", "setProxyHint"],
    ["lblTgApiBase", "lblTgApiBase"], ["tgApiBaseHint", "tgApiBaseHint"], ["lblProxyType", "lblProxyType"], ["lblProxyHost", "lblProxyHost"], ["lblProxyPort", "lblProxyPort"],
    ["lblProxyUser", "lblProxyUser"], ["lblProxyPass", "lblProxyPass"],
    ["setUpdateTitle", "setUpdateTitle"], ["setUpdateHint", "setUpdateHint"],
    ["lblUpdateCurrent", "lblUpdateCurrent"], ["lblUpdateLatest", "lblUpdateLatest"],
    ["lblUpdateChangelog", "lblUpdateChangelog"],
    ["btnUpdateCheck", "btnUpdateCheck"], ["btnUpdateApply", "btnUpdateApply"],
    ["btnDashUpdateGo", "btnUpdateGo"], ["btnOpenPanel", "btnOpenPanel"],
    ["setPassTitle", "setPassTitle"], ["setPassHint", "setPassHint"],
    ["lblCurrentPass", "lblCurrentPass"], ["lblNewPass", "lblNewPass"], ["lblNewPassConfirm", "lblNewPassConfirm"],
    ["lblSetupToken", "lblSetupToken"], ["authSetupTokenHint", "authSetupTokenHint"],
    ["btnSaveSched", "btnSaveSection"], ["btnSaveTg", "btnSaveSection"],
    ["btnSaveWebhook", "btnSaveSection"], ["btnSaveProxy", "btnSaveSection"], ["btnSavePass", "btnSaveSection"],
    ["lblSchedEnabled", "lblSchedEnabled"], ["lblTgEnabled", "lblTgEnabled"],
    ["lblWebhookEnabled", "lblWebhookEnabled"], ["lblProxyEnabled", "lblProxyEnabled"],
    ["streamH2", "streamH2"], ["streamDesc", "streamDesc"], ["lblStreamUrl", "lblStreamUrl"],
    ["lblStreamToken", "lblStreamToken"], ["btnStreamSend", "btnStreamSend"], ["btnCreateAndStream", "btnCreateAndStream"], ["btnStreamBack", "btnStreamBack"],
    ["streamConnTitle", "streamConnTitle"], ["streamUrlHint", "streamUrlHint"], ["streamTokenHint", "streamTokenHint"],
  ];
  for (const [id, key] of map) {
    const el = document.getElementById(id);
    if (el) el.textContent = t(key);
  }
  const steps = document.getElementById("streamSteps");
  if (steps) {
    steps.innerHTML = [t("streamStep1"), t("streamStep2"), t("streamStep3")]
      .map((s) => `<li>${esc(s)}</li>`).join("");
  }
  setStreamStatusTag("idle");
  // Switch aria labels (title is visible; keep accessible name on the control)
  const switchLabels = [
    ["schedEnabled", "lblSchedEnabled"],
    ["schedTelegram", "lblSchedTelegram"],
    ["schedNotifyFail", "lblSchedNotifyFail"],
    ["restoreTest", "lblRestoreTest"],
    ["tgEnabled", "lblTgEnabled"],
    ["webhookEnabled", "lblWebhookEnabled"],
    ["proxyEnabled", "lblProxyEnabled"],
  ];
  for (const [id, key] of switchLabels) {
    const el = document.getElementById(id);
    if (el) el.setAttribute("aria-label", t(key));
  }
  initProxyTypeSelect();
  initSchedIntervalSelect();
  initSchedTimezoneSelect();
  initLangMenu();
  initBackupModal();
  document.getElementById("streamUrl")?.addEventListener("paste", maybeFillStreamFromPaste);
  document.getElementById("streamToken")?.addEventListener("paste", maybeFillStreamFromPaste);
  const tgEnableEl = document.getElementById("tgEnabled");
  if (tgEnableEl && !tgEnableEl.dataset.syncReady) {
    tgEnableEl.dataset.syncReady = "1";
    tgEnableEl.addEventListener("change", () => {
      if (tgEnableEl.checked) {
        const schedTg = document.getElementById("schedTelegram");
        if (schedTg) schedTg.checked = true;
      }
    });
  }
  syncLangMenu(lang);
  const clearBtn = document.getElementById("btnClearLastError");
  if (clearBtn) clearBtn.textContent = t("clearError");
  document.getElementById("authTitle").textContent = setupMode ? t("authSetupTitle") : t("authLoginTitle");
  document.getElementById("authDesc").textContent = setupMode ? t("authSetupDesc") : t("authLoginDesc");
  document.getElementById("btnAuthSubmit").textContent = setupMode ? t("btnSetup") : t("btnLogin");
}

const API_TIMEOUT_MS = 10000;
/** Probe talks to Telegram (often via proxy); must exceed server getMe timeout. */
const API_TELEGRAM_STATUS_TIMEOUT_MS = 45000;


/** Map backup API error codes / FastAPI validation to the active UI language. */
function localizeApiError(detail, status) {
  const codeOf = (raw) => {
    const s = String(raw || "").trim();
    if (!s) return "";
    if (s.startsWith("weak_password")) return "weak_password";
    if (s.startsWith("password_write_failed")) return "password_write_failed";
    if (s.startsWith("webhook_url_unsafe")) return "webhook_url_unsafe";
    return s;
  };

  let code = "";
  if (typeof detail === "string") {
    code = codeOf(detail);
  } else if (Array.isArray(detail)) {
    // FastAPI / Pydantic validation body
    const blob = JSON.stringify(detail).toLowerCase();
    if (
      blob.includes("password")
      || blob.includes("string_too_short")
      || blob.includes("min_length")
      || blob.includes("too_short")
    ) {
      code = "weak_password";
    } else {
      code = "validation_failed";
    }
  } else if (detail && typeof detail === "object") {
    if (typeof detail.detail === "string") code = codeOf(detail.detail);
    else if (detail.fa || detail.en || detail.ru) {
      return detail[lang] || detail.fa || detail.en || detail.ru || t("errUnknown");
    } else {
      code = codeOf(detail.message || detail.error || "");
    }
  }

  const map = {
    setup_token_invalid: "errSetupToken",
    password_mismatch: "errPassMismatch",
    password_already_set: "errPassSet",
    weak_password: "errWeakPass",
    invalid_password: "errBadPass",
    too_many_attempts: "errThrottle",
    password_write_failed: "errPassWrite",
    setup_required: "errSetupRequired",
    Unauthorized: "errUnauthorized",
    unauthorized: "errUnauthorized",
    job_not_found: "errJobNotFound",
    backup_not_found: "errBackupNotFound",
    token_missing: "errTokenMissing",
    telegram_failed: "errTelegramFailed",
    telegram_test_failed: "errTelegramTestFailed",
    webhook_url_unsafe: "errWebhookUnsafe",
    validation_failed: "errValidation",
    "Internal Server Error": "errServer",
  };

  if (status === 401 && (!code || code === "Unauthorized")) {
    return t("errUnauthorized");
  }
  if (map[code]) return t(map[code]);
  // Never dump raw JSON / English pydantic text to the user.
  if (typeof detail === "string" && detail && !detail.startsWith("{") && !detail.startsWith("[")) {
    // Unknown stable code → generic, not English server prose when it looks like a snake_case code
    if (/^[a-z][a-z0-9_.:-]+$/i.test(detail) && detail.includes("_")) return t("errUnknown");
  }
  if (status >= 500) return t("errServer");
  return t("errUnknown");
}

async function api(path, opts = {}) {
  // timeoutMs: 0 → no client abort (long background work must use jobs + short polls).
  let timeoutMs = API_TIMEOUT_MS;
  if (opts.timeoutMs === 0) timeoutMs = 0;
  else if (Number(opts.timeoutMs) > 0) timeoutMs = Number(opts.timeoutMs);
  const fetchOpts = { ...opts };
  delete fetchOpts.timeoutMs;

  const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = ctrl && timeoutMs > 0 ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
  let res;
  try {
    res = await fetch(path, {
      credentials: "same-origin",
      headers: { ...(fetchOpts.body instanceof FormData ? {} : { "Content-Type": "application/json" }), ...(fetchOpts.headers || {}) },
      ...fetchOpts,
      signal: ctrl ? ctrl.signal : fetchOpts.signal,
    });
  } catch (e) {
    const raw = (e && e.message) || "";
    const name = (e && e.name) || "";
    // Safari/WebKit often reports transient fetch failures as "Load failed".
    if (
      name === "AbortError"
      || /load failed|failed to fetch|networkerror|network request failed|aborted/i.test(raw)
    ) {
      throw new Error(t("errNetwork"));
    }
    throw new Error(raw || t("errNetwork"));
  } finally {
    if (timer) clearTimeout(timer);
  }
  let data = null;
  const ct = res.headers.get("content-type") || "";
  if (ct.includes("application/json")) data = await res.json();
  else data = await res.text();
  if (!res.ok) {
    const detail = (data && data.detail) || data || res.statusText;
    throw new Error(localizeApiError(detail, res.status));
  }
  return data;
}

function showPanel(id) {
  document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
  document.getElementById(id)?.classList.add("active");
}

function showBackupTab(tab) {
  document.getElementById("backupTabs").classList.remove("hidden");
  document.getElementById("btnLogout").classList.remove("hidden");
  document.querySelectorAll("#backupTabs .backup-tab").forEach((s) => {
    s.classList.toggle("active", s.dataset.tab === tab);
  });
  if (tab === "dash") {
    showPanel("panel-dash");
    refreshDashboard().catch(() => {});
  } else if (tab === "list") {
    showPanel("panel-list");
    refreshList().catch(() => {});
  } else if (tab === "settings") {
    showPanel("panel-settings");
    loadSettingsForm().catch(() => {});
  } else if (tab === "stream") {
    showPanel("panel-stream");
  }
  // Always open the destination from the top (nav buttons sit mid/bottom of dash).
  const jumpTop = () => {
    try { window.scrollTo({ top: 0, left: 0, behavior: "auto" }); } catch (_) { window.scrollTo(0, 0); }
    document.documentElement.scrollTop = 0;
    document.body.scrollTop = 0;
  };
  jumpTop();
  requestAnimationFrame(jumpTop);
}

function humanSize(n) {
  if (n == null || Number.isNaN(Number(n))) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = Number(n);
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return (i === 0 ? String(Math.round(v)) : v.toFixed(1)) + " " + units[i];
}

/** Simplify ISO/UTC timestamps like 2026-08-29T12:34:56Z → 2026/08/29 12:34 */
function formatSimpleTime(iso) {
  if (!iso) return "—";
  const s = String(iso).trim();
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
  if (m) return `${m[1]}/${m[2]}/${m[3]} ${m[4]}:${m[5]}`;
  return s.replace("T", " ").replace(/Z$/, "").replace(/\.\d+/, "").slice(0, 16);
}

function metricCard({ tone, icon, label, value, sub, subHtml, status, valueLtr = true, hintLtr = false }) {
  const statusCls = status ? ` is-${status}` : "";
  const valueDir = valueLtr ? ' dir="ltr"' : "";
  const hintDir = hintLtr ? ' dir="ltr"' : "";
  let hint = "";
  if (subHtml) {
    hint = `<p class="backup-health-hint">${subHtml}</p>`;
  } else if (sub) {
    hint = `<p class="backup-health-hint"${hintDir}>${esc(sub)}</p>`;
  }
  return `<article class="backup-health-card">
    <span class="choice-icon ${tone}" aria-hidden="true">${icon}</span>
    <div class="backup-health-body">
      <p class="backup-health-label">${esc(label)}</p>
      <p class="backup-health-value${statusCls}"${valueDir}>${esc(value)}</p>
      ${hint}
    </div>
  </article>`;
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

async function boot() {
  let settled = false;
  const safety = setTimeout(() => {
    if (settled) return;
    // Never leave the UI blank if setup/session probes hang on slow links.
    finishBoot();
    if (!document.querySelector(".panel.active")) showPanel("panel-auth");
  }, 5000);
  window.__pgBootSafety = safety;

  try {
    // Paint i18n first while panels are still hidden, then reveal ASAP.
    setBackupLang(lang);
    const st = await api("/api/setup/status", { timeoutMs: 8000 });
    const verEl = document.getElementById("appVersion");
    if (verEl) verEl.textContent = "v" + (st.version || "4.4.5");
    setupMode = !st.password_set;
    window.__setupTokenRequired = !!st.setup_token_required;
    document.getElementById("authConfirmWrap")?.classList.toggle("hidden", !setupMode);
    document.getElementById("authSetupTokenWrap")?.classList.toggle(
      "hidden",
      !(setupMode && window.__setupTokenRequired)
    );
    applyI18n();

    if (!setupMode) {
      try {
        // Lightweight session probe — do not load the heavy dashboard twice.
        await api("/api/session", { timeoutMs: 5000 });
        settled = true;
        finishBoot();
        enterApp();
        return;
      } catch (_) { /* need login */ }
    }
    settled = true;
    finishBoot();
    showPanel("panel-auth");
  } catch (e) {
    settled = true;
    finishBoot();
    showPanel("panel-auth");
    const err = document.getElementById("authError");
    if (err) {
      err.textContent = e.message || String(e);
      err.classList.remove("hidden");
    }
  } finally {
    if (!settled) {
      settled = true;
      finishBoot();
      if (!document.querySelector(".panel.active")) showPanel("panel-auth");
    }
  }
}

function finishBoot() {
  if (window.__pgBootSafety) {
    clearTimeout(window.__pgBootSafety);
    window.__pgBootSafety = null;
  }
  document.documentElement.classList.remove("is-booting");
  document.body.classList.add("is-booted");
  const splash = document.getElementById("bootSplash");
  if (splash) splash.hidden = true;
}


function enterApp() {
  showBackupTab("dash");
}

async function submitAuth() {
  const err = document.getElementById("authError");
  err.classList.add("hidden");
  const password = document.getElementById("authPassword").value;
  try {
    if (setupMode) {
      const password_confirm = document.getElementById("authPasswordConfirm").value;
      const body = { password, password_confirm };
      if (window.__setupTokenRequired) {
        body.setup_token = document.getElementById("authSetupToken").value.trim();
      }
      await api("/api/setup/password", {
        method: "POST",
        body: JSON.stringify(body),
      });
    } else {
      await api("/api/login", { method: "POST", body: JSON.stringify({ password }) });
    }
    enterApp();
  } catch (e) {
    err.textContent = e.message || String(e);
    err.classList.remove("hidden");
  }
}

async function logoutBackup() {
  try { await api("/api/logout", { method: "POST", body: "{}" }); } catch (_) {}
  location.href = "/login";
}

async function refreshDashboard() {
  const data = await api("/api/dashboard");
  const sys = data.system || {};
  const health = data.health || {};
  const access = data.panel_access || {};
  const tg = data.telegram || {};
  const sched = data.schedule || {};
  const installed = data.pasarguard_installed;

  const pgCard = document.getElementById("dashPgCard");
  pgCard.className = "info-box backup-section-card backup-pg-card backup-status-card";
  pgCard.classList.toggle("is-detailed", true);
  const pgIcon = document.getElementById("dashPgIcon");
  if (pgIcon) {
    pgIcon.className = installed ? "choice-icon icon-tone-blue" : "choice-icon icon-tone-yellow";
  }
  document.getElementById("dashPgSub").textContent = installed ? t("dashPgSubOk") : t("dashPgSubMissing");

  const specs = document.getElementById("dashPgSpecs");
  const panelPath = access.dashboard_path || access.root_path || "/dashboard/";
  specs.innerHTML = [
    ["PasarGuard", installed ? "OK" : "—"],
    [t("db"), access.db_type || sys.pasarguard_db || "—"],
    [t("port"), access.port || "—"],
    ["Path", panelPath],
    [t("ssl"), access.ssl == null ? "—" : (access.ssl ? t("yes") : t("no"))],
    ["Host", access.host || access.domain || access.ip || "—"],
  ].map(([label, value]) => `
    <div class="specs-item">
      <span class="specs-label">${esc(label)}</span>
      <span class="specs-value" dir="ltr" title="${esc(value)}">${esc(value)}</span>
    </div>
  `).join("");

  const actions = document.getElementById("dashPgActions");
  const btnPanel = document.getElementById("btnOpenPanel");
  const urlEl = document.getElementById("dashPgUrl");
  const panelUrl = access.login_url || access.url || access.public_url || access.public_http_url || "";
  if (actions && btnPanel && urlEl) {
    if (installed && panelUrl) {
      actions.hidden = false;
      btnPanel.href = panelUrl;
      btnPanel.textContent = t("btnOpenPanel");
      urlEl.textContent = panelUrl;
    } else {
      actions.hidden = true;
      btnPanel.removeAttribute("href");
      urlEl.textContent = "";
    }
  }

  renderUpdateBanner(data.update || {});
  const diskFree = health.backup_disk_free_bytes;
  const diskTotal = health.backup_disk_total_bytes;
  const memFree = health.memory_available_bytes;
  const load = health.load_ratio_1m;
  const schedInterval = normalizeSchedInterval(sched.interval_hours);
  const schedLabel = schedIntervalLabel(schedInterval);
  const nextLocal = (sched.next_run && sched.next_run.at_local) || sched.last_success_local || "";
  const tz = sched.timezone || "UTC";
  document.getElementById("dashHealthGrid").innerHTML = [
    metricCard({
      tone: "icon-tone-blue",
      icon: ICONS.shield,
      label: t("healthPg"),
      value: installed ? t("healthOk") : t("healthMissing"),
      status: installed ? "ok" : "warn",
      valueLtr: false,
      sub: access.db_type || sys.pasarguard_db || "—",
      hintLtr: true,
    }),
    metricCard({
      tone: "icon-tone-cyan",
      icon: ICONS.docker,
      label: t("healthDocker"),
      value: sys.docker ? t("healthOk") : t("healthMissing"),
      status: sys.docker ? "ok" : "off",
      valueLtr: false,
      subHtml: `${esc(t("profile"))}: <bdi dir="ltr">${esc(health.profile || "—")}</bdi>`,
    }),
    metricCard({
      tone: "icon-tone-orange",
      icon: ICONS.disk,
      label: t("healthDisk"),
      value: humanSize(diskFree),
      subHtml: diskTotal != null
        ? `${esc(t("freeOf"))} <bdi dir="ltr">${esc(humanSize(diskTotal))}</bdi>`
        : "",
    }),
    metricCard({
      tone: "icon-tone-green",
      icon: ICONS.cpu,
      label: t("healthMem"),
      value: memFree != null ? humanSize(memFree) : "—",
      subHtml: health.cpu_count != null
        ? `<bdi dir="ltr">CPU ${esc(health.cpu_count)} · load ${esc(load ?? "—")}</bdi>`
        : "",
    }),
    metricCard({
      tone: "icon-tone-yellow",
      icon: ICONS.archive,
      label: t("healthArchives"),
      value: String(data.backup_count ?? 0),
      subHtml: `${esc(t("totalSize"))}: <bdi dir="ltr">${esc(humanSize(data.backup_total_bytes))}</bdi>`,
    }),
    metricCard({
      tone: "icon-tone-blue",
      icon: ICONS.clock,
      label: t("healthSchedule"),
      value: sched.enabled ? schedLabel : t("healthOff"),
      status: sched.enabled ? "ok" : "off",
      valueLtr: false,
      subHtml: sched.enabled
        ? `<bdi dir="ltr">${esc(tz)}</bdi>${nextLocal ? ` · <bdi dir="ltr">${esc(nextLocal)}</bdi>` : ""}`
        : `${esc(t("keepLast"))}: <bdi dir="ltr">${esc(data.retention_count || 10)}</bdi>`,
    }),
  ].join("");

  const last = data.last_backup;
  const lastBox = document.getElementById("dashLast");
  const goBackupsBtn = `<button type="button" class="btn btn-primary btn-sm backup-dash-nav-btn" onclick="showBackupTab('list')">${esc(t("btnGoBackups"))}</button>`;
  if (!last) {
    lastBox.classList.remove("is-detailed");
    lastBox.innerHTML = `<div class="backup-section-head">
      <span class="choice-icon icon-tone-yellow" aria-hidden="true">${ICONS.archive}</span>
      <div class="backup-section-head-body"><h3 style="margin:0;font-size:1rem;line-height:1.35">${esc(t("lastBackup"))}</h3>
      <p class="desc-sm" style="margin:2px 0 0">${esc(t("noLast"))}</p></div>
      ${goBackupsBtn}</div>`;
  } else {
    const c = last.counts || {};
    lastBox.classList.add("is-detailed");
    lastBox.innerHTML = `<div class="backup-section-head">
      <span class="choice-icon icon-tone-green" aria-hidden="true">${ICONS.archive}</span>
      <div class="backup-section-head-body"><h3 style="margin:0;font-size:1rem;line-height:1.35">${esc(t("lastBackup"))}</h3>
      <p class="desc-sm" style="margin:2px 0 0;word-break:break-all">${esc(last.filename || last.backup_id)}</p></div>
      ${goBackupsBtn}</div>
      <div class="specs-grid backup-last-specs">
        <div class="specs-item"><span class="specs-label">${esc(t("size"))}</span><span class="specs-value" dir="ltr">${esc(humanSize(last.size_bytes))}</span></div>
        <div class="specs-item"><span class="specs-label">${esc(t("db"))}</span><span class="specs-value">${esc(last.db_type || "—")}</span></div>
        <div class="specs-item"><span class="specs-label">${esc(t("users"))}</span><span class="specs-value" dir="ltr">${esc(c.users ?? "—")}</span></div>
        <div class="specs-item"><span class="specs-label">${esc(t("nodes"))}</span><span class="specs-value" dir="ltr">${esc(c.nodes ?? "—")}</span></div>
        <div class="specs-item"><span class="specs-label">${esc(t("admins"))}</span><span class="specs-value" dir="ltr">${esc(c.admins ?? "—")}</span></div>
        <div class="specs-item"><span class="specs-label">${esc(t("inbounds"))}</span><span class="specs-value" dir="ltr">${esc(c.inbounds ?? "—")}</span></div>
        <div class="specs-item"><span class="specs-label">${esc(t("time"))}</span><span class="specs-value" dir="ltr">${esc(formatSimpleTime(last.created_at))}</span></div>
      </div>`;
  }

  const delivery = document.getElementById("dashDelivery");
  delivery.classList.add("is-detailed");
  // Paint immediately with config-only status; probe Telegram in the background.
  const tgTagClass = "is-unknown";
  const tgTagLabel = t("tgChecking");
  const goSettingsBtn = `<button type="button" class="btn btn-primary btn-sm backup-dash-nav-btn" onclick="showBackupTab('settings')">${esc(t("btnGoSettings"))}</button>`;
  delivery.innerHTML = `<div class="backup-section-head">
      <span class="choice-icon icon-tone-cyan" aria-hidden="true">${ICONS.send}</span>
      <div class="backup-section-head-body"><h3 style="margin:0;font-size:1rem;line-height:1.35">${esc(t("deliveryTitle"))} <span class="backup-status-tag ${tgTagClass}" id="dashTgStatusTag">${esc(tgTagLabel)}</span></h3>
      <p class="desc-sm" style="margin:2px 0 0">${esc(tg.enabled ? t("telegramOn") : t("telegramOff"))} · ${esc(tg.configured ? t("telegramReady") : t("telegramNeedConfig"))}</p></div>
      ${goSettingsBtn}</div>
      <div class="backup-item-chips">
        <span class="backup-chip">${esc(sched.enabled ? t("scheduleOn") : t("scheduleOff"))}</span>
        ${sched.enabled ? `<span class="backup-chip">${esc(schedLabel)}</span>` : ""}
        <span class="backup-chip">${esc(tg.proxy_enabled ? t("proxyOn") : "Proxy —")}</span>
      </div>`;

  setTelegramStatusTag({ checking: true });
  refreshTelegramStatusTag()
    .then((st) => {
      const el = document.getElementById("dashTgStatusTag");
      if (!el) return;
      const connected = !!(st && st.connected);
      el.classList.remove("is-connected", "is-disconnected", "is-unknown");
      el.classList.add(connected ? "is-connected" : "is-disconnected");
      el.textContent = connected ? t("tgConnected") : t("tgDisconnected");
    })
    .catch(() => {
      const el = document.getElementById("dashTgStatusTag");
      if (!el) return;
      el.classList.remove("is-connected", "is-disconnected", "is-unknown");
      el.classList.add("is-disconnected");
      el.textContent = t("tgDisconnected");
    });

  const errBox = document.getElementById("dashError");
  const errBody = document.getElementById("dashErrorBody");
  const clearBtn = document.getElementById("btnClearLastError");
  if (clearBtn) clearBtn.textContent = t("clearError");
  if (data.last_error && data.last_error.message) {
    errBox.classList.remove("hidden");
    if (errBody) {
      errBody.innerHTML = `<strong>${esc(t("lastError"))}</strong><br>${esc(data.last_error.at || "")} · ${esc(data.last_error.message)}`;
    }
  } else {
    errBox.classList.add("hidden");
    if (errBody) errBody.textContent = "";
  }
}

async function createBackupNow() {
  const box = document.getElementById("backupProgress");
  const title = document.getElementById("backupProgressTitle");
  const logEl = document.getElementById("backupProgressLog");
  const track = box?.querySelector(".backup-progress-track");
  const bar = document.getElementById("backupProgressBar");
  const pctEl = document.getElementById("backupProgressPct");
  const listBtn = document.getElementById("btnBackupNowList");
  showBackupTab("list");
  clearTimeout(backupProgressFadeTimer);
  clearTimeout(backupProgressHideTimer);
  box.classList.remove("hidden", "is-success", "is-error", "is-fading", "is-success-compact");
  box.classList.add("is-running");
  title.textContent = t("backupRunning");
  logEl.classList.remove("hidden");
  track?.classList.remove("hidden");
  logEl.textContent = "";
  setBackupProgressUI(0);
  if (listBtn) listBtn.disabled = true;
  try {
    const job = await api("/api/backups/create", { method: "POST", body: "{}" });
    const done = await pollJob(job.job_id, title, logEl, box);
    box.classList.remove("is-running");
    box.classList.add("is-success", "is-success-compact");
    setBackupProgressUI(100);
    title.textContent = t("backupDone") + (done.filename ? ": " + done.filename : "");
    logEl.classList.add("hidden");
    track?.classList.add("hidden");
    if (pctEl) pctEl.classList.add("hidden");
    // Backup success is independent of Telegram. Toast immediately; TG may follow.
    showToast(t("backupDone") + (done.filename ? ": " + done.filename : ""), "success");
    watchTelegramAfterBackup(done.job_id || job.job_id);
    await refreshDashboard();
    await refreshList();
    backupProgressFadeTimer = setTimeout(() => {
      box.classList.add("is-fading");
      backupProgressHideTimer = setTimeout(() => {
        box.classList.add("hidden");
        box.classList.remove("is-fading", "is-success", "is-success-compact", "is-error", "is-running");
        logEl.classList.remove("hidden");
        track?.classList.remove("hidden");
        pctEl?.classList.remove("hidden");
        setBackupProgressUI(0);
      }, 550);
    }, 4200);
  } catch (e) {
    box.classList.remove("is-running", "is-success-compact");
    box.classList.add("is-error");
    title.textContent = t("backupFail") + ": " + e.message;
    logEl.classList.remove("hidden");
    track?.classList.remove("hidden");
    pctEl?.classList.remove("hidden");
    showToast(t("backupFail") + ": " + e.message, "error");
  } finally {
    if (listBtn) listBtn.disabled = false;
  }
}

/** After backup success, optionally surface Telegram result without blocking create. */
async function watchTelegramAfterBackup(jobId) {
  if (!jobId) return;
  const deadline = Date.now() + 180000;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1200));
    try {
      const job = await api("/api/backups/jobs/" + encodeURIComponent(jobId));
      if (!job || job.status !== "success") return;
      const tg = job.telegram;
      if (!tg) continue;
      if (tg.skipped) return;
      if (tg.ok) {
        showToast(t("tgAutoSent"), "success");
        return;
      }
      if (tg.ok === false) {
        showToast(t("tgAutoFail") + (tg.error ? ": " + tg.error : ""), "warning");
        return;
      }
    } catch (_) {
      // Keep watching; transient poll errors must not undo backup success.
    }
  }
}

function setBackupProgressUI(pct) {
  const bar = document.getElementById("backupProgressBar");
  const pctEl = document.getElementById("backupProgressPct");
  const n = Math.max(0, Math.min(100, Number(pct) || 0));
  if (bar) {
    bar.style.width = n + "%";
    bar.classList.add("is-green");
  }
  if (pctEl) pctEl.textContent = Math.round(n) + "%";
}

async function pollJob(jobId, title, logEl, box) {
  const started = Date.now();
  const hardDeadlineMs = 45 * 60 * 1000;
  let consecutiveErrors = 0;
  return new Promise((resolve, reject) => {
    const tick = async () => {
      try {
        const job = await api("/api/backups/jobs/" + jobId);
        consecutiveErrors = 0;
        logEl.textContent = (job.logs || []).join("\n");
        logEl.scrollTop = logEl.scrollHeight;
        const pct = Number(job.progress);
        if (!Number.isNaN(pct)) setBackupProgressUI(pct);
        if (job.phase && job.status === "running") {
          title.textContent = t("backupRunning") + " · " + job.phase;
        }
        if (job.status === "success") {
          setBackupProgressUI(100);
          title.textContent = t("backupDone") + (job.filename ? ": " + job.filename : "");
          resolve(job);
          return;
        }
        if (job.status === "error") {
          if (box) {
            box.classList.remove("is-running");
            box.classList.add("is-error");
          }
          title.textContent = t("backupFail") + ": " + (job.error || "");
          reject(new Error(job.error || "error"));
          return;
        }
        pollTimer = setTimeout(tick, 700);
      } catch (e) {
        consecutiveErrors += 1;
        const elapsed = Date.now() - started;
        // Transient fetch blips ("Load failed") must not abort a running backup.
        if (elapsed < hardDeadlineMs && consecutiveErrors <= 25) {
          if (title && consecutiveErrors === 1) {
            title.textContent = t("backupRunning") + " · " + t("errNetwork");
          }
          pollTimer = setTimeout(tick, Math.min(2500, 350 * consecutiveErrors));
          return;
        }
        reject(e);
      }
    };
    tick();
  });
}

let wizardPort = 7000;

function testedTag(result) {
  if (!result || result.ok === null) return "";
  return `<span class="backup-chip ${result.ok ? "is-ok" : "is-bad"}" title="${esc(result.error || result.at || "")}">${t(result.ok ? "testedTag" : "testedBadTag")}</span>`;
}

/** The wizard does the restore; it finds this backup on the same server. */
function restoreBackup(id) {
  window.open(`${location.protocol}//${location.hostname}:${wizardPort}/#restore=${encodeURIComponent(id)}`, "_blank", "noopener");
}

async function testBackup(id, btn) {
  btn.disabled = true;
  showToast(t("testRunning"), "warning", { ttl: 8000 });
  try {
    const r = await api(`/api/backups/${encodeURIComponent(id)}/test`, { method: "POST", body: "{}", timeoutMs: 3600000 });
    if (r.ok) showToast(t("testOk").replace("{s}", r.seconds), "success");
    else showToast(`${t(r.ok === false ? "testBad" : "testNone")}: ${r.error}`, "error", { ttl: 15000 });
    refreshList();
  } catch (e) {
    showToast(`${t("testNone")}: ${e.message || e}`, "error");
    btn.disabled = false;
  }
}

async function uploadBackup(input) {
  const file = input.files[0];
  input.value = "";
  if (!file) return;
  showToast(t("uploadingBackup"), "warning", { ttl: 60000 });
  const form = new FormData();
  form.append("file", file);
  try {
    await api("/api/backups/upload", { method: "POST", body: form, timeoutMs: 3600000 });
    showToast(t("uploadedBackup"), "success");
    refreshList();
  } catch (e) {
    showToast(`${t("saveFail")}: ${e.message || e}`, "error");
  }
}

async function refreshList() {
  const data = await api("/api/backups");
  wizardPort = data.wizard_port;
  const root = document.getElementById("backupList");
  const pathEl = document.getElementById("listBackupPath");
  if (pathEl) {
    const p = data.backups_path || "";
    if (p) {
      pathEl.hidden = false;
      pathEl.textContent = `${t("backupsPath")}: ${p}`;
    } else {
      pathEl.hidden = true;
      pathEl.textContent = "";
    }
  }
  const items = data.items || [];
  if (!items.length) {
    root.innerHTML = `<div class="info-box backup-empty">
      <span class="choice-icon icon-tone-yellow" aria-hidden="true">${ICONS.empty}</span>
      <p>${t("emptyList")}</p>
    </div>`;
    return;
  }
  root.innerHTML = items.map((it, idx) => {
    const m = it.manifest || {};
    const c = m.counts || {};
    const latest = idx === 0
      ? `<span class="backup-latest-tag">${esc(t("latestBackupTag"))}</span>`
      : "";
    return `<div class="backup-item${idx === 0 ? " is-latest" : ""}">
      <div class="backup-item-head">
        <div style="display:flex;gap:12px;align-items:flex-start;min-width:0">
          <span class="choice-icon icon-tone-blue" aria-hidden="true">${ICONS.archive}</span>
          <div style="min-width:0">
            <strong>${esc(it.filename)}${latest}</strong>
            <div class="backup-item-meta" dir="ltr">${esc(formatSimpleTime(it.mtime) || it.mtime || "")} · ${esc(m.db_type || "?")}</div>
          </div>
        </div>
        <span class="backup-item-badge" dir="ltr">${humanSize(it.size_bytes)}</span>
      </div>
      <div class="backup-item-chips">
        <span class="backup-chip">${t("users")}: ${c.users ?? "—"}</span>
        <span class="backup-chip">${t("nodes")}: ${c.nodes ?? "—"}</span>
        <span class="backup-chip">${t("admins")}: ${c.admins ?? "—"}</span>
        <span class="backup-chip">${t("inbounds")}: ${c.inbounds ?? "—"}</span>
        ${testedTag(m.restore_test)}
      </div>
      <div class="backup-item-actions">
        <a class="btn-list-action is-download" href="/api/backups/${encodeURIComponent(it.id)}/download">${ICONS.download}<span>${t("download")}</span></a>
        <button type="button" class="btn-list-action is-stream" onclick="restoreBackup('${it.id}')">${ICONS.refresh}<span>${t("restoreHere")}</span></button>
        <button type="button" class="btn-list-action is-tg" onclick="testBackup('${it.id}', this)">${ICONS.shield}<span>${t("testRestore")}</span></button>
        <button type="button" class="btn-list-action is-tg" onclick="sendTelegram('${it.id}')">${ICONS.send}<span>${t("sendTg")}</span></button>
        <button type="button" class="btn-list-action is-stream" onclick="openStream('${it.id}')">${ICONS.stream}<span>${t("sendStream")}</span></button>
        <button type="button" class="btn-list-action is-delete" onclick="deleteBackup('${it.id}')">${ICONS.trash}<span>${t("remove")}</span></button>
      </div>
    </div>`;
  }).join("");
}

async function pollTelegramJob(jobId, { onTick } = {}) {
  const started = Date.now();
  const hardDeadlineMs = 45 * 60 * 1000;
  let consecutiveErrors = 0;
  while (Date.now() - started < hardDeadlineMs) {
    try {
      const job = await api("/api/telegram/jobs/" + encodeURIComponent(jobId));
      consecutiveErrors = 0;
      if (typeof onTick === "function") onTick(job);
      if (job.status === "success") return job;
      if (job.status === "error") {
        const err = new Error(job.error || t("tgSendFail"));
        err.isTelegramJobError = true;
        throw err;
      }
    } catch (e) {
      if (e && e.isTelegramJobError) throw e;
      consecutiveErrors += 1;
      if (consecutiveErrors > 25) throw e;
    }
    await new Promise((r) => setTimeout(r, Math.min(2000, 400 + consecutiveErrors * 200)));
  }
  throw new Error(t("tgSendFail"));
}

async function sendTelegram(id) {
  try {
    showToast(t("tgSending"), "warning", { ttl: 4000 });
    const started = await api("/api/backups/" + encodeURIComponent(id) + "/telegram", {
      method: "POST",
      body: "{}",
    });
    // Legacy sync response (older builds): { ok, parts, ... }
    if (started && started.ok === true && !started.job_id) {
      showToast(t("tgSendOk") + (started.parts ? ` · parts=${started.parts}` : ""), "success");
      return;
    }
    if (!started || !started.job_id) {
      throw new Error(t("tgSendFail"));
    }
    const job = await pollTelegramJob(started.job_id);
    const parts = job.result && job.result.parts;
    showToast(t("tgSendOk") + (parts ? ` · parts=${parts}` : ""), "success");
  } catch (e) {
    showToast(t("tgSendFail") + ": " + (e.message || e), "error");
  }
}

async function deleteBackup(id) {
  const ok = await showBackupModal({
    title: t("confirmDeleteTitle"),
    body: t("confirmDelete"),
    okText: t("modalConfirm"),
    showCancel: true,
    danger: true,
  });
  if (!ok) return;
  await api("/api/backups/" + encodeURIComponent(id), { method: "DELETE" });
  refreshList();
  refreshDashboard();
}

async function openStream(id) {
  document.getElementById("streamBackupId").value = id;
  try {
    const settings = await api("/api/settings");
    document.getElementById("streamUrl").value = (settings.stream && settings.stream.default_dest_url) || "";
  } catch (_) {
    document.getElementById("streamUrl").value = "";
  }
  document.getElementById("streamToken").value = "";
  document.getElementById("streamMsg").classList.add("hidden");
  document.getElementById("streamProgress").classList.add("hidden");
  setStreamStatusTag("idle");
  showBackupTab("stream");
}

function setStreamStatusTag(state) {
  const el = document.getElementById("streamStatusTag");
  if (!el) return;
  el.classList.remove("is-connected", "is-disconnected", "is-unknown");
  const map = {
    idle: ["is-unknown", "streamIdle"],
    connecting: ["is-unknown", "streamConnecting"],
    sending: ["is-unknown", "streamSending"],
    success: ["is-connected", "streamSuccess"],
    error: ["is-disconnected", "streamFail"],
  };
  const [cls, key] = map[state] || map.idle;
  el.classList.add(cls);
  el.textContent = t(key);
}

function setStreamProgressUI({ title, pct, meta, running }) {
  const box = document.getElementById("streamProgress");
  const bar = document.getElementById("streamProgressBar");
  const titleEl = document.getElementById("streamProgressTitle");
  const metaEl = document.getElementById("streamProgressMeta");
  box.classList.remove("hidden", "is-running", "is-success", "is-error");
  if (running) box.classList.add("is-running");
  titleEl.textContent = title || "";
  metaEl.textContent = meta || "";
  const width = Math.max(0, Math.min(100, Number(pct) || 0));
  bar.style.width = width + "%";
  bar.style.animation = running && width < 100 ? "" : "none";
}

function parseStreamPaste(raw) {
  const text = String(raw || "").trim();
  if (!text) return null;
  const lines = text.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  if (lines.length >= 2) {
    const url = lines[0];
    const token = lines.slice(1).join("").trim();
    if (/^https?:\/\//i.test(url) && token.length >= 8) return { url, token };
  }
  const m = text.match(/^(https?:\/\/\S+)\s+(\S{8,})$/i);
  if (m) return { url: m[1], token: m[2] };
  return null;
}

function maybeFillStreamFromPaste(ev) {
  const pasted = (ev.clipboardData || window.clipboardData)?.getData("text");
  const parsed = parseStreamPaste(pasted);
  if (!parsed) return;
  const urlEl = document.getElementById("streamUrl");
  const tokEl = document.getElementById("streamToken");
  if (!urlEl || !tokEl) return;
  const targetId = ev.target && ev.target.id;
  if (targetId === "streamUrl" || (!urlEl.value.trim() && !tokEl.value.trim())) {
    urlEl.value = parsed.url;
    tokEl.value = parsed.token;
    ev.preventDefault();
  }
}

async function createAndStream() {
  const msg = document.getElementById("streamMsg");
  const btn = document.getElementById("btnCreateAndStream");
  const sendBtn = document.getElementById("btnStreamSend");
  if (msg) {
    msg.classList.add("hidden");
    msg.textContent = "";
  }
  setStreamStatusTag("connecting");
  setStreamProgressUI({ title: t("createAndStreamCreating"), pct: 2, meta: "", running: true });
  if (btn) btn.disabled = true;
  if (sendBtn) sendBtn.disabled = true;
  try {
    const started = await api("/api/backups/create-and-stream", {
      method: "POST",
      body: JSON.stringify({
        dest_url: document.getElementById("streamUrl").value,
        token: document.getElementById("streamToken").value,
      }),
    });
    await pollCreateAndStreamJob(started.job_id);
  } catch (e) {
    setStreamStatusTag("error");
    setStreamProgressUI({ title: t("streamFail") + ": " + e.message, pct: 100, meta: "", running: false });
    const box = document.getElementById("streamProgress");
    if (box) box.classList.add("is-error");
    if (msg) {
      msg.classList.remove("hidden");
      msg.textContent = e.message;
    }
    showToast(t("streamFail") + ": " + e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
    if (sendBtn) sendBtn.disabled = false;
  }
}

async function pollCreateAndStreamJob(jobId) {
  return await new Promise((resolve, reject) => {
    const tick = async () => {
      try {
        const job = await api("/api/backups/stream/jobs/" + encodeURIComponent(jobId));
        const sent = Number(job.bytes_sent) || 0;
        const total = Number(job.bytes_total) || 0;
        const pct = total > 0
          ? Math.min(99, Math.round((sent / total) * 100))
          : (job.status === "creating" ? 15 : 5);
        const meta = total > 0 ? `${humanSize(sent)} / ${humanSize(total)}` : (job.filename || "");
        if (job.status === "creating" || job.phase === "creating") {
          setStreamStatusTag("connecting");
          setStreamProgressUI({ title: t("createAndStreamCreating"), pct: Math.max(pct, 8), meta, running: true });
        } else if (job.status === "connecting" || job.status === "queued") {
          setStreamStatusTag("connecting");
          setStreamProgressUI({ title: t("streamConnecting"), pct: Math.max(pct, 20), meta, running: true });
        } else if (job.status === "sending") {
          setStreamStatusTag("sending");
          setStreamProgressUI({ title: t("streamSending"), pct, meta, running: true });
        } else if (job.status === "success") {
          setStreamStatusTag("success");
          setStreamProgressUI({ title: t("createAndStreamDone"), pct: 100, meta, running: false });
          document.getElementById("streamProgress").classList.add("is-success");
          const msg = document.getElementById("streamMsg");
          if (msg) {
            msg.classList.remove("hidden");
            msg.textContent = t("createAndStreamDone") + (job.filename ? ": " + job.filename : "");
          }
          showToast(t("createAndStreamDone"), "success");
          await refreshDashboard();
          await refreshList();
          resolve(job);
          return;
        } else if (job.status === "error") {
          reject(new Error(job.error || "stream_failed"));
          return;
        }
        setTimeout(tick, 900);
      } catch (e) {
        reject(e);
      }
    };
    tick();
  });
}

async function sendStream() {
  const msg = document.getElementById("streamMsg");
  const btn = document.getElementById("btnStreamSend");
  msg.classList.add("hidden");
  msg.textContent = "";
  setStreamStatusTag("connecting");
  setStreamProgressUI({ title: t("streamConnecting"), pct: 0, meta: "", running: true });
  if (btn) btn.disabled = true;
  try {
    const started = await api("/api/backups/stream/send", {
      method: "POST",
      body: JSON.stringify({
        backup_id: document.getElementById("streamBackupId").value,
        dest_url: document.getElementById("streamUrl").value,
        token: document.getElementById("streamToken").value,
      }),
    });
    const jobId = started.job_id;
    if (!jobId) throw new Error("no job_id");
    await pollStreamJob(jobId);
  } catch (e) {
    setStreamStatusTag("error");
    setStreamProgressUI({ title: t("streamFail") + ": " + e.message, pct: 100, meta: "", running: false });
    const box = document.getElementById("streamProgress");
    box.classList.add("is-error");
    msg.classList.remove("hidden");
    msg.textContent = e.message;
    showToast(t("streamFail") + ": " + e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function pollStreamJob(jobId) {
  return new Promise((resolve, reject) => {
    const tick = async () => {
      try {
        const job = await api("/api/backups/stream/jobs/" + encodeURIComponent(jobId));
        const total = Number(job.bytes_total) || 0;
        const sent = Number(job.bytes_sent) || 0;
        const pct = total > 0 ? Math.round((sent / total) * 100) : (job.status === "success" ? 100 : 5);
        const meta = total > 0
          ? `${humanSize(sent)} / ${humanSize(total)} (${pct}%)`
          : humanSize(sent);
        if (job.status === "connecting" || job.status === "queued") {
          setStreamStatusTag("connecting");
          setStreamProgressUI({ title: t("streamConnecting"), pct: Math.max(pct, 2), meta, running: true });
        } else if (job.status === "sending") {
          setStreamStatusTag("sending");
          setStreamProgressUI({ title: t("streamSending"), pct, meta, running: true });
        } else if (job.status === "success") {
          setStreamStatusTag("success");
          setStreamProgressUI({ title: t("streamSuccess"), pct: 100, meta, running: false });
          document.getElementById("streamProgress").classList.add("is-success");
          const msg = document.getElementById("streamMsg");
          msg.classList.remove("hidden");
          msg.textContent = t("streamSuccess") + (job.result && job.result.sha256 ? " · sha256=" + job.result.sha256.slice(0, 12) + "…" : "");
          showToast(msg.textContent, "success");
          resolve(job);
          return;
        } else if (job.status === "error") {
          reject(new Error(job.error || "stream_failed"));
          return;
        }
        setTimeout(tick, 700);
      } catch (e) {
        reject(e);
      }
    };
    tick();
  });
}

/** After saving one card, the others may hold edits that are not saved yet. */
async function refreshSettingsForm() {
  const fields = [...document.querySelectorAll("#panel-settings input, #panel-settings textarea")]
    .filter((el) => el.dataset.edited);
  const kept = fields.map((el) => [el, el.type === "checkbox" ? "checked" : "value", el.type === "checkbox" ? el.checked : el.value]);
  await loadSettingsForm();
  kept.forEach(([el, key, value]) => { el[key] = value; });
}

async function loadSettingsForm() {
  const s = await api("/api/settings");
  const sched = s.schedule || {};
  const tg = s.telegram || {};
  document.getElementById("schedEnabled").checked = !!sched.enabled;
  setSchedIntervalValue(sched.interval_hours ?? 24);
  setSchedTimezoneValue(sched.timezone || "UTC");
  document.getElementById("schedRunAt").value = sched.run_at || "";
  document.getElementById("retentionCount").value = s.retention_count ?? 10;
  document.getElementById("retentionDays").value = s.retention_days ?? 0;
  document.getElementById("schedTelegram").checked = !!sched.send_telegram;
  document.getElementById("schedNotifyFail").checked = sched.notify_on_failure !== false;
  document.getElementById("restoreTest").checked = !!s.integrity?.restore_test;
  const nextEl = document.getElementById("schedNextHint");
  if (nextEl) {
    if (sched.enabled && sched.next_run && sched.next_run.at_local) {
      nextEl.textContent = t("schedNextHint").replace("{time}", sched.next_run.at_local);
    } else {
      nextEl.textContent = t("schedNextHintEmpty");
    }
  }
  document.getElementById("tgEnabled").checked = !!tg.enabled;
  document.getElementById("tgToken").value = "";
  document.getElementById("tgToken").placeholder = tg.bot_token_hint || "";
  document.getElementById("tgTokenHint").textContent = tg.bot_token_set ? (tg.bot_token_hint || "••••") : "";
  document.getElementById("tgChat").value = tg.admin_id || tg.chat_id || "";
  document.getElementById("tgTopic").value = tg.message_thread_id || "";
  const extras = tg.extra_destinations || [];
  document.getElementById("tgChat2").value = (extras[0] && extras[0].chat_id) || "";
  document.getElementById("tgTopic2").value = (extras[0] && extras[0].message_thread_id) || "";
  document.getElementById("tgCaption").value = tg.caption_template || "";
  document.getElementById("tgEncrypt").value = "";
  document.getElementById("tgEncryptHint").textContent = t(tg.encrypt_password_set ? "tgEncryptOn" : "tgEncryptHint");
  document.getElementById("btnTgEncryptOff").classList.toggle("hidden", !tg.encrypt_password_set);
  const notify = s.notify || {};
  document.getElementById("webhookEnabled").checked = !!notify.webhook_enabled;
  document.getElementById("webhookUrl").value = notify.webhook_url || "";
  document.getElementById("proxyEnabled").checked = !!tg.proxy_enabled;
  setProxyTypeValue(tg.proxy_type || "socks5");
  document.getElementById("tgApiBase").value = tg.api_base_url || "";
  document.getElementById("proxyHost").value = tg.proxy_host || "";
  document.getElementById("proxyPort").value = tg.proxy_port || 1080;
  document.getElementById("proxyUser").value = tg.proxy_user || "";
  document.getElementById("proxyPass").value = "";
  setTelegramStatusTag({ checking: true });
  refreshTelegramStatusTag().catch(() => setTelegramStatusTag({ connected: false }));
  checkForUpdate(false).catch(() => {});
}

function setTelegramStatusTag({ connected, checking } = {}) {
  const el = document.getElementById("tgStatusTag");
  if (!el) return;
  el.classList.remove("is-connected", "is-disconnected", "is-unknown");
  if (checking) {
    el.classList.add("is-unknown");
    el.textContent = t("tgChecking");
    return;
  }
  if (connected) {
    el.classList.add("is-connected");
    el.textContent = t("tgConnected");
  } else {
    el.classList.add("is-disconnected");
    el.textContent = t("tgDisconnected");
  }
}

async function refreshTelegramStatusTag() {
  setTelegramStatusTag({ checking: true });
  try {
    const st = await api("/api/telegram/status", { timeoutMs: API_TELEGRAM_STATUS_TIMEOUT_MS });
    setTelegramStatusTag({ connected: !!st.connected });
    return st;
  } catch (_) {
    setTelegramStatusTag({ connected: false });
    return null;
  }
}

async function saveSettings(opts = {}) {
  return saveSettingsSection("all", opts);
}

function collectTelegramPatch() {
  const tokenVal = document.getElementById("tgToken").value.trim();
  const adminId = document.getElementById("tgChat").value.trim();
  const extraChat = document.getElementById("tgChat2").value.trim();
  const extraTopicRaw = document.getElementById("tgTopic2").value.trim();
  const destinations = [];
  if (extraChat) {
    const item = { chat_id: extraChat, label: "secondary" };
    if (extraTopicRaw) item.message_thread_id = Number(extraTopicRaw);
    destinations.push(item);
  }
  const topicRaw = document.getElementById("tgTopic").value.trim();
  return {
    enabled: document.getElementById("tgEnabled").checked,
    bot_token: tokenVal,
    chat_id: adminId,
    admin_id: adminId,
    message_thread_id: topicRaw ? Number(topicRaw) : null,
    destinations,
    caption_template: document.getElementById("tgCaption").value,
    encrypt_password: document.getElementById("tgEncrypt").value,
    proxy_enabled: document.getElementById("proxyEnabled").checked,
    proxy_type: document.getElementById("proxyType").value,
    api_base_url: document.getElementById("tgApiBase").value.trim(),
    proxy_host: document.getElementById("proxyHost").value.trim(),
    proxy_port: Number(document.getElementById("proxyPort").value || 1080),
    proxy_user: document.getElementById("proxyUser").value.trim(),
    proxy_password: document.getElementById("proxyPass").value,
  };
}

function buildSettingsPatch(section) {
  const all = section === "all";
  const patch = {};
  if (all || section === "schedule") {
    patch.retention_count = Number(document.getElementById("retentionCount").value || 10);
    patch.retention_days = Number(document.getElementById("retentionDays").value || 0);
    patch.schedule = {
      enabled: document.getElementById("schedEnabled").checked,
      interval_hours: normalizeSchedInterval(document.getElementById("schedInterval").value || 24),
      timezone: document.getElementById("schedTimezone").value || "UTC",
      run_at: document.getElementById("schedRunAt").value || "",
      send_telegram: document.getElementById("schedTelegram").checked,
      notify_on_failure: document.getElementById("schedNotifyFail").checked,
    };
    patch.integrity = {
      restore_test: document.getElementById("restoreTest").checked,
    };
  }
  if (all || section === "telegram") {
    const tg = collectTelegramPatch();
    // Telegram section saves bot fields; proxy has its own section but token path needs proxy flags from form.
    patch.telegram = {
      enabled: tg.enabled,
      bot_token: tg.bot_token,
      chat_id: tg.chat_id,
      admin_id: tg.admin_id,
      message_thread_id: tg.message_thread_id,
      destinations: tg.destinations,
      caption_template: tg.caption_template,
      encrypt_password: tg.encrypt_password,
    };
    // If enabling Telegram, also enable schedule→Telegram so auto backups deliver.
    if (tg.enabled) {
      patch.schedule = {
        ...(patch.schedule || {}),
        send_telegram: true,
      };
      const el = document.getElementById("schedTelegram");
      if (el) el.checked = true;
    }
  }
  if (all || section === "proxy") {
    const tg = collectTelegramPatch();
    patch.telegram = {
      ...(patch.telegram || {}),
      proxy_enabled: tg.proxy_enabled,
      proxy_type: tg.proxy_type,
      api_base_url: tg.api_base_url,
      proxy_host: tg.proxy_host,
      proxy_port: tg.proxy_port,
      proxy_user: tg.proxy_user,
      proxy_password: tg.proxy_password,
    };
  }
  if (all || section === "webhook") {
    patch.notify = {
      webhook_enabled: document.getElementById("webhookEnabled").checked,
      webhook_url: document.getElementById("webhookUrl").value.trim(),
    };
  }
  return patch;
}

async function savePasswordOnly() {
  const np = document.getElementById("newPassword").value;
  const npc = document.getElementById("newPasswordConfirm").value;
  const cur = document.getElementById("currentPassword").value;
  if (!(np || npc || cur)) {
    throw new Error(t("saveFail"));
  }
  await api("/api/password/change", {
    method: "POST",
    body: JSON.stringify({
      current_password: cur,
      password: np,
      password_confirm: npc,
    }),
  });
  document.getElementById("currentPassword").value = "";
  document.getElementById("newPassword").value = "";
  document.getElementById("newPasswordConfirm").value = "";
}

const SETTINGS_CARDS = { schedule: "setSchedCard", telegram: "setTgCard", proxy: "setProxyCard", webhook: "setWebhookCard" };

document.addEventListener("input", (ev) => {
  if (ev.target.closest?.("#panel-settings")) ev.target.dataset.edited = "1";
});

async function removeEncryption() {
  await api("/api/settings", {
    method: "PUT", body: JSON.stringify({ telegram: { ...collectTelegramPatch(), encrypt_password: "", encrypt_password_clear: true } }),
  });
  showToast(t("saved"), "success");
  refreshSettingsForm();
}

async function saveSettingsSection(section = "all", opts = {}) {
  const quiet = !!opts.quiet;
  try {
    if (section === "password") {
      await savePasswordOnly();
    } else if (section === "all") {
      const patch = {
        ...buildSettingsPatch("schedule"),
        notify: {
          webhook_enabled: document.getElementById("webhookEnabled").checked,
          webhook_url: document.getElementById("webhookUrl").value.trim(),
        },
        telegram: collectTelegramPatch(),
      };
      if (patch.telegram.enabled) {
        patch.schedule = { ...(patch.schedule || {}), send_telegram: true };
        const el = document.getElementById("schedTelegram");
        if (el) el.checked = true;
      }
      await api("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
      const np = document.getElementById("newPassword").value;
      const npc = document.getElementById("newPasswordConfirm").value;
      const cur = document.getElementById("currentPassword").value;
      if (np || npc || cur) await savePasswordOnly();
    } else {
      const patch = buildSettingsPatch(section);
      await api("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
    }
    if (!quiet) showToast(t("saved"), "success");
    refreshTelegramStatusTag().catch(() => {});
    const saved = section === "all" ? "#panel-settings" : `#${SETTINGS_CARDS[section] || "panel-settings"}`;
    document.querySelectorAll(`${saved} [data-edited]`).forEach((el) => delete el.dataset.edited);
    if (section !== "password") refreshSettingsForm().catch(() => {});
  } catch (e) {
    if (!quiet) showToast(t("saveFail") + ": " + (e.message || e), "error");
    throw e;
  }
}

async function testTelegram() {
  const btn = document.getElementById("btnTgTest");
  if (btn) btn.disabled = true;
  try {
    document.getElementById("tgEnabled").checked = true;
    await saveSettings({ quiet: true });
    showToast(t("tgTesting"), "warning", { ttl: 5000 });
    const started = await api("/api/telegram/test", { method: "POST", body: "{}" });
    // Legacy sync response from older builds.
    if (started && started.ok === true && !started.job_id) {
      setTelegramStatusTag({ connected: true });
      const bot = (started.bot && started.bot.username) ? (" @" + started.bot.username) : "";
      const file = (started.backup && started.backup.filename) ? ("\n" + started.backup.filename) : "";
      showToast(t("tgTestOkBody") + bot + file, "success", { ttl: 8000 });
      await refreshList();
      await refreshDashboard();
      await loadSettingsForm();
      return;
    }
    if (!started || !started.job_id) {
      throw new Error(t("errTelegramTestFailed"));
    }
    let lastPhase = "";
    const job = await pollTelegramJob(started.job_id, {
      onTick: (j) => {
        if (!j || j.status === lastPhase) return;
        lastPhase = j.status;
        if (j.status === "backing_up") showToast(t("backupRunning"), "warning", { ttl: 3500 });
        else if (j.status === "sending") showToast(t("tgSending"), "warning", { ttl: 3500 });
      },
    });
    setTelegramStatusTag({ connected: true });
    const botName = job.bot && job.bot.username ? (" @" + job.bot.username) : "";
    const file = (job.backup && job.backup.filename) ? ("\n" + job.backup.filename) : "";
    showToast(t("tgTestOkBody") + botName + file, "success", { ttl: 8000 });
    await refreshList();
    await refreshDashboard();
    await loadSettingsForm();
  } catch (e) {
    setTelegramStatusTag({ connected: false });
    showToast(t("tgTestFailTitle") + ": " + (e.message || e), "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}


function setProxyTypeValue(value) {
  const v = (value === "http") ? "http" : "socks5";
  const hidden = document.getElementById("proxyType");
  const label = document.getElementById("proxyTypeLabel");
  const menu = document.getElementById("proxyTypeMenu");
  if (hidden) hidden.value = v;
  if (label) label.textContent = v.toUpperCase();
  if (menu) {
    menu.querySelectorAll("[role=option]").forEach((li) => {
      const on = li.getAttribute("data-value") === v;
      li.setAttribute("aria-selected", on ? "true" : "false");
      li.classList.toggle("is-active", on);
    });
  }
}

const SCHED_INTERVALS = [0.5, 1, 2, 3, 6, 8, 12, 24];

function normalizeSchedInterval(value) {
  const n = Number(value);
  return SCHED_INTERVALS.includes(n) ? n : 24;
}

function schedIntervalI18nKey(hours) {
  const n = normalizeSchedInterval(hours);
  if (n === 0.5) return "schedInterval30m";
  return `schedInterval${n}`;
}

function schedIntervalLabel(hours) {
  return t(schedIntervalI18nKey(hours));
}

function setSchedIntervalValue(value) {
  const n = normalizeSchedInterval(value);
  const hidden = document.getElementById("schedInterval");
  const label = document.getElementById("schedIntervalLabel");
  const menu = document.getElementById("schedIntervalMenu");
  if (hidden) hidden.value = String(n);
  if (label) label.textContent = schedIntervalLabel(n);
  if (menu) {
    menu.querySelectorAll("[role=option]").forEach((li) => {
      const on = Number(li.getAttribute("data-value")) === n;
      li.setAttribute("aria-selected", on ? "true" : "false");
      li.classList.toggle("is-active", on);
      li.textContent = schedIntervalLabel(li.getAttribute("data-value"));
    });
  }
}

const SCHED_TIMEZONES = [
  "Asia/Tehran", "Europe/Moscow", "UTC", "Asia/Kabul", "Asia/Dubai", "Asia/Istanbul", "Asia/Baghdad", "Asia/Dushanbe",
  "Asia/Tashkent", "Asia/Yekaterinburg", "Asia/Shanghai", "Europe/Berlin", "Europe/London", "America/New_York",
];
const TIMEZONE_KEYS = { "Asia/Tehran": "tzTehran", "Europe/Moscow": "tzMoscow", UTC: "tzUtc" };

function schedTimezoneLabel(value) {
  return TIMEZONE_KEYS[value] ? t(TIMEZONE_KEYS[value]) : value;
}

function setSchedTimezoneValue(value) {
  const v = SCHED_TIMEZONES.includes(value) ? value : "UTC";
  const hidden = document.getElementById("schedTimezone");
  const label = document.getElementById("schedTimezoneLabel");
  const menu = document.getElementById("schedTimezoneMenu");
  if (hidden) hidden.value = v;
  if (label) label.textContent = schedTimezoneLabel(v);
  if (menu) {
    menu.querySelectorAll("[role=option]").forEach((li) => {
      const on = li.getAttribute("data-value") === v;
      li.setAttribute("aria-selected", on ? "true" : "false");
      li.classList.toggle("is-active", on);
      li.textContent = schedTimezoneLabel(li.getAttribute("data-value"));
    });
  }
}

/** One shared binder for panel custom selects (avoids duplicate document listeners). */
function bindBackupSelect(rootId, triggerId, menuId, onPick, refresh) {
  const root = document.getElementById(rootId);
  const trigger = document.getElementById(triggerId);
  const menu = document.getElementById(menuId);
  if (!root || !trigger || !menu) return;
  if (root.dataset.ready) {
    if (typeof refresh === "function") refresh();
    return;
  }
  root.dataset.ready = "1";
  const close = () => {
    menu.classList.add("hidden");
    trigger.setAttribute("aria-expanded", "false");
    root.classList.remove("is-open");
  };
  const open = () => {
    menu.classList.remove("hidden");
    trigger.setAttribute("aria-expanded", "true");
    root.classList.add("is-open");
  };
  trigger.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (menu.classList.contains("hidden")) open();
    else close();
  });
  menu.querySelectorAll("[role=option]").forEach((li) => {
    li.addEventListener("click", (e) => {
      e.preventDefault();
      onPick(li.getAttribute("data-value"));
      close();
    });
  });
  document.addEventListener("click", (e) => {
    if (!root.contains(e.target)) close();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") close();
  });
  if (typeof refresh === "function") refresh();
}

function initSchedIntervalSelect() {
  bindBackupSelect(
    "schedIntervalSelect",
    "schedIntervalTrigger",
    "schedIntervalMenu",
    (v) => setSchedIntervalValue(v),
    () => setSchedIntervalValue(document.getElementById("schedInterval")?.value || "24"),
  );
}

function initSchedTimezoneSelect() {
  const menu = document.getElementById("schedTimezoneMenu");
  if (!menu.children.length) {
    menu.innerHTML = SCHED_TIMEZONES.map((z) => `<li role="option" tabindex="-1" data-value="${z}"></li>`).join("");
  }
  bindBackupSelect(
    "schedTimezoneSelect",
    "schedTimezoneTrigger",
    "schedTimezoneMenu",
    (v) => setSchedTimezoneValue(v),
    () => setSchedTimezoneValue(document.getElementById("schedTimezone")?.value || "UTC"),
  );
}

function initProxyTypeSelect() {
  bindBackupSelect(
    "proxyTypeSelect",
    "proxyTypeTrigger",
    "proxyTypeMenu",
    (v) => setProxyTypeValue(v),
    () => setProxyTypeValue(document.getElementById("proxyType")?.value || "socks5"),
  );
}

async function clearLastError() {
  try {
    await api("/api/dashboard/last-error", { method: "DELETE" });
    const errBox = document.getElementById("dashError");
    const errBody = document.getElementById("dashErrorBody");
    if (errBox) errBox.classList.add("hidden");
    if (errBody) errBody.textContent = "";
    showToast(t("errorCleared"), "success");
  } catch (e) {
    showToast(t("clearErrorFailTitle") + ": " + e.message, "error");
  }
}

function renderUpdateBanner(info) {
  const banner = document.getElementById("dashUpdateBanner");
  if (!banner) return;
  if (!info || !info.available) {
    banner.classList.add("hidden");
    return;
  }
  const latest = info.latest || info.latest_tag || "";
  document.getElementById("dashUpdateTitle").textContent = t("updateBannerTitle");
  document.getElementById("dashUpdateSub").textContent = t("updateBannerSub").replace("{latest}", latest);
  document.getElementById("btnDashUpdateGo").textContent = t("btnUpdateGo");
  banner.classList.remove("hidden");
}

function goUpdateSettings() {
  showBackupTab("settings");
  const card = document.getElementById("setUpdateCard");
  if (card) {
    setTimeout(() => card.scrollIntoView({ behavior: "smooth", block: "start" }), 80);
  }
  checkForUpdate(true).catch(() => {});
}

let _updateCheckResetTimer = null;
let _updateCheckGen = 0;

function resetUpdateCheckButton() {
  const checkBtn = document.getElementById("btnUpdateCheck");
  if (!checkBtn) return;
  checkBtn.disabled = false;
  checkBtn.removeAttribute("aria-busy");
  checkBtn.classList.remove("is-checking", "is-status");
  checkBtn.textContent = t("btnUpdateCheck");
  try { checkBtn.blur(); } catch (_) {}
}

function renderUpdatePanel(info) {
  const cur = document.getElementById("updateCurrentVer");
  const lat = document.getElementById("updateLatestVer");
  const applyBtn = document.getElementById("btnUpdateApply");
  if (cur) cur.textContent = info.current ? ("v" + String(info.current).replace(/^v/i, "")) : "—";
  if (lat) lat.textContent = info.latest ? ("v" + String(info.latest).replace(/^v/i, "")) : "—";
  const wrap = document.getElementById("updateChangelogWrap");
  const body = document.getElementById("updateChangelog");
  if (wrap && body) {
    const text = (info.body || "").trim();
    if (text) {
      wrap.classList.remove("hidden");
      body.textContent = text;
    } else {
      wrap.classList.add("hidden");
      body.textContent = "";
    }
  }
  if (applyBtn) {
    const ready = !!info.available;
    applyBtn.disabled = !ready;
    applyBtn.classList.toggle("btn-success", ready);
    applyBtn.classList.toggle("btn-primary", !ready);
  }
}

async function checkForUpdate(force = false) {
  const checkBtn = document.getElementById("btnUpdateCheck");
  clearTimeout(_updateCheckResetTimer);
  const gen = ++_updateCheckGen;

  const scheduleRestore = (delayMs) => {
    clearTimeout(_updateCheckResetTimer);
    _updateCheckResetTimer = setTimeout(() => {
      if (gen !== _updateCheckGen) return;
      resetUpdateCheckButton();
    }, delayMs);
  };

  if (checkBtn) {
    checkBtn.disabled = true;
    checkBtn.setAttribute("aria-busy", "true");
    checkBtn.classList.add("is-checking");
    checkBtn.classList.remove("is-status");
    checkBtn.textContent = t("updateChecking");
    try { checkBtn.blur(); } catch (_) {}
  }
  try {
    const info = await api("/api/update/status" + (force ? "?force=true" : ""));
    if (gen !== _updateCheckGen) return info;
    renderUpdatePanel(info || {});
    renderUpdateBanner(info || {});
    if (checkBtn) {
      checkBtn.classList.remove("is-checking");
      if (info && info.available) {
        // New update ready — restore the check label immediately; apply button is the CTA.
        resetUpdateCheckButton();
      } else if (info && info.error) {
        checkBtn.disabled = true;
        checkBtn.classList.add("is-status");
        checkBtn.textContent = t("updateCheckFail");
        scheduleRestore(3500);
      } else {
        checkBtn.disabled = true;
        checkBtn.classList.add("is-status");
        checkBtn.textContent = t("updateUpToDate");
        scheduleRestore(3500);
      }
    }
    return info;
  } catch (e) {
    if (gen !== _updateCheckGen) return null;
    if (checkBtn) {
      checkBtn.disabled = true;
      checkBtn.classList.remove("is-checking");
      checkBtn.classList.add("is-status");
      checkBtn.textContent = t("updateCheckFail");
      scheduleRestore(3500);
    }
    showToast(t("updateCheckFail") + ": " + e.message, "error");
    return null;
  }
}

function setUpdateProgressUI(pct, title, logs) {
  const box = document.getElementById("updateProgress");
  const bar = document.getElementById("updateProgressBar");
  const pctEl = document.getElementById("updateProgressPct");
  const titleEl = document.getElementById("updateProgressTitle");
  const logEl = document.getElementById("updateProgressLog");
  if (!box) return;
  box.classList.remove("hidden");
  const n = Math.max(0, Math.min(100, Number(pct) || 0));
  if (bar) {
    bar.style.setProperty("width", n + "%", "important");
  }
  if (pctEl) pctEl.textContent = Math.round(n) + "%";
  if (titleEl && title) titleEl.textContent = title;
  if (logEl && logs) {
    logEl.textContent = (logs || []).join("\n");
    logEl.scrollTop = logEl.scrollHeight;
  }
}

async function applyPanelUpdate() {
  const applyBtn = document.getElementById("btnUpdateApply");
  const checkBtn = document.getElementById("btnUpdateCheck");
  if (applyBtn) applyBtn.disabled = true;
  if (checkBtn) checkBtn.disabled = true;
  const box = document.getElementById("updateProgress");
  box?.classList.remove("hidden", "is-success", "is-error");
  box?.classList.add("is-running");
  setUpdateProgressUI(5, t("updateApplying"), []);
  try {
    // Backend returns a running job immediately (work is backgrounded).
    let job = await api("/api/update/apply", { method: "POST", body: "{}" });
    const before = (await api("/api/update/job")).version;
    let lost = 0; // seconds without an answer while the service restarts
    while (job && (job.status === "running" || job.status === "queued")) {
      const pct = Number(job.progress);
      setUpdateProgressUI(Number.isFinite(pct) ? pct : 5, t("updateApplying"), job.logs || []);
      await new Promise((r) => setTimeout(r, 1000));
      try {
        const next = await api("/api/update/job");
        // A restarted service has no job any more; its version tells how it went.
        if (next.status !== "idle") job = next;
        else job = { ...job, status: next.version === before ? "error" : "success", error: "update_failed" };
        lost = 0;
      } catch (_) {
        lost += 1;
        if (lost > 90) job = { ...job, status: "error", error: t("updateNoAnswer") };
      }
    }
    box?.classList.remove("is-running");
    if (job && job.status === "success") {
      box?.classList.add("is-success");
      setUpdateProgressUI(100, t("updateDone"), job.logs || []);
      showToast(t("updateDone"), "success", { ttl: 10000 });
      setTimeout(() => location.reload(), 3500);
    } else {
      box?.classList.add("is-error");
      const err = (job && job.error) || "update_failed";
      setUpdateProgressUI(100, t("updateFail") + ": " + err, (job && job.logs) || []);
      showToast(t("updateFail") + ": " + err, "error");
      if (applyBtn) applyBtn.disabled = false;
    }
  } catch (e) {
    box?.classList.remove("is-running");
    box?.classList.add("is-error");
    setUpdateProgressUI(100, t("updateFail") + ": " + e.message, []);
    showToast(t("updateFail") + ": " + e.message, "error");
    if (applyBtn) applyBtn.disabled = false;
  } finally {
    if (checkBtn) checkBtn.disabled = false;
  }
}


boot().catch((e) => {
  finishBoot();
  const err = document.getElementById("authError");
  if (err) {
    err.textContent = e.message || String(e);
    err.classList.remove("hidden");
  }
  showPanel("panel-auth");
});
