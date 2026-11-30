# car-agent 软件设计说明书（SDD）

| 项 | 内容 |
|---|---|
| 文档类型 | Software Design Description |
| 系统 | car-agent |
| 版本 | 1.12 |
| 状态 | 已定稿（1.12 库外车型由 LLM 提取，只影响本轮不写记忆） |
| 依据 | [SPEC.md](./SPEC.md) v1.9 |

本文描述 **怎么做**：进程边界、模块、LangGraph、数据、接口字段、目录。需求编号（FR-*）指向 SPEC，不在此重复验收语句。

---

## 1. 设计目标与原则

1. 编排与检索分离：LangGraph 在 car-agent；向量检索在 car-rag。
2. 库内拆分不在 Agent 做第二遍。对比整句交给 `/ask`，RAG 内部分组检索并返回主体级 coverage。
3. 联网只发生在 Agent，且默认 HITL（SPEC FR-QA-04/08）。
4. 状态字段隔离：RAG / Web / 安全裁决互不覆盖。
5. 多 Agent 只服务异常处置：四角色目标冲突（忠实手册 / 覆盖时效 / 偏安全），因此用子图并行 + 对账，而不是一张 prompt。
6. 一期不引入 MCP、Postgres、Redis、Tavily、LangSmith、Deep Agents。
7. LangSmith 只做追踪，不改变图语义；第三期接入。
8. Deep Agents 不是主编排。只作为第四期 `research` 边上的子图；手册 / HITL / incident 始终由 LangGraph 确定性边处理。
9. 不考虑旧用户兼容与 fallback 分支；过渡策略在 RAG 提供 coverage 后删除，不长期保留两套路径。

---

## 2. 逻辑架构

```
+------------------+          HTTP           +------------------+
|  static/index    | <---------------------> |  FastAPI :8081   |
+------------------+                         |  api/main.py     |
                                             +--------+---------+
                                                      |
                                             +--------v---------+
                                             |  LangGraph       |
                                             |  checkpointer    |
                                             +--+-----------+---+
                                                |           |
                                   HTTP /ask    |           | Tavily
                                                v           v
                                          car-rag:8000   web_search
```

| 模块 | 职责 | 对应需求 |
|---|---|---|
| api | HTTP 适配、会话 CRUD 入口 | FR-SES、7.1 |
| graph | 意图、改写、HITL、生成 | FR-QA、FR-INT |
| graph/incident | 四角色子图：并行取证 + 安全对账 | FR-INC |
| graph/research | 第四期：Deep Agents 子图，仅调研 | FR-RSH |
| tools/rag_client | 调用 car-rag | FR-QA-01、FR-MEM-03、FR-INC-09 |
| tools/web_search | 搜索引擎 | FR-QA-06/08、FR-INC-05 |
| memory/sessions | 会话列表 SQLite | FR-SES-01/02/05 |
| prompts / skills | 节点提示与工具包说明 | 实现约束 |

运行时只有 LangGraph。Skill 是提示 + 工具入口的目录约定，不是第二套引擎。

---

## 3. 与 car-rag 的接口设计

### 3.1 当前请求契约

```json
{
  "question": "领克03和BMW M240怎么比",
  "run_id": "本轮唯一标识",
  "vehicle": {"brand": "BMW", "model": "X3", "year": "2024"},
  "required_doc_types": ["用户手册"]
}
```

- `POST /ask` 执行检索与生成；`vehicle` 为 null 时由问句路由提取车型，对比题不套单车过滤。
- `vehicle` 只来自本轮 `effective_vehicle`，不拼进问句；`required_doc_types` 同时约束点查证据和 coverage。
- `POST /retrieve` 使用 `{question, run_id, top_k=5}`，只检索不生成，并返回完整 `vehicle_options`。
- 两类请求共用 run 注册表和 `POST /ask/stop {run_id}`；已完成的探测可由同轮 `/ask` 复用 run_id，活跃任务冲突仍返回 409。

### 3.2 当前响应契约

```json
{
  "answer": "string",
  "sources": [
    {
      "page": 12,
      "chapter": "string",
      "section": "string",
      "text": "string",
      "brand": "BMW",
      "model": "X3",
      "doc_type": "用户手册",
      "score": 0.82,
      "is_table": false
    }
  ],
  "grounded": true,
  "coverage": {
    "found": [{"brand": "领克", "model": "03"}],
    "missing": [{"brand": "BMW", "model": "M240i"}]
  }
}
```

`/retrieve` 返回 `{sources, vehicle_options}`，不调用生成模型。

### 3.3 coverage 与仅缺失侧联网

1. RAG 对比拆问后保留 `{query, subject, nodes}` 分组，逐组检查 `required_doc_types`，不能因存在配置表就把用户手册判为 found。
2. `grounded` 表示是否存在所需类型证据；无显式主体且整问未命中时，coverage 可以为空而 grounded=false。
3. Agent 的 gate 以 `coverage.missing` 或 `grounded=false` 判定 HITL，并将 missing 原样写入 `pending_web`。
4. compose_partial 先给库内答案和出处，再列缺失主体；web_tool 去掉原问句中已命中主体，只保留 pending_web 与信息需求。
5. 同意联网后不重查 rag_result；拒绝联网保留已展示的库内部分。

### 3.4 clarify 探测契约

- `POST /retrieve` 返回 sources 的 `brand/model/score/text` 和库内完整 `vehicle_options`。
- `clarify_probe` 只分析分布与分数；`clarify_interrupt` 是独立节点，resume 不会重复探测。
- 探测和正式问答共用原 run_id，取消任一阶段都通知 car-rag 停止同一 run_id。

---

## 4. LangGraph 设计

### 4.1 AgentState

```python
class AgentState(TypedDict):
    session_id: str
    run_id: str                 # 一轮完整提问标识，HITL 续跑复用
    user_id: str
    messages: list
    raw_input: str
    intent: str                 # session | chat | manual | search | incident | research（四期）
    vehicle_memory: dict | None  # 跨轮保存，显式库内单一车型或澄清确认时更新
    effective_vehicle: dict | None  # 仅本轮；显式车型优先，否则沿用 memory
    explicit_vehicle: dict | None  # 本轮明确提到的车辆主体，含库外品牌
    rewrite_query: str
    pending_web: list           # [{brand, model}, ...]
    await_clarify: bool         # 仅 clarify：等待用户选择车型（二期）
    clarify_options: list       # 库内车型清单 [{brand, model}, ...]（二期）
    incident_brief: dict | None # 仅 incident：rewrite_incident 写出
    rag_result: dict | None
    web_result: dict | None
    safety_verdict: dict | None
    answer: str
    sources: list
    await_web_confirm: bool
```

写权限：

| 字段 | 允许写入的节点 |
|---|---|
| incident_brief | rewrite_incident |
| rag_result | rag / rag_expert |
| web_result | web / web_scout |
| safety_verdict | safety_judge |
| await_web_confirm, pending_web | gate / compose_partial |
| await_clarify, clarify_options | clarify_probe / clarify_incident / clarify_interrupt |
| vehicle_memory | route 检测显式库内单一车型；clarify_interrupt 收到选择后写入；库外车型不写入 |
| effective_vehicle | route / rewrite / clarify_probe / clarify_incident / clarify_interrupt |
| explicit_vehicle | route / rewrite |
| answer, sources | 各 compose / chat / session |

同意联网后禁止清空或重写已成功的 `rag_result`。

### 4.2 主图

```
START → route
          ├─ session  → respond → END
          ├─ chat     → respond → END
          ├─ search   → rewrite → rag → web → compose_mixed → respond → END
          ├─ incident → [二期子图] → respond → END
          ├─ research → [四期 4.5] → respond → END
          └─ manual   → [4.3] → respond → END
```

- `thread_id = session_id`
- Checkpointer：`AsyncSqliteSaver` → `data/graph.sqlite`
- 所有业务分支汇聚到无副作用的公共 `finish` 节点，再进入 END；停止恢复通过 `as_node="finish"` 写入确定终止态。
- 一期：`route` **必须**能输出 `incident`；子图未完工时边临时接到 `manual`，但 `intent` 字段仍记 `incident`，且 **禁止** 对该意图走 HITL 确认框（SPEC 10.1）。二期删除该临时边，改挂 4.4 子图。
- 一～三期：`route` 枚举不含 `research`；调研话术走 `manual`（SPEC FR-INT-02）。四期才增加该枚举与边。
- `route` 先用精确症状规则识别明确 incident；未命中时由 LLM 结合最近对话判断 session/chat/manual/search/incident，覆盖规则未表达的异常语义。
- `route` 输出枚举以外的值视为实现错误，不得静默当 chat

意图到边：

| 信号 | intent | 边 |
|---|---|---|
| 新建/删除/切换对话 | session | session |
| 问候、闲聊 | chat | chat |
| 本句明确上网 | search | search |
| 灯/异响/焦味/还能开吗 | incident | 一期→manual |
| 明确调研/改装方案搜集（四期） | research | 4.5 |
| 其余知识问答、追问、对比 | manual | manual |
| 已 interrupt，消息为确认 | （不 route） | Command.resume |

### 4.3 manual 子图【二期已实现】

```
rewrite → clarify_probe ──┬─ 无歧义/本轮车型已定 → rag_tool → gate
                          │                       ├─ missing 空且 grounded → compose_kb
                          │                       └─ missing/未命中 → compose_partial
                          │                                      → interrupt(web_confirm)
                          │                                      ├─ false → END
                          │                                      └─ true → web_tool → compose_mixed
                          └─ 跨车型歧义 → clarify_interrupt
                                           └─ resume(车型) → 写记忆和本轮车型 → rag_tool
```

#### clarify 节点

判定顺序（纯规则，无 LLM；宁可少问）：

1. 本轮 `effective_vehicle` 已确定，或 rewrite_query 已含车型/品牌词 → 直接 rag。
2. 否则 `clarify_probe` 调 `/retrieve`（top_k=5，只检索不生成）。
3. sources 无车型 → 直接 rag，由 coverage/grounded 决定后续 HITL；集中于单一车型 → 仅本轮采用该车型。
4. 跨 ≥2 车型时，`top1 < 0.35` 或 `top1-top5 < 0.05` → `await_clarify=true`，选项使用 RAG 返回的完整 `vehicle_options`。
5. 结果有显著领先车型 → 只写本轮 `effective_vehicle`，不写跨轮记忆。
6. `clarify_interrupt` 发出 `{type:"clarify", clarify_options}`；RunManager 进入 `awaiting_clarify`。
7. 前端以 `clarify_answer` 和原 run_id 续跑；RunManager 将封闭选项映射为 Vehicle，resume 只回到 interrupt 节点，写 `vehicle_memory` 与 `effective_vehicle`，随后 rag，不重新 route 或 probe。

停止澄清暂停或其后续跑时，baseline 保留已确认 vehicle_memory，清除 await_clarify、clarify_options、effective_vehicle 等临时态。
`compose_partial` 正文结构（顺序固定）：

1. 库内已有（含出处）
2. 明确缺失主体
3. 询问是否联网补齐后再对比/补充

`compose_mixed` 正文结构：

1. 库内部分（只引用 `rag_result`）
2. 标题为「以下来自网络检索」的段落（只引用 `web_result`）
3. 若为对比：基于 1+2 的对比，对比句中不得把网络事实说成手册规定

`search` 路径不 interrupt：rewrite → rag（允许为空）→ web → compose_mixed。

### 4.4 incident 子图（多 Agent 协同）

本子图是 LangGraph 上多 Agent 的唯一落地。普通问答、HITL、对比 **不** 进此图。

#### 4.4.1 为何是多 Agent 而不是多工具

| 角色 | 优化目标 | 只写字段 | 禁止 |
|---|---|---|---|
| 主控 coordinator | 听懂、拆任务、把四段话给人看 | 不写证据字段 | 自己编安全等级 |
| 手册专家 rag_expert | 忠实手册原文与页码 | `rag_result` | 读网页、猜召回 |
| 联网侦察 web_scout | 召回/通病/时效 | `web_result` | 把网页写成手册 |
| 安全裁决 safety_judge | 偏安全的对账 | `safety_verdict` | 发明新事实；改写 rag/web 原文 |

同一模型既检索又当安全官会把论坛和手册混在一句里。因此：并行、字段隔离、汇合后再裁决。

#### 4.4.2 图结构

```
clarify_incident          # 无 effective_vehicle 时确认车型；有车型直接跳过
        │
        ├─ clarify_interrupt (awaiting_clarify) → resume 写记忆与本轮车型
        ▼
rewrite_incident          # 抽出症状：灯色/闪烁/异响位置等
        │
        ├─ rag_expert     # 固定并行边，只调知识库，携带 effective_vehicle
        └─ web_scout      # 只调搜索；查询绑定同一 effective_vehicle + 症状
                │
                ▼
         safety_judge     # 只读 rag_result + web_result
                │
                ▼
         compose_incident # 四段固定结构
```

- 使用 LangGraph 并行边（fan-out/fan-in），两侧同时写入不同 state 键。
- 不使用联网确认 HITL；仅在无车型时使用 `clarify_interrupt`。
- 不复用 `gate`。
- `web_scout` 使用 Tavily（basic 深度），查询仅由 `effective_vehicle`、首句核心症状和「召回 通病」组成，不携带整句追问。
- `web_scout` 失败：`web_result={items:[], error}`，裁决仍进行，网络补充段写明未检索到。
- `rag_expert` 无命中：`rag_result.grounded=false`，裁决按 SPEC FR-INC-08。

#### 4.4.3 safety_verdict

```python
{
  "level": "continue" | "check_soon" | "stop_now",
  "reason": "string",           # 对内，给 compose 用
  "manual_level": "continue" | "check_soon" | "stop_now" | "unknown",
  "web_tightened": bool         # 是否因网络把等级收紧
}
```

对账规则（实现必须写成代码，不得只写在 prompt 里）：

1. 从手册文本映射 `manual_level`（停车/关闭发动机/立即 → `stop_now`；尽快检查/进站 → `check_soon`；可继续/正常现象 → `continue`；无命中 → `unknown`）。
2. `manual_level == stop_now` → 最终 `level = stop_now`，忽略网络中任何「还能开」。
3. `manual_level == check_soon` → 最终不得为 `continue`；网络召回/通病可将 `web_tightened=true` 且 `level=stop_now`。
4. `manual_level == continue` → 默认同；网络召回可收紧为 `check_soon`（或明确「立即停驶」的官方通告则为 `stop_now`）。
5. `manual_level == unknown` → 至少 `check_soon`；用户已描述烟雾、无法行驶、强烈焦味 → `stop_now`。

禁止用 LLM 自由输出 level。当前 manual_level 也由关键词代码提取，最终比较全部在 `safety.py` 完成。

#### 4.4.4 compose_incident 输出

对用户四段，顺序固定：

1. 现在怎么做：由 `level` 通过确定性模板映射短指令，不调用 LLM。
2. 手册依据：只引用 `rag_result`。
3. 网络补充：只引用 `web_result`；空则写「未检索到公开补充」并保留该段。
4. 建议追问：按 brief 中缺失的灯色、闪烁、部位和伴随症状确定性生成。

`sources` 中 kb/web 的 `origin` 仍分开。

#### 4.4.5 二期实现【已完成】

`src/graph/nodes/incident.py` 的 `build_incident_subgraph()` 直接编译完整并行图。原一期 passthrough 已删除，主图仍只依赖该稳定导出，不经过 manual gate 或联网确认。

#### 4.4.6 交互协议（实现契约）

角色之间 **不互发自然语言**，没有 mailbox / scratchpad。唯一信封是 `AgentState`。字段 schema 以 `src/graph/contracts.py` 为准，本节是语义约束。

##### 进入条件

主图 `route` 已写入 `intent="incident"` 和本轮 `effective_vehicle`。子图入口只读：`session_id`、`raw_input`、`messages`、`effective_vehicle`、`intent`。禁止在子图内改 `intent`。无 `effective_vehicle` 时先由 `clarify_incident` 澄清车型，再进入取证。

##### 角色 I/O

| 步骤 | 节点 | 读 | 写 | 禁止 |
|---|---|---|---|---|
| 0 | clarify_incident | raw_input, effective_vehicle | await_clarify, clarify_options | 按检索分数自动选车；调知识库生成 |
| 1 | rewrite_incident | raw_input, messages | incident_brief, rewrite_query | 调知识库/搜索；写 rag/web/verdict |
| 2a | rag_expert | incident_brief, rewrite_query, effective_vehicle | rag_result | 读/写 web_result；猜召回 |
| 2b | web_scout | incident_brief, effective_vehicle | web_result | 读/写 rag_result；把网页写成手册 |
| 3 | safety_judge | incident_brief, rag_result, web_result | safety_verdict | 改写 rag/web 原文；直接写 answer |
| 4 | compose_incident | 上三者 + verdict | answer, sources；await_web_confirm=false | 自己计算 level；调工具 |

`incident_brief`：

```python
{
  "symptom": "lamp" | "noise" | "burn_smell" | "leak" | "other",
  "lamp_color": "red" | "yellow" | "other" | None,
  "flashing": bool | None,
  "location": str | None,
  "can_drive_asked": bool,
  "user_severity": "smoke" | "cannot_drive" | "strong_odor" | None
}
```

`rag_result` / `web_result` / `safety_verdict` 见 3.2 与 4.4.3。incident 路径的 `web_result.query` 必须由真实症状 + effective_vehicle 拼出，禁止复用 HITL 的 `pending_web`。安全收紧只扫描网页 title/snippet，不扫描 query 本身。

##### 并行与汇合

```
rewrite_incident 完成
        │
        ├─ rag_expert  ─┐
        └─ web_scout   ─┴─ 两侧都返回（含失败信封）→ safety_judge → compose_incident
```

1. `rewrite_incident` 未完成前，两侧不得启动。
2. 两侧同时执行，互不等待、互不改对方键。
3. `safety_judge` 的入边是 **fan-in**：缺任一侧结果不得进入（失败也必须写出合法信封后再汇合）。
4. `safety_judge` 之后禁止再调 rag/web。
5. 不使用 `interrupt`、不经过 `gate`。

LangGraph 用并行边实现，不用 Send 动态派发（本期角色固定为 2 路取证）。

##### 失败信封（指定语义，不是兜底分支）

| 情况 | 写入 | 后续 |
|---|---|---|
| rag 无命中 / 空 sources | `rag_result.grounded=false`，sources=[] | 裁决走 FR-INC-08 |
| rag HTTP 失败 | 本轮 `/chat` 503，不自动改走 web 单独裁决 | 与 NFR、SDD §11 一致 |
| web 超时或引擎失败 | `web_result={items:[], error}` | 裁决照常；网络段写明未检索到 |
| 两侧都空 | grounded=false 且 items=[] | 至少 `check_soon`；有烟雾/无法行驶/强烈焦味则 `stop_now` |

##### 对账执行位置

`manual_level` 允许用关键词规则（可辅以 LLM 抽取），**最终 `level` 必须经 `src/graph/safety.py` 的 `reconcile_verdict`**。LLM 若输出 level，节点必须丢弃，不得写进 state。

硬约束（代码断言，不是提示词）：

- `manual_level=stop_now` → 最终必为 `stop_now`
- 最终等级对手册的偏序不得改松：`stop_now` ≯ `check_soon` ≯ `continue`（≯ 表示不得变为更松）
- `web_tightened=true` 仅当最终等级 **严于** `manual_level`（manual 为 unknown 时为 false）

##### 对用户的唯一出口

只有 `compose_incident` 写 `answer`。四段标题与顺序固定，见 4.4.4。`sources[].origin` 为 `kb` 或 `web`，不得混写。

##### 隔离（编译期/评审期对照）

| 对象 | 规则 |
|---|---|
| HITL / gate | incident 子图不得 import 或调用 `gate`；`await_web_confirm` 离开子图时必须为 false |
| pending_web | incident 不读不写 |
| research / Deep Agents | 本子图不引用；一～三期不存在 `research.py` |
| 主控 | 无独立 LLM 节点；coordinator 职责拆在 rewrite_incident + compose_incident |
| 其它车型 | rag_expert 与 web_scout 使用同一 `effective_vehicle` |

##### API 稳定点

- 导出：`build_incident_subgraph()`，返回已 compile 的完整并行子图，作为主图 `incident` 节点。
- 节点位于 `incident.py` / `safety.py`；compose_incident 不调用 LLM，操作指令由 level 直接映射。

### 4.5 research 子图（第四期，Deep Agents）

主图仍是 LangGraph。Deep Agents 只挂在 `intent=research` 这一条边上，作为一颗子图调用。一～三期 **不** 创建 `research.py` 空包装，四期一次性添加。

```
rewrite → rag → gate_research
                    ├─ 库已足够且用户未要求上网 → compose_kb
                    ├─ 需出库且未授权 → compose_partial → interrupt（复用 HITL）
                    └─ 已授权 / 本句明确上网调研 → deep_agents → compose_research → respond
```

约束：

- `deep_agents` 节点输入：`rewrite_query`、`scope`、只读的 `rag_result`（库内已有，禁止节点写回覆盖）。
- 输出只写入 `web_result`（或单独 `research_result`，origin 一律 `web`）。
- 工具：允许 web_search；允许只读调用 rag_client。禁止调用 `safety_judge`，禁止产出 `safety_verdict`。
- 用户中途改口问灯/还能开吗：本轮结束后下一次 `route` 走 incident，不在 Deep Agents 内部自己裁决。
- 超时与步数上限必须有（实现时写死最大工具轮次），禁止无限规划。

`compose_research`：先知识库段，后「以下来自网络检索」的调研整理；结尾提示改装/第三方信息须自行核实（FR-RSH-07）。

### 4.6 节点职责

| 节点 | 输入 | 输出 | 说明 |
|---|---|---|---|
| route | raw_input, vehicle_memory | intent, vehicle_memory, effective_vehicle, explicit_vehicle | incident 规则前置，其余由 LLM 分类并提取车辆主体；显式库内单一车型覆盖已有记忆 |
| rewrite | messages, vehicle_memory | rewrite_query, effective_vehicle | 消解指代后重新计算本轮车型 |
| clarify_probe | effective_vehicle, rewrite_query | await_clarify, clarify_options, effective_vehicle | 纯规则；只调用一次 `/retrieve` |
| clarify_interrupt | clarify_options | vehicle_memory, effective_vehicle | 独立 HITL 节点，原 run_id resume |
| rewrite_incident | raw_input, messages | incident_brief, rewrite_query | 抽症状；不调工具 |
| rag | rewrite_query, effective_vehicle | rag_result | HTTP `/ask` + required_doc_types |
| gate | rag_result | pending_web, await_web_confirm | 纯规则，不调 LLM；intent=incident 时跳过 |
| web | pending_web 或 rewrite_query | web_result | DuckDuckGo |
| compose_* | 对应 result | answer, sources（origin=kb\|web） | 见 4.3 / 4.4.4 |
| session | raw_input | answer | 列表操作的自然语言回执可选；删除走 API 为主 |
| chat | messages | answer | 不调工具 |
| respond | answer | messages 追加 | 若 await_web_confirm 则 interrupt |
| rag_expert | rewrite_query, effective_vehicle | rag_result | 仅 incident |
| web_scout | 症状 + effective_vehicle | web_result | 仅 incident |
| safety_judge | rag_result, web_result | safety_verdict | 规则对账 + 有限抽取 |
| compose_incident | 上三者 | answer, sources | 四段结构 |
| deep_agents | rewrite_query, scope, rag_result（只读） | web_result / research_result | 仅四期 research |
| compose_research | rag_result + 调研输出 | answer, sources | 库/网分段 |

### 4.7 本轮运行与停止【已实现】

详细契约见 [stop-task-design.md](./stop-task-design.md)，实现要点：

- `api/run_manager.py` 以 session 为粒度保存当前或最近一次 `RunRecord`，状态为 running、stopping、awaiting_web_confirm、awaiting_clarify、completed、stopped、failed。
- 每轮由独立 asyncio.Task 覆盖 `graph.ainvoke`、HITL 续跑、assistant 落库和响应构造；`/chat` 通过 shield 等待，浏览器断连不等于停止。
- stop 只 cancel 一次，并等待 worker 将 stopped baseline 通过 `as_node="finish"` 写入 checkpoint；只有 next 和 interrupt 均为空才返回 stopped。
- LLM、RAG HTTP 和全部 IO 节点异步化；car-rag 检索通过有界 to_thread 执行，Tavily 搜索原生异步，迟到结果不写 checkpoint。
- `/chat`、`/chat/stop`、GET session 共用 session 级恢复临界区；可重建 HITL 记录，或将进程异常遗留的 pending checkpoint 恢复为 stopped。
- 删除会话和服务关闭均先等待活跃 worker 收口；运行注册表为单进程内存状态，不引入独立任务数据库。

---

## 5. 数据设计

### 5.1 graph.sqlite

LangGraph 托管。业务代码不直接改表。按 `thread_id` 恢复 `messages`、`rag_result`、`pending_web`。

### 5.2 sessions.sqlite

表 `sessions`：

| 列 | 类型 | 说明 |
|---|---|---|
| id | TEXT PK | 等于 thread_id |
| user_id | TEXT | 一期可用固定默认用户 |
| title | TEXT | 首条用户问题截断 |
| created_at | TEXT | ISO8601 |
| updated_at | TEXT | ISO8601 |

删除：先删 checkpoint 中该 thread，再删本行。

### 5.3 车型记忆

`vehicle_memory` 随 AgentState 存入 graph.sqlite，跨轮恢复；`effective_vehicle` 每轮重算。不另建 profile 表，sessions.sqlite 只保存列表元数据。

车型与品牌识别共用 `VEHICLE_CATALOG`：别名统一归一化后匹配，长别名优先，数字别名检查相邻数字边界；年款仍由单一正则提取。

库内车型由目录精确匹配；库外车辆主体由 LLM 提取（incident 规则命中时单独调用），是否库内由代码做目录成员判断，不用黑名单正则。库外车型只写入 `explicit_vehicle` 和本轮 `effective_vehicle`，不覆盖 `vehicle_memory`。

---

## 6. car-agent HTTP 设计

Base URL：`http://127.0.0.1:8081`

### 6.1 POST /chat

请求：

```json
{
  "session_id": "string",
  "run_id": "string",
  "message": "string | null",
  "web_confirm": "boolean | null",
  "clarify_answer": "string | null"
}
```

规则：

- `session_id`、`run_id` 均为前端生成的必填 UUID；新会话首问也先确定 session_id。
- 正常提问：`message` 必填，`web_confirm/clarify_answer` 为空；每次使用新 run_id。
- 确认联网：复用暂停时的 `session_id/run_id`，`web_confirm` 必填，`message` 可空；内部 `Command.resume`。
- 非等待联网确认时传 `web_confirm` → 400。
- 等待车型澄清：复用原 run_id，`clarify_answer` 为封闭选项之一，其他字段为空；RunManager 映射成 Vehicle 后 resume 到 clarify_interrupt，不重新 route 或 probe。
- `web_confirm` 与 `clarify_answer` 必须且只能提供一个；暂停时发送新 message 返回 409，不自动取消旧 run。

响应：

```json
{
  "session_id": "string",
  "run_id": "string",
  "status": "completed | awaiting_web_confirm | awaiting_clarify | stopped",
  "title": "string",
  "intent": "string",
  "answer": "string",
  "sources": [
    {
      "origin": "kb | web",
      "title": "string",
      "url": "string | null",
      "page": "int | null",
      "chapter": "string | null",
      "section": "string | null"
    }
  ],
  "await_web_confirm": false,
  "await_clarify": false,
  "clarify_options": [],
  "pending_web": []
}
```

### 6.2 POST /chat/stop

请求：`{session_id, run_id}`。running/stopping 时等待 worker 取消和 checkpoint 恢复；awaiting_web_confirm/awaiting_clarify 时直接清除 interrupt；重复停止不重复 cancel。

成功响应：`{session_id, run_id, status: "stopped | completed"}`。run_id 不匹配返回 409，未找到运行记录返回 404，清理失败返回错误且不得伪报 stopped。

### 6.3 GET /sessions

`[{id, title, updated_at}]`，按 updated_at 降序。

### 6.4 GET /sessions/{id}

`{id, title, messages[], vehicle_memory, run_id, run_status, await_web_confirm, await_clarify, clarify_options, pending_web, pending_answer, pending_sources}`

`messages` 和真实 interrupt 从 checkpoint 读取；pending_* 用于刷新后重绘暂停答案与出处。run_status 还包含 running/stopping/completed/stopped/failed/idle。不存在 404。

### 6.5 DELETE /sessions/{id}

204。不存在 404。运行中先停止并等待收口，再调用 `adelete_thread` 和删除 sessions 元数据；删除期间禁止同 session 新 run。

### 6.6 GET /health

`{status: "ok", rag: "ok"|"down"}`。rag 探活失败不阻止 agent 进程启动，但 /chat 在 rag 不可用且需要检索时返回 503。

---

## 7. Prompt 与 Skill

### 7.1 提示文件（一期）

`src/prompts/`：

| 文件 | 节点 |
|---|---|
| route.md | route |
| rewrite.md | rewrite |
| compose_kb.md | compose_kb |
| compose_partial.md | compose_partial |
| compose_mixed.md | compose_mixed |
| chat.md | chat |

约束写入提示：compose_mixed 禁止将网页写为「手册规定」；web 只搜 pending_web。

incident 角色提示一期即提交（节点函数同期落地，不得合并成一份）：`rewrite_incident.md`、`rag_expert.md`、`web_scout.md`、`safety_judge.md`、`compose_incident.md`。

二期补充：`clarify.md`（clarify 节点追问话术，车型选项从库内清单动态渲染，不进提示文件硬编码）。

### 7.2 Skill 目录（约定）

`src/skills/<name>/` 含说明与工具入口引用：

- `lookup_manual`
- `web_search`
- `rewrite_query`

二期：`safety_triage`（安全裁决规则说明 + 等级映射，供 safety_judge 节点加载）。

第一期节点可直接 import tools，不强制动态加载 Skill。目录先建齐，避免二期再拆。

### 7.3 MCP

一期不实现。tools 保持函数接口，便于日后换适配器。

---

## 8. 前端设计

单页 `static/index.html`：

- 左：会话列表，新建/删除/切换。
- 右：消息列表；kb / web 出处样式不同。
- `await_web_confirm`：固定确认条，按钮调用 `/chat` 且 `web_confirm` true/false，复用原 run_id。
- 前端生成 session_id/run_id，维护 currentRunStatus 与 AbortController；停止以后端 `/chat/stop` 结果为准，成功后重新加载 checkpoint 消息。
- 刷新后仅对 running/stopping run 轮询 GET session；awaiting_web_confirm 恢复确认条，stopped 显示轻量提示。
- 切换会话不隐式停止其他会话任务；旧响应必须经 session_id/run_id 隔离。
- 不引入独立前端工程。

---

## 9. 代码结构与依赖

```
car-agent/
  docs/SPEC.md
  docs/SDD.md
  src/
    api/main.py
    api/run_manager.py          # 运行记录、worker、停止与恢复
    graph/state.py
    graph/contracts.py         # incident / rag / web / verdict 信封
    graph/safety.py            # reconcile_verdict，对账必须走这里
    graph/router.py
    graph/graph.py
    graph/nodes/
      route.py
      session.py
      chat.py
      rewrite.py
      rag.py
      gate.py
      web.py
      compose.py
      incident.py          # 并行取证 + 安全对账 + 确定性四段回复
      research.py          # 第四期才添加，勿在一～三期建空文件
    tools/rag_client.py
    tools/web_search.py
    memory/sessions.py
    skills/...
    prompts/...
  static/index.html
  data/                    # gitignore
  requirements.txt
  .env.example
```

依赖：`langgraph`、`langgraph-checkpoint-sqlite`、`aiosqlite`、OpenAI 异步兼容客户端、`fastapi`、`uvicorn`、`httpx`、`tavily-python`。

环境变量：

| 变量 | 默认 |
|---|---|
| AGENT_PORT | 8081 |
| RAG_URL | http://127.0.0.1:8000 |
| 与 LLM 相关 | 与 car-rag 相同命名，避免两套 Key 语义 |
| LANGSMITH_TRACING | 第三期：false；true 时启用 |
| LANGSMITH_API_KEY | 第三期，未设置则关闭追踪 |
| LANGSMITH_PROJECT | car-agent |

独立 venv，不把 car-rag 加进 PYTHONPATH。

---

## 10. 实现分期（对 SPEC 第 10 节）

### 10.1 第一期交付物【一期已完成】

- 主图 + manual HITL + search 直连。
- `route` 输出含 `incident`；`incident.py` 骨架与 passthrough（不 HITL）。
- sessions + AsyncSqliteSaver。
- rag_client 过渡 coverage。（注：一期实际以「sources 是否为空」判定 HITL；scope/coverage 已删除）
- DuckDuckGo。
- 静态前端。
- 无默认车型（FR-MEM-02）：scope 空时全库检索作答（FR-CLR-06），二期起由 clarify 接管。

### 10.2 第二期交付物【已实现】

- 完整 incident 子图：并行 rag_expert / web_scout → safety_judge 规则对账 → 确定性 compose_incident。
- clarify_probe + clarify_interrupt + `/retrieve`：封闭式车型选择、原 run_id 续跑、刷新和停止恢复。
- vehicle_memory / effective_vehicle 分层记忆；`/ask` 结构化 vehicle + required_doc_types。
- 主体级 coverage、compose_partial 和 pending_web 仅缺失侧联网；一期整问级猜测已删除。
- 未接 LangSmith、Deep Agents。

### 10.3 第三期交付物（LangSmith）

- 接入 LangSmith 追踪，见第 12 节。
- 不改节点业务逻辑、不改 HTTP 契约、不改前端。
- 不接 Deep Agents。

### 10.4 第四期交付物（Deep Agents）

- `route` 增加 `research`。
- `research.py`：HITL 与 4.5 子图；依赖 `deepagents`。
- 不改 incident 对账规则，不把 Deep Agents 接到 manual/search/incident。

### 10.5 模块与需求对照

| 模块 | SPEC |
|---|---|
| rag + compose_kb | FR-QA-01/02，UC-01 |
| rewrite | FR-INT-01，UC-02 |
| gate + interrupt | FR-QA-03～06，UC-03～05 |
| web + compose_mixed | FR-QA-07/08，UC-05/06 |
| search 边 | FR-QA-08，UC-06 |
| sessions + checkpointer | FR-SES，UC-07/08 |
| chat | FR-INT-03，UC-09 |
| incident 四角色子图 | FR-INC-01～09，UC-10～12 |
| safety_judge 规则 | FR-INC-04、UC-11 |
| clarify 节点 + /retrieve 探测 | FR-CLR-01～05，UC-17～19 |
| LangSmith tracing | FR-OBS-01～06，UC-13/14 |
| research / Deep Agents | FR-RSH-01～08，UC-15/16 |

---

## 11. 风险与约束（设计层）

| 项 | 处理 |
|---|---|
| 主体抽取错误导致该搜没搜 | RAG 分组覆盖 + required_doc_types 判定；Agent 不做第二套主体猜测 |
| interrupt 后用户发新问题而非确认 | awaiting_web_confirm/awaiting_clarify 均返回 HTTP 409；须先确认或停止本轮，不自动取消旧 run |
| car-rag 超时 | /chat 503，不降级为自动联网 |
| 搜索质量差 | 不保证正确，只保证标注（SPEC A-04） |
| 裁决被模型改松 | 手册映射、等级比较和最终操作指令均在代码中，compose 不调用 LLM |
| 异常协同退化为普通问答 | 主图 incident 直接挂完整并行子图，无 passthrough、gate 或 HITL |
| 追踪失败拖垮问答 | tracing 异常吞掉，不向用户抛错（NFR-07） |
| 过早接 LangSmith | 一、二期节点未稳，trace 无意义；固定第三期 |
| 用 Deep Agents 当主图 | 违反确定性 HITL 与安全对账；只挂 research 边 |
| 一～三期预留 deepagents 空包装 | SPEC FR-RSH-08：四期一次性加 |
| clarify 追问过于频繁打扰用户 | 阈值（`CLARIFY_SCORE_GAP`/`CLARIFY_CONF`）写在代码常量，上线后按真实查询调参；宁可少问（FR-CLR-05） |
| interrupt(clarify) 后用户发新问题而非选车型 | 与 web_confirm 一致返回 409；只有 clarify_answer 或停止可结束暂停，不静默改路由 |

---

## 12. LangSmith（第三期，最后做）

对应 SPEC FR-OBS。一、二期代码不 import LangSmith，不读相关环境变量。

### 12.1 接入方式

- 依赖：`langsmith`（随 LangGraph 生态，第三期写入 `requirements.txt`）。
- 使用 LangGraph 官方 tracing：进程启用 `LANGSMITH_TRACING=true` 后，`graph.invoke` / `graph.ainvoke` 自动上报。不另写一套 span SDK 包一层。
- `configurable.thread_id` 使用 `session_id`，保证 HITL interrupt 与 resume 落在同一 thread，控制台可按会话串起来（FR-OBS-04）。
- 每次 `/chat` 传入 `run_name`（如 `chat` / `chat-resume`）以及 metadata：`session_id`、`intent`（若已有）、`phase`。

### 12.2 必须能看见的字段

在节点返回或 `config.metadata` 中显式带上，避免只剩匿名 LLM 调用：

| 字段 | 来源 |
|---|---|
| intent | route |
| await_web_confirm, pending_web | gate / compose_partial |
| await_clarify, clarify_options | clarify_probe / clarify_interrupt |
| rag 是否调用、coverage.found/missing | rag |
| web 是否调用、结果条数 | web / web_scout |
| safety_verdict.level | safety_judge |

节点名与图上名称一致：`route`、`rewrite`、`clarify_probe`、`clarify_interrupt`、`rag`、`gate`、`web`、`compose_kb`、`compose_partial`、`compose_mixed`、`rag_expert`、`web_scout`、`safety_judge`、`compose_incident`。

### 12.3 开关与失败

- `LANGSMITH_TRACING` 非 true，或无 `LANGSMITH_API_KEY`：零上报，问答照常（UC-14）。
- 上报失败不得让 `/chat` 失败。不为此加业务 fallback 分支，只使用 SDK 默认的非阻塞上报。
- Key 不写入 span。

### 12.4 不做

- 前端展示 trace。
- 用 LangSmith 数据集做一期评测（评测仍在 car-rag）。
- 用 LangSmith 网关替换 LLM 调用。
- 一、二期提前埋点「以后接得上」的空包装器。第三期一次性接到 `graph.py` 的 invoke 入口即可。

---

## 13. Deep Agents 接入（第四期）

对应 SPEC FR-RSH。一～三期禁止 `import deepagents`。

- 运行时：LangGraph 主图 + 该边调用 Deep Agents（其底层也是 LangGraph，但产品上视为一颗黑盒工具节点）。
- 与 incident 的分工：异常协同是确定性四角色；调研是开放拆任务。二者不得共用子图。
- 与 HITL 的关系：出库调研走与 manual 相同的 `await_web_confirm`，同意后再进 `deep_agents`。
- 依赖写入第四期 `requirements.txt`，不提前加入。
- Deep Agents 内部子 Agent 不必映射成主图节点；主图只看到名为 `deep_agents` 的一步。
