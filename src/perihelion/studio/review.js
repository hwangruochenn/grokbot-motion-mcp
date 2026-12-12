"use strict";

const reviewParams = () => new URL(location.href);
const reviewPageSize = 30;
let reviewSession = null;
let reviewSegmentPosition = 0;
let reviewBusy = false;
let reviewLoadVersion = 0;
let reviewListOffset = 0;
let reviewLoadedKey = null;

function reviewPath(id) {
  return "/api/v1/sessions/" + encodeURIComponent(id);
}

function setReviewLocation(id) {
  const url = reviewParams();
  if (id) url.searchParams.set("session", id);
  else url.searchParams.delete("session");
  history.pushState(null, "", url);
  void openReviewView(true);
}

async function openReviewView(force = false) {
  if (reviewBusy) return;
  const id = reviewParams().searchParams.get("session");
  const key = id || "list:" + reviewListOffset;
  if (!force && key === reviewLoadedKey) return;
  const ticket = ++reviewLoadVersion;
  reviewLoadedKey = key;
  reviewSession = null;
  $("review-list-button").hidden = !id;
  $("review-workspace").hidden = true;
  $("review-list").hidden = true;
  $("review-retry").hidden = true;
  $("review-title").textContent = "整期选卡";
  $("review-caption").textContent = id ? "正在打开口播会话" : "打开 Grokbot 创建的口播会话。";
  setStatus("review-status", "正在加载…");
  try {
    const data = await request(id ? reviewPath(id)
      : "/api/v1/sessions?limit=" + (reviewPageSize + 1) + "&offset=" + reviewListOffset);
    if (ticket !== reviewLoadVersion) return;
    if (id) {
      reviewSession = data;
      reviewSegmentPosition = Math.max(0, data.segments.findIndex((seg) => !seg.selected_card_uid));
      $("review-reason").value = "style_preference";
      $("review-session-only").checked = false;
      $("review-title").textContent = data.title;
      $("review-caption").textContent = data.session_id;
      $("review-workspace").hidden = false;
      renderReviewSession();
    } else {
      renderReviewList(data);
    }
    setStatus("review-status");
  } catch (error) {
    if (ticket !== reviewLoadVersion) return;
    reviewLoadedKey = null;
    setStatus("review-status", error.message, "error");
    $("review-retry").hidden = false;
  }
}

function renderReviewList(sessions) {
  const panel = $("review-list");
  panel.hidden = false;
  panel.replaceChildren();
  if (!sessions.length && !reviewListOffset) {
    panel.append(element("div", "empty", "暂无会话。请让 Grokbot 使用 create_review_session 提交整期口播段落。"));
    return;
  }
  const list = element("ul", "review-session-list");
  for (const session of sessions.slice(0, reviewPageSize)) {
    const item = element("li");
    const link = element("a", "", session.title);
    link.href = "/studio?session=" + encodeURIComponent(session.session_id);
    link.addEventListener("click", (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      setReviewLocation(session.session_id);
    });
    item.append(link, element("span", "pill" + (session.status === "finalized" ? " positive" : ""),
      session.status === "finalized" ? "已定稿" : session.selected_count + " / " + session.segment_count + " 段已选"));
    list.append(item);
  }
  panel.append(list);
  for (const [delta, label, visible] of [
    [-reviewPageSize, "上一页", reviewListOffset > 0],
    [reviewPageSize, "下一页", sessions.length > reviewPageSize],
  ]) {
    if (!visible) continue;
    const button = element("button", "button small", label);
    button.type = "button";
    button.addEventListener("click", () => {
      reviewListOffset += delta;
      void openReviewView(true);
    });
    panel.append(button);
  }
}

function reviewCardEntries(segment) {
  return segment.draft_card ? [...segment.candidates, segment.draft_card] : segment.candidates;
}

function reviewCardTitle(segment, uid) {
  return reviewCardEntries(segment).find(({ card }) => card.card_uid === uid)?.card.title || uid;
}

function renderReviewSidebar() {
  const list = $("review-segments");
  list.replaceChildren();
  const { segments } = reviewSession;
  segments.forEach((segment, position) => {
    const item = element("li");
    const button = element("button", "review-segment");
    const top = element("span", "review-segment-top");
    const picked = segment.selected_card_uid;
    button.type = "button";
    if (position === reviewSegmentPosition) button.setAttribute("aria-current", "step");
    top.append(
      element("strong", "", "第 " + (position + 1) + " 段"),
      element("span", picked ? "pill positive" : "pill", picked ? "已选" : "未选"),
    );
    button.append(top,
      element("span", "muted", reviewTimeRange(segment) + " · " + segment.discourse_tag),
      element("span", "review-line-preview", segment.asr_text),
    );
    if (picked) button.append(element("span", "review-card-label", reviewCardTitle(segment, picked)));
    button.addEventListener("click", () => showReviewSegment(position));
    item.append(button);
    list.append(item);
  });
  const count = segments.filter((segment) => segment.selected_card_uid).length;
  $("review-progress").max = segments.length;
  $("review-progress").value = count;
  $("review-progress-label").textContent = count + " / " + segments.length + " 段已定";
  $("review-finalize").disabled = reviewBusy || count !== segments.length;
}

function reviewTimeRange(segment) {
  return segment.start + "s – " + segment.end + "s";
}

function showReviewSegment(position) {
  if (!reviewSession?.segments[position]) return;
  reviewSegmentPosition = position;
  renderReviewSidebar();
  renderReviewSegment();
}

function renderReviewSegment() {
  const { segments, status } = reviewSession;
  const segment = segments[reviewSegmentPosition];
  $("review-segment-title").textContent = "第 " + (reviewSegmentPosition + 1) + " 段";
  $("review-segment-meta").textContent = reviewTimeRange(segment) + " · " + segment.discourse_tag;
  $("review-asr").textContent = segment.asr_text;
  $("review-hint").textContent = segment.discourse_hint ? "修辞意图 · " + segment.discourse_hint : "";
  $("review-relaxed").hidden = !segment.duration_filter_relaxed;
  $("review-next").disabled = reviewSegmentPosition === segments.length - 1;
  const used = new Map();
  for (const [i, previous] of segments.slice(0, reviewSegmentPosition).entries()) {
    if (previous.selected_card_uid) used.set(previous.selected_card_uid, i + 1);
  }
  const repeat = $("review-repeat");
  repeat.hidden = !used.size;
  repeat.textContent = used.size ? "已同步前序 " + used.size + " 张已选卡，重复候选会在卡面上提示。" : "";
  renderCandidateGrid($("review-cards"), reviewCardEntries(segment), (_card, candidate) => candidate,
    (candidate, _index, body, tile) => {
      const uid = candidate.card.card_uid;
      const badges = element("div", "tags");
      if (uid === segment.draft_card_uid) {
        badges.append(element("span", "pill", segment.draft_origin === "grokbot" ? "Grokbot 初选" : "默认初选 #1"));
      }
      if (used.has(uid)) badges.append(element("span", "pill review-repeat-badge", "前序第 " + used.get(uid) + " 段已选"));
      if (badges.childElementCount) body.prepend(badges);
      tile.dataset.reviewUid = uid;
      if (status === "draft") {
        const select = element("button", "button replace-button review-pick");
        select.type = "button";
        select.addEventListener("click", () => void persistReviewChoice(segment, uid));
        body.append(select);
      }
    });
  paintReviewChoices();
}

function paintReviewChoices() {
  const segment = reviewSession.segments[reviewSegmentPosition];
  const picked = segment.selected_card_uid;
  const notes = segment.adaptationNotes ??= new Map();
  const adaptation = $("review-adaptation-note");
  const finalChoice = reviewSession.final_selection.find(item => item.segment_index === segment.segment_index);
  adaptation.value = finalChoice?.adaptation_note ?? notes.get(picked) ?? "";
  adaptation.disabled = !picked || reviewBusy;
  adaptation.readOnly = reviewSession.status === "finalized";
  adaptation.oninput = () => { if (picked) notes.set(picked, adaptation.value); };
  for (const tile of $("review-cards").querySelectorAll("[data-review-uid]")) {
    const selected = picked === tile.dataset.reviewUid;
    tile.classList.toggle("review-selected", selected);
    const select = tile.querySelector(".review-pick");
    if (!select) continue;
    select.classList.toggle("primary", !selected);
    select.textContent = selected ? "已选为本段动效" : "选为本段动效";
    select.setAttribute("aria-pressed", String(selected));
    select.disabled = reviewBusy;
  }
}

async function persistReviewChoice(segment, uid) {
  if (reviewBusy || uid === segment.selected_card_uid) return;
  reviewBusy = true;
  paintReviewChoices();
  renderReviewSidebar();
  const session = reviewSession;
  setStatus("review-status", "正在保存本段选卡…");
  let reload = false;
  try {
    const saved = await request(reviewPath(session.session_id), {
      segment_index: segment.segment_index,
      selected_card_uid: uid,
    }, true, "PATCH");
    segment.selected_card_uid = saved.selected_card_uid;
    setStatus("review-status", "本段选卡已保存。", "success");
  } catch (error) {
    reload = error.status === 409;
    setStatus("review-status", error.message, "error");
  } finally {
    reviewBusy = false;
    if (reload) {
      await openReviewView(true);
    } else {
      renderReviewSidebar();
      // If the reviewer already moved forward, refresh that segment's repeat hints.
      if (session.segments[reviewSegmentPosition] !== segment) renderReviewSegment();
      else paintReviewChoices();
    }
  }
}

function renderReviewSession() {
  const finalized = reviewSession.status === "finalized";
  $("review-finalize-form").hidden = finalized;
  $("review-copy").hidden = !finalized;
  $("review-summary").hidden = !finalized;
  $("review-list-button").disabled = reviewBusy;
  if (finalized) renderReviewSummary();
  showReviewSegment(reviewSegmentPosition);
}

function renderReviewSummary() {
  const panel = $("review-summary");
  const feedback = reviewSession.feedback;
  panel.replaceChildren(element("h2", "", "整期已定稿"));
  if (!feedback) return;
  panel.append(element("p", "muted", "保留 " + feedback.kept_count + " 张 · 换卡 " + feedback.replaced_count + " 张"));
  if (feedback.session_only) {
    panel.append(element("p", "muted", "仅本期。长期 Bandit 权重和错题记忆保持原值。"));
    return;
  }
  const rows = feedback.actions.map((action) => [
    "第 " + (action.draft_index + 1) + " 段",
    action.draft_card_uid,
    action.final_card_uid || "—",
    action.delta_beta ? "+" + action.delta_beta : "—",
    action.delta_alpha ? "+" + action.delta_alpha : "—",
    action.memory_id || "—",
  ]);
  const details = element("details", "review-feedback-details");
  details.append(element("summary", "", "Bandit 更新 · 新增 " + feedback.created_memory_ids.length + " 条错题记忆"),
    dataTable(["段落", "初选卡", "定稿卡", "初选 β", "定稿 α", "错题记忆 ID"], rows));
  panel.append(details);
}

async function finalizeReview(event) {
  event.preventDefault();
  const session = reviewSession;
  if (reviewBusy || session.status !== "draft" || session.segments.some((seg) => !seg.selected_card_uid)) return;
  reviewBusy = true;
  $("review-list-button").disabled = true;
  $("review-reason").disabled = true;
  $("review-session-only").disabled = true;
  paintReviewChoices();
  renderReviewSidebar();
  setStatus("review-status", "正在保存定稿并处理反馈…");
  try {
    reviewSession = await request(reviewPath(session.session_id) + "/finalize", {
      selections: session.segments.map((segment) => ({
        segment_index: segment.segment_index,
        final_card_uid: segment.selected_card_uid,
      adaptation_note: segment.adaptationNotes?.get(segment.selected_card_uid)?.trim() ?? "",
      })),
      edit_reason: $("review-reason").value,
      session_only: $("review-session-only").checked,
    });
    setStatus("review-status", "Grokbot 已可读取本期定稿。", "success");
  } catch (error) {
    setStatus("review-status", error.message, "error");
    if (error.status === 409) $("review-retry").hidden = false;
  } finally {
    reviewBusy = false;
    $("review-reason").disabled = false;
    $("review-session-only").disabled = false;
    renderReviewSession();
  }
}

async function copyReviewJson() {
  const { session_id, title, status, final_selection } = reviewSession;
  const json = JSON.stringify({ session_id, title, status, final_selection }, null, 2);
  try {
    await navigator.clipboard.writeText(json);
    setStatus("review-status", "已复制定稿 JSON。", "success");
  } catch {
    let text = $("review-copy-fallback");
    if (!text) {
      text = element("textarea", "json-editor");
      text.id = "review-copy-fallback";
      text.readOnly = true;
      text.rows = 6;
      text.setAttribute("aria-label", "定稿 JSON");
      $("review-summary").append(text);
    }
    text.value = json;
    text.select();
    setStatus("review-status", "浏览器未允许写入剪贴板。定稿 JSON 已选中，可按 Ctrl+C 复制。");
  }
}

$("review-list-button").addEventListener("click", () => {
  if (!reviewBusy) setReviewLocation(null);
});
$("review-retry").addEventListener("click", () => void openReviewView(true));
$("review-next").addEventListener("click", () => showReviewSegment(reviewSegmentPosition + 1));
$("review-finalize-form").addEventListener("submit", finalizeReview);
$("review-copy").addEventListener("click", copyReviewJson);
window.addEventListener("popstate", () => showView("review"));
if (reviewParams().searchParams.has("session")) showView("review");
