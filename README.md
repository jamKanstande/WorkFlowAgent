# WorkFlowAgent · 个人智能工作规划与排期 Agent

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-Stateful_HITL-5B54D6)
![Vue 3](https://img.shields.io/badge/Vue-3.5-4FC08D?logo=vuedotjs&logoColor=white)
![Gemini](https://img.shields.io/badge/LLM-Google_Gemini-4285F4?logo=google&logoColor=white)

> 一个面向真实日常工作流的 **AI Agent 个人任务规划与时间块（Time-blocking）排期系统**。  
> 基于 **Vue 3 + FastAPI + LangGraph + Google Gemini + SQLite** 构建，重点实践生产级 Agent 工程能力：**有状态工作流编排、确定性护栏校验、冲突自动反思重排（Self-Reflection）、熔断防死锁、Human-in-the-Loop（HITL）人工审批落库**。

---

## 核心工程亮点

1. **LangGraph 有状态编排 + HITL 人工审批闭环**
   * 使用 `StateGraph` + `SqliteSaver` 持久化每个规划会话（`thread_id`）。
   * 在写入数据库节点（`commit_schedule`）前通过 `interrupt_before` 自动挂起，前端预览排期草案并由人工一键【批准写入】或【驳回】，避免 AI 幻觉直接污染日程库。
2. **确定性护栏 + 冲突自动反思重排（Self-Reflection & Circuit Breaker）**
   * 纯 Python 实现 `validate_conflicts_node` 护栏，按日期分组校验**时间格式合法性、日期越界、同日时间重叠、重复排期**。
   * 通过 LangGraph **条件边（Conditional Edge）**，检测到冲突时自动把错误详情回传给模型反思重排；达到最大重试次数（`max_retries=2`）自动触发**熔断保护**交由人工兜底，杜绝无限循环烧 Token。
3. **支持单日与多日计划规划（1 ~ 14 天）**
   * 支持一键规划当日、3 天、7 天（周计划）或 14 天跨日计划，自动按日期均衡分配任务，并按日期分组预览与跳转查看。
   * **三层防重复排期**：上下文源头去重（过滤区间内已排期任务）+ Prompt 强约束 + 校验护栏兜底。
4. **结构化任务拆解（保留分点项）与双向状态联动**
   * 基于 Pydantic `with_structured_output` 强制结构化输出，自动保留用户输入中的细化分点项（`subtasks`）。
   * **任务池 ↔ 今日时间轴双向联动**：任一侧勾选完成/恢复，另一侧状态自动同步。
5. **安静高效的现代化三栏工作台**
   * 暖白低饱和配色，左栏精简任务池（四象限轻标签 + 右对齐等宽时长）、中栏单列时间轴（自动计算并展示浅灰留白空档 + 完整分点清单）、右栏 AI 排期引擎（冲突提醒 + 建议卡片 + 内联审批 + 轻活动时间线）。
6. **个人习惯记忆与晚间 AI 复盘**
   * 支持自定义工作习惯记忆（如深度工作窗口、午休保护、任务缓冲），每次排期自动注入上下文；晚间一键统计完成率、识别瓶颈并给出明日重排建议。
7. **标准 MCP Server 协议接入（Tools & Resources）**
   * 基于官方 Python `mcp` SDK v2（`MCPServer`）封装 [mcp_server.py](backend/mcp_server.py)，暴露 9 个标准 MCP Tools 与 `workflow://today` 只读资源，支持 Cursor / Claude Desktop 通过 `stdio` 或 `streamable-http` 直接操控任务与日程，且保留两阶段 HITL 安全审批边界。

---

## 技术栈

| 层级 | 技术选型 | 说明 |
| :--- | :--- | :--- |
| **Agent 编排** | LangGraph + `SqliteSaver` | 有状态图编排、条件边反思循环、HITL 中断与持久化恢复 |
| **工具通信协议** | 官方 Python `mcp` SDK v2 (`MCPServer`) | 标准 MCP Server（9 个 Tools + `workflow://today` Resource，支持 stdio/Streamable HTTP） |
| **大模型接入** | `langchain-google-genai` (Gemini) | 结构化输出（Structured Output），支持低温度稳定排期 |
| **后端服务** | FastAPI + Pydantic v2 + SQLite | RESTful API、自动轻量字段迁移、双向状态联动 |
| **前端工作台** | Vue 3 + TypeScript + Vite | 三栏效率工作台、按日期分组预览、零重型 UI 依赖 |
| **自动化测试** | Python `unittest.mock` 离线单测 | 零 Token 成本覆盖自愈重排、熔断防死锁、去重与多日越界校验 |

---

## 系统流程图

### 1. LangGraph 核心规划引擎与 HITL 审批流程

```mermaid
flowchart TD
    U["用户输入单日/多日工作需求与待办"] --> API1["POST /api/agent/plan (FastAPI)"]
    API1 --> S["生成唯一 thread_id 并启动 LangGraph"]

    subgraph LG["LangGraph 状态机 (planner_graph.py)"]
        N1["节点 1: load_context\n加载日期区间内已有日程 + 未排期待办(自动去重) + 习惯记忆"]
        N2["节点 2: analyze_and_plan\n调用 Gemini Structured Output\n拆解任务(含分点项) + 分配日期与时间块"]
        N3["节点 3: validate_conflicts (确定性护栏)\n按日期分组校验：越界 / 格式 / 重叠 / 重复排期"]
        ROUTE{"条件边: route_after_validation\n是否存在冲突?"}
        REPLAN["节点 3.5: prepare_replan\n累加 retry_count，记录反思轨迹"]
        PREP["节点 3.9: prepare_approval\n记录自愈成功 或 达到 max_retries 熔断"]
        GATE{"HITL 中断挂起\ninterrupt_before=['commit_schedule']\n状态持久化至 langgraph_checkpoints.db"}
        N4["节点 4: commit_schedule\n根据 approved 决定是否按日期落库"]

        N1 --> N2 --> N3 --> ROUTE
        ROUTE -->|"有冲突 且 retry_count < max_retries"| REPLAN
        REPLAN -->|"回传冲突原因自愈重排"| N2
        ROUTE -->|"无冲突 或 触发熔断防死锁"| PREP --> GATE
    end

    S --> N1
    GATE -->|"返回按日分组草案 + 冲突提醒 + 重试次数 + Trace"| UI["Vue 3 右栏：AI Recommendation 审批卡片"]
    UI -->|"人工点击【批准并写入日程】或【驳回】"| API2["POST /api/agent/approve (携带 thread_id)"]
    API2 -->|"update_state + invoke(None) 恢复线程"| N4

    N4 -->|"approved = True"| DB["写入 work_assistant.db\n(tasks 表 & schedule_blocks 表)"]
    N4 -->|"approved = False"| REJ["不写库，仅记录驳回轨迹"]
    DB --> REFRESH["前端刷新左栏任务池 & 中栏今日时间轴"]
```

### 2. 前后端端到端交互时序

```mermaid
sequenceDiagram
    actor User as 用户
    participant Vue as Vue 3 前端 (App.vue)
    participant API as FastAPI 后端 (main.py)
    participant Graph as LangGraph 引擎 (planner_graph.py)
    participant Gemini as Google Gemini API
    participant DB as SQLite 双库 (业务库 + Checkpoint库)

    Note over User,DB: 流程 A：单日/多日 AI 规划与人工审批闭环 (两阶段提交)
    User->>Vue: 选择规划跨度(1/3/7/14天)，输入工作内容，点击「生成排期草案」
    Vue->>API: POST /api/agent/plan
    API->>Graph: start_plan_workflow(days)
    Graph->>DB: 加载区间已有日程、未排期待办与个人习惯
    Graph->>Gemini: 发送上下文与习惯约束 (要求 Pydantic 结构化输出)
    Gemini-->>Graph: 返回 proposed_tasks(含分点) & proposed_blocks(含 plan_date)
    Graph->>Graph: validate_conflicts_node() 按日冲突/越界/重复校验（必要时自动反思重排）
    Graph->>DB: SqliteSaver 持久化挂起状态 (thread_id)
    Graph-->>API: 返回 waiting_approval 草案 + Trace
    API-->>Vue: 渲染冲突提醒、按日分组草案与活动流

    User->>Vue: 审阅草案，点击「批准并写入日程」
    Vue->>API: POST /api/agent/approve (thread_id, approved=true)
    API->>Graph: resume_plan_workflow() 恢复挂起线程
    Graph->>DB: 写入 tasks 表与多日 schedule_blocks 表
    Graph-->>API: 返回 committed 最终状态
    API-->>Vue: 刷新任务池与当前日期时间轴

    Note over User,DB: 流程 B：晚间 AI 自动复盘
    User->>Vue: 点击顶部「晚间复盘」
    Vue->>API: POST /api/agent/review (plan_date)
    API->>DB: 统计当日完成率 & 读取未完成任务池
    API->>Gemini: 生成结构化复盘 (总结 / 瓶颈 / 明日建议)
    Gemini-->>API: 返回 LLMReviewOutput
    API-->>Vue: 弹出晚间复盘报告
```

---

## 项目目录结构

```text
├── README.md
├── .gitignore
├── backend/
│   ├── .env.example                    # 环境变量模板（不含真实密钥）
│   ├── requirements.txt                # Python 依赖清单
│   ├── mcp_server.py                   # 标准 MCP Server（MCPServer，支持 Cursor/Claude 接入）
│   ├── app/
│   │   ├── config.py                   # 全局配置加载（pydantic-settings）
│   │   ├── schemas.py                  # Pydantic 接口契约与 LLM 结构化输出模型
│   │   ├── database.py                 # SQLite 数据访问、字段自动迁移与双向状态联动
│   │   ├── main.py                     # FastAPI 路由入口
│   │   └── agent/
│   │       └── planner_graph.py        # LangGraph 状态机（自愈循环 + 熔断 + HITL + 复盘）
│   └── tests/
│       ├── test_reflection_loop.py     # 4 场景离线单元测试（Mock LLM，零 Token 消耗）
│       └── test_mcp_server.py          # MCP Server 真实 stdio 端到端协议测试
└── frontend/
    ├── package.json
    ├── vite.config.ts                  # /api 反向代理配置
    └── src/
        ├── api/client.ts               # TypeScript API 客户端
        ├── style.css                   # 暖白极简三栏工作台样式系统
        └── App.vue                     # 任务池 / 时间轴 / AI 排期主界面
```

---

## 快速启动

### 1. 配置环境变量
```bash
cd backend
cp .env.example .env
# 在 backend/.env 中填入你的 GOOGLE_API_KEY（如需代理可同时配置 HTTP_PROXY / HTTPS_PROXY）
```

### 2. 启动后端（推荐 Python 3.11+）
```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

### 3. 启动前端（Node.js 18+）
```bash
cd frontend
npm install
npm run dev
```
启动后访问 `http://localhost:5173`。

### 4. 运行离线单元测试与 MCP 端到端测试（无需 API Key）
```bash
cd backend
# Windows PowerShell:
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe tests\test_reflection_loop.py
$env:PYTHONPATH="."; .\.venv\Scripts\python.exe tests\test_mcp_server.py
```

### 5. 作为标准 MCP Server 接入 Cursor / Claude Desktop
在 Cursor 或 Claude Desktop 的 MCP 配置文件中加入以下配置（路径按本机实际目录调整）：
```json
{
  "mcpServers": {
    "workflow-agent": {
      "command": "d:\\Agent项目\\backend\\.venv\\Scripts\\python.exe",
      "args": ["d:\\Agent项目\\backend\\mcp_server.py"],
      "env": {
        "PYTHONPATH": "d:\\Agent项目\\backend"
      }
    }
  }
}
```
接入后可直接在外部 AI 客户端中对话调用：`查看今天的时间轴`、`新增一个 P0 任务`、`帮我把这几件事规划到未来 3 天（先生成草案给我确认）` 等。

---

## 后续演进路线（Roadmap）

- [x] 单日/多日计划规划（1~14 天跨度，按日期分组校验与落库）
- [x] LangGraph 条件边冲突自愈重排 + `max_retries` 熔断防死锁
- [x] 三层防重复排期 + 任务池与时间轴双向完成状态联动
- [x] 封装标准 **MCP Server**（9 个标准 Tools + `workflow://today` Resource + 真实 stdio 端到端测试）
- [ ] 构建 25+ 条边界场景的 **自动化评测脚本（Eval）**，输出排期准确率与耗时报告
- [ ] 支持 **PostgreSQL + `PostgresSaver` + `pgvector`** 生产化持久化与语义记忆检索
- [ ] 提供 `docker-compose.yml` 一键私有化部署
