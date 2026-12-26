"""Per-request directory. Only resolved, in-scope rules are reachable."""

import json
from typing import ClassVar


class MemoryIndex:
    spec: ClassVar[dict] = {
        "type": "function",
        "name": "read_memory",
        "description": "Read selected preference bodies by handle from this request's memory_index.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["ids"],
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 32}
            },
        },
    }
    policy = (
        "以下读取要求仅适用于索引条目，已提供正文的核心偏好直接参考。"
        "先按 memory_index 中的用途及适用段/镜头选择，再调用 read_memory({ids:[...]}) "
        "批量取正文。必须读过正文且符合条件与例外才能采用。索引只供查找。当前要求优先。"
    )

    def __init__(self, mapping):
        self.rows = {}
        self.directory = {}
        self.reads = []
        keys = {}
        for sid, rows in mapping.items():
            for row in rows:
                key = (row["id"], row["version"], row["target"])
                handle = keys.setdefault(key, f"M{len(keys) + 1}")
                self.rows[handle] = row
                label = row.get("condition") or row.get("problem") or str(row["desired"])[:24]
                entry = self.directory.setdefault(
                    handle,
                    {
                        "hint": label[:48],
                        "target": row["target"],
                        "topics": row.get("topics", []),
                        "for": [],
                    },
                )
                entry["for"].append(sid)

    def snapshot(self, contexts):
        from .memory import rule_key, token

        fetched = {rule_key(self.rows[i]) for call in self.reads for i in call["ids"]}
        result = {}
        for sid, info in contexts.items():
            view = {k: v for k, v in info.items() if k != "digest"}
            view["effective"] = [
                r for r in info["effective"] if r.get("tier") == "core" or rule_key(r) in fetched
            ]
            view["skipped"] = info["skipped"] + [
                dict(r, reason="unread")
                for r in info["effective"]
                if r.get("tier") != "core" and rule_key(r) not in fetched
            ]
            view["digest"] = token(view)
            result[sid] = view
        return result

    def respond(self, params):
        args = params.get("arguments")
        ids = args.get("ids") if isinstance(args, dict) else None
        ok = (
            params.get("tool") == "read_memory"
            and not params.get("namespace")
            and isinstance(ids, list)
            and 0 < len(ids) <= 32
            and all(isinstance(i, str) and i in self.rows for i in ids)
        )
        text = "Unknown memory handle or invalid request"
        if ok:
            text = json.dumps(
                {i: self.rows[i] for i in ids}, ensure_ascii=False, separators=(",", ":")
            )
            self.reads.append({"ids": list(dict.fromkeys(ids)), "bytes": len(text.encode())})
        return {"success": ok, "contentItems": [{"type": "inputText", "text": text}]}
