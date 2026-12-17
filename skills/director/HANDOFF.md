# B 线接入

在仓库根目录用项目虚拟环境运行 `python -m pytest -q tests/test_v4_b.py`。可执行示例见 [本地工作流测试](../../tests/test_v4_b.py) 的 test_workflow_handoff。测试项目、索引和视频都在临时目录。

## A 和 D

宿主先绑定当前授权项目和 workflow。只需要导演工具时在独立 MCPServer 调用 register_director，避免给导演开放旧写工具。原客户端不传 director 时工具清单不变。

```python
from perihelion.motion.director import Director
from perihelion.mcp_server import register_director

director = Director(project_root, project_id, workflow_id, subtitles, settings,
                    estimated=False, workflow=workflow, preferences=preferences)
register_director(server, director)
```

subtitles 是宿主提供的有序 Subtitle 列表。文字草案使用估算时间并保留 estimated=True。字符位置按字幕文本无分隔拼接。只有真实时间轴才传 False。模拟服务显式设 simulated=True。不要向生产工作流提交模拟数据。宿主应在项目或输入变更时重新绑定会话。

Codex 调 director_intents，Qwen 可用 director.from_run(intent_run, segment_ids)。将 bundle_id 和各 segment_id 交 director_search。缺索引返回 index_missing，禁止绕过。真实索引默认与原库同目录，其他路径由宿主注入 open_retriever。默认 baseline，显式 method 可选择 qwen3-rerank 或 qwen-plus。即使 baseline，生产检索也可能调用在线 embedding。

director_visual 需要按段有序的决策，模式 full、partial、combine 或 discard。director_storyboard 默认只验，保存传 save=True。director_read 按 kind 和 key 回读。原始记录是导演编辑格式，A、D 取 director.payload(revision_id) 的 plan 和 storyboard，经过 runtime.contracts 校验。director_submit 的 target_revision_id 取快照当前版本，revision_id 是新提案。以 director 身份提交后停在 awaiting_plan。用户确认只走 D。修改用新版本。

## C 和 E

production_authority.group(attempt_id) 或 .cut(revision_id) 返回 (Workspace, kwargs)，对应 C 的 Workspace.render 和 Workspace.cut。宿主按当前授权检查任务及审批后提供参数，MCP 只取 ID。原片取帧使用 director_frame。成片 extract_frame 与反馈 record_feedback 通过 services 字典注入受控回调，每个回调收一个 payload 并返回字典。未接返回 unavailable。

preferences 接 E 的 Preferences，recall_preferences 固定项目，冲突由 D 处理。导演本地证据保存在项目 director.sqlite3，按项目、工作流、字幕及估时和模拟标志隔离。工作流事件走 A 的 outbox。细粒度检索证据由 query_id 回查，未实现向 E 自动投递每个检索事件。
