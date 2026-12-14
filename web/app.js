/**
 * EchoClass 听障无障碍课堂三栏一体化工作台前端逻辑（零构建 ES Module，对齐 contracts/index.d.ts）。
 */

const CATEGORIES = [
  ["key_points", "核心要点 (key_points)"],
  ["definitions", "定义与公式 (definitions)"],
  ["emphasis", "老师强调 (emphasis)"],
  ["todos", "作业与待办 (todos)"],
  ["prequestion", "课前/课中疑问 (prequestion)"],
];

const SHORT_CAT_TITLES = {
  key_points: "核心要点",
  definitions: "定义与公式",
  emphasis: "老师强调",
  todos: "作业与待办",
  prequestion: "课堂疑问",
  live: "实时语流",
};

const LEVEL_LABELS = { degraded: "服务降级", error: "重构异常", dropped: "积压漏段" };
const MARKER_LABELS = { repeat: "重复强调", slow: "放慢语速", explicit: "明确点出", board: "板书" };
const BASIS_LABELS = { student_asked: "学生提问", teacher_hinted: "教师提示", knowledge_point: "知识点延伸" };
const KIND_LABELS = {
  concept: "核心概念",
  theorem: "定理性质",
  formula: "公式推导",
  emphasis: "重点强调",
  todo: "作业待办",
};
const RAG_STATUS_LABELS = { answered: "已完整回答", partial: "部分覆盖", not_covered: "课堂未提及" };
const DIFF_LABELS = { easy: "简单", medium: "中等", hard: "困难" };

const state = {
  lessons: [],
  currentLessonId: null,
  currentLesson: null,
  windowViews: [],
  mergedNotes: null,
  segmentsBySeq: new Map(),
  qaHistory: [],
  cardsState: null,
  subtitleMode: "display", // display | raw
  notesFilter: "all",      // all | important | todos
  cardDiff: "all",         // all | easy | medium | hard
  autoScroll: true,
  streamWs: null,
  audioWs: null,
  audioCtx: null,
  micStream: null,
  workletNode: null,
  captureMode: null, // null | "mic" | "system"
  cardPollTimer: null,
  mindmapCache: null,
  mindmapBusy: false,
  mindmapSeenIds: new Set(),
  mindmapZoom: 1,
  mindmapUserZoomed: false,
  mindmapCountdown: 20,
  mindmapDirty: false,
  mindmapLastSig: "",
  mindmapNodeCount: 0,
  mindmapTimer: null,
  settingsView: null,
  settingsPrompted: false,
  selectedPresetId: "",
  selectedAsrPresetId: "",
  polishBusy: false,
  lastPolishedSeq: 0,
  mobileTab: "subtitle",
};

const $ = (id) => document.getElementById(id);

function escapeHtml(text) {
  return String(text == null ? "" : text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtTime(sec) {
  const s = Math.max(0, Math.floor(Number(sec || 0)));
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function renderHighlighted(text) {
  const str = String(text == null ? "" : text);
  const re = /([^\s，。！？；,\.!?;〔〕]+)〔建议：([^〕]+)〕/g;
  let out = "";
  let last = 0;
  let match;
  while ((match = re.exec(str)) !== null) {
    out += escapeHtml(str.slice(last, match.index));
    out += `<span class="sugg-pill">${escapeHtml(match[1])}<span class="sugg-label">〔建议：${escapeHtml(match[2])}〕</span></span>`;
    last = re.lastIndex;
  }
  out += escapeHtml(str.slice(last));
  return out;
}

function renderClozeFront(text) {
  const str = String(text == null ? "" : text);
  const re = /\{\{c\d+::([^}]+)\}\}/g;
  let out = "";
  let last = 0;
  let match;
  while ((match = re.exec(str)) !== null) {
    out += escapeHtml(str.slice(last, match.index));
    out += `<button type="button" class="cloze-blank" data-answer="${escapeHtml(match[1])}" title="点击查看填空">[ 点击显示 ]</button>`;
    last = re.lastIndex;
  }
  out += escapeHtml(str.slice(last));
  return out;
}

async function apiJson(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${errText}`);
  }
  return resp.json();
}

function wsUrl(path) {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}${path}`;
}

// ------------------------------------------------------------------ 偏好设置
function initAccessibilityPrefs() {
  const savedFont = localStorage.getItem("echoclass_font") || "md";
  const savedTheme = localStorage.getItem("echoclass_theme") || "light";
  applyFont(savedFont);
  applyTheme(savedTheme);

  $("fontControl").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-font]");
    if (!btn) return;
    applyFont(btn.dataset.font);
  });
  $("themeToggle").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme(next);
  });
}

function applyFont(size) {
  document.documentElement.dataset.font = size;
  localStorage.setItem("echoclass_font", size);
  $("fontControl").querySelectorAll("button").forEach((b) => {
    b.classList.toggle("active", b.dataset.font === size);
  });
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("echoclass_theme", theme);
  const btn = $("themeToggle");
  const isDark = theme === "dark";
  btn.textContent = isDark ? "护眼浅色" : "高对比深色";
  btn.setAttribute("aria-pressed", String(isDark));
  if (typeof renderMindmap === "function") {
    renderMindmap({ force: true });
  }
}

// ------------------------------------------------------------------ 渲染视图
function renderBanners() {
  const all = [];
  for (const view of state.windowViews) {
    for (const b of view.banners || []) {
      all.push({ ...b, window_start: view.window_start, window_end: view.window_end });
    }
  }
  const el = $("bannerContainer");
  el.innerHTML = all.slice(-4).map((b) => {
    const level = LEVEL_LABELS[b.level] ? b.level : "error";
    const span = b.seq_range ? ` (片段 #${b.seq_range[0]}–#${b.seq_range[1]})` : "";
    return `<div class="banner banner-${level}">[${LEVEL_LABELS[level]}] ${escapeHtml(b.message)}${escapeHtml(span)}</div>`;
  }).join("");
}

function renderSubtitles() {
  const segs = Array.from(state.segmentsBySeq.values()).sort((a, b) => a.seq - b.seq);
  $("segCount").textContent = `${segs.length} 段`;
  if ($("mTabSegCount")) $("mTabSegCount").textContent = String(segs.length);
  const el = $("subtitleList");
  if (!segs.length) {
    el.innerHTML = '<div class="empty-state">新建或选择一个课程后，点击「开始上课（麦克风）」或「系统内录（网课）」即可开始实时转写与语义重构。</div>';
    return;
  }
  const showDisplay = state.subtitleMode === "display";
  el.innerHTML = segs.map((seg) => {
    const text = showDisplay ? (seg.text || seg.raw_text) : (seg.raw_text || seg.text);
    const hasAnchored = showDisplay && seg.raw_text && seg.text && seg.raw_text !== seg.text && !seg.text.includes("〔建议：");
    const badge = hasAnchored ? '<span class="tag tag-anchored">已纠错</span>' : "";
    const spk = seg.speaker ? `${escapeHtml(seg.speaker)}: ` : "";
    return (
      `<div class="seg-item" data-seq="${seg.seq}" data-start="${seg.start_ts}" data-end="${seg.end_ts}">` +
      `<div class="seg-meta"><span>#${seg.seq} · ${fmtTime(seg.start_ts)}–${fmtTime(seg.end_ts)}</span>${badge}</div>` +
      `<div class="seg-text">${spk}${renderHighlighted(text)}</div></div>`
    );
  }).join("");

  if (state.autoScroll) {
    const box = $("subtitleScroll");
    box.scrollTop = box.scrollHeight;
  }
}

function renderCoreSummarySection() {
  const ai = state.mindmapCache && state.mindmapCache.data;
  if (!ai || !Array.isArray(ai.branches) || !ai.branches.length) return "";

  let branches = ai.branches;
  if (state.notesFilter === "todos") {
    branches = branches.filter((br) => br && br.kind === "todo");
  } else if (state.notesFilter === "important") {
    branches = branches.filter((br) => br && br.kind !== "todo");
  }
  if (!branches.length) return "";

  const cardsHtml = branches.map((br) => {
    const kind = KIND_LABELS[br.kind] ? br.kind : "concept";
    const span = (br.start_ts != null && br.end_ts != null)
      ? `<button type="button" class="tag" data-jump-start="${br.start_ts}" data-jump-end="${br.end_ts}" title="定位左侧原话">[${fmtTime(br.start_ts)}–${fmtTime(br.end_ts)}]</button>`
      : "";
    const summaryHtml = br.summary
      ? `<div class="core-summary-lead">${escapeHtml(br.summary)}</div>`
      : "";
    const bulletsHtml = (br.children || []).map((ch) => {
      const chJump = (ch.start_ts != null && ch.end_ts != null)
        ? ` data-jump-start="${ch.start_ts}" data-jump-end="${ch.end_ts}"`
        : "";
      const timeTag = (ch.start_ts != null && ch.end_ts != null)
        ? `<span class="tag">${fmtTime(ch.start_ts)}</span>`
        : "";
      const leavesHtml = (ch.children && ch.children.length)
        ? `<div class="core-leaves">${ch.children.map((lf) => `<span class="core-leaf-chip">${escapeHtml(lf.label)}</span>`).join("")}</div>`
        : "";
      return (
        `<button type="button" class="core-bullet-btn"${chJump} title="点击定位左侧原话">` +
        `<div>${timeTag}${escapeHtml(ch.label)}</div>${leavesHtml}</button>`
      );
    }).join("");
    return (
      `<div class="core-card core-card-${kind}">` +
      `<div class="core-card-head">` +
      `<div class="core-card-title"><span class="tag tag-accent">${escapeHtml(KIND_LABELS[kind])}</span><span>${escapeHtml(br.label)}</span></div>` +
      `${span}</div>${summaryHtml}` +
      (bulletsHtml ? `<div class="core-bullet-list">${bulletsHtml}</div>` : "") +
      `</div>`
    );
  }).join("");

  return (
    `<div class="core-summary-block">` +
    `<h3 class="core-section-title"><span>核心要点精讲（${escapeHtml(ai.title || "整课提炼")}）</span>` +
    `<span class="meta-hint">自动拼接断句去噪，点击条目回跳原话</span></h3>` +
    `${cardsHtml}</div>`
  );
}

function renderNotes() {
  $("winCount").textContent = `${state.windowViews.length} 窗`;
  if ($("mTabWinCount")) $("mTabWinCount").textContent = String(state.windowViews.length);
  const el = $("notesList");
  const coreHtml = renderCoreSummarySection();
  const views = state.windowViews.filter((v) => v && (v.display_data || v.data));
  if (!views.length && !coreHtml) {
    el.innerHTML = '<div class="empty-state">等待首窗语义重构完成（约收集 2 段或 8 秒连续语音后触发首窗，之后每 30 秒滚动推进；也可点击「整理笔记」立即补全）。</div>';
    return;
  }

  let windowsHtml = "";
  if (views.length) {
    const combined = { key_points: [], definitions: [], emphasis: [], todos: [], prequestion: [] };
    for (const view of views) {
      const src = (state.subtitleMode === "display" && view.display_data) ? view.display_data : view.data;
      if (!src) continue;
      for (const [cat] of CATEGORIES) {
        for (const item of src[cat] || []) {
          combined[cat].push(item);
        }
      }
    }

    let visibleCats = CATEGORIES;
    if (state.notesFilter === "important") {
      visibleCats = CATEGORIES.filter(([k]) => k === "key_points" || k === "definitions" || k === "emphasis");
    } else if (state.notesFilter === "todos") {
      visibleCats = CATEGORIES.filter(([k]) => k === "todos");
    }

    windowsHtml = visibleCats.map(([key, title]) => {
      const items = combined[key] || [];
      const body = items.length ? items.map((item) => {
        let mainHtml = "";
        let subHtml = "";
        if (key === "definitions") {
          mainHtml = `${escapeHtml(item.term)}：${escapeHtml(item.statement)}`;
          subHtml = item.formula_or_latex ? `公式：<code>${escapeHtml(item.formula_or_latex)}</code>` : "";
        } else {
          mainHtml = escapeHtml(item.text);
          if (key === "key_points" && Array.isArray(item.keywords)) {
            subHtml = item.keywords.map((kw) => `<span class="tag">${escapeHtml(kw)}</span>`).join("");
          } else if (key === "emphasis") {
            subHtml = `<span class="tag tag-warn">${escapeHtml(MARKER_LABELS[item.marker] || item.marker)}</span>`;
          } else if (key === "todos") {
            subHtml = item.due_hint ? `截止：${escapeHtml(item.due_hint)}` : "截止：课堂未说明";
          } else if (key === "prequestion") {
            subHtml = `<span class="tag tag-accent">${escapeHtml(BASIS_LABELS[item.basis] || item.basis)}</span>`;
          }
        }
        return (
          `<div class="note-card">` +
          `<div class="note-main"><span class="tag">${escapeHtml(item.id)}</span>${mainHtml}</div>` +
          (subHtml ? `<div class="note-sub">${subHtml}</div>` : "") +
          `<button type="button" class="evidence-btn" data-jump-start="${item.start_ts}" data-jump-end="${item.end_ts}" title="点击定位左侧对应时间字幕">` +
          `定位原文 [${fmtTime(item.start_ts)}–${fmtTime(item.end_ts)}]：${renderHighlighted(item.evidence)}</button></div>`
        );
      }).join("") : '<div class="empty-state">本类暂无条目</div>';
      return `<div class="cat-block"><h3 class="cat-title">${escapeHtml(title)}</h3>${body}</div>`;
    }).join("");
  }

  const divider = (coreHtml && windowsHtml)
    ? '<div class="notes-divider">分窗原文笔记（严格逐字溯源）</div>'
    : "";
  el.innerHTML = coreHtml + divider + windowsHtml;
}

function setMobileTab(tabName) {
  state.mobileTab = tabName || "subtitle";
  document.querySelectorAll("[data-mobile-pane]").forEach((pane) => {
    pane.classList.toggle("mobile-active", pane.dataset.mobilePane === state.mobileTab);
  });
  document.querySelectorAll("#mobileTabBar button[data-mobile-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mobileTab === state.mobileTab);
  });
  if (state.mobileTab === "mindmap") {
    requestAnimationFrame(() => fitMindmapZoom());
  }
}

function jumpToSubtitle(startTs, endTs) {
  switchTab("live");
  if (window.innerWidth <= 820) {
    setMobileTab("subtitle");
  }
  const segEls = Array.from(document.querySelectorAll("#subtitleList .seg-item"));
  if (!segEls.length) return;
  let best = segEls[0];
  let bestDist = Infinity;
  for (const node of segEls) {
    const s = Number(node.dataset.start);
    const e = Number(node.dataset.end);
    const overlaps = e >= startTs && s <= endTs;
    const dist = overlaps ? 0 : Math.abs(s - startTs);
    if (dist < bestDist) {
      bestDist = dist;
      best = node;
    }
  }
  state.autoScroll = false;
  $("btnJumpLatest").classList.remove("hidden");
  best.scrollIntoView({ behavior: "smooth", block: "center" });
  best.classList.add("flash");
  setTimeout(() => best.classList.remove("flash"), 1800);
}

// ------------------------------------------------------------------ 动态生长 SVG 思维导图
function mindmapPalette() {
  const dark = document.documentElement.dataset.theme === "dark";
  if (dark) {
    return {
      surface: "#131c2e",
      ink: "#f8fafc",
      muted: "#cbd5e1",
      border: "#334155",
      root:        { fill: "#1e3a8a", stroke: "#60a5fa", ink: "#f8fafc", edge: "#60a5fa" },
      concept:     { fill: "#172554", stroke: "#3b82f6", ink: "#dbeafe", edge: "#60a5fa" },
      key_points:  { fill: "#172554", stroke: "#3b82f6", ink: "#dbeafe", edge: "#60a5fa" },
      theorem:     { fill: "#2e1065", stroke: "#a78bfa", ink: "#ede9fe", edge: "#a78bfa" },
      definitions: { fill: "#2e1065", stroke: "#a78bfa", ink: "#ede9fe", edge: "#a78bfa" },
      emphasis:    { fill: "#451a03", stroke: "#f59e0b", ink: "#fef3c7", edge: "#fbbf24" },
      todo:        { fill: "#052e16", stroke: "#34d399", ink: "#dcfce7", edge: "#34d399" },
      todos:       { fill: "#052e16", stroke: "#34d399", ink: "#dcfce7", edge: "#34d399" },
      formula:     { fill: "#083344", stroke: "#22d3ee", ink: "#cffafe", edge: "#22d3ee" },
      prequestion: { fill: "#083344", stroke: "#22d3ee", ink: "#cffafe", edge: "#22d3ee" },
      live:        { fill: "#1e293b", stroke: "#94a3b8", ink: "#e2e8f0", edge: "#94a3b8" },
    };
  }
  return {
    surface: "#ffffff",
    ink: "#101828",
    muted: "#475467",
    border: "#d0d5dd",
    root:        { fill: "#0b5fff", stroke: "#0b5fff", ink: "#ffffff", edge: "#0b5fff" },
    concept:     { fill: "#eff6ff", stroke: "#2563eb", ink: "#1e3a8a", edge: "#3b82f6" },
    key_points:  { fill: "#eff6ff", stroke: "#2563eb", ink: "#1e3a8a", edge: "#3b82f6" },
    theorem:     { fill: "#f5f3ff", stroke: "#7c3aed", ink: "#4c1d95", edge: "#8b5cf6" },
    definitions: { fill: "#f5f3ff", stroke: "#7c3aed", ink: "#4c1d95", edge: "#8b5cf6" },
    emphasis:    { fill: "#fffbeb", stroke: "#d97706", ink: "#78350f", edge: "#f59e0b" },
    todo:        { fill: "#ecfdf5", stroke: "#059669", ink: "#064e3b", edge: "#10b981" },
    todos:       { fill: "#ecfdf5", stroke: "#059669", ink: "#064e3b", edge: "#10b981" },
    formula:     { fill: "#ecfeff", stroke: "#0891b2", ink: "#164e63", edge: "#06b6d4" },
    prequestion: { fill: "#ecfeff", stroke: "#0891b2", ink: "#164e63", edge: "#06b6d4" },
    live:        { fill: "#f8fafc", stroke: "#64748b", ink: "#334155", edge: "#94a3b8" },
  };
}

function buildMindmapTree() {
  const ai = state.mindmapCache && state.mindmapCache.data;
  if (ai && Array.isArray(ai.branches) && ai.branches.length) {
    const title = ai.title || (state.currentLesson && state.currentLesson.title) || "本节课堂";
    const root = { id: "ai:root", label: title, kind: "root", depth: 0, children: [] };
    ai.branches.forEach((br, bi) => {
      const kind = br.kind || "concept";
      const brNode = {
        id: `ai:b:${bi}:${String(br.label || "").slice(0, 16)}`,
        label: String(br.label || ""),
        kind,
        depth: 1,
        start_ts: br.start_ts,
        end_ts: br.end_ts,
        children: [],
      };
      for (const [ci, ch] of (br.children || []).entries()) {
        const chNode = {
          id: `ai:c:${bi}:${ci}:${String(ch.label || "").slice(0, 18)}`,
          label: String(ch.label || ""),
          kind,
          depth: 2,
          start_ts: ch.start_ts,
          end_ts: ch.end_ts,
          children: [],
        };
        for (const [li, lf] of (ch.children || []).entries()) {
          chNode.children.push({
            id: `ai:l:${bi}:${ci}:${li}:${String(lf.label || "").slice(0, 14)}`,
            label: String(lf.label || ""),
            kind,
            depth: 3,
            start_ts: lf.start_ts,
            end_ts: lf.end_ts,
            children: [],
          });
        }
        brNode.children.push(chNode);
      }
      root.children.push(brNode);
    });
    return root;
  }

  // 尚无整课 AI 导图时，仅使用已校验通过的结构化总结兜底（绝不堆砌原始 ASR 碎句）
  const title = (state.currentLesson && state.currentLesson.title) || "本节课堂";
  const root = { id: "root", label: title, kind: "root", depth: 0, children: [] };
  const dedup = {
    key_points: new Map(),
    definitions: new Map(),
    emphasis: new Map(),
    todos: new Map(),
    prequestion: new Map(),
  };

  for (const view of state.windowViews || []) {
    if (!view) continue;
    const src = (state.subtitleMode === "display" && view.display_data) ? view.display_data : view.data;
    if (!src) continue;
    for (const [cat] of CATEGORIES) {
      for (const item of src[cat] || []) {
        const rawLabel = cat === "definitions"
          ? `${item.term || ""}：${item.statement || ""}`
          : String(item.text || "");
        const key = rawLabel.replace(/\s+/g, "");
        if (!key || dedup[cat].has(key)) continue;
        dedup[cat].set(key, { item, rawLabel });
      }
    }
  }

  for (const [cat] of CATEGORIES) {
    const entries = Array.from(dedup[cat].entries());
    if (!entries.length) continue;
    const branch = {
      id: `cat:${cat}`,
      label: `${SHORT_CAT_TITLES[cat] || cat} (${entries.length})`,
      kind: cat,
      depth: 1,
      children: [],
    };
    for (const [key, { item, rawLabel }] of entries) {
      const node = {
        id: `item:${cat}:${key.slice(0, 28)}`,
        label: rawLabel,
        kind: cat,
        depth: 2,
        start_ts: item.start_ts,
        end_ts: item.end_ts,
        children: [],
      };
      if (cat === "definitions" && item.formula_or_latex) {
        node.children.push({
          id: `${node.id}:f`,
          label: `公式：${item.formula_or_latex}`,
          kind: cat,
          depth: 3,
          start_ts: item.start_ts,
          end_ts: item.end_ts,
          children: [],
        });
      }
      branch.children.push(node);
    }
    root.children.push(branch);
  }
  return root;
}

function charDisplayWidth(ch) {
  return ch.charCodeAt(0) > 127 ? 1 : 0.56;
}

function wrapMindmapText(text, maxUnits = 15, maxLines = 3) {
  const src = String(text || "").trim() || "未命名";
  const lines = [];
  let cur = "";
  let units = 0;
  for (let i = 0; i < src.length; i += 1) {
    const ch = src[i];
    const u = charDisplayWidth(ch);
    if (units + u > maxUnits && cur) {
      if (lines.length + 1 >= maxLines) {
        lines.push(`${cur.slice(0, Math.max(1, cur.length - 1))}…`);
        return lines;
      }
      lines.push(cur);
      cur = ch;
      units = u;
    } else {
      cur += ch;
      units += u;
    }
  }
  if (cur) lines.push(cur);
  return lines.slice(0, maxLines);
}

function layoutMindmap(root) {
  const nodes = [];
  const edges = [];

  function measure(node) {
    let maxUnits = 13;
    let fontSize = 14;
    let padX = 14;
    let padY = 9;
    let maxLines = 3;
    if (node.depth === 0) {
      maxUnits = 12; fontSize = 16; padX = 18; padY = 12; maxLines = 2;
    } else if (node.depth === 1) {
      maxUnits = 10; fontSize = 14; padX = 14; padY = 9; maxLines = 1;
    } else if (node.depth === 2) {
      maxUnits = 16; fontSize = 13; padX = 13; padY = 8; maxLines = 3;
    } else {
      maxUnits = 12; fontSize = 12; padX = 10; padY = 6; maxLines = 2;
    }
    const lines = wrapMindmapText(node.label, maxUnits, maxLines);
    const widest = lines.reduce((best, line) => {
      let w = 0;
      for (const ch of line) w += charDisplayWidth(ch);
      return Math.max(best, w);
    }, 3);
    const lineHeight = fontSize + 5;
    node.lines = lines;
    node.fontSize = fontSize;
    node.lineHeight = lineHeight;
    node.w = Math.max(76, Math.round(widest * fontSize + padX * 2));
    node.h = Math.max(32, Math.round(lines.length * lineHeight + padY * 2));

    if (!node.children.length) {
      node.subtreeH = node.h;
      return;
    }
    let total = 0;
    const gapY = node.depth === 0 ? 18 : 11;
    for (let i = 0; i < node.children.length; i += 1) {
      measure(node.children[i]);
      total += node.children[i].subtreeH + (i > 0 ? gapY : 0);
    }
    node.subtreeH = Math.max(node.h, total);
  }

  function place(node, x, yTop) {
    node.x = x;
    node.y = Math.round(yTop + (node.subtreeH - node.h) / 2);
    nodes.push(node);

    const gapY = node.depth === 0 ? 18 : 11;
    const gapX = node.depth === 0 ? 52 : (node.depth === 1 ? 46 : 38);
    let cursor = yTop + (node.subtreeH > node.h ? 0 : (node.h - node.subtreeH) / 2);
    if (node.children.length) {
      const childrenTotal = node.children.reduce((acc, ch, idx) => acc + ch.subtreeH + (idx > 0 ? gapY : 0), 0);
      cursor = yTop + Math.max(0, (node.subtreeH - childrenTotal) / 2);
      for (const child of node.children) {
        place(child, x + node.w + gapX, cursor);
        edges.push({ from: node, to: child });
        cursor += child.subtreeH + gapY;
      }
    }
  }

  measure(root);
  const marginX = 24;
  const marginY = 22;
  place(root, marginX, marginY);

  let maxRight = 0;
  let maxBottom = 0;
  for (const n of nodes) {
    maxRight = Math.max(maxRight, n.x + n.w);
    maxBottom = Math.max(maxBottom, n.y + n.h);
  }
  return {
    nodes,
    edges,
    width: Math.max(480, maxRight + marginX),
    height: Math.max(340, maxBottom + marginY),
  };
}

function updateMindmapBadge() {
  const badge = $("mindmapBadge");
  if ($("mTabNodeCount")) $("mTabNodeCount").textContent = String(state.mindmapNodeCount || 0);
  if (!badge) return;
  const isLive = Boolean(state.currentLesson && state.currentLesson.status === "live");
  if (state.mindmapBusy) {
    badge.className = "count-badge mm-badge mm-live";
    badge.textContent = "AI 正在梳理逻辑导图…";
    return;
  }
  if (!state.mindmapNodeCount) {
    badge.className = "count-badge mm-badge";
    badge.textContent = state.segmentsBySeq.size >= 2 ? "待 AI 提炼…" : "等待语音…";
    return;
  }
  const hasAi = Boolean(state.mindmapCache && state.mindmapCache.data);
  if (isLive) {
    badge.className = "count-badge mm-badge mm-live";
    badge.textContent = state.mindmapDirty
      ? `AI 同步中 (${state.mindmapNodeCount} 节点 · ${state.mindmapCountdown}s 后梳理)`
      : `${hasAi ? "AI 导图" : "摘要导图"} (${state.mindmapNodeCount} 节点 · ${state.mindmapCountdown}s)`;
  } else {
    badge.className = "count-badge mm-badge";
    badge.textContent = `${hasAi ? "AI 导图" : "摘要导图"} · ${state.mindmapNodeCount} 节点`;
  }
}

function renderMindmap({ force = false, replay = false } = {}) {
  const canvas = $("mindmapCanvas");
  const exportBtn = $("btnMmExport");
  if (!canvas) return;

  if (replay) {
    state.mindmapSeenIds.clear();
    state.mindmapLastSig = "";
  }

  const tree = buildMindmapTree();
  if (!tree.children.length) {
    state.mindmapNodeCount = 0;
    state.mindmapLastSig = "";
    if (exportBtn) exportBtn.disabled = true;
    const msg = state.mindmapBusy
      ? "正在通读整课内容并提炼逻辑思维导图，请稍候…"
      : "开始录音或系统内录后，AI 将结合整课语义每 20 秒自动提炼逻辑思维导图（也可随时点击「AI 生成导图」手动整理）。";
    canvas.innerHTML = `<div class="empty-state">${msg}</div>`;
    updateMindmapBadge();
    return;
  }

  const theme = document.documentElement.dataset.theme || "light";
  const layout = layoutMindmap(tree);
  const sig = JSON.stringify({
    theme,
    nodes: layout.nodes.map((n) => [n.id, n.label]),
  });

  if (!force && !replay && sig === state.mindmapLastSig) {
    updateMindmapBadge();
    return;
  }

  const pal = mindmapPalette();
  const isFirstRender = state.mindmapSeenIds.size === 0;
  let newIndex = 0;
  const delayById = new Map();
  let latestNewNode = null;
  for (const n of layout.nodes) {
    if (!state.mindmapSeenIds.has(n.id)) {
      const stepMs = isFirstRender ? 95 : 130;
      const delay = Math.min(newIndex * stepMs, 1500);
      delayById.set(n.id, delay);
      newIndex += 1;
      latestNewNode = n;
    }
  }

  const edgeSvg = layout.edges.map(({ from, to }) => {
    const x1 = from.x + from.w;
    const y1 = Math.round(from.y + from.h / 2);
    const x2 = to.x;
    const y2 = Math.round(to.y + to.h / 2);
    const cx1 = Math.round(x1 + (x2 - x1) * 0.48);
    const cx2 = Math.round(x1 + (x2 - x1) * 0.52);
    const style = pal[to.kind] || pal.live;
    const isNew = delayById.has(to.id);
    const delay = isNew ? Math.max(0, (delayById.get(to.id) || 0) - 60) : 0;
    const classes = [
      "mm-edge",
      to.kind === "live" && !isNew ? "mm-edge-live" : "",
      isNew ? "mm-edge-new" : "",
    ].filter(Boolean).join(" ");
    return (
      `<path class="${classes}" pathLength="100" ` +
      `d="M ${x1} ${y1} C ${cx1} ${y1}, ${cx2} ${y2}, ${x2} ${y2}" ` +
      `stroke="${style.edge}" style="--delay:${delay}ms" />`
    );
  }).join("");

  const nodeSvg = layout.nodes.map((n) => {
    const style = pal[n.kind] || pal.live;
    const isNew = delayById.has(n.id);
    const delay = delayById.get(n.id) || 0;
    const clickable = n.start_ts != null && n.end_ts != null;
    const isLatest = latestNewNode && latestNewNode.id === n.id;
    const classes = [
      "mm-node",
      clickable ? "mm-node-clickable" : "",
      isNew ? "mm-node-new" : "",
      isLatest ? "mm-node-latest" : "",
    ].filter(Boolean).join(" ");
    const jumpAttrs = clickable
      ? ` data-jump-start="${Number(n.start_ts)}" data-jump-end="${Number(n.end_ts)}"`
      : "";
    const rx = n.depth === 0 ? 12 : (n.depth === 1 ? 10 : 8);
    const strokeWidth = n.depth === 0 ? 2 : 1.7;
    const strokeDash = n.kind === "live" && n.depth >= 2 ? ' stroke-dasharray="5 3"' : "";
    const textTotalH = n.lines.length * n.lineHeight;
    const startY = n.y + (n.h - textTotalH) / 2 + n.fontSize * 0.86;
    const tspans = n.lines.map((line, idx) => (
      `<tspan x="${n.x + (n.depth === 0 ? n.w / 2 : 12)}" y="${Math.round(startY + idx * n.lineHeight)}">${escapeHtml(line)}</tspan>`
    )).join("");
    const textAnchor = n.depth === 0 ? "middle" : "start";
    const textClass = isNew ? "mm-text mm-text-new" : "mm-text";
    return (
      `<g class="${classes}" style="--delay:${delay}ms"${jumpAttrs}>` +
      `<title>${escapeHtml(n.label)}${clickable ? "（点击定位左侧字幕）" : ""}</title>` +
      `<rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}" rx="${rx}" ` +
      `fill="${style.fill}" stroke="${style.stroke}" stroke-width="${strokeWidth}"${strokeDash} />` +
      `<text class="${textClass}" style="--delay:${delay}ms" fill="${style.ink}" ` +
      `font-size="${n.fontSize}" font-weight="${n.depth <= 1 ? 700 : 600}" ` +
      `font-family="Segoe UI, PingFang SC, Microsoft YaHei, sans-serif" text-anchor="${textAnchor}">${tspans}</text>` +
      `</g>`
    );
  }).join("");

  const dispW = Math.round(layout.width * state.mindmapZoom);
  const dispH = Math.round(layout.height * state.mindmapZoom);
  canvas.innerHTML = (
    `<svg id="mindmapSvg" xmlns="http://www.w3.org/2000/svg" ` +
    `width="${dispW}" height="${dispH}" viewBox="0 0 ${layout.width} ${layout.height}" ` +
    `data-base-w="${layout.width}" data-base-h="${layout.height}">` +
    `<g class="mm-edges">${edgeSvg}</g>` +
    `<g class="mm-nodes">${nodeSvg}</g>` +
    `</svg>`
  );

  for (const n of layout.nodes) {
    state.mindmapSeenIds.add(n.id);
  }
  state.mindmapLastSig = sig;
  state.mindmapNodeCount = layout.nodes.length;
  if (exportBtn) exportBtn.disabled = false;
  updateMindmapBadge();

  if (!state.mindmapUserZoomed) {
    fitMindmapZoom();
  } else if (latestNewNode) {
    const vp = $("mindmapViewport");
    if (vp) {
      const targetBottom = latestNewNode.y * state.mindmapZoom + latestNewNode.h;
      if (targetBottom > vp.scrollTop + vp.clientHeight - 24) {
        vp.scrollTo({ top: Math.max(0, targetBottom - vp.clientHeight + 48), behavior: "smooth" });
      }
    }
  }
}

function applyMindmapZoom(nextZoom) {
  state.mindmapZoom = Math.min(1.8, Math.max(0.45, Number(nextZoom || 1)));
  const svg = $("mindmapSvg");
  if (!svg) return;
  const bw = Number(svg.dataset.baseW || 600);
  const bh = Number(svg.dataset.baseH || 400);
  svg.setAttribute("width", String(Math.round(bw * state.mindmapZoom)));
  svg.setAttribute("height", String(Math.round(bh * state.mindmapZoom)));
}

function fitMindmapZoom() {
  const vp = $("mindmapViewport");
  const svg = $("mindmapSvg");
  if (!vp || !svg) return;
  const bw = Number(svg.dataset.baseW || 600);
  const bh = Number(svg.dataset.baseH || 400);
  const fitW = (vp.clientWidth - 24) / Math.max(1, bw);
  const fitH = (vp.clientHeight - 24) / Math.max(1, bh);
  const fit = Math.min(1.15, Math.max(0.45, Math.min(fitW, fitH)));
  applyMindmapZoom(fit);
  vp.scrollTop = 0;
  vp.scrollLeft = 0;
}

function exportMindmapSvg() {
  const svg = $("mindmapSvg");
  if (!svg) return;
  const clone = svg.cloneNode(true);
  const bw = clone.getAttribute("data-base-w") || "800";
  const bh = clone.getAttribute("data-base-h") || "600";
  clone.setAttribute("width", bw);
  clone.setAttribute("height", bh);
  const pal = mindmapPalette();
  const bgRect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
  bgRect.setAttribute("width", "100%");
  bgRect.setAttribute("height", "100%");
  bgRect.setAttribute("fill", pal.surface);
  const styleEl = document.createElementNS("http://www.w3.org/2000/svg", "style");
  styleEl.textContent = ".mm-edge{fill:none;stroke-width:2.2;stroke-linecap:round}.mm-edge-live{stroke-dasharray:6 4}";
  clone.insertBefore(bgRect, clone.firstChild);
  clone.insertBefore(styleEl, clone.firstChild);
  const xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + new XMLSerializer().serializeToString(clone);
  const blob = new Blob([xml], { type: "image/svg+xml;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const title = (state.currentLesson && state.currentLesson.title) || "echoclass_mindmap";
  a.href = url;
  a.download = `${title.replace(/[\\/:*?"<>|]/g, "_")}_mindmap.svg`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

function tickMindmapSchedule() {
  if (!state.currentLesson || state.currentLesson.status !== "live") return;
  state.mindmapCountdown -= 1;
  if (state.mindmapCountdown <= 0) {
    state.mindmapCountdown = 20;
    if (state.mindmapDirty && !state.mindmapBusy && state.segmentsBySeq.size >= 2) {
      state.mindmapDirty = false;
      requestAiMindmap({ silent: true });
      return;
    }
  }
  updateMindmapBadge();
}

async function requestAiMindmap({ silent = false } = {}) {
  const lid = state.currentLessonId;
  if (!lid || state.mindmapBusy || state.segmentsBySeq.size === 0) return;
  const btn = $("btnMmRefresh");
  state.mindmapBusy = true;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "梳理中…";
  }
  updateMindmapBadge();
  try {
    const res = await apiJson(`/api/lessons/${lid}/mindmap`, { method: "POST" });
    if (state.currentLessonId !== lid) return;
    if (res && res.mindmap) {
      state.mindmapCache = res.mindmap;
      state.mindmapDirty = false;
      renderNotes();
      renderMindmap({ force: true });
    } else if (res && !res.ok && !silent) {
      alert(res.message || "AI 生成导图失败");
    }
  } catch (err) {
    if (!silent) alert(`AI 生成导图失败：${err.message}`);
  } finally {
    state.mindmapBusy = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = "AI 生成导图";
    }
    updateMindmapBadge();
  }
}

function renderRagHistory() {
  const el = $("ragHistory");
  if (!el) return;
  if (!state.qaHistory.length) {
    el.innerHTML = '<div class="empty-state">还没有课后追问记录，输入问题开始提问吧。</div>';
    return;
  }
  el.innerHTML = state.qaHistory.slice().reverse().map((item) => {
    if (!item.ok || !item.data) {
      return (
        `<div class="qa-card">` +
        `<div class="qa-q">问：${escapeHtml(item.question)}</div>` +
        `<div class="banner banner-degraded">${escapeHtml(item.message || "回答生成失败")}</div></div>`
      );
    }
    const d = item.data;
    const statusCls = d.status === "answered" ? "pill-ok" : (d.status === "partial" ? "pill-warn" : "pill-muted");
    const cites = (d.citations || []).map((c) => (
      `<button type="button" class="cite-btn" data-jump-start="${c.start_ts}" data-jump-end="${c.end_ts}">` +
      `[${escapeHtml(c.slice_id)} ${escapeHtml(c.time_label)}] ${escapeHtml(c.quote)}</button>`
    )).join("");
    const followups = (d.followups || []).map((q) => (
      `<button type="button" class="followup-btn" data-followup="${escapeHtml(q)}">继续问：${escapeHtml(q)}</button>`
    )).join("");
    return (
      `<div class="qa-card">` +
      `<div class="qa-q">问：${escapeHtml(item.question)} ` +
      `<span class="pill ${statusCls}">${escapeHtml(RAG_STATUS_LABELS[d.status] || d.status)}</span>` +
      `<span class="tag">${escapeHtml(d.answer_type)}</span>` +
      (d.conflict ? '<span class="tag tag-warn">课堂表述存在冲突</span>' : "") +
      `</div>` +
      `<div class="qa-a">${escapeHtml(d.answer)}</div>` +
      (d.missing ? `<div class="note-sub">未覆盖部分：${escapeHtml(d.missing)}</div>` : "") +
      (cites ? `<div>${cites}</div>` : "") +
      (followups ? `<div>${followups}</div>` : "") +
      `</div>`
    );
  }).join("");
}

function renderCards() {
  const st = state.cardsState;
  const statusEl = $("cardsStatus");
  const gridEl = $("cardsGrid");
  const exportBtn = $("btnExportAnki");
  const genBtn = $("btnGenCards");
  if (!statusEl || !gridEl || !exportBtn || !genBtn) return;
  if (!st) {
    statusEl.className = "cards-status";
    statusEl.textContent = "";
    gridEl.innerHTML = '<div class="empty-state">请先选择或录制一节课程。</div>';
    exportBtn.disabled = true;
    genBtn.disabled = false;
    genBtn.textContent = "生成复习卡片";
    return;
  }
  const job = st.job || {};
  const cached = st.cards;
  const data = cached && cached.data;
  const cards = (data && Array.isArray(data.cards)) ? data.cards : [];
  exportBtn.disabled = cards.length === 0;

  if (job.status === "running") {
    statusEl.className = "cards-status status-running";
    statusEl.textContent = job.message || "正在分批生成复习卡片（7B 模型约需 60~90 秒，请稍候）…";
    genBtn.disabled = true;
    genBtn.textContent = "生成中…";
  } else {
    genBtn.disabled = false;
    genBtn.textContent = "生成复习卡片";
    if (job.status === "error") {
      statusEl.className = "cards-status status-error";
      statusEl.textContent = job.message || "卡片生成未通过校验。";
    } else if (cards.length) {
      const cov = data.coverage || {};
      statusEl.className = "cards-status status-done";
      statusEl.textContent = `已生成 ${cards.length} 张卡片` + (cov.shortfall_reason ? `（提示：${cov.shortfall_reason}）` : "");
    } else {
      statusEl.className = "cards-status";
      statusEl.textContent = job.message || "";
    }
  }

  const filtered = state.cardDiff === "all" ? cards : cards.filter((c) => c.difficulty === state.cardDiff);
  if (!filtered.length) {
    gridEl.innerHTML = '<div class="empty-state">当前条件下暂无卡片，可点击「生成复习卡片」或切换难度筛选。</div>';
    return;
  }
  gridEl.innerHTML = filtered.map((card) => (
    `<article class="flashcard">` +
    `<div class="seg-meta"><span><span class="tag">${escapeHtml(card.id)}</span>` +
    `<span class="tag tag-accent">${escapeHtml(card.type)}</span>` +
    `<span class="tag">${escapeHtml(DIFF_LABELS[card.difficulty] || card.difficulty)}</span></span>` +
    `<span>${fmtTime(card.start_ts)}~${fmtTime(card.end_ts)}</span></div>` +
    `<div class="flashcard-front">${renderClozeFront(card.front)}</div>` +
    `<button type="button" class="btn-outline btn-flip">查看背面答案与原文</button>` +
    `<div class="flashcard-back hidden">` +
    `<div><strong>答案：</strong>${escapeHtml(card.back)}</div>` +
    `<div class="note-sub">对应笔记 ${escapeHtml(card.note_ref)} · 依据：${escapeHtml(card.evidence)}</div>` +
    `</div></article>`
  )).join("");
}

function switchTab(tabName) {
  const btns = document.querySelectorAll(".tab-btn");
  const panels = document.querySelectorAll(".tab-panel");
  if (!btns.length || !panels.length) return;
  btns.forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
  });
  panels.forEach((panel) => {
    panel.classList.toggle("active", panel.id === `tab-${tabName}`);
  });
}

// ------------------------------------------------------------------ 数据同步 & WS
function setSettingsStatus(kind, message) {
  const box = $("settingsStatus");
  if (!box) return;
  if (!message) {
    box.className = "settings-status hidden";
    box.textContent = "";
    return;
  }
  box.className = `settings-status ${kind || "info"}`;
  box.textContent = message;
}

function renderPresetButtons() {
  const list = $("presetList");
  if (!list || !state.settingsView) return;
  const presets = state.settingsView.presets || [];
  list.innerHTML = presets.map((p) => {
    const active = p.id === state.selectedPresetId ? "active" : "";
    return `<button type="button" class="preset-btn ${active}" data-preset-id="${escapeHtml(p.id)}">${escapeHtml(p.name)}</button>`;
  }).join("");
  const current = presets.find((p) => p.id === state.selectedPresetId);
  if ($("presetHint")) {
    $("presetHint").textContent = current && current.hint ? current.hint : "可任意选择服务商或填入自定义 OpenAI 兼容接口地址。";
  }
}

function applyPresetToForm(presetId) {
  if (!state.settingsView) return;
  const presets = state.settingsView.presets || [];
  const preset = presets.find((p) => p.id === presetId);
  if (!preset) return;
  state.selectedPresetId = preset.id;
  if (preset.base_url) $("setBaseUrl").value = preset.base_url;
  if (preset.model_name) $("setModelName").value = preset.model_name;
  if (preset.requires_key === false) {
    $("setApiKey").value = "EMPTY";
    $("setKeyStatus").textContent = "本机推理引擎无需密钥，使用占位凭据 EMPTY。";
  } else {
    $("setApiKey").value = "";
    $("setKeyStatus").textContent = "请输入该服务商的 API Key；若需保持当前已保存密钥不变，可留空直接保存。";
  }
  if ($("localModelsRow")) {
    $("localModelsRow").classList.add("hidden");
    $("localModelsRow").innerHTML = "";
  }
  setSettingsStatus("", "");
  renderPresetButtons();
}

function renderAsrPresetButtons() {
  const list = $("asrPresetList");
  if (!list || !state.settingsView) return;
  const presets = state.settingsView.asr_presets || [];
  list.innerHTML = presets.map((p) => {
    const active = p.id === state.selectedAsrPresetId ? "active" : "";
    return `<button type="button" class="preset-btn ${active}" data-asr-preset-id="${escapeHtml(p.id)}">${escapeHtml(p.name)}</button>`;
  }).join("");
  const current = presets.find((p) => p.id === state.selectedAsrPresetId);
  if ($("asrPresetHint")) {
    $("asrPresetHint").textContent = current && current.hint ? current.hint : "可保留本机免费离线 FunASR，或填写支持语音转写的云端服务。";
  }
  if ($("asrCloudFields")) {
    const isLocal = Boolean(current && current.local === true);
    $("asrCloudFields").classList.toggle("hidden", isLocal);
  }
}

function applyAsrPresetToForm(presetId) {
  if (!state.settingsView) return;
  const presets = state.settingsView.asr_presets || [];
  const preset = presets.find((p) => p.id === presetId);
  if (!preset) return;
  state.selectedAsrPresetId = preset.id;
  if (preset.local === true) {
    if ($("setAsrKeyStatus")) $("setAsrKeyStatus").textContent = "已选本机内置 FunASR（无需 API Key）。";
  } else {
    if (preset.base_url && $("setAsrBaseUrl")) $("setAsrBaseUrl").value = preset.base_url;
    if (preset.model_name && $("setAsrModelName")) $("setAsrModelName").value = preset.model_name;
    if ($("setAsrApiKey")) $("setAsrApiKey").value = "";
    if ($("setAsrKeyStatus")) {
      $("setAsrKeyStatus").textContent = "请输入语音服务商 API Key（同一服务商可复填同一密钥）；已保存过云端密钥时留空保持不变。";
    }
  }
  setSettingsStatus("", "");
  renderAsrPresetButtons();
}

function renderSettingsModal(view, { onboarding = false } = {}) {
  state.settingsView = view;
  const presets = view.presets || [];
  const llm = view.llm || {};
  let presetId = view.current_preset || "";
  if (!presetId) {
    const byUrl = presets.find((p) => p.base_url && p.base_url === llm.base_url);
    presetId = byUrl ? byUrl.id : (presets[0] ? presets[0].id : "");
  }
  state.selectedPresetId = presetId;
  $("setBaseUrl").value = llm.base_url || "";
  $("setModelName").value = llm.model_name || "";
  $("setApiKey").value = "";
  $("setApiKey").type = "password";
  if ($("btnToggleKeyVis")) $("btnToggleKeyVis").textContent = "显示";
  if (llm.has_key) {
    $("setKeyStatus").textContent = llm.is_local_empty
      ? "当前已配置为本机免密模式（EMPTY）。"
      : `当前已保存密钥：${llm.api_key_masked}（输入框留空即保持原密钥不变）`;
  } else {
    $("setKeyStatus").textContent = "当前尚未保存 API Key；支持任意 OpenAI 兼容密钥。";
  }

  const asrPresets = view.asr_presets || [];
  const asr = view.asr || {};
  let asrPresetId = view.current_asr_preset || "";
  if (!asrPresetId && asrPresets.length) {
    if (asr.is_local) {
      const lp = asrPresets.find((p) => p.local === true);
      asrPresetId = lp ? lp.id : asrPresets[0].id;
    } else {
      const cp = asrPresets.find((p) => p.base_url && p.base_url === asr.base_url) || asrPresets[asrPresets.length - 1];
      asrPresetId = cp ? cp.id : "";
    }
  }
  state.selectedAsrPresetId = asrPresetId;
  const activeAsrPreset = asrPresets.find((p) => p.id === asrPresetId);
  if ($("setAsrBaseUrl")) {
    $("setAsrBaseUrl").value = (!asr.is_local && asr.base_url) ? asr.base_url : ((activeAsrPreset && activeAsrPreset.base_url) || "");
  }
  if ($("setAsrModelName")) {
    $("setAsrModelName").value = (!asr.is_local && asr.model_name) ? asr.model_name : ((activeAsrPreset && activeAsrPreset.model_name) || "");
  }
  if ($("setAsrApiKey")) {
    $("setAsrApiKey").value = "";
    $("setAsrApiKey").type = "password";
  }
  if ($("btnToggleAsrKeyVis")) $("btnToggleAsrKeyVis").textContent = "显示";
  if ($("setAsrKeyStatus")) {
    if (asr.is_local) {
      $("setAsrKeyStatus").textContent = "当前使用本机内置 FunASR 离线识别（已开启远场去噪增强）。";
    } else if (asr.has_key) {
      $("setAsrKeyStatus").textContent = `当前已保存云端语音密钥：${asr.api_key_masked}（留空保持不变）`;
    } else {
      $("setAsrKeyStatus").textContent = "当前未配置云端语音 API Key。";
    }
  }

  if ($("settingsOnboardingHint")) {
    $("settingsOnboardingHint").classList.toggle("hidden", !(onboarding || !llm.has_key));
  }
  if ($("localModelsRow")) {
    $("localModelsRow").classList.add("hidden");
    $("localModelsRow").innerHTML = "";
  }
  setSettingsStatus("", "");
  renderPresetButtons();
  renderAsrPresetButtons();
}

async function openSettingsModal({ onboarding = false } = {}) {
  const modal = $("settingsModal");
  if (!modal) return;
  try {
    const view = await apiJson("/api/settings");
    renderSettingsModal(view, { onboarding });
    modal.classList.remove("hidden");
  } catch (err) {
    alert(`读取模型设置失败：${err.message}`);
  }
}

function closeSettingsModal() {
  const modal = $("settingsModal");
  if (modal) modal.classList.add("hidden");
}

function collectSettingsPayload() {
  const rawKey = $("setApiKey").value.trim();
  const baseUrl = $("setBaseUrl").value.trim();
  const modelName = $("setModelName").value.trim();
  const presets = (state.settingsView && state.settingsView.presets) || [];
  const currentPreset = presets.find((p) => p.id === state.selectedPresetId);
  const previousUrl = (state.settingsView && state.settingsView.llm && state.settingsView.llm.base_url) || "";
  const urlChanged = Boolean(previousUrl && baseUrl && previousUrl !== baseUrl);
  const keepExisting = !rawKey && !urlChanged && (!currentPreset || currentPreset.requires_key !== false);

  const asrPresets = (state.settingsView && state.settingsView.asr_presets) || [];
  const activeAsr = asrPresets.find((p) => p.id === state.selectedAsrPresetId);
  const asrIsLocal = Boolean(activeAsr && activeAsr.local === true);
  const asrRawKey = $("setAsrApiKey") ? $("setAsrApiKey").value.trim() : "";
  const asrBaseUrl = $("setAsrBaseUrl") ? $("setAsrBaseUrl").value.trim() : "";
  const asrModelName = $("setAsrModelName") ? $("setAsrModelName").value.trim() : "";
  const prevAsr = (state.settingsView && state.settingsView.asr) || {};
  const asrUrlChanged = Boolean(prevAsr.base_url && asrBaseUrl && prevAsr.base_url !== asrBaseUrl);

  return {
    preset: state.selectedPresetId || "",
    base_url: baseUrl,
    model_name: modelName,
    api_key: rawKey || null,
    keep_existing_key: keepExisting,
    asr_preset: state.selectedAsrPresetId || "",
    asr_base_url: asrIsLocal ? "" : asrBaseUrl,
    asr_model_name: asrIsLocal ? "" : asrModelName,
    asr_api_key: asrIsLocal ? null : (asrRawKey || null),
    asr_keep_existing_key: !asrIsLocal && !asrRawKey && !asrUrlChanged,
  };
}

async function detectLocalModels() {
  const btn = $("btnDetectLocal");
  const row = $("localModelsRow");
  if (btn) { btn.disabled = true; btn.textContent = "检测中…"; }
  setSettingsStatus("info", "正在探测本机 Ollama 服务…");
  try {
    const res = await apiJson("/api/settings/detect-local", { method: "POST", body: JSON.stringify({}) });
    if (!res.ok) {
      if (row) row.classList.add("hidden");
      setSettingsStatus("err", res.message || "未检测到本机模型服务");
      return;
    }
    state.selectedPresetId = "ollama";
    $("setBaseUrl").value = res.base_url || $("setBaseUrl").value;
    if (res.recommended) $("setModelName").value = res.recommended;
    $("setApiKey").value = "EMPTY";
    renderPresetButtons();
    if (row) {
      if (res.models && res.models.length) {
        row.innerHTML = `<span>检测到本机模型（点击选用）：</span>` + res.models.map((m) => (
          `<button type="button" class="local-chip" data-local-model="${escapeHtml(m)}">${escapeHtml(m)}</button>`
        )).join("");
        row.classList.remove("hidden");
      } else {
        row.classList.add("hidden");
      }
    }
    setSettingsStatus("ok", res.message || "已检测到本机 Ollama 服务");
  } catch (err) {
    setSettingsStatus("err", `检测失败：${err.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "🔍 检测本机 Ollama"; }
  }
}

async function testModelSettings() {
  const payload = collectSettingsPayload();
  if (!payload.base_url || !payload.model_name) {
    setSettingsStatus("err", "请先填写接口地址和模型名称");
    return;
  }
  const btn = $("btnTestSettings");
  if (btn) { btn.disabled = true; btn.textContent = "测试中…"; }
  setSettingsStatus("info", "正在发送测试请求，请稍候…");
  try {
    const res = await apiJson("/api/settings/test", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    setSettingsStatus(res.ok ? "ok" : "err", res.message || (res.ok ? "连接成功" : "连接失败"));
  } catch (err) {
    setSettingsStatus("err", `测试异常：${err.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "测试连接"; }
  }
}

async function saveModelSettings() {
  const payload = collectSettingsPayload();
  if (!payload.base_url || !payload.model_name) {
    setSettingsStatus("err", "请先填写接口地址和模型名称");
    return;
  }
  const btn = $("btnSaveSettings");
  if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
  try {
    const res = await apiJson("/api/settings", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
    state.settingsView = res.settings;
    await refreshHealth();
    setSettingsStatus("ok", "设置已保存并立即生效！");
    setTimeout(() => closeSettingsModal(), 450);
  } catch (err) {
    setSettingsStatus("err", `保存失败：${err.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "保存并生效"; }
  }
}

async function refreshHealth() {
  try {
    const h = await apiJson("/healthz");
    const badge = $("healthBadge");
    if (h.degraded) {
      badge.className = "pill pill-warn";
      badge.textContent = `未配 Key · 点此设置 (${h.llm_model || h.profile})`;
      if (h.llm_has_key === false && !state.settingsPrompted) {
        state.settingsPrompted = true;
        openSettingsModal({ onboarding: true }).catch(() => {});
      }
    } else if (h.service && h.service.warmup_state === "pending") {
      badge.className = "pill pill-warn";
      badge.textContent = `引擎预热中 (${h.llm_model || h.profile})`;
    } else {
      badge.className = "pill pill-ok";
      const asrTag = h.asr_model ? ` · ${h.asr_model}` : "";
      badge.textContent = `服务就绪 · ${h.llm_model || h.profile}${asrTag}`;
    }
  } catch {
    const badge = $("healthBadge");
    badge.className = "pill pill-err";
    badge.textContent = "后端离线";
  }
}

async function refreshLessons(selectId = null) {
  const data = await apiJson("/api/lessons");
  state.lessons = data.lessons || [];
  const select = $("lessonSelect");
  if (!state.lessons.length) {
    select.innerHTML = '<option value="">暂无课程（请新建）</option>';
    state.currentLessonId = null;
    state.currentLesson = null;
    state.windowViews = [];
    state.mergedNotes = null;
    state.segmentsBySeq.clear();
    state.qaHistory = [];
    state.cardsState = null;
    state.mindmapCache = null;
    state.mindmapBusy = false;
    state.mindmapSeenIds.clear();
    state.mindmapLastSig = "";
    state.mindmapDirty = false;
    state.mindmapUserZoomed = false;
    state.mindmapCountdown = 20;
    state.polishBusy = false;
    state.lastPolishedSeq = 0;
    if (state.streamWs) { state.streamWs.close(); state.streamWs = null; }
    renderBanners();
    renderSubtitles();
    renderNotes();
    renderMindmap({ force: true });
    renderRagHistory();
    renderCards();
    updateControlButtons();
    return;
  }
  select.innerHTML = state.lessons.map((l) => {
    const tag = l.status === "live" ? "[进行中] " : "";
    return `<option value="${escapeHtml(l.lesson_id)}">${escapeHtml(tag + l.title)} (${l.window_count || 0}窗/${l.segment_count || 0}段)</option>`;
  }).join("");

  const target = selectId || state.currentLessonId || data.active_lesson_id || state.lessons[0].lesson_id;
  select.value = target;
  await loadLessonDetail(target);
}

function mergeViewSegments(views, dbSegments = []) {
  const putSeg = (seg) => {
    const prev = state.segmentsBySeq.get(seg.seq);
    if (prev && prev.text && prev.raw_text && prev.text !== prev.raw_text && seg.text === seg.raw_text) {
      state.segmentsBySeq.set(seg.seq, { ...seg, text: prev.text });
      return;
    }
    state.segmentsBySeq.set(seg.seq, seg);
  };
  for (const s of dbSegments) putSeg(s);
  for (const view of views) {
    for (const seg of view.display_segments || []) putSeg(seg);
  }
}

async function requestSegmentPolish() {
  const lid = state.currentLessonId;
  if (!lid || state.polishBusy) return;
  if (state.currentLesson && state.currentLesson.enable_correction === false) return;
  const hasPending = Array.from(state.segmentsBySeq.values()).some(
    (s) => s.seq > state.lastPolishedSeq && (!s.text || s.text === s.raw_text)
  );
  if (!hasPending) return;
  state.polishBusy = true;
  try {
    const res = await apiJson(`/api/lessons/${lid}/polish?after_seq=${state.lastPolishedSeq}`, { method: "POST" });
    if (state.currentLessonId !== lid) return;
    if (res && res.ok) {
      if (typeof res.last_seq === "number" && res.last_seq > state.lastPolishedSeq) {
        state.lastPolishedSeq = res.last_seq;
      }
      if (Array.isArray(res.updated) && res.updated.length) {
        for (const seg of res.updated) state.segmentsBySeq.set(seg.seq, seg);
        renderSubtitles();
      }
    }
  } catch {
    // 语义顺句失败静默保留原文，不影响主流程
  } finally {
    state.polishBusy = false;
  }
}

async function loadLessonDetail(lessonId) {
  if (!lessonId) return;
  state.currentLessonId = lessonId;
  const detail = await apiJson(`/api/lessons/${lessonId}`);
  state.currentLesson = detail.lesson;
  state.windowViews = detail.window_views || [];
  state.mergedNotes = detail.merged_notes || null;
  state.qaHistory = detail.qa_history || [];
  state.cardsState = { job: detail.card_job, cards: detail.cards };
  state.mindmapCache = detail.mindmap || null;
  state.mindmapBusy = false;
  state.segmentsBySeq.clear();
  state.mindmapSeenIds.clear();
  state.mindmapLastSig = "";
  state.mindmapDirty = false;
  state.mindmapUserZoomed = false;
  state.mindmapCountdown = 20;
  state.polishBusy = false;
  state.lastPolishedSeq = 0;
  mergeViewSegments(state.windowViews, detail.segments || []);

  renderBanners();
  renderSubtitles();
  renderNotes();
  renderMindmap({ force: true });
  renderRagHistory();
  renderCards();
  updateControlButtons();
  connectStreamWs(lessonId);
  if (detail.card_job && detail.card_job.status === "running") {
    startCardPolling(lessonId);
  }
  const cachedSegCount = state.mindmapCache ? Number(state.mindmapCache.segment_count || 0) : 0;
  if (state.segmentsBySeq.size >= 2 && cachedSegCount < state.segmentsBySeq.size) {
    requestAiMindmap({ silent: true });
  }
  requestSegmentPolish();
}

function updateControlButtons() {
  const hasLesson = Boolean(state.currentLessonId);
  const isLive = state.currentLesson && state.currentLesson.status === "live";
  const wsOpen = Boolean(state.audioWs && state.audioWs.readyState === WebSocket.OPEN);
  const isMic = wsOpen && state.captureMode === "mic";
  const isSys = wsOpen && state.captureMode === "system";
  $("btnStopLesson").disabled = !isLive;
  $("btnDeleteLesson").disabled = !hasLesson;
  $("btnReconstruct").disabled = !hasLesson;
  if ($("btnClearQa")) $("btnClearQa").disabled = !hasLesson;
  $("btnStartMic").textContent = isMic ? "暂停麦克风" : "开始上课（麦克风）";
  if ($("btnStartSystem")) {
    $("btnStartSystem").textContent = isSys ? "停止系统内录" : "系统内录（网课）";
    $("btnStartSystem").className = isSys ? "btn-primary" : "btn-outline";
  }
}

function connectStreamWs(lessonId) {
  if (state.streamWs) {
    state.streamWs.close();
    state.streamWs = null;
  }
  const ws = new WebSocket(wsUrl(`/ws/lessons/${lessonId}/stream`));
  state.streamWs = ws;
  ws.onopen = () => {
    if (!state.audioWs) {
      $("wsBadge").className = "pill pill-ok";
      $("wsBadge").textContent = "流已连接";
    }
  };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "snapshot") {
      state.windowViews = msg.window_views || [];
      mergeViewSegments(state.windowViews, msg.segments || []);
      state.mindmapDirty = false;
      state.mindmapCountdown = 20;
      renderBanners();
      renderSubtitles();
      renderNotes();
      renderMindmap({ force: true });
    } else if (msg.type === "segment" && msg.segment) {
      state.segmentsBySeq.set(msg.segment.seq, msg.segment);
      renderSubtitles();
      state.mindmapDirty = true;
      updateMindmapBadge();
    } else if (msg.type === "window") {
      state.windowViews.push(msg.view);
      mergeViewSegments([msg.view]);
      state.mindmapCountdown = 20;
      renderBanners();
      renderSubtitles();
      renderNotes();
      if (!state.mindmapCache) {
        renderMindmap({ force: false });
      }
      if (state.segmentsBySeq.size >= 2 && !state.mindmapBusy) {
        state.mindmapDirty = false;
        requestAiMindmap({ silent: true });
      }
      requestSegmentPolish();
    } else if (msg.type === "segments_polished" && Array.isArray(msg.segments)) {
      for (const seg of msg.segments) state.segmentsBySeq.set(seg.seq, seg);
      renderSubtitles();
    } else if (msg.type === "mindmap" && msg.mindmap) {
      state.mindmapCache = msg.mindmap;
      state.mindmapDirty = false;
      state.mindmapCountdown = 20;
      renderNotes();
      renderMindmap({ force: true });
    } else if (msg.type === "status") {
      if (state.currentLesson) state.currentLesson.status = msg.status;
      updateControlButtons();
      renderMindmap({ force: false });
    }
  };
  ws.onclose = () => {
    if (!state.audioWs) {
      $("wsBadge").className = "pill pill-muted";
      $("wsBadge").textContent = "流已断开";
    }
  };
}

// ------------------------------------------------------------------ 麦克风与 WAV 推流
async function ensureActiveLesson() {
  if (state.currentLesson && state.currentLesson.status === "live") {
    return state.currentLesson.lesson_id;
  }
  const title = $("inputTitle").value.trim() || "实时课堂";
  const glossary = $("inputGlossary").value;
  const enableCorrection = $("inputCorrection").checked;
  const res = await apiJson("/api/lessons", {
    method: "POST",
    body: JSON.stringify({ title, glossary, enable_correction: enableCorrection }),
  });
  await refreshLessons(res.lesson.lesson_id);
  return res.lesson.lesson_id;
}

async function startAudioStreamCapture(stream, mode, lessonId) {
  const ctx = new AudioContext();
  if (ctx.state === "suspended") {
    await ctx.resume();
  }
  await ctx.audioWorklet.addModule("/audio-processor.js?v=52");
  const audioOnly = new MediaStream(stream.getAudioTracks());
  const source = ctx.createMediaStreamSource(audioOnly);
  const worklet = new AudioWorkletNode(ctx, "echoclass-pcm-processor");
  const ws = new WebSocket(wsUrl(`/ws/lessons/${lessonId}/audio`));
  ws.binaryType = "arraybuffer";

  stream.getTracks().forEach((track) => {
    track.addEventListener("ended", () => {
      if (state.micStream === stream) {
        stopAudioCapture();
      }
    });
  });

  ws.onopen = () => {
    $("wsBadge").className = "pill pill-ok";
    $("wsBadge").textContent = mode === "system" ? "系统内录推流中" : "麦克风推流中";
    updateControlButtons();
  };
  ws.onclose = () => {
    if (state.audioWs === ws) {
      state.captureMode = null;
      $("micLevelBar").style.width = "0%";
      updateControlButtons();
    }
  };
  worklet.port.onmessage = (ev) => {
    const { pcm, rms } = ev.data;
    const pct = Math.min(100, Math.round(rms * 360));
    $("micLevelBar").style.width = `${pct}%`;
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(pcm);
    }
  };
  source.connect(worklet);
  state.audioCtx = ctx;
  state.micStream = stream;
  state.workletNode = worklet;
  state.audioWs = ws;
  state.captureMode = mode;
}

async function startMicCapture() {
  if (state.audioWs && state.audioWs.readyState === WebSocket.OPEN) {
    const wasMic = state.captureMode === "mic";
    stopAudioCapture();
    if (wasMic) return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    throw new Error("当前浏览器不支持麦克风采集，请使用最新版 Chrome / Edge 通过本机地址打开工作台。");
  }
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: false, noiseSuppression: false, autoGainControl: true },
  });
  try {
    const lid = await ensureActiveLesson();
    await startAudioStreamCapture(stream, "mic", lid);
  } catch (err) {
    stream.getTracks().forEach((t) => t.stop());
    throw err;
  }
}

async function startSystemAudioCapture() {
  if (state.audioWs && state.audioWs.readyState === WebSocket.OPEN) {
    const wasSys = state.captureMode === "system";
    stopAudioCapture();
    if (wasSys) return;
  }
  if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
    throw new Error("当前浏览器不支持系统内录，请使用最新版 Chrome / Edge 打开工作台。");
  }
  // 必须在用户点击手势内立即发起共享请求，避免浏览器判定用户激活失效
  const stream = await navigator.mediaDevices.getDisplayMedia({
    video: true,
    audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
    systemAudio: "include",
  });
  if (!stream.getAudioTracks().length) {
    stream.getTracks().forEach((t) => t.stop());
    throw new Error("未检测到系统音频轨！请在共享弹窗勾选左下角「同时分享系统音频」（选整个屏幕）或「同时分享标签页音频」（选网课标签页）后再试。");
  }
  try {
    const lid = await ensureActiveLesson();
    await startAudioStreamCapture(stream, "system", lid);
  } catch (err) {
    stream.getTracks().forEach((t) => t.stop());
    throw err;
  }
}

function stopAudioCapture() {
  state.captureMode = null;
  if (state.workletNode) { state.workletNode.disconnect(); state.workletNode = null; }
  if (state.micStream) { state.micStream.getTracks().forEach((t) => t.stop()); state.micStream = null; }
  if (state.audioCtx) { state.audioCtx.close(); state.audioCtx = null; }
  if (state.audioWs) { state.audioWs.close(); state.audioWs = null; }
  $("micLevelBar").style.width = "0%";
  updateControlButtons();
}

function startCardPolling(lessonId) {
  if (state.cardPollTimer) clearInterval(state.cardPollTimer);
  state.cardPollTimer = setInterval(async () => {
    try {
      const res = await apiJson(`/api/lessons/${lessonId}/cards`);
      if (state.currentLessonId === lessonId) {
        state.cardsState = res;
        renderCards();
      }
      if (!res.job || res.job.status !== "running") {
        clearInterval(state.cardPollTimer);
        state.cardPollTimer = null;
        if (state.currentLessonId === lessonId && res.job && res.job.status === "done") {
          loadLessonDetail(lessonId).catch(() => {});
        }
      }
    } catch {
      clearInterval(state.cardPollTimer);
      state.cardPollTimer = null;
    }
  }, 2000);
}

// ------------------------------------------------------------------ 事件绑定
function bindEvents() {
  $("btnToggleNew").addEventListener("click", () => {
    $("newLessonDrawer").classList.toggle("hidden");
  });
  $("btnCancelNew").addEventListener("click", () => {
    $("newLessonDrawer").classList.add("hidden");
  });
  if ($("btnSuggestGlossary")) {
    $("btnSuggestGlossary").addEventListener("click", async () => {
      const title = $("inputTitle").value.trim();
      if (!title) {
        alert("请先在左侧填写课程名称，再按课名生成术语。");
        $("inputTitle").focus();
        return;
      }
      const btn = $("btnSuggestGlossary");
      const origText = btn.textContent;
      btn.disabled = true;
      btn.textContent = "生成中…";
      try {
        const res = await apiJson("/api/glossary/suggest", {
          method: "POST",
          body: JSON.stringify({ title }),
        });
        if (res && res.ok && res.glossary_text) {
          $("inputGlossary").value = res.glossary_text;
          btn.textContent = `已生成 ${res.terms.length} 词`;
          setTimeout(() => { btn.textContent = origText; }, 1800);
        } else {
          alert((res && res.message) || "生成术语失败，请手动填写。");
          btn.textContent = origText;
        }
      } catch (err) {
        alert(`生成术语失败：${err.message}`);
        btn.textContent = origText;
      } finally {
        btn.disabled = false;
      }
    });
  }
  $("btnCreateOnly").addEventListener("click", async () => {
    const title = $("inputTitle").value.trim() || "实时课堂";
    const glossary = $("inputGlossary").value;
    const enableCorrection = $("inputCorrection").checked;
    const res = await apiJson("/api/lessons", {
      method: "POST",
      body: JSON.stringify({ title, glossary, enable_correction: enableCorrection }),
    });
    $("newLessonDrawer").classList.add("hidden");
    $("inputTitle").value = "";
    $("inputGlossary").value = "";
    await refreshLessons(res.lesson.lesson_id);
  });

  $("lessonSelect").addEventListener("change", (ev) => {
    if (ev.target.value) loadLessonDetail(ev.target.value);
  });

  $("btnDeleteLesson").addEventListener("click", async () => {
    const lid = state.currentLessonId;
    if (!lid) return;
    const title = state.currentLesson ? state.currentLesson.title : lid;
    if (!confirm(`确定删除课程「${title}」的全部字幕、笔记和复习卡片吗？此操作不可恢复。`)) return;
    stopAudioCapture();
    if (state.cardPollTimer) { clearInterval(state.cardPollTimer); state.cardPollTimer = null; }
    await apiJson(`/api/lessons/${lid}`, { method: "DELETE" });
    state.currentLessonId = null;
    await refreshLessons();
  });

  if ($("btnClearQa")) {
    $("btnClearQa").addEventListener("click", async () => {
      const lid = state.currentLessonId;
      if (!lid) return;
      if (!confirm("确定清空本课的全部课后追问历史记录吗？")) return;
      await apiJson(`/api/lessons/${lid}/qa`, { method: "DELETE" });
      state.qaHistory = [];
      renderRagHistory();
    });
  }

  $("btnReconstruct").addEventListener("click", async () => {
    const lid = state.currentLessonId;
    if (!lid) return;
    const btn = $("btnReconstruct");
    btn.disabled = true;
    btn.textContent = "整理中…";
    try {
      const res = await apiJson(`/api/lessons/${lid}/reconstruct`, { method: "POST" });
      await loadLessonDetail(lid);
      if (!res.ok) alert(res.message || "笔记整理失败");
    } catch (err) {
      alert(`整理笔记失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "整理笔记";
    }
  });

  $("btnStartMic").addEventListener("click", () => {
    startMicCapture().catch((err) => alert(`无法启动麦克风：${err.message}`));
  });
  if ($("btnStartSystem")) {
    $("btnStartSystem").addEventListener("click", () => {
      startSystemAudioCapture().catch((err) => {
        if (err && (err.name === "AbortError" || err.name === "NotAllowedError")) return;
        alert(`无法启动系统内录：${err.message}`);
      });
    });
  }
  $("btnStopLesson").addEventListener("click", async () => {
    stopAudioCapture();
    if (!state.currentLessonId) return;
    await apiJson(`/api/lessons/${state.currentLessonId}/stop`, { method: "POST" });
    await refreshLessons(state.currentLessonId);
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("subtitleMode").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-mode]");
    if (!btn) return;
    state.subtitleMode = btn.dataset.mode;
    $("subtitleMode").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
    renderSubtitles();
    renderNotes();
    renderMindmap({ force: true });
  });

  $("notesFilter").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-filter]");
    if (!btn) return;
    state.notesFilter = btn.dataset.filter;
    $("notesFilter").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
    renderNotes();
  });

  $("subtitleScroll").addEventListener("scroll", () => {
    const box = $("subtitleScroll");
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
    state.autoScroll = nearBottom;
    $("btnJumpLatest").classList.toggle("hidden", nearBottom);
  });
  $("btnJumpLatest").addEventListener("click", () => {
    state.autoScroll = true;
    const box = $("subtitleScroll");
    box.scrollTop = box.scrollHeight;
    $("btnJumpLatest").classList.add("hidden");
  });

  document.body.addEventListener("click", (ev) => {
    const jumpBtn = ev.target.closest("[data-jump-start]");
    if (jumpBtn) {
      jumpToSubtitle(Number(jumpBtn.dataset.jumpStart), Number(jumpBtn.dataset.jumpEnd));
      return;
    }
    const followBtn = ev.target.closest("[data-followup]");
    if (followBtn && $("ragInput")) {
      $("ragInput").value = followBtn.dataset.followup;
      $("ragInput").focus();
      return;
    }
    const cloze = ev.target.closest(".cloze-blank");
    if (cloze) {
      cloze.textContent = cloze.dataset.answer;
      return;
    }
    const flipBtn = ev.target.closest(".btn-flip");
    if (flipBtn) {
      const back = flipBtn.parentElement.querySelector(".flashcard-back");
      const hidden = back.classList.toggle("hidden");
      flipBtn.textContent = hidden ? "查看背面答案与原文" : "收起背面";
    }
  });

  if ($("ragForm")) {
    $("ragForm").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      if (!state.currentLessonId) return alert("请先选择或创建课程");
      const q = $("ragInput").value.trim();
      if (!q) return;
      const btn = $("btnAsk");
      btn.disabled = true;
      btn.textContent = "检索思考中…";
      try {
        const entry = await apiJson(`/api/lessons/${state.currentLessonId}/ask`, {
          method: "POST",
          body: JSON.stringify({ question: q }),
        });
        state.qaHistory.push(entry);
        $("ragInput").value = "";
        renderRagHistory();
      } catch (err) {
        alert(`追问失败：${err.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = "发送追问";
      }
    });
  }

  if ($("btnMmZoomOut")) {
    $("btnMmZoomOut").addEventListener("click", () => {
      state.mindmapUserZoomed = true;
      applyMindmapZoom(state.mindmapZoom - 0.15);
    });
  }
  if ($("btnMmZoomIn")) {
    $("btnMmZoomIn").addEventListener("click", () => {
      state.mindmapUserZoomed = true;
      applyMindmapZoom(state.mindmapZoom + 0.15);
    });
  }
  if ($("btnMmFit")) {
    $("btnMmFit").addEventListener("click", () => {
      state.mindmapUserZoomed = false;
      fitMindmapZoom();
    });
  }
  if ($("btnMmReplay")) {
    $("btnMmReplay").addEventListener("click", () => renderMindmap({ force: true, replay: true }));
  }
  if ($("btnMmRefresh")) {
    $("btnMmRefresh").addEventListener("click", () => {
      state.mindmapDirty = false;
      state.mindmapCountdown = 20;
      requestAiMindmap({ silent: false });
    });
  }
  if ($("btnMmExport")) {
    $("btnMmExport").addEventListener("click", () => exportMindmapSvg());
  }

  if ($("cardDiffFilter")) {
    $("cardDiffFilter").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-diff]");
      if (!btn) return;
      state.cardDiff = btn.dataset.diff;
      $("cardDiffFilter").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
      renderCards();
    });
  }

  if ($("btnGenCards")) {
    $("btnGenCards").addEventListener("click", async () => {
      if (!state.currentLessonId) return alert("请先选择或创建课程");
      const res = await apiJson(`/api/lessons/${state.currentLessonId}/cards`, { method: "POST" });
      state.cardsState = res;
      renderCards();
      if (res.job && res.job.status === "running") {
        startCardPolling(state.currentLessonId);
      }
    });
  }

  if ($("btnExportAnki")) {
    $("btnExportAnki").addEventListener("click", () => {
      if (!state.currentLessonId) return;
      location.href = `/api/lessons/${state.currentLessonId}/anki`;
    });
  }

  if ($("btnOpenSettings")) {
    $("btnOpenSettings").addEventListener("click", () => openSettingsModal());
  }
  if ($("healthBadge")) {
    $("healthBadge").addEventListener("click", () => openSettingsModal());
  }
  if ($("btnCloseSettings")) {
    $("btnCloseSettings").addEventListener("click", () => closeSettingsModal());
  }
  if ($("settingsModal")) {
    $("settingsModal").addEventListener("click", (ev) => {
      if (ev.target === $("settingsModal")) closeSettingsModal();
    });
  }
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && $("settingsModal") && !$("settingsModal").classList.contains("hidden")) {
      closeSettingsModal();
    }
  });
  if ($("presetList")) {
    $("presetList").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-preset-id]");
      if (btn) applyPresetToForm(btn.dataset.presetId);
    });
  }
  if ($("asrPresetList")) {
    $("asrPresetList").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-asr-preset-id]");
      if (btn) applyAsrPresetToForm(btn.dataset.asrPresetId);
    });
  }
  if ($("btnToggleAsrKeyVis")) {
    $("btnToggleAsrKeyVis").addEventListener("click", () => {
      const input = $("setAsrApiKey");
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      $("btnToggleAsrKeyVis").textContent = show ? "隐藏" : "显示";
    });
  }
  if ($("localModelsRow")) {
    $("localModelsRow").addEventListener("click", (ev) => {
      const chip = ev.target.closest("button[data-local-model]");
      if (!chip) return;
      $("setModelName").value = chip.dataset.localModel;
      setSettingsStatus("ok", `已选择本机模型 ${chip.dataset.localModel}，点击「保存并生效」即可使用`);
    });
  }
  if ($("btnDetectLocal")) {
    $("btnDetectLocal").addEventListener("click", () => detectLocalModels());
  }
  if ($("btnToggleKeyVis")) {
    $("btnToggleKeyVis").addEventListener("click", () => {
      const input = $("setApiKey");
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      $("btnToggleKeyVis").textContent = show ? "隐藏" : "显示";
    });
  }
  if ($("btnTestSettings")) {
    $("btnTestSettings").addEventListener("click", () => testModelSettings());
  }
  if ($("btnSaveSettings")) {
    $("btnSaveSettings").addEventListener("click", () => saveModelSettings());
  }

  if ($("mobileTabBar")) {
    $("mobileTabBar").addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-mobile-tab]");
      if (btn) setMobileTab(btn.dataset.mobileTab);
    });
  }
}

async function boot() {
  initAccessibilityPrefs();
  bindEvents();
  setMobileTab("subtitle");
  await refreshHealth();
  await refreshLessons();
  setInterval(refreshHealth, 8000);
  state.mindmapTimer = setInterval(tickMindmapSchedule, 1000);
}

boot().catch((err) => {
  console.error(err);
});
