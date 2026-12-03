/**
 * EchoClass 无障碍课堂工作台前端逻辑（零构建 ES Module，对齐 contracts/index.d.ts）。
 */

const CATEGORIES = [
  ["key_points", "核心要点 (key_points)"],
  ["definitions", "定义与公式 (definitions)"],
  ["emphasis", "老师强调 (emphasis)"],
  ["todos", "作业与待办 (todos)"],
  ["prequestion", "课前/课中疑问 (prequestion)"],
];

const LEVEL_LABELS = { degraded: "服务降级", error: "重构异常", dropped: "积压漏段" };
const MARKER_LABELS = { repeat: "重复强调", slow: "放慢语速", explicit: "明确点出", board: "板书" };
const BASIS_LABELS = { student_asked: "学生提问", teacher_hinted: "教师提示", knowledge_point: "知识点延伸" };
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
  wavAbort: false,
  cardPollTimer: null,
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
  const el = $("subtitleList");
  if (!segs.length) {
    el.innerHTML = '<div class="empty-state">新建或选择一个课程后，点击「开始上课（麦克风）」或「导入 WAV 试跑」即可开始实时转写与语义重构。</div>';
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

function renderNotes() {
  $("winCount").textContent = `${state.windowViews.length} 窗`;
  const el = $("notesList");
  const views = state.windowViews.filter((v) => v && (v.display_data || v.data));
  if (!views.length) {
    el.innerHTML = '<div class="empty-state">等待首窗语义重构完成（约收集 2 段或 8 秒连续语音后触发首窗，之后每 30 秒滚动推进）。</div>';
    return;
  }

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

  el.innerHTML = visibleCats.map(([key, title]) => {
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

function jumpToSubtitle(startTs, endTs) {
  switchTab("live");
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
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `tab-${tabName}`);
  });
}

// ------------------------------------------------------------------ 数据同步 & WS
async function refreshHealth() {
  try {
    const h = await apiJson("/healthz");
    const badge = $("healthBadge");
    if (h.degraded) {
      badge.className = "pill pill-warn";
      badge.textContent = `降级 (${h.profile})：${h.reason || "缺凭据"}`;
    } else if (h.service && h.service.warmup_state === "pending") {
      badge.className = "pill pill-warn";
      badge.textContent = `引擎预热中 (${h.profile})`;
    } else {
      badge.className = "pill pill-ok";
      badge.textContent = `服务就绪 (${h.profile})`;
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
    if (state.streamWs) { state.streamWs.close(); state.streamWs = null; }
    renderBanners();
    renderSubtitles();
    renderNotes();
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
  for (const s of dbSegments) {
    state.segmentsBySeq.set(s.seq, s);
  }
  for (const view of views) {
    for (const seg of view.display_segments || []) {
      state.segmentsBySeq.set(seg.seq, seg);
    }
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
  state.segmentsBySeq.clear();
  mergeViewSegments(state.windowViews, detail.segments || []);

  renderBanners();
  renderSubtitles();
  renderNotes();
  renderRagHistory();
  renderCards();
  updateControlButtons();
  connectStreamWs(lessonId);
  if (detail.card_job && detail.card_job.status === "running") {
    startCardPolling(lessonId);
  }
}

function updateControlButtons() {
  const hasLesson = Boolean(state.currentLessonId);
  const isLive = state.currentLesson && state.currentLesson.status === "live";
  const isRecording = Boolean(state.audioWs && state.audioWs.readyState === WebSocket.OPEN);
  $("btnStopLesson").disabled = !isLive;
  $("btnDeleteLesson").disabled = !hasLesson;
  $("btnReconstruct").disabled = !hasLesson;
  if ($("btnClearQa")) $("btnClearQa").disabled = !hasLesson;
  $("btnStartMic").textContent = isRecording ? "暂停麦克风" : "开始上课（麦克风）";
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
      renderBanners();
      renderSubtitles();
      renderNotes();
    } else if (msg.type === "segment" && msg.segment) {
      state.segmentsBySeq.set(msg.segment.seq, msg.segment);
      renderSubtitles();
    } else if (msg.type === "window") {
      state.windowViews.push(msg.view);
      mergeViewSegments([msg.view]);
      renderBanners();
      renderSubtitles();
      renderNotes();
    } else if (msg.type === "status") {
      if (state.currentLesson) state.currentLesson.status = msg.status;
      updateControlButtons();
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

async function startMicCapture() {
  if (state.audioWs && state.audioWs.readyState === WebSocket.OPEN) {
    stopAudioCapture();
    return;
  }
  const lid = await ensureActiveLesson();
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  const ctx = new AudioContext();
  await ctx.audioWorklet.addModule("/audio-processor.js");
  const source = ctx.createMediaStreamSource(stream);
  const worklet = new AudioWorkletNode(ctx, "echoclass-pcm-processor");
  const ws = new WebSocket(wsUrl(`/ws/lessons/${lid}/audio`));
  ws.binaryType = "arraybuffer";

  ws.onopen = () => {
    $("wsBadge").className = "pill pill-ok";
    $("wsBadge").textContent = "麦克风推流中";
    updateControlButtons();
  };
  ws.onclose = () => {
    $("micLevelBar").style.width = "0%";
    updateControlButtons();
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
}

function stopAudioCapture() {
  state.wavAbort = true;
  if (state.workletNode) { state.workletNode.disconnect(); state.workletNode = null; }
  if (state.micStream) { state.micStream.getTracks().forEach((t) => t.stop()); state.micStream = null; }
  if (state.audioCtx) { state.audioCtx.close(); state.audioCtx = null; }
  if (state.audioWs) { state.audioWs.close(); state.audioWs = null; }
  $("micLevelBar").style.width = "0%";
  updateControlButtons();
}

async function streamWavFile(file) {
  const lid = await ensureActiveLesson();
  stopAudioCapture();
  state.wavAbort = false;
  const buf = await file.arrayBuffer();
  const ctx = new OfflineAudioContext(1, 1, 16000);
  const decoded = await ctx.decodeAudioData(buf);
  // 重采样到 16kHz mono
  const targetLen = Math.ceil(decoded.duration * 16000);
  const resampler = new OfflineAudioContext(1, targetLen, 16000);
  const src = resampler.createBufferSource();
  src.buffer = decoded;
  src.connect(resampler.destination);
  src.start(0);
  const rendered = await resampler.startRendering();
  const samples = rendered.getChannelData(0);

  const ws = new WebSocket(wsUrl(`/ws/lessons/${lid}/audio`));
  ws.binaryType = "arraybuffer";
  state.audioWs = ws;
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = reject;
  });
  $("wsBadge").className = "pill pill-ok";
  $("wsBadge").textContent = "WAV 模拟推流中";

  const frameSize = 3200; // 200ms
  for (let off = 0; off < samples.length && !state.wavAbort; off += frameSize) {
    const count = Math.min(frameSize, samples.length - off);
    const out = new Int16Array(count);
    let sq = 0;
    for (let i = 0; i < count; i++) {
      const s = Math.max(-1, Math.min(1, samples[off + i]));
      out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      sq += s * s;
    }
    const rms = Math.sqrt(sq / Math.max(1, count));
    $("micLevelBar").style.width = `${Math.min(100, Math.round(rms * 360))}%`;
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(out.buffer);
    }
    await new Promise((r) => setTimeout(r, 120));
  }
  stopAudioCapture();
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
  $("btnCreateOnly").addEventListener("click", async () => {
    const title = $("inputTitle").value.trim() || "实时课堂";
    const glossary = $("inputGlossary").value;
    const enableCorrection = $("inputCorrection").checked;
    const res = await apiJson("/api/lessons", {
      method: "POST",
      body: JSON.stringify({ title, glossary, enable_correction: enableCorrection }),
    });
    $("newLessonDrawer").classList.add("hidden");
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
  $("btnStopLesson").addEventListener("click", async () => {
    stopAudioCapture();
    if (!state.currentLessonId) return;
    await apiJson(`/api/lessons/${state.currentLessonId}/stop`, { method: "POST" });
    await refreshLessons(state.currentLessonId);
  });
  $("wavFileInput").addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file) return;
    streamWavFile(file).catch((err) => alert(`WAV 推流失败：${err.message}`));
    ev.target.value = "";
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

  $("cardDiffFilter").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-diff]");
    if (!btn) return;
    state.cardDiff = btn.dataset.diff;
    $("cardDiffFilter").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
    renderCards();
  });

  $("btnGenCards").addEventListener("click", async () => {
    if (!state.currentLessonId) return alert("请先选择或创建课程");
    const res = await apiJson(`/api/lessons/${state.currentLessonId}/cards`, { method: "POST" });
    state.cardsState = res;
    renderCards();
    if (res.job && res.job.status === "running") {
      startCardPolling(state.currentLessonId);
    }
  });

  $("btnExportAnki").addEventListener("click", () => {
    if (!state.currentLessonId) return;
    location.href = `/api/lessons/${state.currentLessonId}/anki`;
  });
}

async function boot() {
  initAccessibilityPrefs();
  bindEvents();
  await refreshHealth();
  await refreshLessons();
  setInterval(refreshHealth, 8000);
}

boot().catch((err) => {
  console.error(err);
});
