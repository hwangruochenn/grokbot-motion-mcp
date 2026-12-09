"use strict";

const $ = (id) => document.getElementById(id);
const views = ["review", "search", "feedback", "verify", "eval"];
const tokenKey = "perihelion.studio.bearer";
const presets = {
  pain: {
    asr_text: "普通收藏夹存链接已经很方便了。可是真正要写文章时，找原文、串笔记、核对引用，还是要来回翻。",
    discourse_hint: "先肯定已有能力，转折到真实工作中仍然存在的多个痛点",
    duration_sec: 8.5,
  },
  selection: {
    asr_text: "我先试了浏览器收藏夹、云笔记和表格。最后我选了本地个人知识库，因为它可以全文检索。",
    discourse_hint: "多个互斥候选依次出现，最后揭晓唯一的选择与原因",
    duration_sec: 9,
  },
  composition: {
    asr_text: "我的个人知识库由收件箱、主题笔记和引用索引组成。三个模块连起来，才是一套完整流程。",
    discourse_hint: "逐一拆解整体的组成模块，然后把部件合为一体",
    duration_sec: 10,
  },
};
let lastSearch = null;
let pendingFeedback = null;
let savedFeedback = null;
let evaluationLoaded = false;

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

function setStatus(id, message = "", kind = "") {
  const node = $(id);
  node.textContent = message;
  node.className = kind ? "status " + kind : "status";
}

function formatError(detail) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((issue) => (issue.loc || []).join(".") + " · " + issue.msg).join(" / ");
  }
  return "";
}

async function request(path, payload, authenticated = true, method) {
  const headers = { Accept: "application/json" };
  if (authenticated) {
    const token = $("token").value.trim();
    if (!token) throw new Error("请先输入 Bearer Token。");
    headers.Authorization = "Bearer " + token;
  }
  if (payload !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method: method || (payload === undefined ? "GET" : "POST"),
    headers,
    body: payload === undefined ? undefined : JSON.stringify(payload),
    cache: "no-store",
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = formatError(data?.detail);
    const error = new Error(detail || "请求失败（HTTP " + response.status + "）");
    error.status = response.status;
    throw error;
  }
  return data;
}

function showView(name) {
  for (const view of views) $("view-" + view).hidden = view !== name;
  for (const button of document.querySelectorAll("[data-view]")) {
    if (button.dataset.view === name) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name === "eval" && !evaluationLoaded) void loadEvaluations();
  if (name === "review") void openReviewView();
}

async function checkHealth() {
  try {
    const data = await request("/health", undefined, false);
    $("health").textContent = "已连接 · " + data.total_cards.toLocaleString("zh-CN") + " 张卡";
    $("health").classList.add("online");
  } catch {
    $("health").textContent = "服务不可达";
    $("health").classList.remove("online");
  }
}

function scoreText(value) {
  return value == null ? "—" : Number(value).toFixed(3);
}

function scoreRow(label, value, limit, signed = false) {
  const row = element("div", "score-row");
  row.append(element("span", "", label));
  const track = element("div", signed ? "meter signed" : "meter");
  if (value != null) {
    const fill = element("i", value < 0 ? "negative" : "");
    const width = Math.min(1, Math.abs(value) / limit) * (signed ? 50 : 100);
    fill.style.width = width + "%";
    if (signed) fill.style.left = (value < 0 ? 50 - width : 50) + "%";
    track.append(fill);
  }
  track.setAttribute("aria-hidden", "true");
  row.append(track, element("code", "", scoreText(value)));
  return row;
}

function candidatePreview(media, rank) {
  const preview = element("div", "preview");
  if (media?.preview_url) {
    const video = element("video");
    video.controls = true;
    video.muted = true;
    video.defaultMuted = true;
    video.loop = true;
    video.playsInline = true;
    video.preload = "metadata";
    if (media.poster_url) video.poster = media.poster_url;
    video.addEventListener("error", () => {
      preview.append(element("span", "preview-text", "原片暂时无法播放"));
    }, { once: true });
    video.src = media.preview_url;
    preview.append(video);
  } else {
    if (media?.poster_url) {
      const poster = element("img");
      poster.src = media.poster_url;
      poster.alt = "动效封面";
      poster.loading = "lazy";
      preview.append(poster);
    }
    preview.append(element("span", "preview-text", "暂无原片预览"));
  }
  preview.append(element("span", "rank", rank == null ? "Grokbot 初选" : "#" + rank));
  return preview;
}

function cardBeats(card) {
  const details = element("details");
  details.append(element("summary", "", "原片子节拍 · " + card.actions.length + " 个"));
  const ruler = element("div", "mini-timeline");
  const list = element("ol", "beats");
  for (const beat of card.actions) {
    const marker = element("i");
    marker.style.left = Math.min(100, 100 * beat.clip_sec / (card.duration || 1)) + "%";
    marker.title = beat.cue;
    ruler.append(marker);
    const item = element("li");
    const description = element("span", "", beat.cue);
    description.append(element("small", "", beat.action));
    item.append(element("code", "", "+" + beat.clip_sec.toFixed(2) + "s"), description);
    list.append(item);
  }
  details.append(ruler, list);
  return details;
}

function renderCandidates(snapshot, mediaByUid) {
  const root = $("results");
  $("search-count").textContent = snapshot.candidates.length + " 张候选";
  renderCandidateGrid(root, snapshot.candidates, (card) => mediaByUid[card.card_uid],
    (candidate, index, body) => {
      if (index === 0) return;
      const adopt = element("button", "button replace-button", "采纳此卡替代 #1");
      adopt.type = "button";
      adopt.addEventListener("click", () => openFeedback(snapshot, candidate));
      body.append(adopt);
    });
}

function renderCandidateGrid(root, candidates, mediaFor, addControls) {
  root.replaceChildren();
  if (!candidates.length) {
    root.append(element("div", "empty", "没有找到候选。可以调整时长或增加口播上下文。"));
    return;
  }
  candidates.forEach((candidate, index) => {
    const card = candidate.card;
    const media = mediaFor(card, candidate);
    const ranked = candidate.final_score != null;
    const tile = element("article", index === 0 && ranked ? "card leading" : "card");
    const body = element("div", "card-body");
    const heading = element("div", "card-head");
    const title = element("div");
    title.append(element("h2", "", card.title));
    const author = media?.source_author || card.card_uid.split(":").slice(0, -2).join(":");
    title.append(element("p", "card-meta", (author || "来源未记录") + " · " + card.duration + "s"));
    const finalScore = element("span", "score-number", scoreText(candidate.final_score));
    finalScore.title = "最终排序分";
    heading.append(title);
    if (ranked) heading.append(finalScore);
    body.append(heading, element("p", "intent", card.intent));

    if (card.tags.length) {
      const tags = element("div", "tags");
      for (const tag of card.tags) tags.append(element("span", "pill", tag));
      body.append(tags);
    }
    const slots = element("details");
    slots.append(element("summary", "", "素材槽位 · " + card.materials.length + " 项"));
    const materials = element("ul", "slots");
    for (const slot of card.materials) materials.append(element("li", "", slot));
    if (card.materials.length) slots.append(materials);
    else slots.append(element("p", "muted", "这张卡没有记录素材槽位。"));
    body.append(slots);
    if (candidate.disambiguation_note) {
      body.append(element("p", "callout", candidate.disambiguation_note));
    }

    if (ranked) {
      const scores = element("div", "score-list");
      scores.append(
        scoreRow("语义总分", candidate.semantic_score, 1, true),
        scoreRow("修辞相似", candidate.intent_sim, 1, true),
        scoreRow("台词相似", candidate.utterance_sim, 1, true),
        scoreRow("结构加分", candidate.structural_bonus, 0.5),
        scoreRow("Bandit θ", candidate.bandit_theta, 1),
        scoreRow("记忆偏置", candidate.memory_bonus, 0.12, true),
        scoreRow("近期惩罚", -candidate.recency_penalty, 0.5, true),
      );
      const scoring = element("details");
      scoring.open = index === 0;
      scoring.append(element("summary", "", "排序分数拆解"), scores);
      scoring.append(element("small", "", "修辞和台词合成语义分。当前重排以 75% 语义分和 25% Bandit θ 为基础，再计入结构、记忆与近期惩罚。"));
      body.append(scoring);
    }
    body.append(cardBeats(card));
    addControls(candidate, index, body, tile);
    tile.append(candidatePreview(media, ranked ? index + 1 : null), body);
    root.append(tile);
  });
}

function readQuery() {
  const duration = $("duration").valueAsNumber;
  const finalTopK = $("top-k").valueAsNumber;
  return {
    asr_text: $("asr-text").value.trim(),
    discourse_hint: $("hint").value.trim(),
    discourse_tag: $("tag").value,
    duration_sec: Number.isFinite(duration) ? duration : null,
    used_card_ids: $("used").value.split(/[\s,，]+/).filter(Boolean),
    top_k: Math.max(15, finalTopK),
    final_top_k: finalTopK,
    explore: false,
  };
}

async function runSearch() {
  const button = $("search-submit");
  if (button.disabled) return;
  const payload = readQuery();
  if (!payload.asr_text && !payload.discourse_hint) {
    setStatus("search-status", "请填写口播台词或修辞意图。", "error");
    return;
  }
  button.disabled = true;
  setStatus("search-status", "正在检索并匹配原片…");
  try {
    const response = await request("/api/v1/cards/search", payload);
    const snapshot = { payload, candidates: response.candidates };
    const params = new URLSearchParams();
    for (const candidate of snapshot.candidates) params.append("card_uid", candidate.card.card_uid);
    let media = {};
    let mediaWarning = "";
    if (params.size) {
      try {
        media = await request("/api/v1/studio/media?" + params);
      } catch (error) {
        mediaWarning = "候选已返回，原片索引查询失败。 " + error.message;
      }
    }
    lastSearch = snapshot;
    renderCandidates(snapshot, media);
    setStatus("search-status", mediaWarning || "确定性排序 · 使用后验均值", mediaWarning ? "error" : "");
  } catch (error) {
    setStatus("search-status", error.message + (lastSearch ? " 下方保留上次结果。" : ""), "error");
  } finally {
    button.disabled = false;
  }
}

function openFeedback(snapshot, chosen) {
  const original = snapshot.candidates[0];
  pendingFeedback = { snapshot, original, chosen, eventId: crypto.randomUUID() };
  $("replace-summary").textContent = original.card.title + " → " + chosen.card.title;
  $("edit-reason").value = "style_preference";
  $("session-only").checked = false;
  setStatus("feedback-status");
  $("feedback-dialog").showModal();
}

function feedbackPayload(feedback) {
  const query = feedback.snapshot.payload;
  const end = query.duration_sec || feedback.original.card.duration;
  const plan = { discourse_tag: query.discourse_tag, start: 0, end, materials: [], beats: [] };
  return {
    event_id: feedback.eventId,
    draft_cards: [{ ...plan, card_uid: feedback.original.card.card_uid }],
    final_cards: [{ ...plan, card_uid: feedback.chosen.card.card_uid }],
    asr_segments: query.asr_text ? [{ start: 0, end, text: query.asr_text }] : [],
    edit_reason: $("edit-reason").value,
    session_only: $("session-only").checked,
  };
}

async function submitFeedback(event) {
  event.preventDefault();
  const feedback = pendingFeedback;
  const button = $("feedback-submit");
  if (!feedback || button.disabled) return;
  const payload = feedbackPayload(feedback);
  button.disabled = true;
  $("close-feedback").disabled = true;
  $("edit-reason").disabled = true;
  $("session-only").disabled = true;
  setStatus("feedback-status", "正在提交反馈…");
  try {
    const result = await request("/api/v1/feedback/diff", payload);
    savedFeedback = { ...feedback, result };
    $("feedback-dialog").close();
    renderFeedback(savedFeedback);
    showView("feedback");
  } catch (error) {
    setStatus("feedback-status", "提交未确认。 " + error.message, "error");
  } finally {
    button.disabled = false;
    $("close-feedback").disabled = false;
    $("edit-reason").disabled = false;
    $("session-only").disabled = false;
  }
}

function renderFeedback(feedback) {
  const { result, original, chosen } = feedback;
  const panel = $("feedback-result");
  panel.classList.remove("empty");
  panel.replaceChildren(
    element("h2", "", result.session_only ? "本次调试反馈已记录" : "换卡反馈已保存"),
    element("p", "muted", original.card.title + " → " + chosen.card.title),
  );
  const actions = element("div", "feedback-actions");
  for (const action of result.actions) {
    const block = element("div", "feedback-action");
    block.append(element("strong", "", "修辞桶 " + action.discourse_tag));
    if (result.session_only) {
      block.append(element("p", "muted", "长期 Bandit 权重未更新。"));
    } else {
      block.append(
        element("p", "", "原卡 " + action.draft_card_uid + " · β +" + action.delta_beta),
        element("p", "", "采纳卡 " + action.final_card_uid + " · α +" + action.delta_alpha),
      );
    }
    actions.append(block);
  }
  panel.append(actions, element("p", "muted", result.created_memory_ids.length
    ? "新增错题记忆 " + result.created_memory_ids.join("、")
    : "本次无新增错题记忆。"));
  $("compare-button").hidden = false;
  $("rank-compare").replaceChildren();
  setStatus("compare-status");
}

function dataTable(headers, rows) {
  const wrapper = element("div", "table-wrap");
  const table = element("table");
  const header = table.createTHead().insertRow();
  for (const label of headers) header.append(element("th", "", label));
  const body = table.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    for (const value of row) {
      const cell = tr.insertCell();
      if (value instanceof HTMLElement) cell.append(value);
      else cell.textContent = value;
    }
  }
  wrapper.append(table);
  return wrapper;
}

async function compareRankings() {
  const feedback = savedFeedback;
  const button = $("compare-button");
  if (!feedback || button.disabled) return;
  button.disabled = true;
  setStatus("compare-status", "正在用同一查询重搜…");
  try {
    const after = (await request("/api/v1/cards/search", feedback.snapshot.payload)).candidates;
    if (savedFeedback !== feedback) return;
    const indexed = (candidates) => new Map(candidates.map((item, i) => [
      item.card.card_uid, { item, rank: i + 1 },
    ]));
    const oldRanks = indexed(feedback.snapshot.candidates);
    const newRanks = indexed(after);
    const ids = new Set([...newRanks.keys(), ...oldRanks.keys()]);
    const format = (entry) => entry ? "#" + entry.rank + " · " + scoreText(entry.item.final_score) : "未进 Top-K";
    const rows = Array.from(ids, (uid) => {
      const before = oldRanks.get(uid);
      const now = newRanks.get(uid);
      const change = before && now ? before.rank - now.rank : null;
      const delta = change === null ? (now ? "进入候选" : "移出候选")
        : change === 0 ? "持平" : (change > 0 ? "↑ " : "↓ ") + Math.abs(change);
      return [
        (now || before).item.card.title,
        format(before),
        format(now),
        element("span", change < 0 || !now ? "rank-change down" : "rank-change", delta),
      ];
    });
    $("rank-compare").replaceChildren(dataTable(["动效卡", "反馈前 · 分数", "反馈后 · 分数", "名次变化"], rows));
    setStatus("compare-status", "对比沿用原查询条件与后验均值，名次可能保持不变。");
  } catch (error) {
    if (savedFeedback === feedback) setStatus("compare-status", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function parseJson(value, label) {
  const text = value.trim().replace(/^```(?:json)?\s*([\s\S]*?)\s*```$/i, "$1");
  try {
    return JSON.parse(text);
  } catch {
    throw new Error(label + " 不是有效 JSON。");
  }
}

function packLanes(items) {
  const ends = [];
  const positions = new Map();
  const sorted = items.map((item, index) => ({ item, index }))
    .sort((a, b) => Number(a.item.start) - Number(b.item.start));
  for (const { item, index } of sorted) {
    const start = Math.min(Number(item.start), Number(item.end));
    const end = Math.max(Number(item.start), Number(item.end));
    let lane = ends.findIndex((previousEnd) => previousEnd <= start);
    if (lane === -1) lane = ends.length;
    ends[lane] = end;
    positions.set(index, lane);
  }
  return { positions, count: Math.max(1, ends.length) };
}

function renderTimeline(cards, segments, duration, issues) {
  const timeline = element("div", "panel timeline-scroll");
  const layout = element("div", "timeline-layout");
  const detail = element("p", "timeline-detail", "点击时间块或节拍查看详情。");
  detail.setAttribute("role", "status");
  const maximum = Math.max(1, duration || 0,
    ...segments.map((seg) => Number(seg.end)),
    ...cards.flatMap((card) => [Number(card.start), Number(card.end),
      ...(card.beats || []).map((beat) => Number(beat.trigger_sec))]));
  const percent = (sec) => Math.max(0, Math.min(100, Number(sec) / maximum * 100)) + "%";
  const ruler = element("div", "ruler");
  for (let i = 0; i <= 10; i++) {
    const tick = element("span", "tick", (maximum * i / 10).toFixed(maximum < 100 ? 1 : 0) + "s");
    tick.style.left = i * 10 + "%";
    ruler.append(tick);
  }
  layout.append(element("div", "track-label", "秒"), ruler);

  const cardIssues = new Set();
  const exactMarkers = new Set();
  const badAsr = new Set();
  for (const issue of issues) {
    const card = cards[issue.card_index];
    if (!card) continue;
    cardIssues.add(issue.card_index);
    if (issue.rule === "interval_overlap") {
      const earlier = /前序卡片 #(\d+)/.exec(issue.message);
      if (earlier) cardIssues.add(Number(earlier[1]));
    }
    const beatMatch = /^子节拍 #(\d+)/.exec(issue.message);
    const beatIndex = beatMatch ? Number(beatMatch[1])
      : issue.rule === "subbeat_bunching" ? (card.beats || []).length - 1 : -1;
    if (beatIndex < 0) continue;
    exactMarkers.add(issue.card_index + ":" + beatIndex);
    if (issue.rule === "asr_anchor_snap") {
      const time = Number(card.beats?.[beatIndex]?.trigger_sec);
      segments.forEach((seg, i) => {
        if (time >= Number(seg.start) && time <= Number(seg.end)) badAsr.add(i);
      });
    }
  }

  function timeBlock(track, span, row, label, className) {
    const block = element("button", "block " + className, label);
    block.type = "button";
    block.style.left = percent(Math.min(span.start, span.end));
    block.style.width = percent(Math.abs(span.end - span.start));
    block.style.top = row * 52 + 5 + "px";
    const info = label + " · " + span.start + "s–" + span.end + "s";
    block.title = info;
    block.addEventListener("click", () => { detail.textContent = info; });
    track.append(block);
  }

  const asrTrack = element("div", "track");
  const asrLanes = packLanes(segments);
  asrTrack.style.height = 52 * asrLanes.count + "px";
  segments.forEach((seg, index) => timeBlock(
    asrTrack, seg, asrLanes.positions.get(index), seg.text || "字幕 " + (index + 1),
    badAsr.has(index) ? "asr bad" : "asr",
  ));
  layout.append(element("div", "track-label", "ASR 字幕"), asrTrack);

  const cardTrack = element("div", "track");
  const cardLanes = packLanes(cards);
  cardTrack.style.height = 52 * cardLanes.count + "px";
  cards.forEach((card, index) => {
    const lane = cardLanes.positions.get(index);
    timeBlock(cardTrack, card, lane, "#" + (index + 1) + " " + card.card_uid,
      cardIssues.has(index) ? "bad" : "");
    for (const [beatIndex, beat] of (card.beats || []).entries()) {
      const marker = element("button", exactMarkers.has(index + ":" + beatIndex)
        ? "beat-marker bad" : "beat-marker");
      marker.type = "button";
      marker.style.left = percent(beat.trigger_sec);
      marker.style.top = lane * 52 + 33 + "px";
      const info = "卡 #" + (index + 1) + " · " + beat.trigger_sec + "s · " + beat.cue;
      marker.title = info;
      marker.setAttribute("aria-label", info);
      marker.addEventListener("click", () => { detail.textContent = info; });
      cardTrack.append(marker);
    }
  });
  layout.append(element("div", "track-label", "动效与节拍"), cardTrack);
  timeline.append(layout, detail);
  $("timeline").replaceChildren(timeline);
}

async function verifyTimeline(event) {
  event.preventDefault();
  const button = $("verify-submit");
  button.disabled = true;
  $("timeline").replaceChildren();
  $("violations").replaceChildren();
  setStatus("verify-status", "正在校验时间轴…");
  try {
    const draft = parseJson($("draft-json").value, "动效草稿");
    const subtitleInput = $("asr-json").value.trim();
    const subtitles = subtitleInput && subtitleInput !== "[]"
      ? parseJson(subtitleInput, "逐句字幕") : draft?.asr_segments ?? [];
    const cards = Array.isArray(draft) ? draft : draft?.draft_cards;
    const segments = Array.isArray(subtitles) ? subtitles : subtitles?.asr_segments;
    if (!Array.isArray(cards) || !cards.length || !Array.isArray(segments)) {
      throw new Error("动效草稿需要至少一张卡片，逐句字幕需要是数组。");
    }
    const duration = $("verify-duration").valueAsNumber;
    const payload = {
      draft_cards: cards,
      asr_segments: segments,
      video_duration_sec: Number.isFinite(duration) ? duration : draft?.video_duration_sec ?? null,
    };
    const result = await request("/api/v1/plans/verify", payload);
    renderTimeline(cards, segments, payload.video_duration_sec, result.violations);
    const list = element("div", "violation-list");
    for (const issue of result.violations) {
      const item = element("article", "violation-item");
      item.append(
        element("strong", "", issue.rule + " · 卡 #" + (issue.card_index + 1)),
        element("p", "", issue.message),
        element("p", "", issue.suggested_fix),
      );
      list.append(item);
    }
    $("violations").replaceChildren(list);
    setStatus("verify-status", result.passed ? "校验通过" : "发现 " + result.violations.length + " 项违规",
      result.passed ? "success" : "error");
  } catch (error) {
    setStatus("verify-status", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

const percentage = (value) => (100 * value).toFixed(1) + "%";
const promotedBadge = (run) => element("span", run.promoted ? "pill positive" : "pill",
  run.promoted ? "已晋升" : "未晋升");

function renderEvaluations(runs) {
  const summary = $("eval-comparison");
  const table = $("eval-table");
  summary.replaceChildren();
  if (!runs.length) {
    table.replaceChildren(element("div", "empty", "暂无评测记录。离线评测写入账本后，结果会显示在这里。"));
    return;
  }
  const versions = new Set();
  const latestDataset = runs[0].dataset_hash;
  for (const run of runs) {
    if (run.dataset_hash !== latestDataset || versions.has(run.policy_version)) continue;
    versions.add(run.policy_version);
    const tile = element("article", "panel padded");
    const heading = element("div", "section-heading");
    heading.append(element("h2", "", run.policy_version), promotedBadge(run));
    const metrics = element("div", "eval-metrics");
    const values = [
      ["Recall@3", percentage(run.recall_at_3)],
      ["Hit@1", percentage(run.hit_at_1)],
      ["子节拍 MAE", run.subbeat_mae.toFixed(3) + "s"],
    ];
    for (const [name, value] of values) {
      const metric = element("div", "muted", name);
      metric.append(element("strong", "", value));
      metrics.append(metric);
    }
    tile.append(heading, element("code", "", "数据集 " + run.dataset_hash), metrics);
    summary.append(tile);
    if (versions.size === 3) break;
  }
  table.replaceChildren(dataTable(
    ["策略版本", "数据集", "Recall@3", "Hit@1", "子节拍 MAE", "RSI", "运行时间"],
    runs.map((run) => [
      run.policy_version, run.dataset_hash, percentage(run.recall_at_3), percentage(run.hit_at_1),
      run.subbeat_mae.toFixed(3) + "s", promotedBadge(run), run.created_at,
    ]),
  ));
}

async function loadEvaluations() {
  const button = $("refresh-eval");
  if (button.disabled) return;
  button.disabled = true;
  setStatus("eval-status", "正在读取评测账本…");
  try {
    const runs = await request("/api/v1/eval/leaderboard?limit=100");
    renderEvaluations(runs);
    evaluationLoaded = true;
    setStatus("eval-status", runs.length ? "上方展示最新数据集的最近三代策略。" : "");
  } catch (error) {
    setStatus("eval-status", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

for (const button of document.querySelectorAll("[data-view]")) {
  button.addEventListener("click", () => showView(button.dataset.view));
}

$("token").value = "perihelion-grok-2026";
try {
  $("token").value = localStorage.getItem(tokenKey) ?? $("token").value;
} catch {
  $("save-token").title = "浏览器未允许本地存储";
}
$("save-token").addEventListener("click", () => {
  try {
    localStorage.setItem(tokenKey, $("token").value.trim());
    $("save-token").textContent = "已保存";
  } catch {
    $("save-token").textContent = "无法保存";
  }
  setTimeout(() => { $("save-token").textContent = "保存"; }, 1800);
});
$("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void runSearch();
});
for (const button of document.querySelectorAll("[data-preset]")) {
  button.addEventListener("click", () => {
    if ($("search-submit").disabled) return;
    const preset = presets[button.dataset.preset];
    $("asr-text").value = preset.asr_text;
    $("hint").value = preset.discourse_hint;
    $("tag").value = button.dataset.preset;
    $("duration").value = preset.duration_sec;
    $("used").value = "";
    $("top-k").value = "5";
    $("search-form").requestSubmit();
  });
}
$("close-feedback").addEventListener("click", () => $("feedback-dialog").close());
$("feedback-dialog").addEventListener("cancel", (event) => {
  if ($("feedback-submit").disabled) event.preventDefault();
});
$("feedback-form").addEventListener("submit", submitFeedback);
$("compare-button").addEventListener("click", compareRankings);
$("verify-form").addEventListener("submit", verifyTimeline);
$("refresh-eval").addEventListener("click", loadEvaluations);
void checkHealth();
