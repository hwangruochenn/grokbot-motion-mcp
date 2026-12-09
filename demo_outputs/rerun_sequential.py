import json
from perihelion.config import get_settings
from perihelion.ingest import create_embedder
from perihelion.router import HybridRouter, RouteQuery
from perihelion.schemas import AsrSegment
from perihelion.store import PerihelionStore
from perihelion.mcp_server import McpCandidateSummary

cfg = get_settings()
embedder = create_embedder(cfg)
store = PerihelionStore(db_path=cfg.db_path, embed_dim=embedder.dim)
router = HybridRouter(store=store, embedder=embedder)

def search(tag, hint, duration, asr, used, top_k=5):
    q = RouteQuery(
        asr_segments=[AsrSegment(**a) for a in asr],
        discourse_hint=hint,
        discourse_tag=tag,
        duration_sec=duration,
        used_card_ids=used,
        final_top_k=top_k,
    )
    hits = router.route(q, explore=False)
    return [McpCandidateSummary.from_candidate(h).model_dump() for h in hits]

classic_ids = {
    "hook": "FredTalk:28593e54:hook",
    "pain": "FredTalk:28593e54:pain",
    "selection": "FredTalk:28593e54:A",
    "composition": "FredTalk:28593e54:parts",
    "summary": "FredTalk:28593e54:ending",
}

def find_rank(cands, uid):
    for i, c in enumerate(cands, 1):
        if c["card_uid"] == uid:
            return i, c
    return None, None

# Wide searches for classic pack visibility
wide_notes = {}
specs = {
    "hook": (
        "hook",
        "先指向观众熟悉的搭建阶段（第三周），再预告会撞上一堵隐形墙，最后揭开真正任务：让 AI 读懂本地混合资料",
        6.2,
        [
            {"start": 0.0, "end": 2.1, "text": "我敢说你搭个人知识库搭到第三周"},
            {"start": 2.1, "end": 4.0, "text": "一定会撞上一堵隐形墙"},
            {"start": 4.0, "end": 6.2, "text": "让 AI 真正读懂你的本地混合资料"},
        ],
    ),
    "pain": (
        "pain",
        "先肯定单篇 PDF 总结已经很准，随后话锋转向每天真正要查的活：跨表格对口径、翻聊天记录、找旧截图，全部够不着",
        8.8,
        [
            {"start": 6.2, "end": 8.9, "text": "现在大模型总结单篇 PDF 已经很准了"},
            {"start": 8.9, "end": 11.1, "text": "可你每天真正要查的活"},
            {"start": 11.1, "end": 15.0, "text": "跨表格对口径、翻聊天记录、找旧截图它全够不着"},
        ],
    ),
    "selection": (
        "selection",
        "先说测了市面上四五套知识库工具，再点名四个候选并淘汰到只留一个主力底座",
        7.8,
        [
            {"start": 15.0, "end": 18.2, "text": "市面上那四五套知识库工具我都测了一圈"},
            {"start": 18.2, "end": 22.8, "text": "Obsidian、Notion、ima、NotebookLM 比下来，主力底座我最后只留了一个"},
        ],
    ),
    "composition": (
        "composition",
        "交代五个部件拼进同一个闭环，再连续列举：采集入口、双路索引、重排路由、硬校验器、导出反馈，缺一不可",
        9.0,
        [
            {"start": 22.8, "end": 26.5, "text": "要让这套系统稳定运转，其实是由五个部件拼进同一个闭环里的"},
            {"start": 26.5, "end": 31.8, "text": "采集入口、双路索引、重排路由、硬校验器、还有导出反馈缺一不可"},
        ],
    ),
    "summary": (
        "summary",
        "用一句金句收束：少装任何一块，它都只是一个静态文件夹；没有试用号召或 CTA",
        4.2,
        [
            {"start": 31.8, "end": 36.0, "text": "少装任何一块，它都只是一个静态文件夹"},
        ],
    ),
}

for name, (tag, hint, dur, asr) in specs.items():
    wide = search(tag, hint, dur, asr, [], top_k=20)
    uid = classic_ids[name]
    rank, hit = find_rank(wide, uid)
    wide_notes[name] = {
        "classic_uid": uid,
        "rank_in_top20": rank,
        "classic_scores": None if hit is None else {
            "final_score": hit["final_score"],
            "semantic_score": hit["semantic_score"],
            "bandit_theta": hit["bandit_theta"],
            "recency_penalty": hit["recency_penalty"],
            "title": hit["title"],
            "duration": hit["duration"],
        },
        "top5": [(c["card_uid"], c["final_score"], c["semantic_score"]) for c in wide[:5]],
    }
    print(name, "classic_rank", rank, "scores", wide_notes[name]["classic_scores"])

used = []
results = {}
picks = {}

# HOOK
hook = search(*specs["hook"], used, top_k=5)
results["hook"] = {"tag": "hook", "candidates": hook}
picks["hook"] = "FredTalk:a342b855:talk-01"
assert any(c["card_uid"] == picks["hook"] for c in hook)
used.append(picks["hook"])

# PAIN + CONTRAST
pain = search(*specs["pain"], used, top_k=5)
pain_c = search("contrast", specs["pain"][1], specs["pain"][2], specs["pain"][3], used, top_k=5)
results["pain"] = {"tag": "pain", "candidates": pain}
results["pain_contrast"] = {"tag": "contrast", "candidates": pain_c}
picks["pain"] = "FredTalk:9bbe237e:request-to-checklist"
if not any(c["card_uid"] == picks["pain"] for c in pain + pain_c):
    picks["pain"] = pain[0]["card_uid"]
used.append(picks["pain"])

# SELECTION
sel = search(*specs["selection"], used, top_k=5)
results["selection"] = {"tag": "selection", "candidates": sel}
picks["selection"] = "FredTalk:01f1ee17:model_alternatives"
if not any(c["card_uid"] == picks["selection"] for c in sel):
    alt = "柱子哥TzFilm:17ff1e49:price_and_reliability"
    picks["selection"] = alt if any(c["card_uid"] == alt for c in sel) else sel[0]["card_uid"]
used.append(picks["selection"])

# COMPOSITION
comp = search(*specs["composition"], used, top_k=5)
results["composition"] = {"tag": "composition", "candidates": comp}
# Prefer closed-loop / incremental listing
for pref in [
    "柱子哥TzFilm:8bc17010:service_loop",
    "FredTalk:9bbe237e:incremental-progress",
    "FredTalk:e8bb2e22:ranking-and-rotation",
]:
    if any(c["card_uid"] == pref for c in comp):
        picks["composition"] = pref
        break
else:
    picks["composition"] = comp[0]["card_uid"]
used.append(picks["composition"])

# SUMMARY
summary = search(*specs["summary"], used, top_k=5)
results["summary"] = {"tag": "summary", "candidates": summary}
picks["summary"] = "FredTalk:9bbe237e:persistent-not-once"
if not any(c["card_uid"] == picks["summary"] for c in summary):
    # avoid picking pain card for summary if possible
    for c in summary:
        if not c["card_uid"].endswith(":pain"):
            picks["summary"] = c["card_uid"]
            break
    else:
        picks["summary"] = summary[0]["card_uid"]
used.append(picks["summary"])

out = {"picks": picks, "used_chain": used, "wide_notes": wide_notes, "results": results}
path = r"E:\aphelion\perihelion\demo_outputs\rerun_sequential.json"
json.dump(out, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("\nPICKS", json.dumps(picks, ensure_ascii=False, indent=2))
for name in ["hook", "pain", "pain_contrast", "selection", "composition", "summary"]:
    block = results[name]
    print(f"\n=== {name} tag={block['tag']} ===")
    for i, c in enumerate(block["candidates"], 1):
        mark = " <PICK>" if c["card_uid"] == picks.get(name if name != "pain_contrast" else "pain") else ""
        print(f"{i}. {c['card_uid']} final={c['final_score']} sem={c['semantic_score']} bandit={c['bandit_theta']} recency={c['recency_penalty']} dur={c['duration']} mats={c['required_material_count']} | {c['title']}{mark}")
        print(f"   cue: {c['cue_chain']}")
        if c.get("disambiguation_note"):
            print(f"   DISAMB: {c['disambiguation_note']}")
