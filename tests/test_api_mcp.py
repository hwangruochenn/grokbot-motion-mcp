"""Day 6 & Day 7 tests: FastAPI REST shell (`api.py`) + MCP Server shell (`mcp_server.py`)."""

from __future__ import annotations

import json
from asyncio import gather
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from perihelion.api import create_app
from perihelion.config import Settings
from perihelion.mcp_server import create_mcp_server
from perihelion.store import PerihelionStore

SAMPLE_PATH = Path(__file__).resolve().parents[1] / "data" / "samples" / "fredtalk_dsphere.json"
EXPECTED_DISCOURSE_TAGS = [
    "hook",
    "pain",
    "contrast",
    "selection",
    "composition",
    "steps",
    "demo",
    "summary",
    "general",
]


@pytest.fixture()
def test_settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=tmp_path / "dual_protocol.db",
        samples_dir=SAMPLE_PATH.parent,
        api_token="perihelion-test-secret",
        embed_dim=64,
    )


@pytest.fixture()
def auth_headers(test_settings: Settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {test_settings.api_token}"}


@pytest.fixture()
async def api_client(test_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """Run FastAPI lifespan + in-memory ASGI transport natively on the asyncio event loop."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client


# ======================================================================
# Day 6: FastAPI Lifespan, Bearer Auth & REST Endpoints
# ======================================================================


async def test_api_health_and_bearer_auth_guard(api_client: httpx.AsyncClient) -> None:
    """验收标准：/health 公开可探活且确认 WAL 开启；未带或带错 Token 访问 /api/v1/* 一律返回 401。"""
    health = await api_client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["journal_mode"] == "wal"
    assert body["total_cards"] == 0

    # 1. Missing Authorization header -> 401 (NOT 403)
    r_missing = await api_client.get("/api/v1/cards")
    assert r_missing.status_code == 401
    assert r_missing.headers.get("WWW-Authenticate") == "Bearer"

    # 2. Wrong Bearer token -> 401
    r_wrong = await api_client.post(
        "/api/v1/cards/search",
        headers={"Authorization": "Bearer wrong-token"},
        json={"discourse_hint": "痛点转折"},
    )
    assert r_wrong.status_code == 401


@pytest.mark.parametrize("token", ["", "   "])
async def test_unconfigured_api_token(test_settings: Settings, token: str) -> None:
    from perihelion.mcp_server import create_mcp_http_app

    assert Settings.model_fields["api_token"].default == ""
    settings = test_settings.model_copy(update={"api_token": token})
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/api/v1/cards")).status_code == 401
            response = await client.get("/api/v1/cards", headers={"Authorization": "Bearer test"})
            assert response.status_code == 503
    with pytest.raises(ValueError, match="non-empty API token"):
        create_mcp_http_app(create_mcp_server(settings), api_token=token)


async def test_api_idempotent_ingest_search_and_verify(
    api_client: httpx.AsyncClient,
    test_settings: Settings,
    auth_headers: dict[str, str],
) -> None:
    """验证 REST 接口全链路：幂等入库 -> 卡片查询 -> 混合检索 -> 时间轴硬校验。"""
    # 1. First ingest from samples_dir (19 cards inserted)
    r_ing1 = await api_client.post("/api/v1/cards/ingest", headers=auth_headers, json={})
    assert r_ing1.status_code == 200
    ing1 = r_ing1.json()
    assert ing1["inserted"] == 19
    assert ing1["skipped"] == 0
    assert ing1["total_cards"] == 19

    # 2. Second ingest is strictly idempotent (0 inserted, 19 skipped)
    r_ing2 = await api_client.post("/api/v1/cards/ingest", headers=auth_headers, json={})
    assert r_ing2.status_code == 200
    ing2 = r_ing2.json()
    assert ing2["inserted"] == 0
    assert ing2["skipped"] == 19

    # 3. Inline JSON pack ingest also works idempotently
    raw_pack = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    r_inline = await api_client.post(
        "/api/v1/cards/ingest",
        headers=auth_headers,
        json={"pack": raw_pack},
    )
    assert r_inline.status_code == 200
    assert r_inline.json()["skipped"] == 19

    # 4. Nonexistent input_path returns 404
    r_missing_path = await api_client.post(
        "/api/v1/cards/ingest",
        headers=auth_headers,
        json={"input_path": str(test_settings.db_path.parent / "no_such_file.json")},
    )
    assert r_missing_path.status_code == 404

    # 5. List cards & get single card by card_uid
    cards = (await api_client.get("/api/v1/cards", headers=auth_headers)).json()
    assert len(cards) == 19
    pain_card = next(c for c in cards if c["id"] == "pain")

    r_one = await api_client.get(f"/api/v1/cards/{pain_card['card_uid']}", headers=auth_headers)
    assert r_one.status_code == 200
    assert r_one.json()["id"] == "pain"

    r_not_found = await api_client.get("/api/v1/cards/FredTalk:0000:missing", headers=auth_headers)
    assert r_not_found.status_code == 404

    # 6. Search recalls `pain` with full white-box score breakdown
    r_search = await api_client.post(
        "/api/v1/cards/search",
        headers=auth_headers,
        json={
            "asr_text": "AI自动切气口已经很强了，可真正要干的找素材调色还是够不着",
            "discourse_hint": "先肯定已有能力，话锋转向真正的工作，右边补齐现实痛点",
            "discourse_tag": "pain",
            "final_top_k": 3,
            "explore": False,
        },
    )
    assert r_search.status_code == 200
    search_data = r_search.json()
    assert search_data["count"] == 3
    assert "pain" in [c["card"]["id"] for c in search_data["candidates"]]

    # Empty search & invalid discourse_tag both return 422
    assert (
        await api_client.post("/api/v1/cards/search", headers=auth_headers, json={})
    ).status_code == 422
    assert (
        await api_client.post(
            "/api/v1/cards/search",
            headers=auth_headers,
            json={"discourse_hint": "测试", "discourse_tag": "invented_tag"},
        )
    ).status_code == 422

    # 7. Verify plan endpoint catches violations and passes valid plan
    r_bad = await api_client.post(
        "/api/v1/plans/verify",
        headers=auth_headers,
        json={
            "draft_cards": [
                {
                    "card_uid": pain_card["card_uid"],
                    "discourse_tag": "pain",
                    "start": 0.0,
                    "end": 8.4,
                    "materials": ["只给1项不够"],
                    "beats": [{"cue": "开场", "trigger_sec": 0.2}],
                }
            ],
            "asr_segments": [{"start": 0.0, "end": 8.4, "text": "测试句子"}],
        },
    )
    assert r_bad.status_code == 200
    assert r_bad.json()["passed"] is False
    assert any(v["rule"] == "material_slots" for v in r_bad.json()["violations"])

    r_good = await api_client.post(
        "/api/v1/plans/verify",
        headers=auth_headers,
        json={
            "draft_cards": [
                {
                    "card_uid": pain_card["card_uid"],
                    "discourse_tag": "pain",
                    "start": 0.0,
                    "end": 8.4,
                    "materials": ["素材1", "素材2", "素材3", "素材4"],
                    "beats": [{"cue": "开场", "trigger_sec": 0.2}],
                }
            ],
            "asr_segments": [{"start": 0.0, "end": 8.4, "text": "测试句子"}],
        },
    )
    assert r_good.status_code == 200
    assert r_good.json()["passed"] is True
    assert r_good.json()["violations"] == []


# ======================================================================
# Day 7: MCPServer Schema Constraints, Self-Repair Loop & Shared WAL DB
# ======================================================================


def _extract_enum_from_property(schema: dict[str, Any], prop_name: str) -> list[str]:
    """Extract JSON Schema `enum` values whether inlined or placed under `$defs`."""
    prop = schema["properties"][prop_name]
    if "enum" in prop:
        return list(prop["enum"])
    if "$ref" in prop:
        ref_name = prop["$ref"].split("/")[-1]
        return list(schema["$defs"][ref_name]["enum"])
    raise AssertionError(f"Property {prop_name!r} has no enum in schema: {prop}")


async def test_mcp_tool_schemas_enforce_9_discourse_tag_buckets(test_settings: Settings) -> None:
    """Day 7 核心考点：Literal[...] 自动编译为 JSON Schema enum，从协议层阻止大模型乱造标签。"""
    server = create_mcp_server(test_settings, auto_seed=False)
    tools = {t.name: t for t in await server.list_tools()}

    assert set(tools) == {
        "search_motion_cards",
        "verify_choreography_plan",
        "get_motion_card",
        "record_export_feedback",
        "create_review_session",
        "get_review_session",
    }

    search_schema = tools["search_motion_cards"].input_schema
    enum_values = _extract_enum_from_property(search_schema, "discourse_tag")
    assert enum_values == EXPECTED_DISCOURSE_TAGS


async def test_dual_protocol_shared_wal_and_grokbot_self_repair_loop(
    api_client: httpx.AsyncClient,
    test_settings: Settings,
    auth_headers: dict[str, str],
) -> None:
    """端到端双协议联调验证：
    1. Overlay Studio 侧通过 FastAPI `/api/v1/cards/ingest` 写入卡片；
    2. Grokbot 侧通过 MCPServer 同一 SQLite WAL 库检索 `search_motion_cards`；
    3. Grokbot 提交半句切点的脏草案 -> `verify_choreography_plan` 拦截并给出修复秒数 -> 修正后复检通过！
    """
    # Step 1: Ingest via FastAPI HTTP shell
    resp = await api_client.post("/api/v1/cards/ingest", headers=auth_headers, json={})
    assert resp.status_code == 200
    assert resp.json()["total_cards"] == 19

    # Step 2: Connect MCPServer to the exact same SQLite WAL database
    mcp_srv = create_mcp_server(test_settings, auto_seed=False)

    search_call = await mcp_srv.call_tool(
        "search_motion_cards",
        {
            "asr_text": "AI写代码改文档已经很强了，可每天真正要干的活全在网页上它就是够不着",
            "discourse_hint": "先肯定已有能力，话锋转向真正的工作痛点",
            "discourse_tag": "pain",
            "final_top_k": 3,
            "explore": False,
        },
    )
    assert search_call.is_error is False
    search_payload = search_call.structured_content
    assert search_payload is not None
    assert search_payload["count"] == 3
    pain_cand = next(c for c in search_payload["candidates"] if c["id"] == "pain")
    pain_uid = pain_cand["card_uid"]
    assert pain_cand["required_material_count"] == 4

    # Verify `get_motion_card` reads full spec and rejects hallucinated UID
    card_call = await mcp_srv.call_tool("get_motion_card", {"card_uid": pain_uid})
    assert card_call.is_error is False
    assert card_call.structured_content is not None
    assert card_call.structured_content["card_uid"] == pain_uid

    with pytest.raises(ToolError, match="不存在"):
        await mcp_srv.call_tool("get_motion_card", {"card_uid": "FredTalk:fake:ghost"})

    with pytest.raises(ToolError):
        await mcp_srv.call_tool(
            "search_motion_cards",
            {"discourse_hint": "测试", "discourse_tag": "not_in_9_buckets"},
        )

    # Step 3: Grokbot submits draft with a beat at 11.9s (1.7s away from nearest ASR start 10.2s)
    asr_segments = [
        {"start": 6.08, "end": 8.58, "text": "AI写代码改文档已经很强了"},
        {"start": 8.58, "end": 10.20, "text": "可你每天真正要干的活"},
        {"start": 10.20, "end": 14.70, "text": "发视频回评论进后台全在网页上"},
    ]
    draft_v1 = [
        {
            "card_uid": pain_uid,
            "discourse_tag": "pain",
            "start": 6.08,
            "end": 14.70,
            "materials": ["代码卡", "网页截图", "标签", "对勾"],
            "beats": [
                {"cue": "列出已有能力", "trigger_sec": 6.30},
                {"cue": "话锋转向真正的工作", "trigger_sec": 8.80},
                {"cue": "半句话中间乱切", "trigger_sec": 11.90},
            ],
        }
    ]
    verify_v1 = await mcp_srv.call_tool(
        "verify_choreography_plan",
        {"draft_cards": draft_v1, "asr_segments": asr_segments},
    )
    assert verify_v1.structured_content is not None
    assert verify_v1.structured_content["passed"] is False
    violations = verify_v1.structured_content["violations"]
    assert len(violations) == 1
    assert violations[0]["rule"] == "asr_anchor_snap"
    assert "10.20s" in violations[0]["suggested_fix"]

    # Step 4: Grokbot repairs trigger_sec -> 10.40s following suggested_fix and re-verifies
    draft_v1[0]["beats"][2]["trigger_sec"] = 10.40
    verify_v2 = await mcp_srv.call_tool(
        "verify_choreography_plan",
        {"draft_cards": draft_v1, "asr_segments": asr_segments},
    )
    assert verify_v2.structured_content is not None
    assert verify_v2.structured_content["passed"] is True
    assert verify_v2.structured_content["violations"] == []


async def test_review_session_mcp_create_rest_finalize_mcp_read(
    api_client: httpx.AsyncClient,
    test_settings: Settings,
    auth_headers: dict[str, str],
) -> None:
    assert (await api_client.post(
        "/api/v1/cards/ingest", headers=auth_headers, json={}
    )).status_code == 200
    server = create_mcp_server(test_settings)
    store = PerihelionStore(test_settings.db_path, embed_dim=test_settings.embed_dim)
    pain = next(card for card in store.list_cards() if card.id == "pain")
    first = {
        "segment_index": 0, "start": 0, "end": 9,
        "asr_text": "已有能力已经很强，但发布和管理还有困难。",
        "discourse_hint": "先肯定再揭出真实工作痛点",
        "discourse_tag": "pain", "draft_card_uid": pain.card_uid,
    }
    second = {
        "segment_index": 1, "start": 9, "end": 18,
        "asr_text": "最后我们只选其中一个工具。",
        "discourse_hint": "多个候选中揭晓唯一选择", "discourse_tag": "selection",
    }
    created = await server.call_tool(
        "create_review_session", {"title": "知识库试片", "segments": [second, first]}
    )
    assert not created.is_error
    info = created.structured_content
    assert info is not None
    uid = info["session_id"]
    assert info["review_url"] == f"http://127.0.0.1:8000/studio?session={uid}"

    path = f"/api/v1/sessions/{uid}"
    assert (await api_client.get(path)).status_code == 401
    detail = (await api_client.get(path, headers=auth_headers)).json()
    seg_a, seg_b = detail["segments"]
    assert [seg_a["segment_index"], seg_b["segment_index"]] == [0, 1]
    assert seg_a["draft_card_uid"] == pain.card_uid
    assert seg_b["draft_card_uid"] == seg_b["candidates"][0]["card"]["card_uid"]
    assert all(len(segment["candidates"]) == 5 for segment in (seg_a, seg_b))
    assert "preview_url" in seg_a["candidates"][0]
    chosen = next(
        candidate["card"]["card_uid"]
        for candidate in seg_a["candidates"]
        if candidate["card"]["card_uid"] != pain.card_uid
    )
    selection = {"segment_index": 0, "selected_card_uid": chosen}
    saved = await api_client.patch(path, headers=auth_headers, json=selection)
    assert saved.status_code == 200
    assert saved.json() == selection
    listing = (await api_client.get("/api/v1/sessions", headers=auth_headers)).json()
    assert listing[0]["selected_count"] == 1
    assert listing[0]["status"] == "draft"
    mcp_draft = (await server.call_tool("get_review_session", {"session_id": uid})).structured_content
    assert mcp_draft is not None
    assert mcp_draft["status"] == "draft"
    assert mcp_draft["final_selection"] == []
    assert (await api_client.get(path, headers=auth_headers)).json()["segments"][0][
        "selected_card_uid"
    ] == chosen

    payload = {"selections": [
        {"segment_index": 0, "final_card_uid": chosen},
        {"segment_index": 1, "final_card_uid": seg_b["draft_card_uid"]},
    ]}
    first_response, concurrent_response = await gather(*(
        api_client.post(path + "/finalize", headers=auth_headers, json=payload)
        for _ in range(2)
    ))
    assert first_response.status_code == concurrent_response.status_code == 200
    final = first_response.json()
    assert final == concurrent_response.json()
    assert final["status"] == "finalized"
    assert final["feedback"]["replaced_count"] == 1
    assert final["feedback"]["kept_count"] == 1
    assert len(final["feedback"]["created_memory_ids"]) == 1
    arms = store.get_bandit_arms("pain", [chosen, pain.card_uid])
    assert arms[chosen].alpha == 3.5
    assert arms[pain.card_uid].beta == 2.5

    mcp_result = (await server.call_tool("get_review_session", {"session_id": uid})).structured_content
    assert mcp_result is not None
    assert mcp_result["status"] == "finalized"
    assert mcp_result["final_selection"] == final["final_selection"]
    spec = mcp_result["final_selection"][0]
    assert spec["final_card_uid"] == spec["card"]["card_uid"] == chosen
    assert spec["card"]["actions"]
    assert "materials" in spec["card"]
    payload["selections"][0]["final_card_uid"] = pain.card_uid
    assert (await api_client.post(path + "/finalize", headers=auth_headers, json=payload)).status_code == 409
    assert (await api_client.patch(path, headers=auth_headers, json=selection)).status_code == 409
