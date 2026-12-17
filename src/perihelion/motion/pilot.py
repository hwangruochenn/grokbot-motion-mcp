"""Replay the saved 100-card single-channel pilot. No live M3/M4 claims."""

import json

import numpy as np

from perihelion.projects.alignment import Subtitle

from .examples import reference
from .schemas import Context, Phase

# Hand timed subtitles, manually reviewed entities. No audio in this old trial.
CASES = {
    "q04": (
        "台灯选择",
        ["最亮", "最便宜", "可调色温"],
        "e3",
        [
            ("三款台灯我都试过。", 1700),
            ("第一款最亮，第二款最便宜，第三款可以调色温。", 6300),
            ("晚上看书，我选第三款。", 8800),
        ],
        (1700, 7650),
    ),
    "q05": (
        "学习方式",
        ["线下班", "网课"],
        "e1",
        [
            ("周末想学点新东西，有两个选择：线下班和网课。", 4400),
            ("线下班有人带着，网课随时能看。", 7600),
            ("我自律一般，所以选线下班。", 10600),
        ],
        (3000, 9470),
    ),
    "q10": (
        "简历结构",
        ["基本信息", "工作经历", "项目成果"],
        None,
        [
            ("一份完整的简历，其实就三部分：", 3000),
            ("基本信息、工作经历和项目成果。", 6300),
            ("三部分各管一件事，少了哪一块都不完整。", 10300),
        ],
        (3000, 6300),
    ),
}


def replay(cfg, root):
    queries = json.loads(
        (root / "perihelion-reviewed-queries-15.json").read_text(encoding="utf-8-sig")
    )
    with np.load(root / "text-embedding-v4-15-query-hints.npz", allow_pickle=False) as z:
        for key, (title, labels, focus, lines, times) in CASES.items():
            row = list(z["query_ids"]).index(key)
            query = next(q for q in queries if q["query_id"] == key)
            if "".join(t for t, _ in lines) != query["asr_text"]:
                raise ValueError("评测口播已变化")
            refs = {}
            notes = ["旧单路向量试验，当前库按 UID 回查。人工字幕和时间。"]
            for i, uid in enumerate(z["top20_card_uids"][row, :3], 1):
                try:
                    refs[f"R{i}"] = reference(cfg, str(uid))
                except ValueError:
                    notes.append("缺失或变更 " + str(uid))
            phases = []
            start = 0
            for j, (text, end) in enumerate(lines):
                line = Subtitle(id=f"s{j}", start_ms=start, end_ms=end, text=text)
                start = end
                if times[0] < end and not phases:
                    phases.append(
                        Phase(
                            id="B1",
                            line=line,
                            at_ms=times[0],
                            quote=text,
                            goal="列举同级候选",
                            overview=True,
                        )
                    )
                elif times[1] < end:
                    phases.append(
                        Phase(
                            id="B2",
                            line=line,
                            at_ms=times[1],
                            quote=text,
                            goal="强调选择" if focus else "保留全部",
                            focus=focus,
                            overview=not focus,
                        )
                    )
            yield Context(
                key=key,
                title=title,
                project_id="demo",
                source_revision=0,
                intent_run_id=0,
                base_kind="background",
                start_ms=0,
                end_ms=start,
                phases=phases,
                refs=refs,
                notes=notes,
                summary={"label": title, "subtitles": lines, "hint": query["discourse_hint"]},
                entities={f"e{i + 1}": name for i, name in enumerate(labels)},
            )
