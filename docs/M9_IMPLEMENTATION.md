# M9 本地采集与评测第一版

在仓库根目录运行。一次采集可重复执行，持续采集另加 --watch，每五秒扫描一次，Ctrl+C 停止。未注册后台服务。

~~~powershell
.venv/Scripts/python.exe -m perihelion.observability
.venv/Scripts/python.exe -m perihelion.observability --answers E:/workspace/perihelion-embedding-pilot/perihelion-top10-answer-set.json
~~~

仅信任本地 M8 job.json。按工作流读取追加式 outbox，按事件 ID 和来源序号拒绝冲突。快照有多个观测版本，按内容哈希去重。旧任务 legacy:job_id 只代表历史观察。复用旧预览时保留首次绑定。按采集位置翻页，跨来源时序参考 at。M7 独立 Store 可用 Ledger.pull(store,run,workflow,segment,revision) 每次拉一页，workflow 必须已入库。重试不会改 delivered。检查 gaps 表排查异常，修复源文件重新采集。原始数据仅限本地，保护 data/observability.db 和 data/m9。

集成负责人可在已有鉴权服务挂载以下只读路由，当前未修改主服务。

~~~python
from perihelion.observability import Ledger
from perihelion.observability.api import router
app.include_router(router(Ledger()))
~~~

- GET /m9/projects/{project}/runs
- GET /m9/runs/{workflow}/timeline?after=0
- GET /m9/segments/{segment}/revisions?workflow=...
- GET /m9/runs/{workflow}/evidence
- GET /m9/experiments/{experiment}/metrics

M10 应全量刷新当前证据，撤销通过记录消失体现，after 只过滤新增，不提供撤销通知。只信任 M8 后端已经核验并确认的同一结果，M9 不重新解码视频。未观察到曝光返回 null。禁止直接据此写偏好。示例见 tests/test_m9.py。

历史评测输出在 data/m9/数据集哈希 下。合并 adapt 和 partial_adapt 评估可改编命中。退库后不足 K 且无已知正例、未审或判断不全均为未知。rate 分母只包含可判样本。仅回放原排序，不代表新索引或重排性能。

tracing.enqueue(ledger,workflow,attempt,"m4.rank",elapsed_ms) 由调用方在每次实际尝试后执行。独立工作者调用 tracing.flush(ledger,tracing.langfuse_send,int(time.time()))。仅 PERIHELION_LANGFUSE_ENABLED=1 启用发送，需 LANGFUSE_BASE_URL、LANGFUSE_PUBLIC_KEY、LANGFUSE_SECRET_KEY。使用 HTTP ingestion，未实网测试。失败六次进入 dead，核对远端后可按 id 将 trace_queue 的 state、tries、due 重置为 pending、0、0。当前只支持匿名阶段耗时和失败标志。尚未接入各模块调用点、计费、自动补发进程和在线评分。
