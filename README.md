# car-agent 车主助手

基于 FastAPI、LangGraph 和 DeepSeek 的汽车问答 Agent。负责意图识别、车型记忆、多轮对话、人工确认、联网补充和异常处置；知识库检索与生成由独立的 car-rag 服务完成。

## 主要能力

- 五类意图：会话管理、闲聊、手册问答、联网搜索、异常处置。
- 安全分层路由：明确故障症状优先进入 incident，其余输入由 LLM 结合最近对话分类。
- 车型上下文：通过车型配置表识别品牌和车型，支持年款、跨轮记忆、多车型对比及车型澄清。
- 手册问答：按问题类型选择配置表或用户手册，并携带结构化车型过滤条件。
- 联网确认：知识库整体未命中或部分车型缺失时，经用户确认后联网补充。
- 异常处置：并行获取手册和网络证据，由确定性代码生成安全等级，网络证据只能收紧、不能放宽手册结论。
- 会话管理：持久化消息、车型记忆和运行状态，支持刷新恢复、HITL 续跑及停止本轮任务。
- 自带 Web 前端：提供会话列表、消息来源、车型选择、联网确认、复制和停止控件。

## 系统结构

```text
用户 / Web 前端
      |
      v
car-agent :8081
      |-- route：incident 规则前置，其余由 LLM 分类
      |-- manual：车型探测与澄清 -> RAG -> 覆盖率判断 -> 联网确认
      |-- incident：车型澄清 -> 手册与网络并行取证 -> 安全裁决
      |-- search / chat / session
      |
      +--> car-rag :8000（MCP）：检索、生成、主体级 coverage
      +--> DeepSeek：意图分类、问题改写和文本生成
      +--> Tavily：网络搜索
      +--> SQLite：会话元数据与 LangGraph checkpoint
```

## 环境要求

- Python 3.10+
- 可访问的 DeepSeek API
- 已启动的 car-rag 服务
- 联网补充和异常处置需要可访问外部搜索服务

## 安装与配置

```bash
cd car-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

编辑 `.env`：

```dotenv
AGENT_PORT=8081
RAG_MCP_URL=http://127.0.0.1:8000/mcp/
RAG_MCP_TOKEN=与 car-rag MCP_TOKENS 对应的 token（未开鉴权可留空）
TAVILY_API_KEY=联网搜索 Key
DEEPSEEK_API_KEY=你的 DeepSeek API Key
```

`AGENT_PORT` 是配置示例；使用下方命令启动时，以 uvicorn 的 `--port` 参数为准。

### LangSmith 链路观测

在 `.env` 中配置：

```dotenv
LANGSMITH_TRACING=true
LANGSMITH_ENDPOINT=https://api.smith.langchain.com
LANGSMITH_API_KEY=你的 LangSmith API Key
LANGSMITH_PROJECT=car-agent
```

启动后每次问答会自动上报 LangGraph 节点链路，并额外记录 DeepSeek 调用、car-rag 检索/问答和联网搜索的输入输出与耗时。不需要观测时设为 `false`。

## 启动

先启动 car-rag，并确认 `/mcp/` 可达：

```bash
curl http://127.0.0.1:8000/health    # 存活
curl http://127.0.0.1:8000/ready     # 就绪（模型/索引已加载）
```

再在 car-agent 目录启动：

```bash
source .venv/bin/activate
python -m uvicorn src.api.main:app --host 127.0.0.1 --port 8081
```

打开：

- Web 界面：http://127.0.0.1:8081
- 健康检查：http://127.0.0.1:8081/health
- API 文档：http://127.0.0.1:8081/docs

运行注册表和任务状态保存在进程内，必须使用单个 uvicorn worker，不要使用 `--workers` 或多进程启动。

## 核心流程

### 普通手册问答

1. 根据当前输入和会话记忆确定本轮车型。
2. 无车型时先调 MCP `retrieve` 工具探测；多车型且区分度不足时暂停，让用户选择。
3. 调 MCP `ask` 工具，传入 `vehicle` 和 `required_doc_types`。
4. `grounded=false` 或 `coverage.missing` 非空时，询问用户是否联网。
5. 用户同意后只补充缺失内容，并区分知识库与网络来源。

### 异常处置

1. 明确症状规则命中时直接进入 incident；其他输入仍可被 LLM 识别为 incident。
2. 没有当前车型时先澄清，不根据检索分数自动选车。
3. 手册专家与网络检索并行执行，两者使用同一车型范围。
4. 安全等级由代码统一裁决：`continue`、`check_soon` 或 `stop_now`。
5. 输出固定的手册依据、网络补充、安全结论和操作建议，不经过联网确认 HITL。

## HTTP 接口

### 发起提问

`POST /chat`

```json
{
  "session_id": "前端生成的会话 UUID",
  "run_id": "本轮任务 UUID",
  "message": "领克 03 的最高时速是多少"
}
```

每次新提问使用新的 `run_id`。同一会话存在运行中任务时，不能并发发起新提问。

### 车型澄清续跑

沿用被中断请求的 `session_id` 和 `run_id`：

```json
{
  "session_id": "原会话 UUID",
  "run_id": "原任务 UUID",
  "clarify_answer": "领克 03"
}
```

`clarify_answer` 必须能唯一匹配当前 `clarify_options` 中的车型。

### 联网确认续跑

```json
{
  "session_id": "原会话 UUID",
  "run_id": "原任务 UUID",
  "web_confirm": true
}
```

拒绝联网时传 `false`。每次续跑只能提供 `web_confirm` 或 `clarify_answer` 之一。

### 停止本轮任务

`POST /chat/stop`

```json
{
  "session_id": "原会话 UUID",
  "run_id": "原任务 UUID"
}
```

停止会清理本轮中间状态，保留会话历史、车型记忆和本轮用户消息，并通知 car-rag 停止同一个 `run_id`。

### 会话接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/sessions` | 会话列表 |
| GET | `/sessions/{session_id}` | 会话消息及当前运行状态 |
| DELETE | `/sessions/{session_id}` | 删除会话 |
| GET | `/health` | Agent 与 car-rag 健康状态 |

`/chat` 的主要响应字段包括 `status`、`intent`、`answer`、`sources`、`await_clarify`、`clarify_options`、`await_web_confirm` 和 `pending_web`。

## car-rag 接口依赖（MCP）

car-agent 通过 **MCP（streamable_http）** 连接 car-rag 的 `RAG_MCP_URL`，调用以下 MCP 工具（带 `Authorization: Bearer $RAG_MCP_TOKEN`）：

| MCP 工具 | 用途 |
|---|---|
| `ask` | 知识库问答，接收结构化车型和文档类型过滤条件 |
| `retrieve` | 只检索不生成，用于车型歧义探测 |
| `stop` | 按 `run_id` 停止检索或问答 |
| `list_vehicles` | 列出可用车型 |

- 断线自动重连 + 传输失败退避重试 + 熔断；`ask` 重试靠服务端同 `run_id` 幂等 join 安全复用。
- car-rag 不可用 → 本服务返回 **503**（不裸 500）；`/health` 用 MCP ping 真实探测下游。

## 数据与目录

```text
car-agent/
├── src/
│   ├── api/             # FastAPI 接口、运行注册与停止恢复
│   ├── graph/           # 主图、子图、状态、路由和安全裁决
│   │   └── nodes/       # manual、incident、search 等节点
│   ├── memory/          # 会话元数据
│   └── tools/           # car-rag 客户端与网络搜索
├── static/              # Web 前端
├── data/                # 本地 SQLite 数据，不提交到 Git
├── docs/                # 需求与设计文档
├── .env.example
└── requirements.txt
```

- `data/sessions.sqlite`：会话标题和时间等列表元数据。
- `data/graph.sqlite`：消息、车型记忆、图状态和 HITL checkpoint。

## 设计文档

- 需求与验收：`docs/SPEC.md`
- 架构与详细设计：`docs/SDD.md`
