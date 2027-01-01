import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';

const SVG_NS = 'http://www.w3.org/2000/svg';
const DEFAULT_VERSION = '1.6.0';
const AUTO_REFRESH_MS = 5000;
const INITIAL_FALLBACK_MS = 700;
const MAX_RULE_LEN = 500;

/* -------------------------------------------------------------------------- */
/* Safe DOM & SVG Builders (Zero innerHTML anywhere)                          */
/* -------------------------------------------------------------------------- */

function appendChildren(parent, children) {
  for (const child of children) {
    if (child == null || child === false) continue;
    if (Array.isArray(child)) {
      appendChildren(parent, child);
    } else if (child instanceof Node) {
      parent.appendChild(child);
    } else {
      parent.appendChild(document.createTextNode(String(child)));
    }
  }
}

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, val] of Object.entries(attrs)) {
      if (val == null || val === false) continue;
      if (key === 'className') {
        node.className = String(val);
      } else if (key === 'dataset' && typeof val === 'object') {
        for (const [dk, dv] of Object.entries(val)) {
          if (dv != null) node.dataset[dk] = String(dv);
        }
      } else if (key === 'style' && typeof val === 'object') {
        Object.assign(node.style, val);
      } else if (key.startsWith('on') && typeof val === 'function') {
        node.addEventListener(key.slice(2).toLowerCase(), val);
      } else if (val === true) {
        node.setAttribute(key, '');
      } else {
        node.setAttribute(key, String(val));
      }
    }
  }
  appendChildren(node, children);
  return node;
}

function svgEl(tag, attrs, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  if (attrs) {
    for (const [key, val] of Object.entries(attrs)) {
      if (val == null || val === false) continue;
      if (key === 'className') {
        node.setAttribute('class', String(val));
      } else if (key.startsWith('on') && typeof val === 'function') {
        node.addEventListener(key.slice(2).toLowerCase(), val);
      } else {
        node.setAttribute(key, String(val));
      }
    }
  }
  appendChildren(node, children);
  return node;
}

function clearNode(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

/* -------------------------------------------------------------------------- */
/* Formatting & Safe Helpers                                                  */
/* -------------------------------------------------------------------------- */

function num(v, fallback = 0) {
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}

function fmtInt(v) {
  return Math.round(num(v)).toLocaleString();
}

function fmtTokens(v) {
  const n = num(v);
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n >= 10_000_000 ? 1 : 2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(n >= 100_000 ? 0 : 1)}k`;
  return String(Math.round(n));
}

function fmtDuration(seconds) {
  if (seconds == null || seconds === '' || !Number.isFinite(Number(seconds))) return '—';
  const s = Math.max(0, Number(seconds));
  if (s < 1) return `${s.toFixed(1)}s`;
  if (s < 60) return `${Math.round(s)}s`;
  const m = Math.floor(s / 60);
  const rem = Math.round(s % 60);
  if (m < 60) return rem > 0 ? `${m}m ${rem}s` : `${m}m`;
  const h = Math.floor(m / 60);
  const rm = m % 60;
  return rm > 0 ? `${h}h ${rm}m` : `${h}h`;
}

function fmtBytes(bytes) {
  const b = Math.max(0, num(bytes));
  if (b >= 1024 * 1024 * 1024) return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  if (b >= 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  if (b >= 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${Math.round(b)} B`;
}

function fmtShortTime(raw) {
  if (!raw) return '—';
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return String(raw).slice(0, 19);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function fmtRelativeTime(raw) {
  if (!raw) return '—';
  const d = typeof raw === 'number' ? new Date(raw * (raw < 1e12 ? 1000 : 1)) : new Date(raw);
  if (Number.isNaN(d.getTime())) return String(raw);
  const diff = Math.round((Date.now() - d.getTime()) / 1000);
  if (diff < 0) return fmtShortTime(d.toISOString());
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return `${Math.floor(diff / 86400)}d ago`;
}

function shortId(id, max = 18) {
  const s = String(id || '');
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

function normalizeStatus(status) {
  const raw = String(status || 'unknown').toLowerCase().trim();
  if (raw === 'done_ok' || raw === 'done:ok' || raw === 'ok' || raw === 'completed') return 'ok';
  if (raw === 'running' || raw === 'active' || raw.startsWith('active_remote')) return 'info';
  if (raw === 'queued' || raw.startsWith('queued')) return 'queued';
  if (
    raw === 'done_partial' ||
    raw === 'done:partial' ||
    raw === 'partial' ||
    raw === 'paused' ||
    raw === 'blocked' ||
    raw === 'done_blocked' ||
    raw === 'done:blocked' ||
    raw === 'warn' ||
    raw === 'warning'
  ) {
    return 'warn';
  }
  if (
    raw === 'failed' ||
    raw === 'done_failed' ||
    raw === 'done:failed' ||
    raw === 'stopped' ||
    raw.startsWith('stopped:') ||
    raw === 'cancelled' ||
    raw === 'canceled' ||
    raw === 'error'
  ) {
    return 'error';
  }
  if (raw === 'skipped') return 'queued';
  return 'queued';
}

function statusColors(status) {
  const tone = normalizeStatus(status);
  if (tone === 'ok') {
    return { fill: 'var(--bg-success)', stroke: 'var(--bd-success)', text: 'var(--fg-success)', dot: '#10b981' };
  }
  if (tone === 'info') {
    return { fill: 'var(--bg-info)', stroke: 'var(--bd-info)', text: 'var(--fg-info)', dot: '#0ea5e9' };
  }
  if (tone === 'warn') {
    return { fill: 'var(--bg-warning)', stroke: 'var(--bd-warning)', text: 'var(--fg-warning)', dot: '#f59e0b' };
  }
  if (tone === 'error') {
    return { fill: 'var(--bg-danger)', stroke: 'var(--bd-danger)', text: 'var(--fg-danger)', dot: '#ef4444' };
  }
  return {
    fill: 'var(--sw-queued-bg)',
    stroke: 'var(--sw-queued-border)',
    text: 'var(--sw-queued-fg)',
    dot: '#94a3b8',
  };
}

function taskMatchesFilter(task, filter) {
  const st = String(task?.status || '').toLowerCase();
  if (filter === 'all') return true;
  if (filter === 'running') {
    return st === 'running' || st === 'active' || st.startsWith('active');
  }
  if (filter === 'queued') {
    return st === 'queued' || st.startsWith('queued');
  }
  if (filter === 'done') {
    return st === 'done_ok' || st === 'done:ok' || st === 'ok' || st === 'completed';
  }
  if (filter === 'attention') {
    const tone = normalizeStatus(st);
    const hasWarn = Array.isArray(task?.budget_warnings) && task.budget_warnings.length > 0;
    const unmergedDone =
      (tone === 'ok' || tone === 'warn') &&
      Boolean(task?.worktree_branch) &&
      !task?.merged_commit &&
      task?.worktree_merged !== true;
    return tone === 'warn' || tone === 'error' || hasWarn || unmergedDone;
  }
  return true;
}

function taskMatchesQuery(task, q, projectLabelMap) {
  if (!q) return true;
  const hay = [
    task.title,
    task.task_id,
    task.mode,
    task.model,
    task.target,
    task.execution_target,
    task.status,
    task.worktree_branch,
    task.error_class,
    task.chain_id,
    task.project_key,
    projectLabelMap.get(task.project_key) || '',
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
  return hay.includes(q);
}

function isUnmergedWorktree(task) {
  if (!task?.worktree_branch) return false;
  if (task.merged_commit) return false;
  if (task.worktree_merged === true) return false;
  const st = String(task.status || '').toLowerCase();
  return st !== 'running' && st !== 'active' && !st.startsWith('active') && !st.startsWith('queued');
}

function formatBudgetSummary(budgets) {
  if (!budgets || typeof budgets !== 'object') return '';
  const parts = [];
  const rt = num(budgets.max_runtime ?? budgets.default_max_runtime);
  const tk = num(budgets.max_tokens ?? budgets.default_max_tokens);
  const cp = num(budgets.max_compactions ?? budgets.default_max_compactions);
  const action = budgets.action ?? budgets.default_budget_action;
  if (rt > 0) parts.push(`rt<=${rt}s`);
  if (tk > 0) parts.push(`tok<=${fmtTokens(tk)}`);
  if (cp > 0) parts.push(`cmp<=${cp}`);
  if (parts.length && action) parts.push(`(${action})`);
  return parts.join(' ');
}

function projectLabel(projects, key) {
  if (!key) return 'default';
  const match = (projects || []).find((p) => p.project_key === key);
  return match?.label || shortId(key, 12);
}

function getEffectiveConfigGroups(cfg) {
  if (!cfg || typeof cfg !== 'object') return [];
  const models = cfg.models || {};
  const archive = cfg.archive_policy || {};
  const bootstrap = cfg.auto_bootstrap;
  const budgets = cfg.budgets || {};

  const rows = [];
  const defModel = models.default_model ?? models.model ?? cfg.default_model;
  const fallbackModel = models.default_fallback_model ?? models.fallback_model ?? cfg.default_fallback_model;
  const verifierModel = models.default_verifier_model ?? models.verifier_model ?? cfg.default_verifier_model;
  const crossVerify = models.default_cross_verify ?? models.cross_verify ?? cfg.default_cross_verify;
  if (defModel != null) rows.push(['Model', String(defModel)]);
  if (fallbackModel != null) rows.push(['Fallback', fallbackModel ? String(fallbackModel) : 'none']);
  if (verifierModel != null) rows.push(['Verifier', verifierModel ? String(verifierModel) : 'none']);
  if (crossVerify != null) rows.push(['Cross-Verify', String(crossVerify)]);

  const autoArchive = archive.auto_archive ?? cfg.auto_archive;
  const keepLast = archive.auto_archive_keep_last ?? archive.keep_last ?? cfg.auto_archive_keep_last;
  if (autoArchive != null) {
    rows.push(['Archive Policy', `${autoArchive}${keepLast != null ? ` (keep ${keepLast})` : ''}`]);
  }
  if (bootstrap != null) {
    let val;
    if (typeof bootstrap === 'object') {
      const enabled = bootstrap.auto_bootstrap_after_compact ?? bootstrap.enabled;
      const source = bootstrap.source;
      if (enabled != null) {
        val = `${enabled ? 'enabled' : 'disabled'}${source ? ` (${source})` : ''}`;
      } else {
        val = JSON.stringify(bootstrap);
      }
    } else {
      val = String(bootstrap);
    }
    rows.push(['Auto Bootstrap', val]);
  }
  const bStr = formatBudgetSummary(budgets);
  rows.push(['Budgets', bStr || 'none']);
  return rows;
}

function extractPayload(result) {
  if (!result || typeof result !== 'object') return null;
  if (result.structuredContent && typeof result.structuredContent === 'object') {
    return result.structuredContent;
  }
  return null;
}

function extractErrorText(result, fallback) {
  if (!result) return fallback;
  if (Array.isArray(result.content)) {
    const text = result.content
      .filter((b) => b && b.type === 'text' && b.text)
      .map((b) => b.text)
      .join(' ')
      .trim();
    if (text) return text;
  }
  if (typeof result.error === 'string' && result.error) return result.error;
  if (typeof result.message === 'string' && result.message) return result.message;
  return fallback;
}

async function copyText(text) {
  const value = String(text || '');
  if (!value) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch {
    // Fall through to execCommand fallback for sandboxed iframes.
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = value;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    ta.style.pointerEvents = 'none';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

/* -------------------------------------------------------------------------- */
/* Safe Markdown Renderer (Pure DOM, Zero HTML Parsing)                       */
/* -------------------------------------------------------------------------- */

function appendInlineMarkdown(parent, text) {
  const src = String(text || '');
  const re = /(`[^`]+`|\*\*[^*]+\*\*)/g;
  let last = 0;
  let match;
  while ((match = re.exec(src)) !== null) {
    if (match.index > last) {
      parent.appendChild(document.createTextNode(src.slice(last, match.index)));
    }
    const token = match[0];
    if (token.startsWith('`') && token.endsWith('`') && token.length >= 2) {
      parent.appendChild(el('code', { className: 'inline-code' }, token.slice(1, -1)));
    } else if (token.startsWith('**') && token.endsWith('**') && token.length >= 4) {
      parent.appendChild(el('strong', null, token.slice(2, -2)));
    } else {
      parent.appendChild(document.createTextNode(token));
    }
    last = re.lastIndex;
  }
  if (last < src.length) {
    parent.appendChild(document.createTextNode(src.slice(last)));
  }
}

function renderMarkdownSafe(markdown) {
  const root = el('div', { className: 'md-view' });
  const lines = String(markdown || '').replace(/\r\n/g, '\n').split('\n');
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith('```')) {
      const codeLines = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      root.appendChild(el('pre', { className: 'code-block' }, codeLines.join('\n')));
      continue;
    }
    if (!line.trim()) {
      i += 1;
      continue;
    }
    const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const level = Math.min(3, hMatch[1].length);
      const h = el('div', { className: `md-h md-h${level}` });
      appendInlineMarkdown(h, hMatch[2].trim());
      root.appendChild(h);
      i += 1;
      continue;
    }
    if (line.trim().startsWith('> ')) {
      const q = el('blockquote', { className: 'md-quote' });
      appendInlineMarkdown(q, line.trim().slice(2));
      root.appendChild(q);
      i += 1;
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const ul = el('ul', { className: 'md-list' });
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        const li = el('li');
        appendInlineMarkdown(li, lines[i].replace(/^\s*[-*]\s+/, ''));
        ul.appendChild(li);
        i += 1;
      }
      root.appendChild(ul);
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const ol = el('ol', { className: 'md-list' });
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        const li = el('li');
        appendInlineMarkdown(li, lines[i].replace(/^\s*\d+\.\s+/, ''));
        ol.appendChild(li);
        i += 1;
      }
      root.appendChild(ol);
      continue;
    }
    const p = el('p', { className: 'md-p' });
    appendInlineMarkdown(p, line);
    root.appendChild(p);
    i += 1;
  }
  return root;
}

/* -------------------------------------------------------------------------- */
/* Inline SVG Marks & Icons                                                   */
/* -------------------------------------------------------------------------- */

function buildSwarmerLogo() {
  return svgEl(
    'svg',
    {
      className: 'brand-mark',
      viewBox: '0 0 128 128',
      fill: 'none',
      'aria-hidden': 'true',
    },
    svgEl('circle', {
      cx: '64',
      cy: '64',
      r: '42',
      stroke: '#6366F1',
      'stroke-width': '4',
      'stroke-dasharray': '7 6',
      opacity: '0.78',
    }),
    svgEl('line', { x1: '64', y1: '64', x2: '64', y2: '22', stroke: '#38BDF8', 'stroke-width': '4.5', 'stroke-linecap': 'round' }),
    svgEl('line', { x1: '64', y1: '64', x2: '100.4', y2: '85', stroke: '#38BDF8', 'stroke-width': '4.5', 'stroke-linecap': 'round' }),
    svgEl('line', { x1: '64', y1: '64', x2: '27.6', y2: '85', stroke: '#38BDF8', 'stroke-width': '4.5', 'stroke-linecap': 'round' }),
    svgEl('circle', { cx: '64', cy: '22', r: '10.5', fill: '#0EA5E9', stroke: '#E0F2FE', 'stroke-width': '2.5' }),
    svgEl('circle', { cx: '100.4', cy: '85', r: '10.5', fill: '#10B981', stroke: '#D1FAE5', 'stroke-width': '2.5' }),
    svgEl('circle', { cx: '27.6', cy: '85', r: '10.5', fill: '#F59E0B', stroke: '#FEF3C7', 'stroke-width': '2.5' }),
    svgEl('circle', { cx: '64', cy: '64', r: '17', fill: '#4F46E5', stroke: '#EEF2FF', 'stroke-width': '3.5' }),
    svgEl('circle', { cx: '64', cy: '64', r: '6', fill: '#FFFFFF' })
  );
}

function buildRefreshIcon(spinning) {
  return svgEl(
    'svg',
    {
      width: '13',
      height: '13',
      viewBox: '0 0 24 24',
      fill: 'none',
      stroke: 'currentColor',
      'stroke-width': '2',
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
      className: spinning ? 'spin' : '',
      'aria-hidden': 'true',
    },
    svgEl('path', { d: 'M21 12a9 9 0 1 1-2.64-6.36L21 8' }),
    svgEl('path', { d: 'M21 3v5h-5' })
  );
}

/* -------------------------------------------------------------------------- */
/* Application State                                                          */
/* -------------------------------------------------------------------------- */

const state = {
  connected: false,
  canCallTools: false,
  loading: true,
  refreshing: false,
  error: null,
  lastUpdated: null,
  snapshot: null,

  activeTab: 'tasks',
  selectedProjectKey: '', // '' = all projects
  autoRefresh: false,

  // Tasks tab
  taskFilter: 'all',
  taskSearch: '',
  selectedTaskId: null,
  inspectedTask: null,
  inspectLoading: false,
  inspectError: null,
  mergeDryRunByTask: new Map(),
  confirmCancelTaskId: null,

  // Chains tab
  selectedChainId: null,
  selectedNodeId: null,

  // Memory & Ops tab
  pinDraft: '',
  pinProjectKey: '',
  confirmCleanup: false,
  cleanupResult: null,
  doctorLoading: false,
  doctorResult: null,

  // In-flight action lock set + toast queue
  inFlight: new Set(),
  toasts: [],
};

let autoTimer = null;
let fallbackTimer = null;
let toastSeq = 1;
let refreshSeq = 0;
let inspectSeq = 0;
let appRoot = null;
let tasksListContainer = null;

/* -------------------------------------------------------------------------- */
/* SDK Initialization                                                         */
/* -------------------------------------------------------------------------- */

const app = new App(
  { name: 'Swarmer Mission Control', version: DEFAULT_VERSION },
  {},
  { autoResize: true }
);

function applyContext(ctx) {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
}

// Register ALL handlers BEFORE calling app.connect().
app.ontoolinput = () => {
  if (!state.snapshot) {
    state.loading = true;
    render();
  }
};

app.ontoolresult = (result) => {
  clearFallbackTimer();
  const payload = extractPayload(result);
  if (payload && (Array.isArray(payload.tasks) || payload.stats || payload.scope)) {
    applySnapshot(payload);
  } else if (result?.isError) {
    state.loading = false;
    state.error = extractErrorText(result, 'Failed to load dashboard snapshot.');
    render();
  }
};

app.ontoolcancelled = () => {
  clearFallbackTimer();
  state.loading = false;
  state.refreshing = false;
  if (!state.snapshot) {
    state.error = 'Dashboard tool call was cancelled.';
  }
  render();
};

app.onhostcontextchanged = (ctx) => {
  applyContext(ctx);
};

/* -------------------------------------------------------------------------- */
/* Timers, Toasts & Tool Calls                                                */
/* -------------------------------------------------------------------------- */

function clearFallbackTimer() {
  if (fallbackTimer != null) {
    clearTimeout(fallbackTimer);
    fallbackTimer = null;
  }
}

function stopAutoTimer() {
  if (autoTimer != null) {
    clearInterval(autoTimer);
    autoTimer = null;
  }
}

function syncAutoTimer() {
  stopAutoTimer();
  if (state.autoRefresh && !document.hidden && state.canCallTools) {
    autoTimer = setInterval(() => {
      if (!state.refreshing) {
        void refreshSnapshot({ live: true, silent: true });
      }
    }, AUTO_REFRESH_MS);
  }
}

function pushToast(message, tone = 'info') {
  const id = toastSeq++;
  state.toasts.push({ id, message: String(message), tone });
  if (state.toasts.length > 4) state.toasts.shift();
  renderToasts();
  setTimeout(() => {
    const idx = state.toasts.findIndex((t) => t.id === id);
    if (idx !== -1) {
      state.toasts.splice(idx, 1);
      renderToasts();
    }
  }, 4200);
}

function dismissToast(id) {
  state.toasts = state.toasts.filter((t) => t.id !== id);
  renderToasts();
}

function applySnapshot(snap) {
  state.snapshot = snap;
  state.loading = false;
  state.refreshing = false;
  state.error = null;
  state.lastUpdated = snap.generated_at || new Date().toISOString();

  // Keep project selector aligned with server scope only on initial load.
  if (state.selectedProjectKey === '' && snap.scope && snap.scope.all_projects === false && snap.scope.project_key) {
    state.selectedProjectKey = String(snap.scope.project_key);
  }
  const projects = Array.isArray(snap.projects) ? snap.projects : [];
  if (state.selectedProjectKey && !projects.some((p) => p.project_key === state.selectedProjectKey)) {
    state.selectedProjectKey = '';
  }
  if (!state.pinProjectKey || (state.pinProjectKey && !projects.some((p) => p.project_key === state.pinProjectKey))) {
    state.pinProjectKey = state.selectedProjectKey || (projects[0]?.project_key ?? '');
  }

  const chains = Array.isArray(snap.chains) ? snap.chains : [];
  if (chains.length > 0 && (!state.selectedChainId || !chains.some((c) => c.chain_id === state.selectedChainId))) {
    state.selectedChainId = chains[0].chain_id;
    state.selectedNodeId = null;
  } else if (chains.length === 0) {
    state.selectedChainId = null;
    state.selectedNodeId = null;
  }

  render();
}

async function callServer(name, args) {
  if (!state.canCallTools) {
    throw new Error('This host surface does not allow server tool calls.');
  }
  const res = await app.callServerTool({ name, arguments: args || {} });
  if (res?.isError) {
    throw new Error(extractErrorText(res, `Tool ${name} returned an error.`));
  }
  return res;
}

function buildScopeArgs() {
  if (!state.selectedProjectKey) {
    return { all_projects: true };
  }
  const projects = state.snapshot?.projects || [];
  const proj = projects.find((p) => p.project_key === state.selectedProjectKey);
  const args = { all_projects: false, project_key: state.selectedProjectKey };
  if (proj?.cwd) args.cwd = proj.cwd;
  return args;
}

async function refreshSnapshot({ live = false, silent = false } = {}) {
  if (!state.canCallTools) {
    if (!silent) pushToast('Server tool calls are unavailable in this view.', 'warn');
    return;
  }
  const mySeq = ++refreshSeq;
  state.refreshing = true;
  if (!silent) render();
  try {
    const args = { ...buildScopeArgs(), live: Boolean(live) };
    const res = await callServer('app_refresh', args);
    if (mySeq !== refreshSeq) return;
    const payload = extractPayload(res);
    if (payload) {
      applySnapshot(payload);
    } else {
      state.refreshing = false;
      state.loading = false;
      if (!silent) render();
    }
  } catch (err) {
    if (mySeq !== refreshSeq) return;
    state.refreshing = false;
    state.loading = false;
    const msg = err instanceof Error ? err.message : String(err);
    if (!state.snapshot) state.error = msg;
    if (!silent) pushToast(msg, 'error');
    render();
  }
}

async function inspectTask(taskId) {
  if (!taskId) return;
  const mySeq = ++inspectSeq;
  state.selectedTaskId = taskId;
  state.confirmCancelTaskId = null;
  state.inspectLoading = true;
  state.inspectError = null;
  state.inspectedTask = null;
  render();
  if (typeof window !== 'undefined' && window.innerWidth < 960) {
    requestAnimationFrame(() => {
      document.querySelector('.inspector')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
  }

  if (!state.canCallTools) {
    state.inspectLoading = false;
    state.inspectError = 'Task inspection requires serverTools capability.';
    render();
    return;
  }

  try {
    const res = await callServer('app_inspect_task', { task_id: taskId });
    if (mySeq !== inspectSeq) return;
    state.inspectLoading = false;
    state.inspectedTask = extractPayload(res) || null;
    render();
  } catch (err) {
    if (mySeq !== inspectSeq) return;
    state.inspectLoading = false;
    state.inspectError = err instanceof Error ? err.message : String(err);
    render();
  }
}

async function runMergeDryRun(taskId) {
  const key = `merge:${taskId}`;
  if (state.inFlight.has(key)) return;
  state.inFlight.add(key);
  render();
  try {
    const res = await callServer('app_merge_dry_run', { task_id: taskId });
    const payload = extractPayload(res) || { ok: false, error: 'Empty dry-run response.' };
    state.mergeDryRunByTask.set(taskId, payload);
    if (payload.conflict_detected) {
      pushToast('Merge dry-run detected conflicts.', 'warn');
    } else if (payload.already_merged) {
      pushToast('Branch is already merged.', 'ok');
    } else if (payload.would_merge) {
      pushToast(`Dry-run ready: ${num(payload.commits_ahead)} commit(s) ahead.`, 'ok');
    } else if (payload.error) {
      pushToast(payload.error, 'error');
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    state.mergeDryRunByTask.set(taskId, { ok: false, error: msg });
    pushToast(msg, 'error');
  } finally {
    state.inFlight.delete(key);
    render();
  }
}

async function cancelTask(taskId) {
  const key = `cancel:${taskId}`;
  if (state.inFlight.has(key)) return;
  state.inFlight.add(key);
  state.confirmCancelTaskId = null;
  render();
  try {
    const res = await callServer('app_cancel_task', { task_id: taskId });
    const payload = extractPayload(res) || {};
    if (payload.ok === false) {
      pushToast(payload.message || payload.detail || 'Cancel refused.', 'warn');
    } else {
      pushToast(payload.message || `Cancelled ${taskId}.`, 'ok');
    }
    await refreshSnapshot({ live: true, silent: true });
    if (state.selectedTaskId === taskId) {
      await inspectTask(taskId);
    }
  } catch (err) {
    pushToast(err instanceof Error ? err.message : String(err), 'error');
  } finally {
    state.inFlight.delete(key);
    render();
  }
}

async function runDoctor({ switchTab = true } = {}) {
  const key = 'doctor';
  if (state.inFlight.has(key)) return;
  if (switchTab) state.activeTab = 'ops';
  state.inFlight.add(key);
  state.doctorLoading = true;
  render();
  if (switchTab) {
    requestAnimationFrame(() => {
      document.getElementById('doctor-panel')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
  }
  try {
    const args = {};
    if (state.selectedProjectKey) {
      const proj = (state.snapshot?.projects || []).find((p) => p.project_key === state.selectedProjectKey);
      if (proj?.cwd) args.cwd = proj.cwd;
    }
    const res = await callServer('app_run_doctor', args);
    const payload = extractPayload(res);
    state.doctorResult = payload || null;
    if (payload?.healthy) {
      const hasWarn = Array.isArray(payload.warnings) && payload.warnings.length > 0;
      pushToast(hasWarn ? 'Doctor healthy with warnings.' : 'Doctor checks passed.', hasWarn ? 'warn' : 'ok');
    } else {
      pushToast('Doctor reported issues.', 'error');
    }
  } catch (err) {
    pushToast(err instanceof Error ? err.message : String(err), 'error');
  } finally {
    state.inFlight.delete(key);
    state.doctorLoading = false;
    render();
  }
}

async function runCleanup(dryRun) {
  const key = 'cleanup';
  if (state.inFlight.has(key)) return;
  state.inFlight.add(key);
  state.confirmCleanup = false;
  render();
  try {
    const scope = buildScopeArgs();
    const res = await callServer('app_cleanup_done', {
      dry_run: Boolean(dryRun),
      ...scope,
    });
    const payload = extractPayload(res) || null;
    state.cleanupResult = payload;
    if (dryRun) {
      const cnt = Array.isArray(payload?.candidates) ? payload.candidates.length : num(payload?.candidates);
      pushToast(`Cleanup dry-run: ${cnt} candidate(s).`, 'info');
    } else {
      const cleaned = Array.isArray(payload?.cleaned) ? payload.cleaned.length : num(payload?.cleaned);
      pushToast(`Cleaned ${cleaned} worktree(s).`, 'ok');
      await refreshSnapshot({ live: false, silent: true });
    }
  } catch (err) {
    pushToast(err instanceof Error ? err.message : String(err), 'error');
  } finally {
    state.inFlight.delete(key);
    render();
  }
}

async function pinInvariant() {
  const rule = state.pinDraft.replace(/\s+/g, ' ').trim();
  if (!rule) {
    pushToast('Enter an invariant rule first.', 'warn');
    return;
  }
  if (rule.length > MAX_RULE_LEN) {
    pushToast(`Rule must be <= ${MAX_RULE_LEN} characters.`, 'warn');
    return;
  }
  const key = 'pin';
  if (state.inFlight.has(key)) return;
  state.inFlight.add(key);
  render();
  try {
    const targetProjectKey = state.selectedProjectKey || state.pinProjectKey || undefined;
    const proj = (state.snapshot?.projects || []).find((p) => p.project_key === targetProjectKey);
    const args = { rule };
    if (targetProjectKey) args.project_key = targetProjectKey;
    if (proj?.cwd) args.cwd = proj.cwd;
    const res = await callServer('app_pin_invariant', args);
    const payload = extractPayload(res) || {};
    state.pinDraft = '';
    pushToast(payload.added === false ? 'Invariant already pinned.' : 'Invariant pinned.', 'ok');
    await refreshSnapshot({ live: false, silent: true });
  } catch (err) {
    pushToast(err instanceof Error ? err.message : String(err), 'error');
  } finally {
    state.inFlight.delete(key);
    render();
  }
}

async function unpinInvariant(inv) {
  const target = inv.index != null ? inv.index : inv.text;
  const key = `unpin:${inv.project_key || ''}:${target}`;
  if (state.inFlight.has(key)) return;
  state.inFlight.add(key);
  render();
  try {
    const args = { target };
    const pkey = inv.project_key || state.selectedProjectKey || undefined;
    if (pkey) args.project_key = pkey;
    const proj = (state.snapshot?.projects || []).find((p) => p.project_key === pkey);
    if (proj?.cwd) args.cwd = proj.cwd;
    const res = await callServer('app_unpin_invariant', args);
    const payload = extractPayload(res) || {};
    const nothingRemoved = Array.isArray(payload.removed)
      ? payload.removed.length === 0
      : payload.removed === false;
    pushToast(nothingRemoved ? 'Invariant not found.' : 'Invariant unpinned.', nothingRemoved ? 'warn' : 'ok');
    await refreshSnapshot({ live: false, silent: true });
  } catch (err) {
    pushToast(err instanceof Error ? err.message : String(err), 'error');
  } finally {
    state.inFlight.delete(key);
    render();
  }
}

/* -------------------------------------------------------------------------- */
/* View Sections                                                              */
/* -------------------------------------------------------------------------- */

function getDoctorTone() {
  if (!state.doctorResult) return '';
  if (!state.doctorResult.healthy) return 'error';
  if (Array.isArray(state.doctorResult.warnings) && state.doctorResult.warnings.length > 0) {
    return 'warn';
  }
  return 'ok';
}

function renderHeader(snap) {
  const projects = Array.isArray(snap?.projects) ? snap.projects : [];
  const version = snap?.version || DEFAULT_VERSION;
  const docTone = getDoctorTone();

  const select = el(
    'select',
    {
      className: 'project-select',
      'aria-label': 'Filter by project',
      onchange: (e) => {
        state.selectedProjectKey = e.target.value;
        if (state.selectedProjectKey) state.pinProjectKey = state.selectedProjectKey;
        state.selectedTaskId = null;
        state.inspectedTask = null;
        void refreshSnapshot({ live: false });
      },
    },
    el('option', { value: '', selected: state.selectedProjectKey === '' }, `All Projects (${projects.length})`),
    ...projects.map((p) =>
      el(
        'option',
        { value: p.project_key, selected: state.selectedProjectKey === p.project_key },
        `${p.label || shortId(p.project_key, 12)} (${num(p.task_count)})`
      )
    )
  );

  return el(
    'header',
    { className: 'topbar' },
    el(
      'div',
      { className: 'brand' },
      buildSwarmerLogo(),
      el('h1', { className: 'brand-title' }, 'Swarmer'),
      el('span', { className: 'version-pill' }, `v${version}`)
    ),
    el(
      'div',
      { className: 'toolbar' },
      select,
      el(
        'button',
        {
          type: 'button',
          className: `btn btn-toggle${state.autoRefresh ? ' active' : ''}`,
          'aria-pressed': String(state.autoRefresh),
          disabled: !state.canCallTools,
          title: 'Poll running tasks every 5 seconds',
          onclick: () => {
            state.autoRefresh = !state.autoRefresh;
            syncAutoTimer();
            render();
            if (state.autoRefresh) {
              void refreshSnapshot({ live: true, silent: true });
            }
          },
        },
        el('span', { className: `dot${state.autoRefresh ? ' live' : ''}` }),
        'Auto 5s'
      ),
      el(
        'button',
        {
          type: 'button',
          className: 'btn',
          disabled: state.refreshing || !state.canCallTools,
          onclick: () => void refreshSnapshot({ live: true }),
        },
        buildRefreshIcon(state.refreshing),
        'Refresh'
      ),
      el(
        'button',
        {
          type: 'button',
          className: 'btn',
          disabled: state.doctorLoading || !state.canCallTools,
          onclick: () => void runDoctor({ switchTab: true }),
        },
        el('span', { className: `dot${docTone ? ` ${docTone}` : ''}` }),
        state.doctorLoading ? 'Checking…' : 'Doctor'
      )
    )
  );
}

function renderKpiStrip(snap) {
  const stats = snap?.stats || {};
  const tasks = Array.isArray(snap?.tasks) ? snap.tasks : [];
  const hygiene = snap?.worktree_hygiene || stats.worktree_hygiene || {};

  const active = stats.running ?? tasks.filter((t) => taskMatchesFilter(t, 'running')).length;
  const queued = stats.queued ?? tasks.filter((t) => taskMatchesFilter(t, 'queued')).length;
  const doneOk = stats.done_ok ?? tasks.filter((t) => taskMatchesFilter(t, 'done')).length;
  const finished = num(stats.finished);
  const failedOrStopped =
    num(stats.done_failed) + num(stats.stopped) + num(stats.done_blocked) + num(stats.done_partial);
  const successRate = finished > 0 ? `${num(stats.success_rate_pct).toFixed(1)}%` : '—';

  const activeTokens =
    stats.active_tokens != null
      ? num(stats.active_tokens)
      : num(stats.total_input_tokens) + num(stats.total_output_tokens);
  const cacheReadTokens = num(stats.total_cache_read_tokens);
  const compactions = num(stats.total_compactions);
  const uncleanedCount = num(hygiene.count ?? hygiene.uncleaned_count);
  const uncleanedMb = num(hygiene.total_mb ?? hygiene.uncleaned_mb);
  const hasWtWarn = Boolean(hygiene.warning);

  const cards = [
    {
      label: 'Active',
      value: fmtInt(active),
      sub: `${fmtInt(stats.total ?? tasks.length)} total tasks`,
      accent: num(active) > 0 ? 'accent-info' : '',
    },
    {
      label: 'Queued',
      value: fmtInt(queued),
      sub: failedOrStopped > 0 ? `${fmtInt(failedOrStopped)} attn` : 'waiting deps',
      accent: '',
    },
    {
      label: 'Done OK',
      value: fmtInt(doneOk),
      sub: finished > 0 ? `${fmtInt(finished)} finished` : 'no completions',
      accent: num(doneOk) > 0 ? 'accent-ok' : '',
    },
    {
      label: 'Success Rate',
      value: successRate,
      sub: finished > 0 ? `${fmtInt(doneOk)} / ${fmtInt(finished)}` : 'denominator 0',
      accent: finished > 0 ? 'accent-accent' : '',
    },
    {
      label: 'Active Tokens',
      value: fmtTokens(activeTokens),
      sub: `cache read ${fmtTokens(cacheReadTokens)}`,
      title: `Active: ${fmtInt(activeTokens)} | Input: ${fmtInt(stats.total_input_tokens)} | Output: ${fmtInt(stats.total_output_tokens)} | Cache read: ${fmtInt(cacheReadTokens)}`,
      accent: '',
    },
    {
      label: 'Compactions / WT',
      value: `${fmtInt(compactions)} / ${fmtInt(uncleanedCount)}`,
      sub: `${uncleanedMb.toFixed(1)} MB uncleaned`,
      title: hasWtWarn ? String(hygiene.warning) : `${uncleanedCount} uncleaned worktree(s)`,
      accent: hasWtWarn ? 'accent-warn' : '',
    },
  ];

  return el(
    'section',
    { className: 'kpi-grid', 'aria-label': 'Summary metrics' },
    ...cards.map((c) =>
      el(
        'div',
        { className: `kpi-card${c.accent ? ` ${c.accent}` : ''}`, title: c.title || null },
        el('div', { className: 'kpi-label' }, c.label),
        el('div', { className: 'kpi-value' }, c.value),
        el('div', { className: 'kpi-sub' }, c.sub)
      )
    )
  );
}

function renderAlerts(snap) {
  const alerts = [];
  const cooldowns = Array.isArray(snap?.cooldowns) ? snap.cooldowns : [];
  if (cooldowns.length > 0) {
    const names = cooldowns
      .slice(0, 3)
      .map((c) => `${c.model || 'model'} (${num(c.remaining_seconds)}s)`)
      .join(', ');
    alerts.push({
      tone: 'warn',
      text: `${cooldowns.length} active 429 cooldown(s): ${names}`,
    });
  }
  const hygiene = snap?.worktree_hygiene || {};
  if (hygiene.warning) {
    alerts.push({
      tone: 'warn',
      text: String(hygiene.warning),
    });
  }
  if (!alerts.length) return null;

  return el(
    'div',
    { className: 'alert-strip', role: 'status' },
    el('span', null, alerts.map((a) => a.text).join(' • ')),
    el(
      'button',
      {
        type: 'button',
        className: 'btn btn-sm',
        onclick: () => {
          state.activeTab = 'ops';
          render();
        },
      },
      'Open Ops'
    )
  );
}

function renderTabs(snap) {
  const tasksCount = Array.isArray(snap?.tasks) ? snap.tasks.length : 0;
  const chainsCount = Array.isArray(snap?.chains) ? snap.chains.length : 0;
  const tplCount = Array.isArray(snap?.templates) ? snap.templates.length : 0;
  const invCount = Array.isArray(snap?.invariants) ? snap.invariants.length : 0;

  const tabs = [
    { id: 'tasks', label: 'Tasks', count: tasksCount },
    { id: 'chains', label: 'Chains (DAG)', count: chainsCount },
    { id: 'templates', label: 'Templates', count: tplCount },
    { id: 'ops', label: 'Memory & Ops', count: invCount },
  ];

  return el(
    'div',
    { className: 'tabs-row' },
    el(
      'div',
      { className: 'tablist', role: 'tablist', 'aria-label': 'Dashboard sections' },
      ...tabs.map((t) =>
        el(
          'button',
          {
            type: 'button',
            role: 'tab',
            className: 'tab-btn',
            'aria-selected': String(state.activeTab === t.id),
            onclick: () => {
              state.activeTab = t.id;
              render();
            },
          },
          t.label,
          el('span', { className: 'tab-count' }, fmtInt(t.count))
        )
      )
    ),
    el(
      'div',
      { className: 'sync-meta' },
      state.refreshing
        ? 'Syncing…'
        : state.lastUpdated
          ? `Updated ${fmtShortTime(state.lastUpdated)}`
          : 'Waiting for data'
    )
  );
}

/* ----------------------------- Tasks Tab ---------------------------------- */

function renderTaskCard(task, projectLabelMap) {
  const tone = normalizeStatus(task.status);
  const selected = state.selectedTaskId === task.task_id;
  const activeTok =
    task.active_tokens != null ? num(task.active_tokens) : num(task.total_tokens);
  const budgetWarns = Array.isArray(task.budget_warnings) ? task.budget_warnings : [];
  const unmerged = isUnmergedWorktree(task);
  const target = task.target || task.execution_target || 'local';

  return el(
    'button',
    {
      type: 'button',
      className: `task-card${selected ? ' selected' : ''}`,
      onclick: () => void inspectTask(task.task_id),
    },
    el(
      'div',
      { className: 'task-card-top' },
      el('div', { className: 'task-title' }, task.title || task.task_id),
      el('span', { className: `pill ${tone === 'queued' ? '' : tone}` }, String(task.status || 'unknown'))
    ),
    el(
      'div',
      { className: 'task-meta-row' },
      el('span', { className: 'chip', title: task.task_id }, shortId(task.task_id, 22)),
      task.mode ? el('span', { className: 'chip' }, task.mode) : null,
      task.model ? el('span', { className: 'chip' }, task.model) : null,
      el('span', { className: 'chip' }, target),
      !state.selectedProjectKey && task.project_key
        ? el('span', { className: 'chip' }, projectLabelMap.get(task.project_key) || shortId(task.project_key, 10))
        : null,
      task.chain_id ? el('span', { className: 'pill accent' }, `chain:${shortId(task.chain_id, 10)}`) : null,
      budgetWarns.length > 0 ? el('span', { className: 'pill warn' }, `budget:${budgetWarns.length}`) : null,
      unmerged ? el('span', { className: 'pill warn' }, 'unmerged wt') : null,
      task.error_class ? el('span', { className: 'pill error' }, task.error_class) : null
    ),
    el(
      'div',
      { className: 'task-metrics-row' },
      el(
        'div',
        { className: 'task-metrics-group' },
        el('span', null, `Dur ${fmtDuration(task.duration_s)}`),
        el(
          'span',
          { title: `Cache read: ${fmtInt(task.cache_read_tokens)}` },
          `Tok ${fmtTokens(activeTok)}`
        ),
        el('span', null, `Cmp ${fmtInt(task.compactions)}`)
      ),
      el('span', { className: 'muted' }, fmtRelativeTime(task.created_at || task.created_ts))
    )
  );
}

function populateTaskList(container, snap) {
  clearNode(container);
  const tasks = Array.isArray(snap?.tasks) ? snap.tasks : [];
  const projects = Array.isArray(snap?.projects) ? snap.projects : [];
  const labelMap = new Map(projects.map((p) => [p.project_key, p.label || p.project_key]));
  const query = state.taskSearch.trim().toLowerCase();

  const filtered = tasks.filter(
    (t) => taskMatchesFilter(t, state.taskFilter) && taskMatchesQuery(t, query, labelMap)
  );

  if (!filtered.length) {
    container.appendChild(
      el(
        'div',
        { className: 'empty-state' },
        el('h3', null, tasks.length ? 'No matching tasks' : 'No tasks yet'),
        el(
          'p',
          null,
          tasks.length
            ? 'Adjust your search query or status filter to see more tasks.'
            : 'Launch a task with Swarmer CLI and click Refresh to monitor it here.'
        )
      )
    );
    return;
  }

  for (const task of filtered) {
    container.appendChild(renderTaskCard(task, labelMap));
  }
}

function renderMergeDryRunResult(dryRun) {
  if (!dryRun) return null;
  let tone = '';
  let headline = 'Dry-run result';
  if (dryRun.error && !dryRun.would_merge && !dryRun.already_merged) {
    tone = 'error';
    headline = 'Dry-run failed';
  } else if (dryRun.conflict_detected) {
    tone = 'error';
    headline = 'Conflict detected';
  } else if (dryRun.already_merged) {
    tone = 'ok';
    headline = 'Already merged';
  } else if (dryRun.would_merge) {
    tone = 'ok';
    headline = dryRun.fast_forward_possible ? 'Fast-forward merge ready' : 'Merge ready';
  }

  return el(
    'div',
    { className: `sub-card${tone ? ` ${tone}` : ''}` },
    el('div', { className: 'sub-title' }, headline),
    dryRun.error ? el('div', { className: 'small' }, String(dryRun.error)) : null,
    el(
      'div',
      { className: 'kv-grid' },
      el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Would Merge'), el('div', { className: 'kv-val' }, String(Boolean(dryRun.would_merge)))),
      el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Commits Ahead'), el('div', { className: 'kv-val' }, fmtInt(dryRun.commits_ahead))),
      el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Fast-Forward'), el('div', { className: 'kv-val' }, String(Boolean(dryRun.fast_forward_possible)))),
      el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Conflict'), el('div', { className: 'kv-val' }, String(Boolean(dryRun.conflict_detected))))
    ),
    dryRun.branch ? el('div', { className: 'small mono' }, `Branch: ${dryRun.branch}`) : null,
    dryRun.diff_stat ? el('pre', { className: 'code-block' }, String(dryRun.diff_stat)) : null
  );
}

function renderTaskInspector(snap) {
  const taskId = state.selectedTaskId;
  if (!taskId) return null;
  const fallback = (snap?.tasks || []).find((t) => t.task_id === taskId) || { task_id: taskId };
  const insp = state.inspectedTask;
  const meta = insp && typeof insp.meta === 'object' && insp.meta ? insp.meta : {};
  const rec = (insp?.done && typeof insp.done === 'object' ? insp.done : null) ||
    (insp?.stopped && typeof insp.stopped === 'object' ? insp.stopped : null);
  const detail = insp
    ? {
        ...fallback,
        ...meta,
        ...insp,
        target: meta.execution_target || fallback.target || 'local',
        error_class: rec?.error_class || (insp.stopped ? insp.stopped.reason : null) || fallback.error_class,
        duration_s:
          rec?.duration_seconds ?? rec?.elapsed_seconds ?? fallback.duration_s,
      }
    : fallback;
  const tone = normalizeStatus(detail.status);
  const canMerge = Boolean(detail.can_merge ?? (detail.worktree_branch && !detail.merged_commit));
  const canCancel = Boolean(detail.can_cancel);
  const mergeInFlight = state.inFlight.has(`merge:${taskId}`);
  const cancelInFlight = state.inFlight.has(`cancel:${taskId}`);
  const confirmingCancel = state.confirmCancelTaskId === taskId;
  const dryRun = state.mergeDryRunByTask.get(taskId);

  const tokensObj = detail.tokens && typeof detail.tokens === 'object' ? detail.tokens : {};
  const inputTok = tokensObj.input_tokens ?? tokensObj.total_input_tokens ?? detail.total_input_tokens ?? detail.input_tokens;
  const cacheTok = tokensObj.cache_read_tokens ?? tokensObj.total_cache_read_tokens ?? detail.cache_read_tokens;
  const outputTok = tokensObj.output_tokens ?? tokensObj.total_output_tokens ?? detail.total_output_tokens ?? detail.output_tokens;
  const activeTok = tokensObj.active_tokens ?? detail.active_tokens ?? (num(inputTok) + num(outputTok) || detail.total_tokens);
  const compactions = tokensObj.compactions ?? tokensObj.total_compactions ?? detail.compactions ?? 0;

  const att = detail.attestation || detail.git_attestation || null;
  const commitsAdded =
    att && typeof att.commits_added === 'number' && Number.isFinite(att.commits_added)
      ? att.commits_added
      : null;
  const commits = Array.isArray(att?.commits) ? att.commits : [];
  const dirtyFiles = Array.isArray(att?.dirty_files) ? att.dirty_files : [];
  const filesChanged = Array.isArray(detail.files_changed) ? detail.files_changed : [];
  const budgetWarnings = Array.isArray(detail.budget_warnings) ? detail.budget_warnings : [];
  const budgetSummary = formatBudgetSummary(detail.budgets);
  const reportText = detail.report_md || detail.report || '';
  const reportTruncated = Boolean(
    detail.report_truncated || (typeof reportText === 'string' && reportText.endsWith('...(truncated)'))
  );

  return el(
    'aside',
    { className: 'inspector', 'aria-label': 'Task inspector' },
    el(
      'div',
      { className: 'inspector-header' },
      el(
        'div',
        { style: { minWidth: '0', flex: '1' } },
        el(
          'div',
          { className: 'row-wrap' },
          el('span', { className: `pill ${tone === 'queued' ? '' : tone}` }, String(detail.status || 'unknown')),
          detail.error_class ? el('span', { className: 'pill error' }, detail.error_class) : null
        ),
        el('h2', { className: 'inspector-title' }, detail.title || taskId),
        el(
          'div',
          { className: 'row-wrap small mono muted' },
          taskId,
          el(
            'button',
            {
              type: 'button',
              className: 'btn btn-ghost btn-sm',
              onclick: async () => {
                const ok = await copyText(taskId);
                pushToast(ok ? 'Task ID copied.' : 'Clipboard copy unavailable.', ok ? 'ok' : 'warn');
              },
            },
            'Copy ID'
          )
        )
      ),
      el(
        'button',
        {
          type: 'button',
          className: 'btn btn-ghost btn-sm',
          'aria-label': 'Close inspector',
          onclick: () => {
            state.selectedTaskId = null;
            state.inspectedTask = null;
            state.confirmCancelTaskId = null;
            render();
          },
        },
        '✕'
      )
    ),
    el(
      'div',
      { className: 'inspector-body' },
      el(
        'div',
        { className: 'inspector-actions' },
        el(
          'button',
          {
            type: 'button',
            className: 'btn btn-sm',
            disabled: !state.canCallTools || !canMerge || mergeInFlight,
            title: canMerge ? 'Read-only git merge dry-run' : 'No unmerged worktree branch available',
            onclick: () => void runMergeDryRun(taskId),
          },
          mergeInFlight ? 'Checking merge…' : 'Merge Dry-Run'
        ),
        confirmingCancel
          ? el(
              'span',
              { className: 'confirm-bar' },
              'Cancel this task?',
              el(
                'button',
                {
                  type: 'button',
                  className: 'btn btn-danger btn-sm',
                  disabled: cancelInFlight,
                  onclick: () => void cancelTask(taskId),
                },
                cancelInFlight ? 'Cancelling…' : 'Confirm Cancel'
              ),
              el(
                'button',
                {
                  type: 'button',
                  className: 'btn btn-sm',
                  onclick: () => {
                    state.confirmCancelTaskId = null;
                    render();
                  },
                },
                'Keep'
              )
            )
          : el(
              'button',
              {
                type: 'button',
                className: 'btn btn-danger btn-sm',
                disabled: !state.canCallTools || !canCancel || cancelInFlight,
                title: canCancel ? 'Request graceful task cancellation' : 'Task is not cancellable',
                onclick: () => {
                  state.confirmCancelTaskId = taskId;
                  render();
                },
              },
              'Cancel Task'
            )
      ),
      state.inspectLoading ? el('div', { className: 'skeleton', 'aria-label': 'Loading task details' }) : null,
      state.inspectError ? el('div', { className: 'sub-card error' }, state.inspectError) : null,
      renderMergeDryRunResult(dryRun),
      el(
        'div',
        { className: 'kv-grid' },
        el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Mode / Access'), el('div', { className: 'kv-val' }, `${detail.mode || '—'} / ${detail.access || '—'}`)),
        el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Model'), el('div', { className: 'kv-val mono' }, detail.model || '—')),
        el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Target'), el('div', { className: 'kv-val' }, detail.target || detail.execution_target || 'local')),
        el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Duration'), el('div', { className: 'kv-val' }, fmtDuration(detail.duration_s))),
        el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Active Tokens'), el('div', { className: 'kv-val' }, fmtInt(activeTok))),
        el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Cache Read'), el('div', { className: 'kv-val' }, fmtInt(cacheTok))),
        el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Compactions'), el('div', { className: 'kv-val' }, fmtInt(compactions))),
        el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Project'), el('div', { className: 'kv-val mono' }, projectLabel(snap?.projects, detail.project_key))),
        detail.conversation_id
          ? el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Conversation'), el('div', { className: 'kv-val mono' }, shortId(detail.conversation_id, 18)))
          : null,
        detail.worktree_branch
          ? el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Worktree Branch'), el('div', { className: 'kv-val mono' }, detail.worktree_branch))
          : null,
        detail.merged_commit
          ? el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Merged Commit'), el('div', { className: 'kv-val mono' }, shortId(detail.merged_commit, 12)))
          : null
      ),
      budgetSummary || budgetWarnings.length > 0
        ? el(
            'div',
            { className: `sub-card${budgetWarnings.length > 0 ? ' warn' : ''}` },
            el('div', { className: 'sub-title' }, 'Budgets & Warnings'),
            budgetSummary ? el('div', { className: 'small mono' }, budgetSummary) : null,
            ...budgetWarnings.map((w) =>
              el(
                'div',
                { className: 'small' },
                w && typeof w === 'object' ? String(w.message || JSON.stringify(w)) : String(w)
              )
            )
          )
        : null,
      att
        ? el(
            'div',
            { className: 'sub-card' },
            el('div', { className: 'sub-title' }, 'Git SHA Attestation'),
            el(
              'div',
              { className: 'small mono' },
              `${att.base_sha ? String(att.base_sha).slice(0, 10) : '—'}..${att.head_sha ? String(att.head_sha).slice(0, 10) : '—'}${commitsAdded != null ? ` · ${fmtInt(commitsAdded)} commit${commitsAdded === 1 ? '' : 's'}` : ''}`
            ),
            commits.length > 0
              ? el(
                  'ul',
                  { className: 'file-list' },
                  ...commits.map((c) => el('li', null, typeof c === 'object' ? `${c.sha || ''} ${c.subject || c.message || ''}`.trim() : String(c)))
                )
              : null,
            dirtyFiles.length > 0
              ? el(
                  'div',
                  { className: 'small' },
                  el('strong', null, `Dirty files (${dirtyFiles.length}): `),
                  dirtyFiles.slice(0, 8).join(', ')
                )
              : null
          )
        : null,
      filesChanged.length > 0
        ? el(
            'div',
            { className: 'sub-card' },
            el('div', { className: 'sub-title' }, `Files Changed (${filesChanged.length})`),
            el('ul', { className: 'file-list' }, ...filesChanged.map((f) => el('li', null, String(f))))
          )
        : null,
      el(
        'div',
        { className: 'sub-card' },
        el(
          'div',
          { className: 'sub-title' },
          'Report',
          detail.report_truncated || reportTruncated ? el('span', { className: 'pill warn' }, 'truncated') : null
        ),
        reportText ? renderMarkdownSafe(reportText) : el('div', { className: 'small muted' }, 'No report recorded yet.')
      )
    )
  );
}

function renderTasksTab(snap) {
  const filters = [
    { id: 'all', label: 'All' },
    { id: 'running', label: 'Running' },
    { id: 'queued', label: 'Queued' },
    { id: 'done', label: 'Done' },
    { id: 'attention', label: 'Needs Attention' },
  ];

  const listEl = el('div', { className: 'task-list' });
  tasksListContainer = listEl;
  populateTaskList(listEl, snap);

  const searchInput = el('input', {
    type: 'search',
    className: 'search-input',
    placeholder: 'Search title, ID, model, branch, error…',
    'aria-label': 'Search tasks',
    value: state.taskSearch,
    oninput: (e) => {
      state.taskSearch = e.target.value;
      if (tasksListContainer && state.snapshot) {
        populateTaskList(tasksListContainer, state.snapshot);
      }
    },
  });

  const inspector = renderTaskInspector(snap);
  return el(
    'section',
    { 'aria-label': 'Tasks' },
    el(
      'div',
      { className: 'filter-bar' },
      searchInput,
      el(
        'div',
        { className: 'filter-pills', role: 'group', 'aria-label': 'Status filter' },
        ...filters.map((f) =>
          el(
            'button',
            {
              type: 'button',
              className: `filter-pill${state.taskFilter === f.id ? ' active' : ''}`,
              'aria-pressed': String(state.taskFilter === f.id),
              onclick: () => {
                state.taskFilter = f.id;
                render();
              },
            },
            f.label
          )
        )
      )
    ),
    el(
      'div',
      { className: `tasks-layout${inspector ? ' has-selection' : ''}` },
      listEl,
      inspector
    )
  );
}

/* ----------------------------- Chains Tab (SVG DAG) ----------------------- */

function buildDagSvg(chain) {
  const nodes = Array.isArray(chain?.nodes) ? chain.nodes : [];
  const edges = Array.isArray(chain?.edges) ? chain.edges : [];
  let layers = Array.isArray(chain?.layers) ? chain.layers : [];

  const nodeMap = new Map();
  for (const n of nodes) {
    const id = n.id || n.name;
    if (id) nodeMap.set(id, n);
  }
  if (!layers.length && nodes.length) {
    const grouped = new Map();
    for (const n of nodes) {
      const l = num(n.layer, 0);
      if (!grouped.has(l)) grouped.set(l, []);
      grouped.get(l).push(n.id || n.name);
    }
    layers = [...grouped.entries()].sort((a, b) => a[0] - b[0]).map(([, ids]) => ids);
  }
  if (!layers.length) {
    return el('div', { className: 'small muted' }, 'No DAG layers recorded for this chain.');
  }

  const nodeW = 166;
  const nodeH = 66;
  const colGap = 64;
  const rowGap = 20;
  const padX = 24;
  const padY = 24;
  const maxRows = Math.max(1, ...layers.map((l) => (Array.isArray(l) ? l.length : 0)));
  const contentH = maxRows * nodeH + Math.max(0, maxRows - 1) * rowGap;
  const totalW = padX * 2 + layers.length * nodeW + Math.max(0, layers.length - 1) * colGap;
  const totalH = padY * 2 + contentH;

  const pos = new Map();
  layers.forEach((layer, colIdx) => {
    const arr = Array.isArray(layer) ? layer : [];
    const colH = arr.length * nodeH + Math.max(0, arr.length - 1) * rowGap;
    const startY = padY + (contentH - colH) / 2;
    const x = padX + colIdx * (nodeW + colGap);
    arr.forEach((stepName, rowIdx) => {
      const y = startY + rowIdx * (nodeH + rowGap);
      pos.set(String(stepName), { x, y, cx: x + nodeW / 2, cy: y + nodeH / 2 });
    });
  });

  // Fallback positions for any node missing from layers
  for (const [id] of nodeMap) {
    if (!pos.has(id)) {
      const x = padX;
      const y = padY;
      pos.set(id, { x, y, cx: x + nodeW / 2, cy: y + nodeH / 2 });
    }
  }

  const activeNodeId = state.selectedNodeId;
  const svg = svgEl('svg', {
    className: 'dag-svg',
    viewBox: `0 0 ${totalW} ${totalH}`,
    width: totalW,
    height: totalH,
    role: 'img',
    'aria-label': `DAG graph for ${chain.name || chain.chain_id}`,
  });

  const defs = svgEl(
    'defs',
    null,
    svgEl(
      'marker',
      {
        id: 'dag-arrow',
        viewBox: '0 0 10 10',
        refX: '9',
        refY: '5',
        markerWidth: '6',
        markerHeight: '6',
        orient: 'auto-start-reverse',
      },
      svgEl('path', { d: 'M 0 1 L 10 5 L 0 9 z', fill: 'var(--bd-primary)' })
    ),
    svgEl(
      'marker',
      {
        id: 'dag-arrow-hi',
        viewBox: '0 0 10 10',
        refX: '9',
        refY: '5',
        markerWidth: '6',
        markerHeight: '6',
        orient: 'auto-start-reverse',
      },
      svgEl('path', { d: 'M 0 1 L 10 5 L 0 9 z', fill: 'var(--sw-accent)' })
    )
  );
  svg.appendChild(defs);

  // Subtle column layer labels
  layers.forEach((_, colIdx) => {
    const x = padX + colIdx * (nodeW + colGap) + nodeW / 2;
    svg.appendChild(
      svgEl(
        'text',
        {
          x,
          y: 13,
          'text-anchor': 'middle',
          fill: 'var(--fg-tertiary)',
          'font-size': '10',
          'font-weight': '600',
          'font-family': 'var(--font-mono)',
        },
        `L${colIdx}`
      )
    );
  });

  // Edges (smooth cubic Beziers)
  for (const edge of edges) {
    const fromId = String(edge.from || '');
    const toId = String(edge.to || '');
    const p1 = pos.get(fromId);
    const p2 = pos.get(toId);
    if (!p1 || !p2) continue;
    const x1 = p1.x + nodeW;
    const y1 = p1.cy;
    const x2 = p2.x - 2;
    const y2 = p2.cy;
    const dx = Math.max(24, Math.abs(x2 - x1) * 0.5);
    const isHit = activeNodeId && (fromId === activeNodeId || toId === activeNodeId);
    const isDim = activeNodeId && !isHit;
    const sameLayer = Math.abs(p1.x - p2.x) < 1;
    const pathD = sameLayer
      ? `M ${p1.x + nodeW} ${y1} C ${p1.x + nodeW + 34} ${y1}, ${p2.x + nodeW + 34} ${y2}, ${p2.x + nodeW + 2} ${y2}`
      : `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;

    svg.appendChild(
      svgEl('path', {
        className: `dag-edge${isHit ? ' highlight' : ''}${isDim ? ' dim' : ''}`,
        d: pathD,
        'marker-end': isHit ? 'url(#dag-arrow-hi)' : 'url(#dag-arrow)',
      })
    );
  }

  // Nodes
  for (const [id, p] of pos.entries()) {
    const node = nodeMap.get(id) || { id, name: id, status: 'queued' };
    const colors = statusColors(node.status);
    const isSel = activeNodeId === id;
    const selectNode = () => {
      state.selectedNodeId = state.selectedNodeId === id ? null : id;
      render();
    };

    const g = svgEl(
      'g',
      {
        className: 'dag-node',
        role: 'button',
        tabindex: '0',
        'aria-label': `Step ${id}, status ${node.status || 'queued'}`,
        onclick: selectNode,
        onkeydown: (e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            selectNode();
          }
        },
      },
      svgEl('rect', {
        className: 'dag-node-rect',
        x: p.x,
        y: p.y,
        width: nodeW,
        height: nodeH,
        rx: '10',
        fill: colors.fill,
        stroke: isSel ? 'var(--sw-accent)' : colors.stroke,
        'stroke-width': isSel ? '2.5' : '1.4',
      }),
      svgEl('circle', {
        cx: p.x + 14,
        cy: p.y + 20,
        r: '4.5',
        fill: colors.dot,
      }),
      svgEl(
        'text',
        {
          x: p.x + 25,
          y: p.y + 24,
          fill: 'var(--fg-primary)',
          'font-size': '12',
          'font-weight': '700',
          'font-family': 'var(--font-ui)',
        },
        shortId(node.name || id, 17)
      ),
      svgEl(
        'text',
        {
          x: p.x + 12,
          y: p.y + 41,
          fill: colors.text,
          'font-size': '10.5',
          'font-weight': '600',
          'font-family': 'var(--font-mono)',
        },
        shortId(String(node.status || 'queued'), 19)
      ),
      svgEl(
        'text',
        {
          x: p.x + 12,
          y: p.y + 56,
          fill: 'var(--fg-secondary)',
          'font-size': '10',
          'font-family': 'var(--font-mono)',
        },
        `${node.mode || 'step'} · ${node.duration_s != null ? fmtDuration(node.duration_s) : fmtTokens(node.active_tokens ?? node.total_tokens)}`
      )
    );
    svg.appendChild(g);
  }

  return el('div', { className: 'dag-scroll' }, svg);
}

function renderChainsTab(snap) {
  const chains = Array.isArray(snap?.chains) ? snap.chains : [];
  if (!chains.length) {
    const cmd = 'python3 scripts/swarmer.py template list';
    return el(
      'div',
      { className: 'empty-state' },
      el('h3', null, 'No DAG chains recorded yet'),
      el('p', null, 'Run a multi-step DAG chain or template to visualize layers, dependencies, and step status here.'),
      el(
        'div',
        { className: 'tpl-cmd' },
        el('code', null, cmd),
        el(
          'button',
          {
            type: 'button',
            className: 'btn btn-sm',
            onclick: async () => {
              const ok = await copyText(cmd);
              pushToast(ok ? 'CLI command copied.' : 'Clipboard copy unavailable.', ok ? 'ok' : 'warn');
            },
          },
          'Copy'
        )
      )
    );
  }

  const selectedChain =
    chains.find((c) => c.chain_id === state.selectedChainId) || chains[0];
  const nodes = Array.isArray(selectedChain.nodes) ? selectedChain.nodes : [];
  const selectedNode =
    nodes.find((n) => (n.id || n.name) === state.selectedNodeId) || null;
  const warnings = Array.isArray(selectedChain.budget_warnings) ? selectedChain.budget_warnings : [];

  return el(
    'section',
    { className: 'chains-layout', 'aria-label': 'Chains DAG' },
    el(
      'div',
      { className: 'chain-strip' },
      ...chains.map((c) => {
        const tone = normalizeStatus(c.status);
        const layerCount = Array.isArray(c.layers) ? c.layers.length : 0;
        const nodeCount = Array.isArray(c.nodes) ? c.nodes.length : 0;
        return el(
          'button',
          {
            type: 'button',
            className: `chain-card${selectedChain.chain_id === c.chain_id ? ' selected' : ''}`,
            onclick: () => {
              state.selectedChainId = c.chain_id;
              state.selectedNodeId = null;
              render();
            },
          },
          el(
            'div',
            { className: 'task-card-top' },
            el('strong', { style: { fontSize: '12.5px' } }, c.name || shortId(c.chain_id, 18)),
            el('span', { className: `pill ${tone === 'queued' ? '' : tone}` }, String(c.status || 'unknown'))
          ),
          el(
            'div',
            { className: 'row-wrap small muted mono' },
            shortId(c.chain_id, 18),
            `· ${layerCount}L / ${nodeCount}N`,
            `· ${fmtRelativeTime(c.created_at || c.created_ts)}`
          )
        );
      })
    ),
    el(
      'div',
      { className: 'panel' },
      el(
        'div',
        { className: 'panel-header' },
        el('h2', { className: 'panel-title' }, selectedChain.name || selectedChain.chain_id),
        el(
          'div',
          { className: 'row-wrap' },
          selectedChain.budgets && formatBudgetSummary(selectedChain.budgets)
            ? el('span', { className: 'chip' }, formatBudgetSummary(selectedChain.budgets))
            : null,
          warnings.length > 0
            ? el('span', { className: 'pill warn' }, `${warnings.length} budget warning(s)`)
            : null
        )
      ),
      el(
        'div',
        { className: 'panel-body', style: { display: 'flex', flexDirection: 'column', gap: '10px' } },
        buildDagSvg(selectedChain),
        selectedNode
          ? el(
              'div',
              { className: 'sub-card' },
              el(
                'div',
                { className: 'sub-title' },
                `Step: ${selectedNode.name || selectedNode.id}`,
                selectedNode.task_id
                  ? el(
                      'button',
                      {
                        type: 'button',
                        className: 'btn btn-primary btn-sm',
                        onclick: () => {
                          state.activeTab = 'tasks';
                          void inspectTask(selectedNode.task_id);
                        },
                      },
                      'Inspect Task'
                    )
                  : null
              ),
              el(
                'div',
                { className: 'kv-grid' },
                el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Status'), el('div', { className: 'kv-val' }, String(selectedNode.status || 'unknown'))),
                el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Layer'), el('div', { className: 'kv-val' }, String(selectedNode.layer ?? '—'))),
                el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Mode / Model'), el('div', { className: 'kv-val mono' }, `${selectedNode.mode || '—'} / ${selectedNode.model || '—'}`)),
                el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Duration'), el('div', { className: 'kv-val' }, fmtDuration(selectedNode.duration_s))),
                el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Active Tokens'), el('div', { className: 'kv-val' }, fmtInt(selectedNode.active_tokens ?? selectedNode.total_tokens))),
                el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Compactions'), el('div', { className: 'kv-val' }, fmtInt(selectedNode.compactions))),
                selectedNode.task_id
                  ? el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Task ID'), el('div', { className: 'kv-val mono' }, shortId(selectedNode.task_id, 20)))
                  : null,
                selectedNode.error_class
                  ? el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Error Class'), el('div', { className: 'kv-val mono' }, selectedNode.error_class))
                  : null
              ),
              selectedNode.title ? el('div', { className: 'small' }, selectedNode.title) : null,
              Array.isArray(selectedNode.depends_on) && selectedNode.depends_on.length > 0
                ? el('div', { className: 'small mono muted' }, `Depends on: ${selectedNode.depends_on.join(', ')}`)
                : null
            )
          : el('div', { className: 'small muted' }, 'Click or press Enter on any node in the graph to inspect its details.')
      )
    )
  );
}

/* ----------------------------- Templates Tab ------------------------------ */

function buildMiniLayerSvg(layers) {
  const safeLayers = Array.isArray(layers) ? layers.filter((l) => Array.isArray(l) && l.length > 0) : [];
  if (!safeLayers.length) return null;
  const r = 7;
  const colStep = 44;
  const rowStep = 22;
  const maxRows = Math.max(...safeLayers.map((l) => l.length));
  const h = Math.max(42, maxRows * rowStep + 14);
  const w = Math.max(120, safeLayers.length * colStep + 16);

  const svg = svgEl('svg', {
    width: '100%',
    height: h,
    viewBox: `0 0 ${w} ${h}`,
    role: 'img',
    'aria-label': 'Template layer topology preview',
  });

  const coords = safeLayers.map((layer, ci) => {
    const cx = 22 + ci * colStep;
    const totalH = (layer.length - 1) * rowStep;
    const sy = (h - totalH) / 2;
    return layer.map((_, ri) => ({ cx, cy: sy + ri * rowStep }));
  });

  for (let ci = 0; ci < coords.length - 1; ci += 1) {
    for (const p1 of coords[ci]) {
      for (const p2 of coords[ci + 1]) {
        const mx = (p1.cx + p2.cx) / 2;
        svg.appendChild(
          svgEl('path', {
            d: `M ${p1.cx + r} ${p1.cy} C ${mx} ${p1.cy}, ${mx} ${p2.cy}, ${p2.cx - r} ${p2.cy}`,
            fill: 'none',
            stroke: 'var(--bd-primary)',
            'stroke-width': '1.3',
            opacity: '0.65',
          })
        );
      }
    }
  }

  for (const col of coords) {
    for (const p of col) {
      svg.appendChild(
        svgEl('circle', {
          cx: p.cx,
          cy: p.cy,
          r,
          fill: 'var(--sw-accent-soft)',
          stroke: 'var(--sw-accent)',
          'stroke-width': '1.5',
        })
      );
    }
  }

  return el('div', { className: 'tpl-preview' }, svg);
}

function renderTemplatesTab(snap) {
  const templates = Array.isArray(snap?.templates) ? snap.templates : [];
  if (!templates.length) {
    return el(
      'div',
      { className: 'empty-state' },
      el('h3', null, 'No templates found'),
      el('p', null, 'Built-in and custom chain templates will appear here once loaded.')
    );
  }

  return el(
    'section',
    { className: 'templates-grid', 'aria-label': 'Chain templates' },
    ...templates.map((tpl) => {
      const params = Array.isArray(tpl.params) ? tpl.params : [];
      const bStr = formatBudgetSummary(tpl.budgets);
      const cmd = tpl.example_cmd || `python3 scripts/swarmer.py chain run --template ${tpl.name}`;
      const isCustom = String(tpl.source || '').toLowerCase() === 'custom';
      return el(
        'article',
        { className: 'tpl-card' },
        el(
          'div',
          { className: 'task-card-top' },
          el('strong', { style: { fontSize: '13.5px' } }, tpl.name || 'template'),
          el('span', { className: `pill ${isCustom ? 'accent' : 'info'}` }, tpl.source || 'builtin')
        ),
        tpl.description ? el('div', { className: 'small', style: { color: 'var(--fg-secondary)' } }, tpl.description) : null,
        buildMiniLayerSvg(tpl.layers),
        params.length > 0
          ? el(
              'div',
              { className: 'row-wrap' },
              ...params.map((p) => {
                const label = `${p.name || 'param'}${p.required ? '*' : p.default != null ? `=${p.default}` : ''}`;
                return el('span', { className: 'chip', title: p.description || '' }, label);
              })
            )
          : null,
        bStr ? el('div', { className: 'row-wrap' }, el('span', { className: 'pill warn' }, bStr)) : null,
        el(
          'div',
          { className: 'tpl-cmd' },
          el('code', { title: cmd }, cmd),
          el(
            'button',
            {
              type: 'button',
              className: 'btn btn-sm',
              onclick: async () => {
                const ok = await copyText(cmd);
                pushToast(ok ? `Copied command for ${tpl.name}.` : 'Clipboard copy unavailable.', ok ? 'ok' : 'warn');
              },
            },
            'Copy'
          )
        )
      );
    })
  );
}

/* ----------------------------- Memory & Ops Tab --------------------------- */

function renderOpsTab(snap) {
  const projects = Array.isArray(snap?.projects) ? snap.projects : [];
  const invariants = Array.isArray(snap?.invariants) ? snap.invariants : [];
  const memoryEntries = Array.isArray(snap?.memory_entries) ? snap.memory_entries : [];
  const cooldowns = Array.isArray(snap?.cooldowns) ? snap.cooldowns : [];
  const hygiene = snap?.worktree_hygiene || {};
  const effRows = getEffectiveConfigGroups(snap?.effective_config);

  const pinInFlight = state.inFlight.has('pin');
  const cleanupInFlight = state.inFlight.has('cleanup');
  const uncleanedCount = num(hygiene.count ?? hygiene.uncleaned_count);
  const uncleanedMb = num(hygiene.total_mb ?? hygiene.uncleaned_mb);
  const hygieneItems = Array.isArray(hygiene.items) ? hygiene.items : Array.isArray(hygiene.worktrees) ? hygiene.worktrees : [];

  const invCard = el(
    'div',
    { className: 'panel' },
    el(
      'div',
      { className: 'panel-header' },
      el('h2', { className: 'panel-title' }, `Pinned Invariants (${invariants.length})`),
      !state.selectedProjectKey && projects.length > 1
        ? el(
            'select',
            {
              className: 'project-select',
              style: { height: '26px', maxWidth: '150px' },
              'aria-label': 'Target project for new invariant',
              onchange: (e) => {
                state.pinProjectKey = e.target.value;
              },
            },
            ...projects.map((p) =>
              el(
                'option',
                { value: p.project_key, selected: state.pinProjectKey === p.project_key },
                p.label || shortId(p.project_key, 12)
              )
            )
          )
        : null
    ),
    el(
      'div',
      { className: 'panel-body' },
      el(
        'form',
        {
          className: 'pin-form',
          onsubmit: (e) => {
            e.preventDefault();
            void pinInvariant();
          },
        },
        el('input', {
          type: 'text',
          maxlength: String(MAX_RULE_LEN),
          placeholder: 'Add invariant rule (max 500 chars)…',
          'aria-label': 'New invariant rule',
          value: state.pinDraft,
          disabled: !state.canCallTools || pinInFlight,
          oninput: (e) => {
            state.pinDraft = e.target.value;
          },
        }),
        el(
          'button',
          {
            type: 'submit',
            className: 'btn btn-primary',
            disabled: !state.canCallTools || pinInFlight,
          },
          pinInFlight ? 'Pinning…' : 'Pin'
        )
      ),
      invariants.length === 0
        ? el('div', { className: 'small muted' }, 'No invariants pinned yet.')
        : el(
            'div',
            { className: 'list-stack' },
            ...invariants.map((inv, idx) => {
              const text = typeof inv === 'string' ? inv : inv.text || '';
              const pkey = typeof inv === 'object' ? inv.project_key : '';
              const target = typeof inv === 'object' && inv.index != null ? inv.index : idx + 1;
              const uKey = `unpin:${pkey || ''}:${target}`;
              return el(
                'div',
                { className: 'list-row' },
                el(
                  'div',
                  { className: 'list-row-text' },
                  !state.selectedProjectKey && pkey
                    ? el('span', { className: 'chip', style: { marginRight: '6px' } }, projectLabel(projects, pkey))
                    : null,
                  text
                ),
                el(
                  'button',
                  {
                    type: 'button',
                    className: 'btn btn-ghost btn-sm',
                    disabled: !state.canCallTools || state.inFlight.has(uKey),
                    'aria-label': `Unpin invariant ${target}`,
                    onclick: () =>
                      void unpinInvariant(typeof inv === 'object' ? inv : { index: idx + 1, text }),
                  },
                  'Unpin'
                )
              );
            })
          )
    )
  );

  const memoryCard = el(
    'div',
    { className: 'panel' },
    el('div', { className: 'panel-header' }, el('h2', { className: 'panel-title' }, `Recent Memory (${memoryEntries.length})`)),
    el(
      'div',
      { className: 'panel-body' },
      memoryEntries.length === 0
        ? el('div', { className: 'small muted' }, 'No memory entries logged yet.')
        : el(
            'div',
            { className: 'list-stack' },
            ...memoryEntries.map((entry) => {
              const text = typeof entry === 'string' ? entry : entry.text || '';
              const pkey = typeof entry === 'object' ? entry.project_key : '';
              return el(
                'div',
                { className: 'list-row' },
                el(
                  'div',
                  { className: 'list-row-text' },
                  !state.selectedProjectKey && pkey
                    ? el('span', { className: 'chip', style: { marginRight: '6px' } }, projectLabel(projects, pkey))
                    : null,
                  text
                )
              );
            })
          )
    )
  );

  const hygieneCard = el(
    'div',
    { className: 'panel' },
    el(
      'div',
      { className: 'panel-header' },
      el('h2', { className: 'panel-title' }, 'Worktree Hygiene'),
      el('span', { className: `pill ${hygiene.warning ? 'warn' : 'ok'}` }, `${uncleanedCount} · ${uncleanedMb.toFixed(2)} MB`)
    ),
    el(
      'div',
      { className: 'panel-body', style: { display: 'flex', flexDirection: 'column', gap: '8px' } },
      hygiene.warning ? el('div', { className: 'sub-card warn small' }, String(hygiene.warning)) : null,
      el(
        'div',
        { className: 'row-wrap' },
        el(
          'button',
          {
            type: 'button',
            className: 'btn btn-sm',
            disabled: !state.canCallTools || cleanupInFlight,
            onclick: () => void runCleanup(true),
          },
          cleanupInFlight ? 'Running…' : 'Cleanup Dry-Run'
        ),
        state.confirmCleanup
          ? el(
              'span',
              { className: 'confirm-bar' },
              'Remove clean finished worktrees?',
              el(
                'button',
                {
                  type: 'button',
                  className: 'btn btn-danger btn-sm',
                  disabled: cleanupInFlight,
                  onclick: () => void runCleanup(false),
                },
                'Confirm Cleanup'
              ),
              el(
                'button',
                {
                  type: 'button',
                  className: 'btn btn-sm',
                  onclick: () => {
                    state.confirmCleanup = false;
                    render();
                  },
                },
                'Keep'
              )
            )
          : el(
              'button',
              {
                type: 'button',
                className: 'btn btn-danger btn-sm',
                disabled: !state.canCallTools || cleanupInFlight,
                onclick: () => {
                  state.confirmCleanup = true;
                  render();
                },
              },
              'Cleanup Done'
            )
      ),
      state.cleanupResult
        ? el(
            'div',
            { className: 'sub-card small' },
            el(
              'div',
              { className: 'sub-title' },
              state.cleanupResult.dry_run ? 'Cleanup Dry-Run Result' : 'Cleanup Result'
            ),
            el(
              'div',
              { className: 'kv-grid' },
              el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Candidates'), el('div', { className: 'kv-val' }, fmtInt(Array.isArray(state.cleanupResult.candidates) ? state.cleanupResult.candidates.length : state.cleanupResult.candidates))),
              el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Cleaned'), el('div', { className: 'kv-val' }, fmtInt(Array.isArray(state.cleanupResult.cleaned) ? state.cleanupResult.cleaned.length : state.cleanupResult.cleaned))),
              el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Skipped'), el('div', { className: 'kv-val' }, fmtInt(Array.isArray(state.cleanupResult.skipped) ? state.cleanupResult.skipped.length : state.cleanupResult.skipped))),
              el('div', { className: 'kv-item' }, el('div', { className: 'kv-label' }, 'Reclaimed'), el('div', { className: 'kv-val' }, fmtBytes(state.cleanupResult.reclaimed_bytes)))
            ),
            Array.isArray(state.cleanupResult.errors) && state.cleanupResult.errors.length > 0
              ? el(
                  'div',
                  { className: 'small', style: { color: 'var(--fg-danger)' } },
                  state.cleanupResult.errors
                    .map((e) =>
                      e && typeof e === 'object'
                        ? [e.task_id, e.error || e.action || JSON.stringify(e)].filter(Boolean).join(': ')
                        : String(e)
                    )
                    .join(' | ')
                )
              : null
          )
        : null,
      hygieneItems.length > 0
        ? el(
            'div',
            { className: 'list-stack' },
            ...hygieneItems.slice(0, 15).map((item) => {
              const label = typeof item === 'string' ? item : item.branch || item.worktree_branch || item.task_id || item.path || item.worktree_path || 'worktree';
              const rawMb = typeof item === 'object' ? (item.mb ?? item.size_mb ?? (item.bytes != null ? num(item.bytes) / (1024 * 1024) : null)) : null;
              const mb = rawMb != null ? `${num(rawMb).toFixed(2)} MB` : '';
              return el(
                'div',
                { className: 'list-row' },
                el('span', { className: 'list-row-text mono small' }, label),
                mb ? el('span', { className: 'small muted tabular' }, mb) : null
              );
            })
          )
        : el('div', { className: 'small muted' }, 'No uncleaned completed/stopped worktrees.')
    )
  );

  const configCard = el(
    'div',
    { className: 'panel' },
    el('div', { className: 'panel-header' }, el('h2', { className: 'panel-title' }, 'Cooldowns & Effective Config')),
    el(
      'div',
      { className: 'panel-body', style: { display: 'flex', flexDirection: 'column', gap: '10px' } },
      cooldowns.length > 0
        ? el(
            'div',
            { className: 'sub-card warn' },
            el('div', { className: 'sub-title' }, `Active 429 Cooldowns (${cooldowns.length})`),
            ...cooldowns.map((c) =>
              el(
                'div',
                { className: 'small mono' },
                `${c.model || 'unknown'} — ${num(c.remaining_seconds)}s left${c.reason ? ` (${c.reason})` : ''}`
              )
            )
          )
        : el('div', { className: 'small muted' }, 'No active 429 model cooldowns.'),
      effRows.length > 0
        ? el(
            'div',
            { className: 'kv-grid' },
            ...effRows.map(([k, v]) =>
              el(
                'div',
                { className: 'kv-item' },
                el('div', { className: 'kv-label' }, k),
                el('div', { className: 'kv-val mono' }, v)
              )
            )
          )
        : null
    )
  );

  const doc = state.doctorResult;
  const checks = Array.isArray(doc?.checks) ? doc.checks : [];
  const docTone = getDoctorTone();

  const doctorCard = el(
    'div',
    { className: 'panel ops-span-2', id: 'doctor-panel' },
    el(
      'div',
      { className: 'panel-header' },
      el(
        'h2',
        { className: 'panel-title' },
        'Doctor Diagnostics',
        doc
          ? el(
              'span',
              { className: `pill ${docTone === 'ok' ? 'ok' : docTone === 'warn' ? 'warn' : 'error'}` },
              doc.healthy ? (docTone === 'warn' ? 'healthy (warn)' : 'healthy') : 'issues found'
            )
          : el('span', { className: 'pill' }, 'not run')
      ),
      el(
        'button',
        {
          type: 'button',
          className: 'btn btn-sm',
          disabled: !state.canCallTools || state.doctorLoading,
          onclick: () => void runDoctor({ switchTab: false }),
        },
        state.doctorLoading ? 'Running…' : 'Run Doctor'
      )
    ),
    el(
      'div',
      { className: 'panel-body' },
      state.doctorLoading
        ? el('div', { className: 'skeleton', 'aria-label': 'Running doctor checks' })
        : checks.length === 0
          ? el('div', { className: 'small muted' }, 'Click Doctor to run plugin, git, preflight, cooldown, and hygiene diagnostics.')
          : el(
              'div',
              { className: 'list-stack', style: { maxHeight: '380px' } },
              ...checks.map((ch) => {
                const st = String(ch.status || 'skipped').toLowerCase();
                const tone = st === 'ok' ? 'ok' : st === 'warn' ? 'warn' : st === 'error' || st === 'fail' ? 'error' : '';
                return el(
                  'div',
                  { className: 'doctor-row' },
                  el(
                    'div',
                    { className: 'doctor-row-main' },
                    el('div', { className: 'doctor-name' }, ch.name || 'check'),
                    el('div', { className: 'doctor-detail' }, ch.detail || '')
                  ),
                  el('span', { className: `pill ${tone}` }, st)
                );
              })
            )
    )
  );

  return el('section', { className: 'ops-grid', 'aria-label': 'Memory and Ops' }, invCard, memoryCard, hygieneCard, configCard, doctorCard);
}

/* -------------------------------------------------------------------------- */
/* Root Renderer                                                              */
/* -------------------------------------------------------------------------- */

function renderToasts() {
  let host = document.getElementById('toast-host');
  if (!host) {
    host = el('div', { id: 'toast-host', className: 'toast-container', 'aria-live': 'polite' });
    document.body.appendChild(host);
  }
  clearNode(host);
  for (const t of state.toasts) {
    host.appendChild(
      el(
        'div',
        { className: `toast ${t.tone}`, role: 'status' },
        el('span', null, t.message),
        el(
          'button',
          {
            type: 'button',
            className: 'toast-close',
            'aria-label': 'Dismiss notification',
            onclick: () => dismissToast(t.id),
          },
          '×'
        )
      )
    );
  }
}

function render() {
  if (!appRoot) return;
  clearNode(appRoot);
  tasksListContainer = null;

  appRoot.appendChild(renderHeader(state.snapshot));

  const main = el('main', { className: 'main' });

  if (state.loading && !state.snapshot) {
    main.appendChild(el('div', { className: 'kpi-grid' }, ...Array.from({ length: 6 }, () => el('div', { className: 'skeleton' }))));
    main.appendChild(el('div', { className: 'skeleton', style: { height: '140px' } }));
    appRoot.appendChild(main);
    renderToasts();
    return;
  }

  if (state.error && !state.snapshot) {
    main.appendChild(
      el(
        'div',
        { className: 'empty-state' },
        el('h3', null, 'Unable to load Swarmer snapshot'),
        el('p', null, state.error),
        state.canCallTools
          ? el(
              'button',
              {
                type: 'button',
                className: 'btn btn-primary',
                onclick: () => void refreshSnapshot({ live: false }),
              },
              'Retry'
            )
          : null
      )
    );
    appRoot.appendChild(main);
    renderToasts();
    return;
  }

  const snap = state.snapshot || {
    version: DEFAULT_VERSION,
    projects: [],
    stats: {},
    tasks: [],
    chains: [],
    templates: [],
    invariants: [],
    memory_entries: [],
    cooldowns: [],
    worktree_hygiene: {},
    effective_config: {},
  };

  main.appendChild(renderKpiStrip(snap));
  const alertBar = renderAlerts(snap);
  if (alertBar) main.appendChild(alertBar);
  main.appendChild(renderTabs(snap));

  if (state.activeTab === 'tasks') {
    main.appendChild(renderTasksTab(snap));
  } else if (state.activeTab === 'chains') {
    main.appendChild(renderChainsTab(snap));
  } else if (state.activeTab === 'templates') {
    main.appendChild(renderTemplatesTab(snap));
  } else {
    main.appendChild(renderOpsTab(snap));
  }

  appRoot.appendChild(main);
  renderToasts();
}

/* -------------------------------------------------------------------------- */
/* Boot & Lifecycle Teardown                                                  */
/* -------------------------------------------------------------------------- */

document.addEventListener('visibilitychange', () => {
  syncAutoTimer();
  if (!document.hidden && state.autoRefresh && state.canCallTools && !state.refreshing) {
    void refreshSnapshot({ live: true, silent: true });
  }
});

window.addEventListener('pagehide', () => {
  stopAutoTimer();
  clearFallbackTimer();
});

async function boot() {
  appRoot = document.getElementById('app');
  render();

  try {
    await app.connect();
    state.connected = true;
    applyContext(app.getHostContext());
    const caps = app.getHostCapabilities();
    state.canCallTools = Boolean(caps?.serverTools);
    render();

    if (!state.snapshot && state.canCallTools) {
      fallbackTimer = setTimeout(() => {
        if (!state.snapshot && !state.refreshing) {
          void refreshSnapshot({ live: false });
        }
      }, INITIAL_FALLBACK_MS);
    } else if (!state.snapshot && !state.canCallTools) {
      state.loading = false;
      state.error = 'Waiting for host tool result (serverTools capability unavailable).';
      render();
    }
  } catch (err) {
    state.loading = false;
    state.error = err instanceof Error ? err.message : String(err);
    render();
  }
}

void boot();
