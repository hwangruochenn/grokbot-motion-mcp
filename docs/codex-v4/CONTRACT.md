# V4 接口契约 · 开发基线

下列名称为新增逻辑接口，未声明已上线。A 维护共享类型和样例，B 注册 MCP，D 对接 Studio，E 消费事件。保留原版工具、job.json、M7 Store、M8 Command 和 motion.v1/v2。适配层转换，不直接重命名旧字段。

## 一、身份与命令

project_id 标识视频项目，workflow_id 绑定一次制作流程，job_id 映射 M8 工作台任务，run_id 标识一次运行，group_id 是视觉连续组，segment_id 是稳定片段 ID。shot_id 可引用多个 segment_id。revision_id 标识不可变内容版本，parent_revision_id 指向来源，attempt_id 区分重试。thread_id、turn_id 仅供会话恢复。拆分合并记录全部来源 ID，禁止拿数组下标当长期身份。

```json
{"schema":"command.v1","command_id":"cmd1","project_id":"p1","workflow_id":"w1","expected_version":7,"op":"approve_plan","target_revision_id":"plan3","payload":{}}
```

响应返回 command_id、version、state、revision_id、event_id。相同命令同内容返回原结果，异内容拒绝。先检查身份和幂等，再检查 expected_version 与目标版本。M8 适配到 Command.version，新审批操作走新处理器。无权 403，缺失 404，版本冲突或锁定 409，非法引用 422。错误带 code、message、retryable 和 current_version。旧结果到达只归档，禁止覆盖新版本。

## 二、数据流与最低字段

| 生产 → 消费 | 对象 | 必须提供 |
|---|---|---|
| M2 → B | intent_bundle.v1 | segment_id、原文区间、起止毫秒或估时标志、IntentFrame、semantic_hint、structure_hint、beat_hints、模型来源 |
| B → 导演 | retrieval.v1 | query_id、segment_id、索引版本、候选 card_uid、各路分数、排名、局部 beat_id 和 action_indices、原片区间与证据引用。无局部匹配可空 |
| 导演 → A、D | visual_plan.v1 | revision_id、风格规范、场景序列、叙事目标、连续性规则、引用的查询及候选决策 |
| 导演 → A、C | storyboard.v1 | plan_revision_id、shots、groups。每镜含 shot_id、segment_ids、start_ms、end_ms、动作及锚点、引用卡和局部区间、素材槽、进出状态。每组含 group_id、shot_ids、depends_on |
| A → C | production_task.v1 | group_id、attempt_id、已批版本、输入摘要、邻接状态、偏好快照、素材引用、输出目录授权、渲染参数 |
| C → A、D | production_result.v1 | attempt_id、输入摘要、状态、源码和预览 artifact_id、关键帧、技术检查、失败原因。底层映射 component_request.v1、capabilities.v1、motion.v2、render_result.v1 |
| 合成 → D | cut.v1 | revision_id、manifest_revision、有序分组版本、音轨与字幕引用、时长、预览、检查结果、导出文件摘要 |

时间为整数毫秒，区间左闭右开，原片时间和成片时间分字段。动作下标从 0 开始。素材用受控 ID 解析，禁止任意绝对路径。渲染缓存键包含源代码、输入版本、有效偏好、素材哈希、相邻边界和渲染参数。

## 三、运行控制

draft → planning → awaiting_plan → producing → composing → awaiting_cut → accepted → exported。批准命令 approve_plan 和 approve_cut 仅允许用户来源，分别绑定计划及成片版本。导出前校验版本仍有效。暂停、取消、重试分别用 pause、cancel、retry，恢复用 resume。暂停禁止派发新组，取消使在途结果失效，恢复先核对已有产物。缺素材、额度耗尽、断连分开记录 blocked_reason。重试有次数上限，超限留待处理。

局部修改创建新版本，按依赖和边界变化计算失效范围。未改变计划的微调保留计划批准，旧成片批准立即失效。锁定镜头被波及时列出冲突，等待用户解锁。用户撤销也创建新版本。无依赖组最多并发 2，配置可改。拒绝环、未知依赖、越界引用和同一镜头多写者。

## 四、事件与记忆

```json
{"schema":"event.v1","event_id":"e9","seq":9,"at":"2026-12-15T14:00:00Z","project_id":"p1","workflow_id":"w1","job_id":"j1","run_id":"r1","type":"edit_recorded","actor":"user","revision_id":"v2","parent_revision_id":"v1","payload":{"scope":"card","card_uid":"c1","instruction":"以后只用最后的聚焦动作","before":"a1","after":"a2"}}
```

业务写入与 outbox 同一持久化边界。每个来源单调递增，以来源和 event_id 去重，缺序标记并补拉。M8 旧事件保留原 ID，经适配补齐映射。覆盖模型调用、检索、选卡、审批、任务派发、重试、渲染、审核、修改、采纳、导出和记忆变更。记录可见业务输入输出及简短依据，不采集隐藏推理、密钥或认证信息。大文件本地按哈希引用。Langfuse 默认关闭，仅白名单摘要可发送。

| UI | scope | 条件与效果 |
|---|---|---|
| 仅本次 | once | 默认，仅当前修改，写 M9 |
| 本期视频 | project | 限当前项目匹配场景，不跨项目 |
| 这张卡 | card | 必须有唯一 card_uid，多卡时用户指定 |
| 同类动效 | pattern | 保存动作特征与匹配条件，匹配不明确先列候选 |
| 全局偏好 | global | 跨项目通用，可随时停用 |

偏好含 preference_id、scope、selector、rule、source_event_ids、status、version。显式授权的规则生效，推断候选须确认。当前指令优先，再按本期、指定卡、同类、全局匹配，同级冲突展示来源供选择。暂停、删除立即停止召回，保留不含已删除规则正文的审计标记。修改记录与有效规则分离，取消或否决修改不能自动累计为正向采纳。

## 五、工具分工

B 暴露组合检索、局部细查、原片证据、方案校验与保存。A 提供项目快照、任务和版本操作。C 提供渲染、取帧与合成。E 提供偏好召回与反馈。D 持有用户确认入口。业务工具返回结构化结果及错误，不能绕过权限代替用户批准。
