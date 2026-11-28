# car-agent 停止本轮任务全量改造方案

| 项 | 内容 |
|---|---|
| 文档版本 | 1.0 |
| 状态 | 已实施（2026-11-27） |
| 日期 | 2026-11-26 |
| 涉及系统 | car-agent、car-rag、car-agent 静态前端 |
| 关联文档 | SPEC.md、SDD.md |
| 核心目标 | 用户点击停止后，本轮编排不再推进，正在等待的 IO 被取消，下游收到停止通知，checkpoint 恢复到可继续新提问的确定状态 |

---

## 1. 背景

当前 car-agent 的普通提问和 HITL 续跑都通过同步 `graph.invoke()` 执行，工具层使用同步 OpenAI、同步 httpx 和同步 ddgs。正在执行的请求无法从外部可靠取消，只能等待自然返回或超时。

停止功能不是单纯增加一个前端按钮，也不是只取消浏览器 fetch。它需要同时解决：

1. Agent 图任务如何取消。
2. RAG、LLM、web_search 等当前阶段如何停止等待并阻止后续阶段启动。
3. car-rag 内部任务如何收到停止信号。
4. LangGraph checkpoint 如何清除待执行节点，避免下一轮续跑旧任务。
5. 普通提问、HITL 暂停、HITL 续跑、重复停止、完成与停止竞争等状态如何统一。
6. 刷新、切换和删除会话时，前端如何展示真实状态。

本方案不引入 SSE，不改变当前“普通 HTTP 请求返回完整答案”的交互方式。

---

## 2. 目标与明确决策

### 2.1 功能目标

- 普通提问在执行期间可以停止。
- HITL 同意联网后的续跑可以停止。
- HITL 暂停期间可以取消本轮提问并清除确认态。
- route、rewrite、rag、web_search、compose、chat、search、incident 等阶段统一受同一个取消机制管理。
- 停止后不执行后续图节点，不写本轮 assistant 答案。
- 停止后保留历史消息和本轮用户消息。
- 停止后清除本轮中间结果，下一次提问必须重新 route，不能从旧节点继续。
- car-rag 收到显式停止通知，不再只依赖 Agent 断开 HTTP 连接。
- 前端在停止请求未成功时不得虚假展示“已停止”。

### 2.2 状态决策

停止的语义是“取消本轮回答”，不是“撤销用户提问”，也不是“恢复上一轮全部字段”。

采用以下唯一规则：

> 恢复稳定字段，保留本轮用户消息，舍弃本轮回答和全部中间状态。

不恢复上一轮的 `rag_result`、`web_result`、`answer` 等字段，避免旧问题数据污染下一轮。

### 2.3 明确不做

- 不引入 SSE 或新的流式响应。
- 不引入 Redis、Celery、消息队列或独立任务数据库。
- 不支持多 uvicorn worker；运行注册表是单进程内存状态。
- 不通过杀死线程实现取消，Python 不支持安全终止任意线程。
- 不为 ddgs、本地向量化和本地重排引入进程池及进程强杀。
- 不把“已停止”写成 assistant 消息，避免污染后续模型上下文。
- 不删除整个 LangGraph thread 来恢复停止态。
- 不改变 car-rag 现有 `/ask/stream` 的调用契约。

---

## 3. 停止能力边界

“停止”分为两层：

- **编排停止**：任务不再等待，后续节点不启动，迟到结果被丢弃，checkpoint 恢复完成。
- **底层物理停止**：线程、同步 C 扩展或远端模型服务立即停止计算。

本方案保证第一层；第二层按下表界定。

| 任务 | 改造方式 | 停止保证 |
|---|---|---|
| car-agent 调用 car-rag | `httpx.AsyncClient` | 本地 HTTP 等待和连接可取消 |
| car-agent LLM | `AsyncOpenAI` | 本地生成请求可取消，后续节点不执行 |
| car-rag 答案生成 | `AsyncOpenAI` | car-rag 收到 stop 后取消生成请求 |
| car-rag 同步检索、向量化、重排 | `asyncio.to_thread` | car-rag 立即停止等待并丢弃结果；线程可运行到当前同步调用结束 |
| ddgs | `asyncio.to_thread` | Agent 立即停止等待并丢弃结果；底层线程自然结束 |
| DeepSeek、DashScope 等服务端计算 | 取消客户端请求 | 不承诺供应商服务端已经停止计算或停止计费 |

同步线程必须设置明确超时，不能把“通常几秒内结束”当作停止保证。

只要底层线程迟到返回，它都不得再写 checkpoint、触发答案生成或改变运行状态。

---

## 4. 总体架构

```text
浏览器
  │  POST /chat {session_id, run_id, message/web_confirm}
  │  POST /chat/stop {session_id, run_id}
  ▼
car-agent RunManager
  │  注册运行、并发控制、状态迁移、等待停止清理
  ▼
Run worker（独立 asyncio.Task）
  │  graph.ainvoke + assistant 落库 + 异常/取消收口
  ▼
LangGraph + AsyncSqliteSaver
  │
  ├─ AsyncOpenAI ───────────────► DeepSeek
  │
  ├─ asyncio.to_thread ─────────► ddgs
  │
  └─ rag_client.ask(run_id)
         │  POST /ask
         │  取消时 POST /ask/stop
         ▼
     car-rag RunManager
         │  注册并取消本次 /ask worker
         ▼
     RAGService.ask
         ├─ to_thread：同步检索、向量化、重排、对比改写
         └─ AsyncOpenAI：答案生成
```

关键原则：

1. 一个 worker 覆盖“图执行 + assistant 落库 + 响应构造”，不能只包装 `graph.ainvoke`。
2. 停止清理由 worker 自己收口，避免 `/chat` 请求断开后无人恢复 checkpoint。
3. `/chat` 等待 worker 时使用 `asyncio.shield`，浏览器断开连接本身不取消任务；只有显式 stop 才取消。
4. `/chat/stop` 必须等待 worker 完成停止清理后再返回 `stopped`。

---

## 5. 运行标识与状态模型

### 5.1 session_id 与 run_id

- `session_id`：会话标识，同时作为 LangGraph `thread_id`。
- `run_id`：一轮完整用户提问的标识。
- 新会话的 `session_id` 由前端在首次发送前生成，避免后端创建会话前无法停止。
- 每次新提问生成新的 `run_id`。
- 同一提问的 HITL 暂停、同意联网、拒绝联网、停止续跑，全部复用原 `run_id`。

复用同一个 `run_id` 后，运行记录可以保存该轮最初的停止 baseline，续跑停止时不需要重新推导用户消息。

### 5.2 运行状态

| 状态 | 含义 | 是否有活跃 worker |
|---|---|---|
| running | 图或 assistant 落库正在执行 | 有 |
| stopping | 已收到停止，正在取消和恢复 checkpoint | 有，或正在结束 |
| awaiting_web_confirm | 图已 interrupt，等待用户选择 | 无 |
| completed | 本轮完成，assistant 已按现有规则落库 | 无 |
| stopped | 停止清理完成，checkpoint 已是终止态 | 无 |
| failed | 本轮异常结束，与 stopped 区分 | 无 |

### 5.3 状态迁移

```text
新提问：  （无）→ running → completed
                    │
                    ├─→ awaiting_web_confirm
                    │       ├─ 同意/拒绝 → running → completed
                    │       └─ 停止 → stopping → stopped
                    │
                    ├─ 停止 → stopping → stopped
                    └─ 异常 → failed

重复停止：stopping/stopped → stopped（不重复 cancel）
完成竞争：worker 已完成 → completed（不得再改成 stopped）
```

`awaiting_web_confirm` 是运行记录的暂停状态，同时也必须能从 checkpoint 的 interrupt 信息恢复，不能只依赖内存。

### 5.4 并发规则

- 同一 session 同时最多一个 running 或 stopping run。
- running/stopping 时收到新提问：HTTP 409。
- awaiting_web_confirm 时收到另一新提问：HTTP 409，提示先完成确认或停止本轮。
- HITL resume 的 `run_id` 必须与暂停 run 一致，否则 HTTP 409。
- 非暂停状态收到 `web_confirm`：HTTP 400。
- 新 run 不得自动取消旧 run。
- 旧 `run_id` 的停止请求不得取消同 session 的新 run。
- 运行记录按 session 只保留当前/最近一次 run，删除会话时移除，避免随运行次数无限增长。

---

## 6. car-agent HTTP 契约

### 6.1 POST /chat

请求：

```json
{
  "session_id": "string",
  "run_id": "string",
  "message": "string | null",
  "web_confirm": "boolean | null"
}
```

规则：

- `session_id`、`run_id` 必填，均为前端生成的 UUID 字符串。
- 正常提问：`message` 非空，`web_confirm=null`。
- HITL 续跑：复用暂停时的 `session_id/run_id`，`web_confirm=true/false`。
- 服务端在第一个不 awaited 的同步代码段完成运行注册，然后才执行其他操作，缩短 stop 与注册之间的竞争窗口。
- `/chat` 返回完整结果，不改为流式。

响应：

```json
{
  "session_id": "string",
  "run_id": "string",
  "status": "completed | awaiting_web_confirm | stopped",
  "title": "string",
  "intent": "string",
  "answer": "string",
  "sources": [],
  "await_web_confirm": false
}
```

stopped 响应固定为：`answer=""`、`sources=[]`、`await_web_confirm=false`。

### 6.2 POST /chat/stop

请求：

```json
{
  "session_id": "string",
  "run_id": "string"
}
```

处理前先执行第 6.6 节的可恢复性检查：内存无记录时，允许从 checkpoint 重建暂停 run；只有无法恢复时才按未找到处理。

处理：

1. 校验 session/run 是否匹配。
2. running：标记 `stop_requested=true`，状态改为 stopping，只调用一次 `task.cancel()`，等待 worker 清理完成。
3. stopping：不重复 cancel，等待同一 worker。
4. awaiting_web_confirm：无 worker 可取消，直接清除 interrupt 并写入 stopped 终止 checkpoint。
5. stopped：直接返回 stopped。
6. completed：不修改状态，返回 completed，前端重新加载真实答案。
7. run_id 不匹配：HTTP 409，当前运行不受影响。
8. 未找到运行记录：HTTP 404，前端不得展示“已停止”；刷新会话后允许用户重试。

成功响应：

```json
{
  "session_id": "string",
  "run_id": "string",
  "status": "stopped | completed"
}
```

### 6.3 GET /sessions/{session_id}

响应扩展为：

```json
{
  "id": "string",
  "title": "string",
  "messages": [],
  "run_id": "string | null",
  "run_status": "running | stopping | awaiting_web_confirm | completed | stopped | failed | idle",
  "await_web_confirm": false
}
```

判定顺序：

1. 内存中有匹配的运行记录，以运行记录状态为准。
2. 无活跃记录但 checkpoint 存在 `web_confirm` interrupt，则为 awaiting_web_confirm。
3. 否则为 idle 或已保留的最近完成状态。

`await_web_confirm` 必须从 `snapshot.tasks[*].interrupts` 判断，不能继续固定返回 false。

进程重启后运行注册表丢失：历史消息和 HITL interrupt 仍从 checkpoint 恢复；纯前端“已停止”提示不保证跨进程重启保留。

### 6.4 DELETE /sessions/{session_id}

- running/stopping：先执行停止并等待清理，再删除 checkpoint 和 sessions 元数据。
- awaiting_web_confirm：直接清除暂停态后删除。
- 删除过程中禁止同 session 新 run 注册。
- 使用 AsyncSqliteSaver 后，删除改为 `await graph.checkpointer.adelete_thread(session_id)`。

### 6.5 服务关闭

lifespan 关闭阶段：

1. 禁止注册新 run。
2. 对所有 running run 执行取消。
3. 等待所有 worker 完成清理。
4. 再关闭 AsyncSqliteSaver 和其他资源。

### 6.6 进程重启后的恢复

`/chat`、`/chat/stop`、`GET /sessions/{id}` 在操作 session 前执行同一个可恢复性检查：

1. 内存存在 running/stopping 记录：不读取旧 checkpoint 做清理，以活跃 worker 为准。
2. 内存无记录，checkpoint 含 `web_confirm` interrupt：
   - 从 state 读取原 run_id 和 messages。
   - 重建 awaiting_web_confirm 的 RunRecord。
   - baseline 由 session_id、user_id、现有 messages 和第 8.3 节的空中间字段组成，不追加用户消息。
   - 后续 resume 和 stop 继续复用该记录。
3. 内存无记录，`snapshot.next` 非空且没有 interrupt：视为进程异常退出留下的未完成 run。
   - 不能继续执行旧节点。
   - 按现有 messages 构造 stopped baseline。
   - 通过 `as_node="finish"` 写成终止 checkpoint。
   - 重建 stopped 运行记录后再允许新提问。
4. `snapshot.next == ()` 且无运行记录：没有待恢复执行，按 idle 处理。

可恢复性检查与新 run 注册必须在同一个 session 级临界区内完成，避免恢复和注册并发写 checkpoint。

---

## 7. car-agent 内部改造

### 7.1 新增 RunManager

新增 `src/api/run_manager.py`，负责：

- `RunRecord` 数据结构和状态。
- 注册普通 run、注册 HITL resume。
- session/run 一致性校验。
- 同 session 并发拒绝。
- 创建和保存 worker Task。
- stop_requested 标记和单次 cancel。
- 等待 running/stopping worker。
- 处理 awaiting_web_confirm 的停止。
- 服务关闭时批量取消。
- 删除会话时移除运行记录。

建议字段：

```text
RunRecord
  session_id
  run_id
  status
  task
  stop_requested
  baseline
  result
  error
```

`baseline` 在普通提问注册时生成，HITL 暂停和续跑都复用，不在 resume 时追加新的用户消息。

### 7.2 worker 统一收口

worker 执行完整过程：

```text
1. 执行 graph.ainvoke 或 graph.ainvoke(Command(resume=...))
2. 若 stop_requested 已置位，即使图正常返回也按 stopped 处理，不写 assistant
3. 若结果为 HITL interrupt：
   - 不写 assistant
   - 状态改为 awaiting_web_confirm
   - 返回确认响应
4. 若正常完成：
   - 按现有 session 意图规则决定是否写 assistant
   - 状态改为 completed
5. 若捕获 CancelledError：
   - 等待下游取消通知结束
   - 写入 stopped 终止 checkpoint
   - 状态改为 stopped，不再向外抛本轮答案
6. 若捕获其他异常：
   - 状态改为 failed
   - 清除可能遗留的待执行节点
   - 按原有 HTTP 错误语义返回，不伪装成 stopped
```

停止清理期间不响应第二次 cancel；数据库恢复操作使用 `asyncio.shield` 保护，确保能写入最终终止态。只有终止 checkpoint 写入成功才能返回 stopped；恢复失败时将 run 标记为 failed 并返回服务错误，不得虚假报告停止完成。

### 7.3 main.py

`src/api/main.py` 调整：

- lifespan 中使用 `AsyncSqliteSaver`，移除同步 sqlite3 连接管理。
- `_load_messages` 改为 async，内部使用 `await graph.aget_state()`。
- `_append_assistant` 改为 async，内部使用 `await graph.aget_state()/aupdate_state()`。
- `_handle_chat`、`_handle_resume` 合并到统一 run 创建/续跑流程，不再直接调用同步 invoke。
- `chat()` 改为 `async def`，通过 RunManager 获取 worker，并 `await asyncio.shield(worker)`。
- 新增 `stop_chat()`。
- `get_session()` 改为 async，恢复真实 HITL 状态。
- `delete_session()` 改为 async，先停止再删除。
- 原有 RAG 不可用等错误仍按错误处理，不得自动联网或伪装成停止。

`sessions.sqlite` 的短事务可继续使用现有同步实现，不需要为本功能重写会话元数据存储。

### 7.4 AsyncSqliteSaver

当前 `SqliteSaver` 的异步 checkpoint 方法不可用，必须整体替换：

```text
SqliteSaver             → AsyncSqliteSaver
graph.get_state         → await graph.aget_state
graph.update_state      → await graph.aupdate_state
delete_thread           → await adelete_thread
```

在 `requirements.txt` 显式声明 `aiosqlite`，避免只依赖传递依赖。

AsyncSqliteSaver 仍使用现有 `data/graph.sqlite` 和 `thread_id=session_id`，不新增业务表，不改变会话与 checkpoint 的对应关系。

---

## 8. LangGraph 与 checkpoint 改造

### 8.1 增加公共终止节点

在 `src/graph/graph.py` 增加无副作用的 `finish` 节点：

```text
incident ─┐
manual  ──┤
chat    ──┼─→ finish → END
search  ──┤
session ──┘
```

`finish` 不修改任何字段，只作为所有分支共同的终止边界。

不能只执行：

```python
await graph.aupdate_state(config, stopped_state)
```

因为这只覆盖值，可能保留旧的 `state.next` 和待执行任务。

停止后必须执行：

```python
await graph.aupdate_state(
    config,
    stopped_state,
    as_node="finish",
)
```

最终不变量：

```text
snapshot.next == ()
无待执行任务
无 web_confirm interrupt
```

旧的部分 checkpoint 可以保留在历史中，当前最新 checkpoint 必须是上述终止态。

### 8.2 AgentState

`src/graph/state.py` 增加：

```text
run_id: str
```

用途：图节点调用 rag_client 时传递取消标识。

其余字段保持现有职责，不增加 run 数据表，不把完整 RunRecord 放入图状态。

### 8.3 stopped baseline

普通提问在 invoke 前保存：

```python
{
    "session_id": session_id,
    "user_id": user_id,
    "messages": history + [user_msg],

    "run_id": "",
    "raw_input": "",
    "intent": "",
    "rewrite_query": "",
    "agree_web": False,
    "incident_brief": None,
    "rag_result": None,
    "web_result": None,
    "safety_verdict": None,
    "answer": "",
    "sources": [],
    "await_web_confirm": False,
}
```

规则：

- 普通提问：history 是 invoke 前历史，追加当前 user_msg。
- HITL 续跑：复用初次提问保存的 baseline，不重复追加 user_msg。
- 新会话首次提问即停止：会话保留，标题保留，messages 中只有当前用户消息。
- 停止不写 assistant，不写空 assistant，不写“已停止”assistant。
- `await_web_confirm` 固定恢复为 false。
- 下一轮正常提问必须传入新的 run_id 并重新进入 route。

---

## 9. car-agent 工具与节点异步化

### 9.1 LLM

`src/llm.py`：

- `OpenAI` 改为 `AsyncOpenAI`。
- `chat_completion`、`chat_completion_json`、`classify_intent` 全部改为 async。
- 每次调用通过 async 上下文管理客户端，取消或异常时关闭连接。
- 不捕获并吞掉 `asyncio.CancelledError`。
- 非法意图、JSON 解析错误等现有错误语义保持不变。

### 9.2 rag_client

`src/tools/rag_client.py`：

```text
ask(question, run_id) → async
httpx.Client          → httpx.AsyncClient
client.post           → await client.post
```

请求体：

```json
{
  "question": "string",
  "run_id": "string"
}
```

捕获 `CancelledError` 时：

1. 使用独立 AsyncClient 调用 car-rag `POST /ask/stop`。
2. 停止通知设置短超时，避免下游不可用导致本地永远无法完成清理。
3. 记录通知成功、失败或超时。
4. 无论通知结果如何，都重新抛出 `CancelledError`，不得转成空 RAG 结果或触发联网。

`health()` 不属于本轮图执行，可保持同步。

### 9.3 web_search

`src/tools/web_search.py`：

- 对外改为 `async def search(...)`。
- 使用 `await asyncio.to_thread(...)` 执行现有 ddgs 同步实现。
- 保留现有 `WebResult` 信封。
- 配置 ddgs 当前版本支持的网络超时。
- 取消后线程迟到返回的结果直接丢弃，不写 `web_result`，不进入 compose。

不通过捕获宽泛异常后返回空结果的方式吞掉取消。

### 9.4 节点改造清单

| 文件 | 需要 async 的函数 | 保持同步的函数 |
|---|---|---|
| nodes/route.py | route | 规则型 is_incident |
| nodes/manual.py | _resolve_coref、rewrite、rag_tool、web_tool、compose_mixed | gate、compose_kb、compose_partial、await_confirm、条件路由 |
| nodes/chat.py | chat | 无 |
| nodes/search.py | search | 无 |
| nodes/incident.py | rag_expert、web_scout、_compose_advice_with_llm、compose_incident | rewrite_incident、safety_judge、compose_kb_passthrough |
| nodes/session.py | 无 | session |

所有 helper 必须一起改，不能只把节点声明为 async 后在内部继续执行同步 IO。

---

## 10. car-rag 改造

### 10.1 接口

保持现有 `/ask/stream` 的 `AskRequest` 不变。

为普通 `/ask` 增加请求模型：

```json
{
  "question": "string",
  "run_id": "string"
}
```

新增：

```text
POST /ask/stop
{"run_id": "string"}
```

响应语义：

- running/stopping：取消并等待 worker 收口，返回 stopped。
- completed：返回 completed。
- 未找到：返回 not_running，表示当前没有可取消任务。
- 重复停止不重复 cancel。

`/ask` 注册 worker 后再进入检索；`/ask/stop` 通过 run_id 找到对应 worker。

### 10.2 RAGService

`src/api/rag_service.py`：

- `ask()` 改为 async。
- 保留现有同步 `_retrieve()`，通过 `await asyncio.to_thread(self._retrieve, question)` 执行。
- 检索 await 被取消后，不再执行答案生成。
- 检索完成后调用 async `generate()`。
- `retrieve_only()`、`ask_stream()` 及其同步调用路径保持不变，避免为本功能重写现有流式能力。

因此，停止发生在检索阶段时，同步检索线程可能自然结束，但不会再启动 generate；停止发生在 generate 阶段时，生成 HTTP 请求可取消。

### 10.3 generate

`src/core/generate.py`：

- 普通 `generate()` 改为 async，使用 `AsyncOpenAI`。
- `rewrite_compare_query()` 当前位于同步 `_retrieve()` 内，本期保持同步，属于“逻辑停止”范围。
- `generate_stream()` 保持同步，不影响现有 `/ask/stream`。
- 不吞掉 CancelledError，不把取消转换成“根据现有资料无法确定”。

### 10.4 car-rag 无会话状态

car-rag 不保存会话，不需要恢复消息 checkpoint。停止后只需：

- worker 状态改为 stopped。
- 丢弃检索或生成结果。
- 清理运行记录。
- 不启动后续生成。

---

## 11. 前端改造

### 11.1 状态

`static/index.html` 增加：

```text
currentRunId
currentRunStatus
chatAbortController
pollTimer（仅刷新后恢复活跃任务时使用）
```

新会话和新提问均在前端生成 UUID；HITL 按钮复用 currentRunId。

### 11.2 按钮与展示

| 状态 | 发送 | 停止 | 确认条 |
|---|---|---|---|
| running | 禁用 | 显示且可用 | 隐藏 |
| stopping | 禁用 | 显示“停止中”并禁用 | 隐藏 |
| awaiting_web_confirm | 禁用新提问 | 显示“停止本轮”且可用 | 显示 |
| stopped | 可用 | 隐藏 | 隐藏 |
| completed | 可用 | 隐藏 | 按结果决定 |
| failed | 可用 | 隐藏 | 隐藏 |

停止成功后，在当前用户气泡后显示轻量“已停止”提示，不新增 assistant 气泡。

“不用”和“停止本轮”语义不同：“不用”是拒绝联网并完成现有 HITL 流程；“停止本轮”是清除 interrupt、中间答案和本轮中间状态。

### 11.3 点击停止顺序

1. 捕获本次 session_id/run_id。
2. 状态切为 stopping。
3. 发起 `/chat/stop`。
4. 若仍有等待中的 `/chat` fetch，调用 `AbortController.abort()`；HITL 暂停时没有活跃 fetch，跳过此动作。
5. `AbortError` 单独处理，不能显示“请求失败”。
6. 等待 `/chat/stop` 的真实结果：
   - stopped：重新加载并渲染 checkpoint messages，移除 HITL 中间答案等未落库内容，再显示“已停止”并恢复输入。
   - completed：重新加载会话并展示答案。
   - 404/409/网络错误：显示停止失败并刷新会话状态，不得声称后端已停止。

所有异步响应都校验 session_id/run_id，切换会话或开始新 run 后，旧响应不得修改当前界面。

### 11.4 刷新恢复

- running/stopping：显示真实运行状态，允许按返回的 run_id 停止；通过轮询 `GET /sessions/{id}` 等待最终消息。
- awaiting_web_confirm：仍显示“联网搜索/不用”。
- stopped：同一进程内可依据最近运行记录显示“已停止”。
- idle/completed：直接展示 checkpoint 中的消息。
- 轮询只用于刷新后仍存在活跃 run 的场景，不对所有会话持续轮询，不引入 SSE。

### 11.5 切换和删除

- 切换会话不隐式停止其他会话任务。
- 删除当前运行会话时调用现有 DELETE，由后端先停止再删除。
- 新会话首次提问也能停止，因为 session_id 在发送前已确定。

---

## 12. 日志与可排查性

每次运行至少记录：

```text
session_id、run_id、status、当前节点/阶段、取消来源、下游停止结果
```

关键日志点：

- run registered / resumed / completed / failed。
- stop requested / worker cancelled / checkpoint restored。
- rag request started / cancelled / remote stop acknowledged。
- web search started / cancelled / late result discarded。
- HITL interrupted / resumed / cleared。

日志不记录 API Key，不需要新增 LangSmith 依赖。

---

## 13. 文件改动清单

### 13.1 car-agent

| 文件 | 改动 |
|---|---|
| requirements.txt | 显式增加 aiosqlite |
| src/api/run_manager.py | 新增运行记录、worker、并发与停止管理 |
| src/api/main.py | 全入口 async 化，接入 RunManager、AsyncSqliteSaver、stop、会话状态恢复 |
| src/graph/state.py | 增加 run_id |
| src/graph/graph.py | 增加公共 finish 终止节点 |
| src/llm.py | AsyncOpenAI 与 async 函数 |
| src/tools/rag_client.py | AsyncClient、传递 run_id、取消时通知 car-rag |
| src/tools/web_search.py | to_thread、取消与超时语义 |
| src/graph/nodes/route.py | async route |
| src/graph/nodes/manual.py | IO 节点与 helper async 化 |
| src/graph/nodes/chat.py | async chat |
| src/graph/nodes/search.py | async search |
| src/graph/nodes/incident.py | 所有 IO 节点与 helper async 化 |
| static/index.html | 停止按钮、运行状态、AbortController、刷新恢复 |
| docs/SPEC.md | 实现后补充停止需求和验收结果 |
| docs/SDD.md | 实现后同步接口、图结构、运行状态和数据设计 |

### 13.2 car-rag

| 文件 | 改动 |
|---|---|
| src/api/main.py | /ask worker 注册、async /ask、/ask/stop、关闭时取消 |
| src/api/rag_service.py | async ask，检索 to_thread，等待 async generate |
| src/core/generate.py | 普通 generate 改 AsyncOpenAI；流式函数保持原状 |

不为停止功能修改索引结构、ES mapping、向量模型或检索规则。

---

## 14. 实施顺序

### 阶段一：car-rag 停止能力

1. 增加 `/ask` 的 run_id 契约和运行注册。
2. 增加 `/ask/stop`。
3. `ask()` 改为“to_thread 检索 + async generate”。
4. 验证停止检索后不再生成，停止生成后请求取消。

### 阶段二：car-agent 异步基础设施

1. 替换 AsyncSqliteSaver。
2. LLM、rag_client、web_search async 化。
3. 全部 IO 节点与 helper 接入 await。
4. 增加 finish 节点。
5. 在不启用停止按钮前验证原有五种意图正常。

### 阶段三：运行管理与 checkpoint

1. 实现 RunManager 和统一 worker。
2. 普通提问与 HITL resume 共用 run_id。
3. 实现 `/chat/stop`。
4. 实现 stopped baseline 与 `as_node="finish"` 恢复。
5. 修正 GET session 的真实 HITL 状态。
6. 接入删除会话和服务关闭流程。

### 阶段四：前端

1. 前端生成 session_id/run_id。
2. 增加停止按钮与状态展示。
3. 处理 AbortError、停止失败、完成竞争和旧响应隔离。
4. 增加刷新后的活跃 run 与 HITL 恢复。

### 阶段五：联调与文档回收

1. 按第 15 节验收。
2. 更新 SPEC/SDD 的实际完成状态。
3. car-rag、car-agent 分别提交，部署时先启动新版 car-rag，再启动新版 car-agent。
4. 两个服务均使用单 worker。

---

## 15. 验收矩阵

### 15.1 各执行阶段停止

| 场景 | 预期 |
|---|---|
| route/意图分类中停止 | 不进入后续节点，不写 assistant |
| rewrite 中停止 | 不调用 RAG |
| RAG 请求中停止 | Agent 断开等待，car-rag 收到 stop；检索迟到返回后不再 generate |
| HITL 暂停时停止 | interrupt 清除，确认条消失，无 assistant |
| 同意联网后的 web_search 中停止 | 不进入 compose_mixed，ddgs 迟到结果丢弃 |
| compose_mixed 中停止 | LLM 请求取消，不写 mixed 答案 |
| search 意图搜索中停止 | 不进入搜索整理阶段 |
| chat 意图生成中停止 | 不写闲聊答案 |
| incident RAG 中停止 | 不进入后续 compose |
| assistant 落库前停止 | 最终 checkpoint 不含本轮 assistant |

### 15.2 checkpoint 不变量

每次停止后检查：

```text
snapshot.next == ()
snapshot.tasks 无待执行项和 interrupt
messages == 停止前历史 + 本轮用户消息
answer == ""
sources == []
await_web_confirm == false
rag_result/web_result 等本轮字段已清空
```

停止后再提一个新问题，必须从 route 开始，不能续跑旧节点，不能重复追加被停止的用户消息。

### 15.3 竞争与异常

- 连续点击停止：只取消一次，最终均为 stopped。
- 停止与正常完成同时发生：要么 completed 且保留答案，要么 stopped 且无答案，不能混合。
- 旧 run_id 停止新 run：返回 409，新 run 不受影响。
- 运行中重复发送：返回 409。
- 新会话首问停止：会话和用户消息保留，可继续提问。
- 停止 car-rag 不可用时的通知：本地清理有界完成，日志明确下游通知失败，不伪报远程已停止。
- ddgs 迟到返回：不改变 stopped 状态，不写 web_result。
- 停止后刷新：用户消息仍在，无悬空确认条。
- 运行中刷新：能恢复 running 状态和停止按钮。
- 运行中删除会话：任务停止后才删除，不会重新写入孤儿 checkpoint。
- 服务关闭：活跃 worker 被取消并完成清理后才关闭 checkpoint。
- HITL 暂停后重启进程：能从 checkpoint 重建暂停 run，继续同意、拒绝或停止。
- 运行中进程异常退出：重启后发现无 interrupt 的 pending next，先恢复为 stopped，再接受新提问，不续跑旧节点。
- checkpoint 恢复失败：停止接口返回错误，run 为 failed，不得返回 stopped。

### 15.4 原有能力回归

- manual 库内命中直接回答并带 KB 来源。
- manual 库内未命中进入 HITL，同意和拒绝均正常。
- search 直接联网并标注网络来源。
- chat 不调用 RAG/搜索。
- session 清空、新建、删除行为不变。
- incident 一期 passthrough 行为不变。
- car-rag `/ask/stream` 现有行为不变。

---

## 16. 完成定义

只有同时满足以下条件，停止功能才算完成：

1. 前端停止按钮不再只是取消 fetch。
2. 普通提问和 HITL 续跑都可停止。
3. `/chat/stop` 返回 stopped 时，checkpoint 清理已经完成。
4. 任意停止点的 `snapshot.next` 都为空，下一次提问不会续跑旧任务。
5. car-rag 有独立的 run_id 停止入口，不依赖“断连可能被服务端感知”的假设。
6. 同步线程的停止边界在日志和文档中准确表达，不承诺物理终止。
7. 完成/停止竞争、重复停止、新会话首问、刷新和删除会话均有确定行为。
8. 原有问答、HITL 和会话能力回归通过。

---

## 17. 实施回收（2026-11-27）

- 已完成本方案第 13 节列出的 car-agent、car-rag 和静态前端改动，未加入 scope、clarify、SSE 或其他额外设计。
- Python 全量语法检查、前端 JavaScript 语法检查和 git diff 格式检查通过。
- 使用真实 LangGraph + AsyncSqliteSaver 和受控外部 IO，已验证普通完成、运行中停止、重复停止、停止后新提问、HITL 同意联网、HITL 暂停停止、HITL 续跑停止、进程重启恢复、遗留 pending 恢复、运行中删除和服务关闭。
- car-rag 的 stopped、重复 stopped、completed、not_running 状态已通过接口函数级验证。
- 真实 DeepSeek、car-rag 模型检索、搜索引擎及浏览器端到端验收需在部署运行环境继续执行，本节不将其虚假标记为已通过。
