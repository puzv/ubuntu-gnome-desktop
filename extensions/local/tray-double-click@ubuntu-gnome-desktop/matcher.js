// SPDX-License-Identifier: MIT
// Pure matching, scoring, and double-click state logic for tray-double-click@ubuntu-gnome-desktop.
// Kept free of GNOME Shell runtime imports so it can be unit-tested directly under GJS.

'use strict';

export const DEFAULT_DOUBLE_CLICK_TIME_MS = 400;
export const MIN_DOUBLE_CLICK_TIME_MS = 100;
export const MAX_DOUBLE_CLICK_TIME_MS = 2000;
export const MIN_DOUBLE_CLICK_DISTANCE_PX = 8;

const GENERIC_APP_TOKENS = new Set([
    'app',
    'application',
    'asar',
    'bash',
    'bin',
    'chrome',
    'chromium',
    'dbus',
    'desktop',
    'electron',
    'env',
    'files',
    'flatpak',
    'gnome',
    'gtk',
    'helper',
    'home',
    'icon',
    'indicator',
    'java',
    'lib',
    'linux',
    'local',
    'main',
    'node',
    'opt',
    'python',
    'python3',
    'resources',
    'run',
    'share',
    'snap',
    'status',
    'statusicon',
    'statusnotifieritem',
    'tray',
    'usr',
    'var',
    'window',
]);

const GENERIC_RUNTIMES = new Set([
    'bash',
    'dash',
    'electron',
    'env',
    'java',
    'node',
    'python',
    'python3',
    'sh',
]);

// Exact normalized labels (lowercase, mnemonic underscores removed) that unambiguously
// open/show/restore an application's main window.
const EXACT_OPEN_LABELS = new Set([
    // Chinese
    '显示',
    '显示窗口',
    '显示主窗口',
    '显示主界面',
    '打开',
    '打开窗口',
    '打开主窗口',
    '打开主界面',
    '主界面',
    '主窗口',
    '仪表板',
    '控制面板',
    '首页',
    '恢复',
    '还原',
    // English
    'show',
    'open',
    'show window',
    'open window',
    'show main window',
    'open main window',
    'main window',
    'dashboard',
    'restore',
    'home',
    'unhide',
    'bring to front',
]);

// Substrings that disqualify a DBusMenu item from being triggered automatically on double-click.
// Protects against quitting apps, toggling proxies/modes, opening directories/URLs, or opening settings.
const MENU_LABEL_DENY_PATTERNS = [
    /\b(quit|exit|close|logout|log\s*out|sign\s*out|restart|reload|reboot)\b/i,
    /\b(settings?|preferences?|options?|config|configuration)\b/i,
    /\b(about|help|feedback|support|updates?|upgrade|check\s+for)\b/i,
    /\b(website|official|home\s*page|docs?|documentation|changelog|link|url)\b/i,
    /\b(folder|directory|dir|file|logs?|devtools|console|terminal)\b/i,
    /\b(proxy|system\s*proxy|tun|mode|rule|rules|global|direct|subscribe|subscription|profile|lightweight)\b/i,
    /\b(new\s+chat|new\s+window|new\s+tab|new\s+message|more|recent|notifications?)\b/i,
    /\b(pause|resume|mute|unmute|disable|enable|copy|paste|clear|delete|remove|install)\b/i,
    /\b(login|at\s+login|startup|on\s+startup|auto\s*start|boot|tray\s*icon|floating|overlay|lyrics)\b/i,
    /(退出|关闭|结束|注销|重启|重载|设置|偏好|选项|配置|关于|帮助|反馈|意见|更新|升级|官网|网站|链接|目录|文件夹|文件|日志|控制台|终端|代理|模式|规则|订阅|轻量|更多|最近|通知|新建|暂停|静音|禁用|启用|复制|清空|删除|安装|开机|自启|登录时|托盘|悬浮|歌词)/,
];

const OPEN_PREFIX_RE = /^(?:open|show|restore|launch|focus|unhide)\s+\S+/i;
const OPEN_ZH_PREFIX_RE = /^(?:打开|显示|恢复|还原|唤起)\S+/;
const OPEN_CONTAINS_RE = /(?:\b(?:show|open|dashboard|main\s*window|restore)\b|显示|打开|仪表板|主界面|主窗口)/i;
const MAX_FUZZY_MENU_LABEL_LENGTH = 28;
const MAX_FUZZY_MENU_LABEL_WORDS = 4;

export function clampDoubleClickTime(ms) {
    if (typeof ms !== 'number' || !Number.isFinite(ms))
        return DEFAULT_DOUBLE_CLICK_TIME_MS;
    return Math.round(Math.max(MIN_DOUBLE_CLICK_TIME_MS, Math.min(MAX_DOUBLE_CLICK_TIME_MS, ms)));
}

export function clampDoubleClickDistance(px) {
    if (typeof px !== 'number' || !Number.isFinite(px))
        return MIN_DOUBLE_CLICK_DISTANCE_PX;
    return Math.max(MIN_DOUBLE_CLICK_DISTANCE_PX, px);
}

/**
 * Pure double-click state machine for primary pointer presses on a tray icon.
 */
export class DoubleClickTracker {
    constructor() {
        this.reset();
    }

    reset() {
        this._lastTime = -1;
        this._lastX = -1;
        this._lastY = -1;
        this._clickCount = 0;
    }

    recordPress(time, x, y, doubleClickTime, doubleClickDistance) {
        const maxDt = clampDoubleClickTime(doubleClickTime);
        const maxDist = clampDoubleClickDistance(doubleClickDistance);

        const dt = this._lastTime >= 0 ? time - this._lastTime : Infinity;
        const dx = Math.abs(x - this._lastX);
        const dy = Math.abs(y - this._lastY);

        const isContinuation = this._clickCount === 1 &&
            dt >= 0 &&
            dt <= maxDt &&
            dx <= maxDist &&
            dy <= maxDist;

        if (isContinuation) {
            // Reset immediately so a 3rd click starts a fresh sequence instead of firing twice.
            this.reset();
            return 2;
        }

        this._lastTime = time;
        this._lastX = x;
        this._lastY = y;
        this._clickCount = 1;
        return 1;
    }
}

export function normalizeMenuLabel(rawLabel) {
    if (typeof rawLabel !== 'string')
        return '';
    // Unescape GTK/Qt mnemonic underscores: "__" -> literal "_", single "_" removed.
    return rawLabel
        .replace(/__/g, '\u0000')
        .replace(/_/g, '')
        .replace(/\u0000/g, '_')
        .replace(/\s+/g, ' ')
        .trim();
}

export function normalizeAppToken(raw) {
    if (typeof raw !== 'string')
        return '';
    let s = raw.trim().toLowerCase();
    if (!s)
        return '';

    // Strip common desktop/tray suffixes
    s = s.replace(/\.desktop$/i, '');
    s = s.replace(/[-_.]?status[-_.]?icon[-_.]?\d*$/i, '');
    s = s.replace(/[-_.]?tray[-_.]?icon[-_.]?\d*$/i, '');
    s = s.replace(/[-_.]?rev[-_.]?tray$/i, '');
    s = s.replace(/[-_.]?tray$/i, '');
    s = s.replace(/[-_.]?indicator$/i, '');

    // Keep clean identifier characters
    s = s.replace(/[^a-z0-9._-]+/g, '');
    return s;
}

function addCandidateToken(set, raw) {
    const token = normalizeAppToken(raw);
    if (!token || token.length < 3 || GENERIC_APP_TOKENS.has(token))
        return;

    set.add(token);

    // If reverse-DNS (e.g. io.github.msojocs.bilibili), also add final segment ("bilibili")
    if (token.includes('.')) {
        const tail = normalizeAppToken(token.split('.').pop());
        if (tail && tail.length >= 3 && !GENERIC_APP_TOKENS.has(tail))
            set.add(tail);
    }

    // If hyphenated with "-rev" (e.g. clash-verge-rev), also add base ("clash-verge")
    if (token.endsWith('-rev')) {
        const base = token.slice(0, -4);
        if (base.length >= 3 && !GENERIC_APP_TOKENS.has(base))
            set.add(base);
    }
}

export function extractCmdlineTokens(rawCmdline) {
    const tokens = new Set();
    if (typeof rawCmdline !== 'string' || !rawCmdline)
        return tokens;

    // Chromium/Electron rewrite /proc/<pid>/cmdline using spaces instead of NUL bytes;
    // split NUL-separated entries and also split a single space-joined command line.
    let argv = rawCmdline.split('\0').filter(Boolean);
    if (argv.length === 1 && /\s/.test(argv[0]))
        argv = argv[0].trim().split(/\s+/).filter(Boolean);
    if (!argv.length)
        return tokens;

    const exeBase = argv[0].split('/').pop() || '';
    const exeNorm = normalizeAppToken(exeBase);
    addCandidateToken(tokens, exeBase);

    // If launched through a generic runtime (e.g. electron /opt/apps/io.github.msojocs.bilibili/.../app.asar),
    // inspect non-flag path segments across argv for reverse-DNS app identifiers.
    if (GENERIC_RUNTIMES.has(exeNorm)) {
        for (const arg of argv) {
            if (!arg || arg.startsWith('-'))
                continue;
            const segments = arg.split('/').filter(Boolean);
            for (const seg of segments) {
                const clean = seg.replace(/\.(asar|py|js|mjs|jar|sh)$/i, '');
                if (clean.includes('.'))
                    addCandidateToken(tokens, clean);
            }
        }
    }

    return tokens;
}

export function collectIndicatorTokens(context = {}) {
    const tokens = new Set();
    addCandidateToken(tokens, context.indicatorId);
    addCandidateToken(tokens, context.indicatorTitle);
    addCandidateToken(tokens, context.indicatorAppId);
    for (const tok of extractCmdlineTokens(context.rawCmdline || ''))
        tokens.add(tok);
    return tokens;
}

function collectWindowTokens(winDesc) {
    const tokens = new Set();
    addCandidateToken(tokens, winDesc.wmClass);
    addCandidateToken(tokens, winDesc.wmClassInstance);
    addCandidateToken(tokens, winDesc.appId);
    return tokens;
}

function sortWindowCandidates(candidates) {
    return [...candidates].sort((a, b) => {
        const timeA = Number(a.userTime || 0);
        const timeB = Number(b.userTime || 0);
        if (timeA !== timeB)
            return timeB - timeA;
        if (Boolean(a.minimized) !== Boolean(b.minimized))
            return a.minimized ? 1 : -1;
        return 0;
    });
}

/**
 * Pick the best existing NORMAL Meta.Window for an indicator using tiered matching:
 *   Tier 1: Exact PID match
 *   Tier 2: Exact Shell.App ID match
 *   Tier 3: Exact normalized non-generic identity token match
 * Returns the matched descriptor or null.
 */
export function pickBestWindow(windowDescriptors, context = {}) {
    if (!Array.isArray(windowDescriptors) || windowDescriptors.length === 0)
        return null;

    const eligible = windowDescriptors.filter(
        w => w && w.windowTypeIsNormal && !w.isOverrideRedirect && !w.isSkipTaskbar
    );
    if (eligible.length === 0)
        return null;

    // Tier 1: Exact PID match
    const pid = Number(context.indicatorPid || 0);
    if (pid > 0) {
        const byPid = eligible.filter(w => Number(w.pid || 0) === pid);
        if (byPid.length > 0)
            return sortWindowCandidates(byPid)[0];
    }

    // Tier 2: Exact Shell.App ID match
    const appId = typeof context.indicatorAppId === 'string' ? context.indicatorAppId.trim() : '';
    if (appId) {
        const byApp = eligible.filter(w => w.appId && w.appId === appId);
        if (byApp.length > 0)
            return sortWindowCandidates(byApp)[0];
    }

    // Tier 3: Exact normalized non-generic token match
    const indicatorTokens = collectIndicatorTokens(context);
    if (indicatorTokens.size > 0) {
        const byToken = eligible.filter(w => {
            const winTokens = collectWindowTokens(w);
            for (const tok of winTokens) {
                if (indicatorTokens.has(tok))
                    return true;
            }
            return false;
        });
        if (byToken.length > 0)
            return sortWindowCandidates(byToken)[0];
    }

    return null;
}

export function isMenuLabelDenied(normalizedLabel) {
    if (!normalizedLabel)
        return true;
    return MENU_LABEL_DENY_PATTERNS.some(re => re.test(normalizedLabel));
}

export function scoreOpenMenuItem(item, context = {}) {
    if (!item || item.enabled === false || item.visible === false)
        return 0;
    if (item.type === 'separator' || item.isSubmenu)
        return 0;
    if (item.toggleType === 'checkmark' || item.toggleType === 'radio')
        return 0;

    const label = normalizeMenuLabel(item.label);
    if (!label)
        return 0;

    const lower = label.toLowerCase();
    if (isMenuLabelDenied(lower))
        return 0;

    // Exact app-named action (e.g. "Open ChatGPT") outranks generic exact labels
    // so user content items (e.g. a recent chat titled "Dashboard" or "Home") cannot hijack it.
    const appTokens = collectIndicatorTokens(context);
    const matchesExactAppOpen = [...appTokens].some(tok =>
        lower === `open ${tok}` ||
        lower === `show ${tok}` ||
        lower === `打开${tok}` ||
        lower === `打开 ${tok}` ||
        lower === `显示${tok}` ||
        lower === `显示 ${tok}`
    );
    if (matchesExactAppOpen)
        return 110;

    if (EXACT_OPEN_LABELS.has(lower))
        return 100;

    // Guard against matching long user-content labels (e.g. recent chat titles in ChatGPT's menu).
    const wordCount = lower.split(/\s+/).filter(Boolean).length;
    if (label.length > MAX_FUZZY_MENU_LABEL_LENGTH || wordCount > MAX_FUZZY_MENU_LABEL_WORDS)
        return 0;

    const mentionsApp = [...appTokens].some(tok => lower.includes(tok));

    if (OPEN_PREFIX_RE.test(lower) || OPEN_ZH_PREFIX_RE.test(label))
        return mentionsApp ? 95 : 88;

    if (OPEN_CONTAINS_RE.test(label))
        return mentionsApp ? 82 : 75;

    return 0;
}

/**
 * Choose the safest, highest-scoring top-level DBusMenu item that opens/shows the app's main window.
 * Returns the winning item object or null if no safe candidate exists.
 */
export function pickOpenMenuItem(menuItems, context = {}) {
    if (!Array.isArray(menuItems) || menuItems.length === 0)
        return null;

    let bestItem = null;
    let bestScore = 0;

    for (const item of menuItems) {
        const score = scoreOpenMenuItem(item, context);
        if (score > bestScore) {
            bestScore = score;
            bestItem = item;
        }
    }

    return bestItem;
}
