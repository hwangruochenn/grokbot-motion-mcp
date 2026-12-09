import json
from perihelion.config import get_settings
from perihelion.ingest import create_embedder
from perihelion.schemas import AsrSegment, PlannedBeat, PlannedCard
from perihelion.store import PerihelionStore
from perihelion.verifier import SubBeatVerifier

cfg = get_settings()
embedder = create_embedder(cfg)
store = PerihelionStore(db_path=cfg.db_path, embed_dim=embedder.dim)
verifier = SubBeatVerifier(store=store)

asr = [
    AsrSegment(start=0.0, end=2.1, text="我敢说你搭个人知识库搭到第三周"),
    AsrSegment(start=2.1, end=4.0, text="一定会撞上一堵隐形墙"),
    AsrSegment(start=4.0, end=6.2, text="让 AI 真正读懂你的本地混合资料"),
    AsrSegment(start=6.2, end=8.9, text="现在大模型总结单篇 PDF 已经很准了"),
    AsrSegment(start=8.9, end=11.1, text="可你每天真正要查的活"),
    AsrSegment(start=11.1, end=15.0, text="跨表格对口径、翻聊天记录、找旧截图它全够不着"),
    AsrSegment(start=15.0, end=18.2, text="市面上那四五套知识库工具我都测了一圈"),
    AsrSegment(start=18.2, end=22.8, text="Obsidian、Notion、ima、NotebookLM 比下来，主力底座我最后只留了一个"),
    AsrSegment(start=22.8, end=26.5, text="要让这套系统稳定运转，其实是由五个部件拼进同一个闭环里的"),
    AsrSegment(start=26.5, end=31.8, text="采集入口、双路索引、重排路由、硬校验器、还有导出反馈缺一不可"),
    AsrSegment(start=31.8, end=36.0, text="少装任何一块，它都只是一个静态文件夹"),
]

draft = [
    PlannedCard(
        card_uid="FredTalk:a342b855:talk-01",
        discourse_tag="hook",
        start=0.0,
        end=6.2,
        materials=[
            "知识库搭建相关界面：第三周进度、隐形墙示意、本地混合资料缩略图",
            "两类象征图标：隐形墙 / 让 AI 读懂本地资料",
        ],
        beats=[
            PlannedBeat(cue="别再跟 AI 说", trigger_sec=0.0),
            PlannedBeat(cue="让它扮演角色", trigger_sec=0.5),
            PlannedBeat(cue="扮演某个角色", trigger_sec=2.1),
            PlannedBeat(cue="分享两个方法", trigger_sec=4.0),
            PlannedBeat(cue="提高沟通效率", trigger_sec=5.5),
        ],
    ),
    PlannedCard(
        card_uid="FredTalk:9bbe237e:request-to-checklist",
        discourse_tag="pain",
        start=6.2,
        end=15.0,
        materials=[
            "单篇 PDF 总结能力示意 + 跨表格对口径、翻聊天记录、找旧截图三项任务工作台状态",
        ],
        beats=[
            PlannedBeat(cue="以往要在多个文件寻找", trigger_sec=6.2),
            PlannedBeat(cue="现在点开就能看", trigger_sec=8.9),
            PlannedBeat(cue="查看进度", trigger_sec=10.2),
            PlannedBeat(cue="逐项了解", trigger_sec=11.1),
            PlannedBeat(cue="比如方案做得好不好", trigger_sec=12.2),
            PlannedBeat(cue="读完确认", trigger_sec=13.4),
            PlannedBeat(cue="展示确认结果", trigger_sec=14.5),
        ],
    ),
    PlannedCard(
        card_uid="FredTalk:01f1ee17:model_alternatives",
        discourse_tag="selection",
        start=15.0,
        end=22.8,
        materials=[
            "四五套知识库工具相关界面示例（测了一圈）",
            "四个候选标签 Obsidian / Notion / ima / NotebookLM，共同目标为「主力底座」（口播未点名胜出具体品牌）",
        ],
        beats=[
            PlannedBeat(cue="举模型产生多样作品", trigger_sec=15.0),
            PlannedBeat(cue="点明原因", trigger_sec=18.2),
            PlannedBeat(cue="说明原方案未必可用", trigger_sec=19.3),
            PlannedBeat(cue="列举其他可用选项", trigger_sec=20.5),
            PlannedBeat(cue="说明仍然要实现同种成果", trigger_sec=21.8),
        ],
    ),
    PlannedCard(
        card_uid="柱子哥TzFilm:8bc17010:service_loop",
        discourse_tag="composition",
        start=22.8,
        end=31.8,
        materials=[
            "个人知识库闭环示意：采集入口、双路索引、重排路由、硬校验器、导出反馈五部件",
        ],
        beats=[
            PlannedBeat(cue="把两个角色结合", trigger_sec=22.8),
            PlannedBeat(cue="持续积累资料", trigger_sec=24.5),
            PlannedBeat(cue="另一位处理客户", trigger_sec=26.5),
            PlannedBeat(cue="客户提出问题", trigger_sec=27.5),
            PlannedBeat(cue="给出更深入的了解", trigger_sec=28.5),
            PlannedBeat(cue="反馈服务结果", trigger_sec=29.6),
            PlannedBeat(cue="体验持续更新的记忆", trigger_sec=30.9),
        ],
    ),
    PlannedCard(
        card_uid="FredTalk:9bbe237e:persistent-not-once",
        discourse_tag="summary",
        start=31.8,
        end=36.0,
        materials=[
            "深色结论窗两行对照：「少装任何一块」/「它都只是一个静态文件夹」（无 CTA）",
        ],
        beats=[
            PlannedBeat(cue="指出产品特别之处", trigger_sec=31.8),
            PlannedBeat(cue="持续带教", trigger_sec=33.0),
            PlannedBeat(cue="不只是一次性的文档整理", trigger_sec=34.2),
        ],
    ),
]

result = verifier.verify(draft, asr, video_duration_sec=36.0)
print(json.dumps(result.model_dump(), ensure_ascii=False, indent=2))

# save draft payload
payload = [c.model_dump() for c in draft]
json.dump(
    {"draft_cards": payload, "verify": result.model_dump()},
    open(r"E:\aphelion\perihelion\demo_outputs\rerun_verify_out.json", "w", encoding="utf-8"),
    ensure_ascii=False,
    indent=2,
)
