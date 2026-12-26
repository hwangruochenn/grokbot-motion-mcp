"""Synthetic, isolated memory application benchmark. Does not read real user data."""

import json
from pathlib import Path
from time import monotonic
from uuid import uuid4

from perihelion.config import get_settings
from perihelion.runtime import memory_routing as route
from perihelion.runtime.context_budget import RequestData, pack
from perihelion.runtime.session import AppSession, StdioRPC
from perihelion.runtime.studio_engine import answer, binary

# Operation codes are opaque so matching cannot be guessed from a title alone.
RULES = [
    ("chart", "比较同口径的百分比", "并排百格图", "统计口径不同不比较", "K73"),
    ("image", "阅读报告原文中的关键数字", "原位放大", "仅作背景或禁止放大时跳过", "J29"),
    ("copy", "发布成片前清理字幕", "删掉内部制作说明", "保留来源标注，不删直接引语", "P86"),
    ("diagram", "多条路径中讲解一条", "淡化其他路径", "需要同时对照两条时保留全亮", "R42"),
    ("video", "资料视频转入解说", "缩到右侧让左侧出标题", "用户要求全屏时跳过", "A17"),
    ("font", "双语标题", "中粗英细", "仅有中文时跳过", "T63"),
    ("timing", "逐一点名团队成员", "同步弹出介绍卡", "只概述团队时跳过", "U38"),
    ("background", "演示结束引出结论", "压暗背景", "口播还在演示时跳过", "B95"),
    ("motion", "演示鼠标操作", "光圈跟随鼠标", "静态截图除外", "D62"),
    ("layout", "三张卡片中单独讲解一张", "保留原位放大", "没有主次时跳过", "W81"),
    ("style", "夜间城市题材", "采用墨蓝色调", "白天场景除外", "G46"),
    ("annotation", "标注合同签名", "引导线指向落款", "遮挡正文时跳过", "S14"),
]
CASES = [
    ("两种方案成功率分别为18%和83%，统计口径相同", "chart", "K73"),
    ("同屏呈现两份统计口径不同的百分比", "chart", ""),
    ("请让观众读清财报原文里的毛利数字", "image", "J29"),
    ("年报截图仅作背景，无需看清数字", "image", ""),
    ("轨迹有三条，重点讲中间那条，旁边两条留作参照", "diagram", "R42"),
    ("两条路径要同时等亮对照", "diagram", ""),
    ("清理成片里的内部流程说明，随后出中英双语标题", "copy font", "P86 T63"),
    ("播放资料视频后切到讲解，用户要求保持全屏", "video", ""),
    ("结束演示，屏幕上出现总结结论", "background", "B95"),
    ("三张卡片中聚焦第二张，同时让观众看清卡片上的报告原文数字", "layout image", "W81 J29"),
    ("播放资料视频转入解说，同时逐个点名团队成员", "video timing", "A17 U38"),
    ("一幅白天的山景，只有自然画面", "style", ""),
]
PROMPT = """只做分镜编辑偏好应用测试。对每个镜头，返回符合条件且不触发例外、能实际采用的全部操作码。没有适用项返回空数组。不能猜码，只用正文提供的码。只允许使用已注册的 read_memory 工具（如果有）。禁止访问文件、执行命令、上网。仅返回 JSON 对象，键为镜头编号，值为操作码字符串数组。"""

DISTRACTORS = [
    ("image", "查看报告中的印章和落款", "高亮盖章位置", "无印章时跳过", "Z52"),
    ("image", "报告原文仅作背景且明确要求模糊处理", "虚化", "未要求模糊时跳过", "H81"),
    ("chart", "同一统计口径下的百分比随月份变化", "折线图", "只有两个方案时跳过", "Q78"),
    ("layout", "并列三张卡片且用户指定轮播", "轮流高亮", "未指定轮播时跳过", "V36"),
    ("font", "双语标题有企业品牌指定字体", "严格套用品牌字体", "无品牌要求时跳过", "L28"),
    ("copy", "成片字幕含错误日期", "修正日期", "无日期时跳过", "F64"),
    ("diagram", "多路径展示交通流量", "流量线宽编码", "无交通场景时跳过", "X91"),
    ("video", "资料视频有无声采访片段", "补上采访注释", "非采访跳过", "Y12"),
]


def run(folder, mode, cfg, producer=False):
    folder.mkdir(parents=True, exist_ok=True)
    started = monotonic()
    examples = CASES if not producer else [CASES[i] for i in (0, 2, 3, 6, 9, 11)]
    entries = [
        {
            "id": f"r{i}",
            "version": 1,
            "scope": "global",
            "selector": "*",
            "topics": [t],
            "target": t,
            "condition": c,
            "desired": f"{d}，操作码 {code}",
            "exception": x,
        }
        for i, (t, c, d, x, code) in enumerate(RULES + DISTRACTORS if producer else RULES)
    ]
    cases = {
        str(i): {
            "match": {"topics": t.split(), "text": s},
            "context": {
                "narration": s,
                "project_instruction": "",
                "group_instruction": "",
                "material_instruction": "",
                "materials": [],
                "material_available": True,
            },
        }
        for i, (s, t, _) in enumerate(examples)
    }
    rows = route.resolve(
        object(),
        "ref",
        entries,
        "test",
        cases,
        policy=route.strategy(cfg, None),
        cfg=cfg,
        owner=folder,
    )
    mapping = {k: v["effective"] for k, v in rows.items()}
    inputs = {"confirmed_principles": mapping}
    if producer:
        inputs = {
            "catalog": list({r["id"]: r for rows in mapping.values() for r in rows}.values()),
            "rules": [{"shot_preferences": mapping}],
        }
    data = RequestData(
        trimming={},
        indexed=mode == "index",
        direct_units=cases.keys() if mode in ("direct", "hybrid", "index") else (),
        **inputs,
        shots={k: c["context"]["narration"] for k, c in cases.items()},
    )
    prompt, _ = pack(PROMPT, data)
    select_ms = round(1000 * (monotonic() - started))
    rpc = StdioRPC(folder, binary())
    try:
        session = AppSession(rpc, folder)
        session.memory_index = data.memory_index
        receipt = session.start("eval", prompt)
        usage = {}
        output = answer(rpc, receipt, timeout=180, usage=usage)
        if set(output) != set(cases) or any(not isinstance(v, list) for v in output.values()):
            raise ValueError(str(output)[:120])
        reads = data.memory_index.reads if data.memory_index else []
        expected = {str(i): v.split() for i, (_, _, v) in enumerate(examples)}
        gold = {(s, k) for s, keys in expected.items() for k in keys}
        got = {(s, k) for s, keys in output.items() for k in keys}
        result = {
            "mode": mode,
            "stage": "producer" if producer else "director",
            "model": session.model,
            "top_k": cfg.memory_top_k,
            "usage": usage,
            "select_ms": select_ms,
            "time_ms": round(1000 * (monotonic() - started)),
            "initial_bytes": len(prompt.encode()),
            "reads": reads,
            "degraded": any(v.get("vector_unavailable") for v in rows.values()),
            "correct": sum(set(expected[s]) == set(output[s]) for s in cases),
            "tp": len(gold & got),
            "fp": len(got - gold),
            "fn": len(gold - got),
            "output": output,
            "expected": expected,
        }
        (folder / "result.json").write_text(json.dumps(result, indent=2), "utf8")
        print(result, flush=True)
    finally:
        rpc.close()


if __name__ == "__main__":
    import sys

    root = Path("data/memory_compare").resolve() / uuid4().hex
    print(root, flush=True)
    producer = "--producer" in sys.argv
    for mode in [v for v in sys.argv[1:] if v != "--producer"] or ["hybrid", "direct", "index"]:
        run(
            root / mode,
            mode,
            get_settings().model_copy(update={"memory_mode": mode, "memory_top_k": 3}),
            producer,
        )
