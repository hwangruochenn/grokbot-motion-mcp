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

segments = [
  {
    "name": "hook",
    "tag": "hook",
    "hint": "先指向观众熟悉的搭建阶段（第三周），再预告会撞上一堵隐形墙，最后揭开真正任务：让 AI 读懂本地混合资料",
    "duration": 6.2,
    "asr": [
      {"start": 0.0, "end": 2.1, "text": "我敢说你搭个人知识库搭到第三周"},
      {"start": 2.1, "end": 4.0, "text": "一定会撞上一堵隐形墙"},
      {"start": 4.0, "end": 6.2, "text": "让 AI 真正读懂你的本地混合资料"},
    ],
  },
  {
    "name": "pain",
    "tag": "pain",
    "hint": "先肯定单篇 PDF 总结已经很准，随后话锋转向每天真正要查的活：跨表格对口径、翻聊天记录、找旧截图，全部够不着",
    "duration": 8.8,
    "asr": [
      {"start": 6.2, "end": 8.9, "text": "现在大模型总结单篇 PDF 已经很准了"},
      {"start": 8.9, "end": 11.1, "text": "可你每天真正要查的活"},
      {"start": 11.1, "end": 15.0, "text": "跨表格对口径、翻聊天记录、找旧截图它全够不着"},
    ],
  },
  {
    "name": "selection",
    "tag": "selection",
    "hint": "先说测了市面上四五套知识库工具，再点名四个候选并淘汰到只留一个主力底座",
    "duration": 7.8,
    "asr": [
      {"start": 15.0, "end": 18.2, "text": "市面上那四五套知识库工具我都测了一圈"},
      {"start": 18.2, "end": 22.8, "text": "Obsidian、Notion、ima、NotebookLM 比下来，主力底座我最后只留了一个"},
    ],
  },
  {
    "name": "composition",
    "tag": "composition",
    "hint": "交代五个部件拼进同一个闭环，再连续列举：采集入口、双路索引、重排路由、硬校验器、导出反馈，缺一不可",
    "duration": 9.0,
    "asr": [
      {"start": 22.8, "end": 26.5, "text": "要让这套系统稳定运转，其实是由五个部件拼进同一个闭环里的"},
      {"start": 26.5, "end": 31.8, "text": "采集入口、双路索引、重排路由、硬校验器、还有导出反馈缺一不可"},
    ],
  },
  {
    "name": "summary",
    "tag": "summary",
    "hint": "用一句金句收束：少装任何一块，它都只是一个静态文件夹；没有试用号召或 CTA",
    "duration": 4.2,
    "asr": [
      {"start": 31.8, "end": 36.0, "text": "少装任何一块，它都只是一个静态文件夹"},
    ],
  },
]

used = []
out = {}
for seg in segments:
    query = RouteQuery(
        asr_segments=[AsrSegment(**a) for a in seg["asr"]],
        asr_text="",
        discourse_hint=seg["hint"],
        discourse_tag=seg["tag"],
        duration_sec=seg["duration"],
        used_card_ids=list(used),
        final_top_k=5,
    )
    hits = router.route(query, explore=False)
    cands = [McpCandidateSummary.from_candidate(h).model_dump() for h in hits]
    out[seg["name"]] = {"discourse_tag": seg["tag"], "count": len(cands), "candidates": cands}
    # provisional pick: rank1 for chaining used ids for subsequent searches (will refine after review)
    if cands:
        used.append(cands[0]["card_uid"])
        out[seg["name"]]["provisional_used_pick"] = cands[0]["card_uid"]

# also run contrast search for pain span with used from hook only
hook_uid = out.get("hook", {}).get("provisional_used_pick")
pain_used = [hook_uid] if hook_uid else []
pain_seg = segments[1]
query = RouteQuery(
    asr_segments=[AsrSegment(**a) for a in pain_seg["asr"]],
    asr_text="",
    discourse_hint=pain_seg["hint"],
    discourse_tag="contrast",
    duration_sec=pain_seg["duration"],
    used_card_ids=pain_used,
    final_top_k=5,
)
hits = router.route(query, explore=False)
out["pain_contrast"] = {
    "discourse_tag": "contrast",
    "count": len(hits),
    "candidates": [McpCandidateSummary.from_candidate(h).model_dump() for h in hits],
}

path = r"E:\aphelion\perihelion\demo_outputs\rerun_search_raw.json"
with open(path, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)
print(path)
print("cards", store.count_cards())
print("used_chain", used)
for name, block in out.items():
    print("\n===", name, "tag=", block["discourse_tag"], "count=", block["count"])
    for i, c in enumerate(block["candidates"], 1):
        print(f"{i}. {c['card_uid']} final={c['final_score']} semantic={c['semantic_score']} bandit={c['bandit_theta']} recency={c['recency_penalty']} dur={c['duration']} mats={c['required_material_count']} title={c['title']}")
