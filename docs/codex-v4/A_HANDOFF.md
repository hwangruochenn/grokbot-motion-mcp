# A 接线（离线开发）
共享类型见 src/perihelion/runtime/contracts.py，model_validate(data) 入站，wire() 出站。模拟会话 session.MockSession.start(role,prompt,thread_id=None)，subscribe(after=0)。
B 提交 submit_plan 的 payload 为 {plan:VisualPlan, storyboard:Storyboard}。C 从 scheduler.Workflow.dispatch() 领取 ProductionTask，向 finish(result) 交 ProductionResult，按 groups 顺序以 attempt_id 作为 group_versions 提交 Cut。输出目录是服务端分配的单级令牌。
D 使用 Workflow(store, project_id, workflow_id, job_id).snapshot() 和 command(data,actor="user")，actor 只从受信服务取得。E 用 events(after=0) 拉取 event.v1，成功消费再推进游标。
合法样例
```json
{"schema":"command.v1","project_id":"p","workflow_id":"w","command_id":"c","op":"start","expected_version":0,"target_revision_id":"draft","payload":{}}
```
非法样例（负版本）
```json
{"schema":"command.v1","project_id":"p","workflow_id":"w","command_id":"c","op":"start","expected_version":-1,"target_revision_id":"draft","payload":{}}
```


## 离线复现

在仓库根目录运行：

```powershell
.venv/Scripts/python -m pytest -q tests/test_v4_a.py tests/test_runtime.py tests/test_runtime_flow.py tests/test_codex_motion.py
```

完整的临时目录渲染案例见 tests/test_v4_a.py 的 test_local_production。该用例复用 C 组 test_v4_c.five，使用合成音、测试字幕与 FakeDirector，export 只登记核验后的本地回执，不复制或发布文件。

```python
from perihelion.runtime.store import Store
from perihelion.runtime.scheduler import Workflow
from perihelion.runtime.session import MockSession
from perihelion.render.production import Workspace

media = Workspace(media_dir)  # 服务端分配，隔离每个项目
w = Workflow(Store(runtime_dir), "p", "w", "j", verify=media.verify, capacity=2)
w.command(dict(schema="command.v1", project_id="p", workflow_id="w",
               command_id="c", expected_version=0, target_revision_id="draft",
               op="start", payload={}), actor="user")
w.run_turn(MockSession(), "生成分镜")
print(w.events(after=0))
```

- B 使用 Director.submit，先读取最新 version。AppSession(StdioRPC(directory), directory) 由宿主显式创建，结束关闭 rpc.close()。每个执行组独立连接，通过 run_turn(session,prompt,task) 启动。仅受控服务写入，CLIApp.run 为显式兼容入口。传输层订阅为实时队列，业务回放以 Workflow.events 为准。
- C 调用 media.render(task,motion,project_id=...,run_id=...)，经宿主审核后交 finish。media.cut 返回值以 composer 提交。recover(lookup) 遇到 None 保留在途，False 只用于已证实丢失的尝试。丢失后需显式 retry。
- D 调用 studio.register_v4(app,create=create,resolve=resolve,preference=...,decorate=...)。create(brief,request) 负责创建并启动有权访问的 Workflow，resolve(workflow_id,request) 必须验证身份与归属，无权时返回 None。decorate(view,snapshot,request) 填充受控媒体 URL。默认不注入匿名写权限。
- E 对每条事件调用 observability.v4.receive(ledger,"runtime",event)，按工作流保存游标。事件和状态在同一 SQLite 事务提交。偏好管理通过 preference(workflow,command,request) 注入。
- 修改默认沿依赖传播。仅已验证边界不变的调整设置 boundary_changed=false。变更整片方案需要新流程。运行时不自动发起付费调用。

