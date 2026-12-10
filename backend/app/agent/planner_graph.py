"""
LangGraph 核心规划引擎（Plan -> Validate -> Reflect/Replan Loop -> HITL Approval -> Commit）

工作流拓扑（含条件边自愈循环与熔断机制）：
    START
      -> load_context           (加载待办 / 当日已有日程 / 个人习惯记忆)
      -> analyze_and_plan       (Gemini 结构化输出：初次规划 或 携带冲突原因反思重排)
      -> validate_conflicts     (确定性护栏：纯代码检测时间格式与重叠冲突)
      --[条件边 route_after_validation]-->
          ├─ 有冲突 且 retry_count < max_retries:
          │    -> prepare_replan (累加 retry_count，记录反思轨迹) -> 回到 analyze_and_plan
          └─ 无冲突 或 retry_count >= max_retries (熔断):
               -> prepare_approval (记录通过/熔断状态与 HITL 挂起轨迹)
               -> [HITL 中断挂起: interrupt_before=["commit_schedule"]]
               -> commit_schedule (人工审批通过后写库)
               -> END

面试核心设计亮点：
1. Structured Output：强制 Gemini 按 Pydantic Schema 输出，降低 JSON 解析失败率。
2. 确定性护栏 + Self-Reflection 自愈：用纯代码捕捉大模型“时间幻觉”，自动把错误回传给模型重排。
3. 循环防死锁（Circuit Breaker）：通过 max_retries 熔断，避免模型反复冲突导致死循环烧 Token。
4. 路由函数纯函数原则：LangGraph 条件边路由函数不修改状态，状态累加由独立节点 prepare_replan 完成。
5. HITL 持久化审批：SqliteSaver 保存挂起态，前端审批后凭 thread_id 恢复执行并落库。
"""

import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Literal, Optional, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from app import database as db
from app.config import settings
from app.schemas import ProposedBlock, ProposedTask, TraceStep

# 默认最大自动反思重排次数（熔断阈值，防止无限循环）
DEFAULT_MAX_RETRIES = 2


class LLMPlanOutput(BaseModel):
    """Gemini 规划节点的结构化输出 Schema。"""

    analysis_summary: str = Field(description="对用户今日工作负载与重点的简明中文分析（2-3句话）")
    proposed_tasks: List[ProposedTask] = Field(description="从用户输入中拆解出的新任务列表")
    proposed_blocks: List[ProposedBlock] = Field(description="按时间顺序排列的今日时间块方案")


class LLMReviewOutput(BaseModel):
    """Gemini 晚间复盘的结构化输出 Schema。"""

    summary: str = Field(description="今日工作执行情况总结（中文，2-3句话）")
    bottlenecks: List[str] = Field(description="识别出的效率瓶颈或延误原因（1-3条）")
    tomorrow_suggestions: List[str] = Field(description="明日任务重排与优化建议（2-4条）")


class PlannerState(TypedDict, total=False):
    """
    LangGraph 状态机在各节点之间流转的共享上下文。
    每次节点返回的字典会自动按字段合并（patch）到当前状态中。
    """

    plan_date: str
    days: int  # 规划跨度天数（1 表示单日，>1 表示多日）
    date_range: List[str]  # 本次规划允许覆盖的完整日期列表 [start_date, ..., end_date]
    user_input: str
    include_existing_todos: bool
    existing_tasks: List[Dict[str, Any]]
    existing_blocks: List[Dict[str, Any]]
    preferences: List[Dict[str, Any]]
    analysis_summary: str
    proposed_tasks: List[Dict[str, Any]]
    proposed_blocks: List[Dict[str, Any]]
    conflicts_detected: List[str]
    # --- 反思重排与熔断控制字段 ---
    retry_count: int  # 已触发反思重排的次数（初始为 0）
    max_retries: int  # 允许的最大重试次数（超过则触发熔断，交由人工兜底）
    # --- 执行轨迹与人工审批字段 ---
    traces: List[Dict[str, Any]]
    approved: Optional[bool]
    feedback: str
    committed_count: int


def _get_llm() -> ChatGoogleGenerativeAI:
    """构建 Google Gemini 客户端（低温度 0.2 保证排期与 JSON 输出更稳定）。"""
    if not settings.google_api_key or settings.google_api_key == "your_google_api_key_here":
        raise ValueError(
            "尚未配置 GOOGLE_API_KEY。请在 backend/.env 中填入你的 Google AI Studio API Key 后重启后端。"
        )
    return ChatGoogleGenerativeAI(
        model=settings.gemini_model,
        google_api_key=settings.google_api_key,
        temperature=0.2,
    )


def _to_minutes(hhmm: str) -> Optional[int]:
    """将 24 小时制 HH:MM 转换为当天分钟数（如 09:30 -> 570），便于确定性区间重叠判断。"""
    try:
        parts = hhmm.strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        return None
    return None


def _build_date_range(start_date: str, days: int) -> List[str]:
    """根据起始日期与天数生成连续的 YYYY-MM-DD 日期列表（如 2026-12-09 起 3 天）。"""
    safe_days = max(1, min(14, int(days or 1)))
    try:
        base = datetime.strptime(start_date, "%Y-%m-%d").date()
    except ValueError:
        return [start_date]
    return [(base + timedelta(days=i)).isoformat() for i in range(safe_days)]


def load_context_node(state: PlannerState) -> PlannerState:
    """
    节点 1：从 SQLite 加载规划日期区间内的已有日程、未排期历史待办与个人习惯记忆。

    关键防重复设计：
    将规划日期范围内“已有日程（非 cancelled）”中已经排期过的任务（按 task_id 或标题匹配）
    从待办池中过滤掉，避免把已排期的任务再次喂给模型导致重复排期。
    """
    plan_date = state["plan_date"]
    days = max(1, int(state.get("days", 1)))
    date_range = _build_date_range(plan_date, days)

    if days == 1:
        existing_blocks = db.list_schedule_blocks(plan_date)
    else:
        existing_blocks = db.list_schedule_blocks_range(date_range[0], date_range[-1])

    # 提取规划区间内已生效日程的 task_id 与标准化标题集合，用于过滤待办池
    scheduled_task_ids = {
        b["task_id"] for b in existing_blocks if b.get("status") != "cancelled" and b.get("task_id") is not None
    }
    scheduled_titles = {
        b["title"].strip().lower() for b in existing_blocks if b.get("status") != "cancelled" and b.get("title")
    }

    if state.get("include_existing_todos", True):
        raw_todos = db.list_tasks("todo") + db.list_tasks("in_progress")
        # 仅保留“尚未在规划区间内排期”的历史待办
        existing_tasks = [
            t
            for t in raw_todos
            if t["id"] not in scheduled_task_ids and t["title"].strip().lower() not in scheduled_titles
        ]
    else:
        existing_tasks = []

    preferences = db.list_preferences()

    range_label = plan_date if days == 1 else f"{date_range[0]}~{date_range[-1]}（共 {days} 天）"
    traces = list(state.get("traces") or [])
    traces.append(
        TraceStep(
            node="load_context",
            summary=(
                f"加载上下文（{range_label}）：未排期待办 {len(existing_tasks)} 项、"
                f"区间内已有日程 {len(existing_blocks)} 项（已去重）、"
                f"个人习惯记忆 {len(preferences)} 条"
            ),
        ).model_dump()
    )
    return {
        "days": days,
        "date_range": date_range,
        "existing_tasks": existing_tasks,
        "existing_blocks": existing_blocks,
        "preferences": preferences,
        "retry_count": state.get("retry_count", 0),
        "max_retries": state.get("max_retries", DEFAULT_MAX_RETRIES),
        "traces": traces,
    }


def analyze_and_plan_node(state: PlannerState) -> PlannerState:
    """
    节点 2：调用 Gemini 结构化输出，完成任务拆解（含分点项）与时间块排期。

    支持两种模式：
    - 初次规划（retry_count == 0）：直接根据用户输入与上下文生成排期草案。
    - 反思重排（retry_count > 0）：把上一轮草案和确定性护栏检测到的冲突列表注入 Prompt，
      要求模型针对冲突做自我修正（Self-Reflection）。
    """
    llm = _get_llm().with_structured_output(LLMPlanOutput)
    retry_count = state.get("retry_count", 0)
    prev_conflicts = state.get("conflicts_detected") or []
    prev_blocks = state.get("proposed_blocks") or []
    days = max(1, int(state.get("days", 1)))
    date_range = state.get("date_range") or _build_date_range(state["plan_date"], days)

    pref_text = "\n".join([f"- [{p['key']}]: {p['content']}" for p in state.get("preferences", [])]) or "无特殊偏好"
    blocks_text = "\n".join(
        [
            f"- [{b.get('plan_date', state['plan_date'])}] {b['start_time']}~{b['end_time']} {b['title']} ({b['priority']})"
            for b in state.get("existing_blocks", [])
        ]
    ) or "暂无已排日程"
    todos_text = "\n".join(
        [f"- [#{t['id']}][{t['priority']}][{t['estimated_minutes']}min] {t['title']}" for t in state.get("existing_tasks", [])]
    ) or "暂无历史待办"

    if days == 1:
        scope_desc = f"单日计划：{state['plan_date']}（所有时间块的 plan_date 必须填 {state['plan_date']}）"
        multi_day_rule = f"所有时间块的 `plan_date` 必须填写 `{state['plan_date']}`。"
    else:
        scope_desc = f"多日计划：{date_range[0]} 至 {date_range[-1]}（共 {days} 天，允许日期：{', '.join(date_range)}）"
        multi_day_rule = (
            f"**多日均衡分配**：必须为每个时间块填写准确的 `plan_date`（只能取 {', '.join(date_range)} 中的日期），"
            "按先后依赖与每日合理工作量分配到不同日期，不要把所有多日任务堆在同一天，并按 (plan_date, start_time) 升序排列。"
        )

    system_prompt = f"""你是一位资深个人工作规划与效率 Agent（WorkFlowAgent）。
请根据用户的自然语言输入、已有日程、历史待办和个人工作习惯，为用户制定【{scope_desc}】的可执行任务拆解与时间块（Time-blocking）安排。

【每日工作时间范围】{settings.workday_start} - {settings.workday_end}
【个人工作习惯记忆（必须严格遵守）】
{pref_text}

【规划区间内已有日程（严禁时间重叠，且严禁重复安排这些已排期任务）】
{blocks_text}

【未排期历史待办（尚未安排时间块，可按优先级顺便纳入空闲时段）】
{todos_text}

【排期硬性规则】
1. 将用户输入的模糊目标拆解为粒度适中（30~120 分钟）、可验收的具体任务。
2. {multi_day_rule}
3. **严禁重复排期**：凡是已经出现在【规划区间内已有日程】中的任务，严禁再次出现在 `proposed_tasks` 或 `proposed_blocks` 中（仅规划本次新增的任务及尚未排期的待办）。
4. **保留并细化分点项（subtasks）**：如果用户输入中本身带有分点、细节或子要求，必须原样保留并整理进 `subtasks` 列表；如果是较粗的任务，也请拆解出 2~4 条具体可执行的分点步骤填入 `subtasks`，并同步填到对应时间块的 `subtasks` 中。
5. 遵循四象限优先级：P0(紧急重要) > P1(重要不紧急) > P2(紧急不重要) > P3(一般)。
6. 所有时间块必须使用 24 小时制 HH:MM，同一天内严禁与已有日程或午休时间重叠。
7. 为每个时间块给出简洁明确的排期理由（rationale），体现你对个人习惯、日期递进和优先级的考量。
"""

    # 构造用户消息：若处于反思重排阶段，附加“上一轮失败草案 + 具体冲突原因”引导模型纠偏
    human_content = f"用户工作输入：\n{state['user_input']}"
    if retry_count > 0 and prev_conflicts:
        prev_blocks_text = "\n".join(
            [
                f"- [{b.get('plan_date', state['plan_date'])}] {b['start_time']}~{b['end_time']} {b['task_title']}"
                for b in prev_blocks
            ]
        )
        conflicts_text = "\n".join([f"- {c}" for c in prev_conflicts])
        human_content += (
            f"\n\n【重要：第 {retry_count} 次冲突反思重排指令】\n"
            f"你上一轮生成的排期草案如下：\n{prev_blocks_text}\n\n"
            f"系统确定性校验发现了以下时间冲突、日期越界或重复排期错误：\n{conflicts_text}\n\n"
            "请严格避开上述所有冲突时段与重复项，确保每个时间块的 plan_date 在允许范围内，"
            "重新调整日期或起止时间并输出一份完全无冲突的新方案，同时完整保留各任务的分点项（subtasks）。"
        )

    result: LLMPlanOutput = llm.invoke(
        [
            SystemMessage(content=system_prompt),
            HumanMessage(content=human_content),
        ]
    )

    # 兜底归一化：若模型漏填单个时间块的 plan_date，默认回填起始日期 state['plan_date']
    normalized_blocks = []
    for b in result.proposed_blocks:
        bd = b.model_dump()
        if not bd.get("plan_date"):
            bd["plan_date"] = state["plan_date"]
        normalized_blocks.append(bd)

    traces = list(state.get("traces") or [])
    stage_label = f"第 {retry_count} 次反思重排" if retry_count > 0 else "初次规划"
    traces.append(
        TraceStep(
            node="analyze_and_plan",
            summary=f"Gemini ({settings.gemini_model}) {stage_label}完成：拆解 {len(result.proposed_tasks)} 项任务、{len(normalized_blocks)} 个时间块",
        ).model_dump()
    )

    return {
        "analysis_summary": result.analysis_summary,
        "proposed_tasks": [t.model_dump() for t in result.proposed_tasks],
        "proposed_blocks": normalized_blocks,
        "traces": traces,
    }


def validate_conflicts_node(state: PlannerState) -> PlannerState:
    """
    节点 3（确定性护栏，按日期分组校验）：纯 Python 校验新排期是否合法。
    检查五类问题：
    1. 时间块的 plan_date 是否超出本次规划的日期范围；
    2. 时间格式非法或开始时间 >= 结束时间；
    3. 同一天内与数据库中已有日程重叠（区间交集判断：max(s1, s2) < min(e1, e2)）；
    4. 重复排期：同一天的新草案中出现了当日已有日程里已经排过的同名任务；
    5. 同一天内新生成的多个时间块之间相互重叠。
    """
    default_date = state.get("plan_date", "")
    days = max(1, int(state.get("days", 1)))
    allowed_dates = set(state.get("date_range") or (_build_date_range(default_date, days) if default_date else []))

    existing = state.get("existing_blocks", [])
    proposed = state.get("proposed_blocks", [])
    conflicts: List[str] = []

    # 按日期分组索引已有日程，确保跨多日的不同日期互不误报冲突
    existing_by_date: Dict[str, List[tuple]] = defaultdict(list)
    existing_titles_by_date: Dict[str, set] = defaultdict(set)
    for eb in existing:
        if eb.get("status") == "cancelled":
            continue
        eb_date = eb.get("plan_date") or default_date
        if eb.get("title"):
            existing_titles_by_date[eb_date].add(eb["title"].strip().lower())
        s, e = _to_minutes(eb["start_time"]), _to_minutes(eb["end_time"])
        if s is not None and e is not None:
            existing_by_date[eb_date].append((s, e, eb["title"]))

    # 按日期分组逐条校验新草案
    proposed_by_date: Dict[str, List[tuple]] = defaultdict(list)
    for pb in proposed:
        pb_date = pb.get("plan_date") or default_date
        if allowed_dates and pb_date not in allowed_dates:
            conflicts.append(
                f"日期越界：「{pb['task_title']}」被安排在 {pb_date}，超出本次规划范围"
            )

        title_norm = pb["task_title"].strip().lower()
        if title_norm in existing_titles_by_date[pb_date]:
            conflicts.append(
                f"重复排期：[{pb_date}]「{pb['task_title']}」已在当日日程中安排过，请勿重复排期"
            )

        s, e = _to_minutes(pb["start_time"]), _to_minutes(pb["end_time"])
        if s is None or e is None or s >= e:
            conflicts.append(
                f"时间块 [{pb_date}]「{pb['task_title']}」时间格式无效 ({pb['start_time']}~{pb['end_time']})"
            )
            continue
        for es, ee, etitle in existing_by_date[pb_date]:
            if max(s, es) < min(e, ee):
                conflicts.append(
                    f"新排期 [{pb_date}]「{pb['task_title']}」({pb['start_time']}~{pb['end_time']}) 与已有日程「{etitle}」冲突"
                )
        for ps, pe, ptitle in proposed_by_date[pb_date]:
            if max(s, ps) < min(e, pe):
                conflicts.append(f"新排期 [{pb_date}]「{pb['task_title']}」与「{ptitle}」存在时间重叠")
        proposed_by_date[pb_date].append((s, e, pb["task_title"]))

    traces = list(state.get("traces") or [])
    traces.append(
        TraceStep(
            node="validate_conflicts",
            summary="多日/当日冲突与重复排期校验通过" if not conflicts else f"检测到 {len(conflicts)} 处冲突/越界/重复排期问题",
        ).model_dump()
    )

    return {
        "conflicts_detected": conflicts,
        "traces": traces,
    }


def route_after_validation(state: PlannerState) -> Literal["prepare_replan", "prepare_approval"]:
    """
    条件边路由函数（纯只读函数，严禁在此修改 state）：
    - 若存在冲突 且 当前重试次数 < 最大允许重试次数 -> 走 prepare_replan 节点触发反思重排；
    - 若无冲突 或 已达到最大重试次数（熔断） -> 走 prepare_approval 节点进入人工审批。
    """
    conflicts = state.get("conflicts_detected") or []
    retry_count = state.get("retry_count", 0)
    max_retries = state.get("max_retries", DEFAULT_MAX_RETRIES)

    if conflicts and retry_count < max_retries:
        return "prepare_replan"
    return "prepare_approval"


def prepare_replan_node(state: PlannerState) -> PlannerState:
    """
    节点 3.5（反思重排准备节点）：
    累加 retry_count 并在执行轨迹中记录反思原因，随后边会跳回 analyze_and_plan。
    """
    next_retry = state.get("retry_count", 0) + 1
    max_retries = state.get("max_retries", DEFAULT_MAX_RETRIES)
    conflict_count = len(state.get("conflicts_detected") or [])

    traces = list(state.get("traces") or [])
    traces.append(
        TraceStep(
            node="reflect_replan",
            summary=f"触发自动反思重排（第 {next_retry}/{max_retries} 次）：已将 {conflict_count} 处冲突详情回传给模型纠偏",
        ).model_dump()
    )
    return {
        "retry_count": next_retry,
        "traces": traces,
    }


def prepare_approval_node(state: PlannerState) -> PlannerState:
    """
    节点 3.9（HITL 挂起前准备节点）：
    区分“校验通过”与“重试耗尽熔断”两种出口，追加 HITL 等待审批的轨迹提示。
    本节点执行完后，图会在 commit_schedule 之前自动中断挂起（interrupt_before）。
    """
    conflicts = state.get("conflicts_detected") or []
    retry_count = state.get("retry_count", 0)
    max_retries = state.get("max_retries", DEFAULT_MAX_RETRIES)

    traces = list(state.get("traces") or [])
    if conflicts:
        # 熔断保护：达到 max_retries 仍有冲突，停止自动循环，转交人工裁决
        traces.append(
            TraceStep(
                node="circuit_breaker",
                summary=f"已达到最大重排次数 ({retry_count}/{max_retries}) 触发熔断防死锁，保留当前草案交由人工决策",
                status="waiting_approval",
            ).model_dump()
        )
    elif retry_count > 0:
        traces.append(
            TraceStep(
                node="self_healing_ok",
                summary=f"经过 {retry_count} 次自动反思重排后冲突已全部消除！",
            ).model_dump()
        )

    traces.append(
        TraceStep(
            node="human_approval_gate",
            summary="流程已挂起（HITL），等待人工确认排期草案后再写入数据库",
            status="waiting_approval",
        ).model_dump()
    )
    return {"traces": traces}


def commit_schedule_node(state: PlannerState) -> PlannerState:
    """节点 4（审批后恢复执行）：仅在人工 approved=True 时将任务与时间块写入 SQLite 数据库。"""
    traces = list(state.get("traces") or [])
    if not state.get("approved"):
        traces.append(
            TraceStep(
                node="commit_schedule",
                summary=f"用户已驳回该排期草案（未写入数据库）。备注：{state.get('feedback') or '无'}",
            ).model_dump()
        )
        return {"committed_count": 0, "traces": traces}

    plan_date = state["plan_date"]
    # 预先索引任务池里已有的未完成任务，避免对历史待办重复插库
    existing_open_tasks = {
        t["title"].strip().lower(): t for t in (db.list_tasks("todo") + db.list_tasks("in_progress"))
    }
    # 预先收集每个任务被排到的日期，便于给任务表填入准确的 due_date
    title_to_block_date = {
        b["task_title"]: b.get("plan_date") or plan_date for b in state.get("proposed_blocks", [])
    }
    title_to_task_id: Dict[str, int] = {}
    title_to_subtasks: Dict[str, List[str]] = {}
    created_task_count = 0

    for t in state.get("proposed_tasks", []):
        subtasks = t.get("subtasks") or []
        key = t["title"].strip().lower()
        if key in existing_open_tasks:
            # 复用已有任务 ID，不重复创建任务卡片
            existed = existing_open_tasks[key]
            title_to_task_id[t["title"]] = existed["id"]
            title_to_subtasks[t["title"]] = subtasks or existed.get("subtasks", [])
        else:
            created = db.create_task(
                title=t["title"],
                description=t.get("description", ""),
                subtasks=subtasks,
                priority=t.get("priority", "P1"),
                estimated_minutes=t.get("estimated_minutes", 60),
                due_date=t.get("due_date") or title_to_block_date.get(t["title"]) or plan_date,
                tags=t.get("tags", []),
            )
            title_to_task_id[created["title"]] = created["id"]
            title_to_subtasks[created["title"]] = subtasks
            created_task_count += 1

    block_count = 0
    touched_dates = set()
    for b in state.get("proposed_blocks", []):
        block_date = b.get("plan_date") or plan_date
        touched_dates.add(block_date)
        block_subtasks = b.get("subtasks") or title_to_subtasks.get(b["task_title"], [])
        db.create_schedule_block(
            title=b["task_title"],
            plan_date=block_date,
            start_time=b["start_time"],
            end_time=b["end_time"],
            priority=b.get("priority", "P1"),
            rationale=b.get("rationale", ""),
            task_id=title_to_task_id.get(b["task_title"]),
            subtasks=block_subtasks,
        )
        block_count += 1

    traces.append(
        TraceStep(
            node="commit_schedule",
            summary=f"人工审批通过！新增 {created_task_count} 项任务，共写入 {len(touched_dates)} 天 / {block_count} 个时间块",
        ).model_dump()
    )
    return {"committed_count": block_count, "traces": traces}


# --- 初始化持久化 Checkpointer 与编译带条件边循环的状态图 ---
_checkpoint_conn = sqlite3.connect(settings.checkpoint_db_path, check_same_thread=False)
_checkpointer = SqliteSaver(_checkpoint_conn)

_builder = StateGraph(PlannerState)
_builder.add_node("load_context", load_context_node)
_builder.add_node("analyze_and_plan", analyze_and_plan_node)
_builder.add_node("validate_conflicts", validate_conflicts_node)
_builder.add_node("prepare_replan", prepare_replan_node)
_builder.add_node("prepare_approval", prepare_approval_node)
_builder.add_node("commit_schedule", commit_schedule_node)

# 主链路边
_builder.add_edge(START, "load_context")
_builder.add_edge("load_context", "analyze_and_plan")
_builder.add_edge("analyze_and_plan", "validate_conflicts")

# 条件边：根据冲突校验结果与重试次数决定“反思重排”还是“进入人工审批”
_builder.add_conditional_edges(
    "validate_conflicts",
    route_after_validation,
    {
        "prepare_replan": "prepare_replan",
        "prepare_approval": "prepare_approval",
    },
)
# 自愈回路：prepare_replan 累加次数后重新进入 analyze_and_plan
_builder.add_edge("prepare_replan", "analyze_and_plan")

# 审批落库边（在进入 commit_schedule 之前触发 HITL 中断挂起）
_builder.add_edge("prepare_approval", "commit_schedule")
_builder.add_edge("commit_schedule", END)

planner_graph = _builder.compile(
    checkpointer=_checkpointer,
    interrupt_before=["commit_schedule"],
)


def start_plan_workflow(
    user_input: str,
    plan_date: str,
    include_existing_todos: bool = True,
    days: int = 1,
) -> Dict[str, Any]:
    """启动一次新的规划会话（支持 1~14 天跨度），完成规划/自愈后在 commit_schedule 前挂起返回草案。"""
    safe_days = max(1, min(14, int(days or 1)))
    date_range = _build_date_range(plan_date, safe_days)
    thread_id = f"plan-{plan_date}-d{safe_days}-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}
    initial_state: PlannerState = {
        "plan_date": plan_date,
        "days": safe_days,
        "date_range": date_range,
        "user_input": user_input,
        "include_existing_todos": include_existing_todos,
        "retry_count": 0,
        "max_retries": DEFAULT_MAX_RETRIES,
        "traces": [],
    }
    planner_graph.invoke(initial_state, config=config)
    snapshot = planner_graph.get_state(config)
    values = snapshot.values
    return {
        "thread_id": thread_id,
        "plan_date": plan_date,
        "end_date": date_range[-1],
        "days": safe_days,
        "status": "waiting_approval",
        "analysis_summary": values.get("analysis_summary", ""),
        "proposed_tasks": values.get("proposed_tasks", []),
        "proposed_blocks": values.get("proposed_blocks", []),
        "conflicts_detected": values.get("conflicts_detected", []),
        "retry_count": values.get("retry_count", 0),
        "traces": values.get("traces", []),
    }


def resume_plan_workflow(
    thread_id: str,
    approved: bool,
    feedback: str = "",
    edited_blocks: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """根据前端人工审批结果更新状态并恢复挂起的 LangGraph 线程。"""
    config = {"configurable": {"thread_id": thread_id}}
    snapshot = planner_graph.get_state(config)
    if not snapshot or not snapshot.values:
        raise KeyError(f"未找到对应的规划会话 thread_id={thread_id}")

    update_payload: Dict[str, Any] = {
        "approved": approved,
        "feedback": feedback,
    }
    if edited_blocks is not None:
        update_payload["proposed_blocks"] = edited_blocks

    planner_graph.update_state(config, update_payload)
    planner_graph.invoke(None, config=config)
    final_state = planner_graph.get_state(config).values
    dr = final_state.get("date_range") or [final_state.get("plan_date", "")]
    return {
        "thread_id": thread_id,
        "plan_date": final_state.get("plan_date", ""),
        "end_date": dr[-1] if dr else "",
        "days": final_state.get("days", 1),
        "status": "committed" if approved else "rejected",
        "analysis_summary": final_state.get("analysis_summary", ""),
        "proposed_tasks": final_state.get("proposed_tasks", []),
        "proposed_blocks": final_state.get("proposed_blocks", []),
        "conflicts_detected": final_state.get("conflicts_detected", []),
        "retry_count": final_state.get("retry_count", 0),
        "traces": final_state.get("traces", []),
    }


def run_daily_review(plan_date: str) -> Dict[str, Any]:
    """晚间复盘：汇总当日时间块完成率与未完成任务池，由 Gemini 生成瓶颈分析与明日建议。"""
    blocks = db.list_schedule_blocks(plan_date)
    tasks = db.list_tasks()
    total = len(blocks)
    completed = sum(1 for b in blocks if b["status"] == "done")
    rate = round((completed / total) * 100, 1) if total > 0 else 0.0

    llm = _get_llm().with_structured_output(LLMReviewOutput)
    blocks_summary = "\n".join(
        [f"- [{b['status']}] {b['start_time']}~{b['end_time']} {b['title']} ({b['priority']})" for b in blocks]
    ) or "当日无排期记录"
    pending_tasks = "\n".join(
        [f"- [{t['priority']}][{t['status']}] {t['title']} ({t['estimated_minutes']}min)" for t in tasks if t["status"] != "done"][:15]
    ) or "无未完成待办"

    result: LLMReviewOutput = llm.invoke(
        [
            SystemMessage(content="你是一位个人效能教练，请基于用户的当日时间块执行情况与未完成待办，输出客观、务实的中文晚间复盘与明日重排建议。"),
            HumanMessage(
                content=f"复盘日期：{plan_date}\n完成率：{completed}/{total} ({rate}%)\n\n【当日时间块】\n{blocks_summary}\n\n【未完成任务池】\n{pending_tasks}"
            ),
        ]
    )

    return {
        "plan_date": plan_date,
        "completion_rate": rate,
        "completed_count": completed,
        "total_count": total,
        "summary": result.summary,
        "bottlenecks": result.bottlenecks,
        "tomorrow_suggestions": result.tomorrow_suggestions,
    }
