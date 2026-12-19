"""
WorkFlowAgent 标准 MCP Server（基于官方 Model Context Protocol Python SDK v2 / MCPServer）

设计目的与面试亮点：
1. 标准化工具协议（MCP）：将 WorkFlowAgent 的任务库、多日时间轴、个人习惯记忆、
   LangGraph 排期引擎与晚间复盘封装为标准 MCP Tools & Resources，
   让 Cursor、Claude Desktop 或任意支持 MCP 的宿主 Agent 都能即插即用。
2. 安全边界不降级（HITL 保留）：即使通过外部 MCP 客户端触发排期，依然拆分为
   `generate_plan_draft`（生成草案并挂起）与 `approve_plan_draft`（人工确认后落库）
   两阶段工具，绝不允许外部模型绕过审批直接污染本地日程。
3. 传输方式支持：默认使用 `stdio`（本地桌面客户端最常用），也支持 `--transport sse`
   供远程/容器化客户端接入。

本地启动方式（Cursor / Claude Desktop 会自动以 stdio 拉起）：
    python mcp_server.py
"""

from __future__ import annotations

import argparse
from datetime import date
from typing import Any, Dict, List, Literal, Optional

try:
    # MCP Python SDK v2.x 标准入口
    from mcp.server.mcpserver import MCPServer
except ImportError:
    # 兼容 MCP SDK v1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore

from app import database as db
from app.agent.planner_graph import (
    resume_plan_workflow,
    run_daily_review as graph_daily_review,
    start_plan_workflow,
)

# 启动时确保 SQLite 表结构与自动字段迁移就绪
db.init_db()

# 创建 MCPServer 实例：名称会暴露给 Cursor / Claude Desktop 等 MCP Host
mcp = MCPServer(
    name="WorkFlowAgent",
    instructions=(
        "个人智能工作规划与多日排期助手（WorkFlowAgent）。"
        "你可以用它查询/管理任务池、查看单日或多日时间轴、维护个人工作习惯记忆，"
        "以及触发 LangGraph 排期引擎（两阶段 HITL 审批：先调用 generate_plan_draft 生成草案，"
        "经用户明确确认后再调用 approve_plan_draft 写入日程）。"
    ),
)


# =============================================================================
# 一、MCP Resources（只读上下文资源，供客户端直接挂载或读取）
# =============================================================================


@mcp.resource("workflow://today")
def get_today_overview_resource() -> str:
    """只读资源：返回今日日期、未完成任务概览与今日已排时间轴摘要。"""
    today = date.today().isoformat()
    todos = db.list_tasks("todo") + db.list_tasks("in_progress")
    blocks = db.list_schedule_blocks(today)

    lines = [f"# WorkFlowAgent 今日概览 ({today})", ""]
    lines.append(f"## 今日时间轴（共 {len(blocks)} 段）")
    if not blocks:
        lines.append("- 暂无已排时间块")
    else:
        for b in blocks:
            status_mark = "[已完成]" if b["status"] == "done" else "[待执行]"
            lines.append(f"- {status_mark} {b['start_time']}~{b['end_time']} [{b['priority']}] {b['title']}")
            for st in b.get("subtasks") or []:
                lines.append(f"  - {st}")

    lines.append("")
    lines.append(f"## 未完成任务池（共 {len(todos)} 项）")
    if not todos:
        lines.append("- 无未完成任务")
    else:
        for t in todos:
            lines.append(f"- [#{t['id']}][{t['priority']}][约{t['estimated_minutes']}分钟] {t['title']}")

    return "\n".join(lines)


# =============================================================================
# 二、MCP Tools（标准可执行工具，带清晰的类型注解与文档供模型精准调用）
# =============================================================================


@mcp.tool()
def list_tasks(
    status: Optional[Literal["todo", "in_progress", "done"]] = None,
) -> Dict[str, Any]:
    """
    查询任务池列表。

    Args:
        status: 可选状态过滤（todo / in_progress / done），不传则返回全部任务。
    """
    items = db.list_tasks(status)
    return {
        "count": len(items),
        "tasks": items,
    }


@mcp.tool()
def create_task(
    title: str,
    priority: Literal["P0", "P1", "P2", "P3"] = "P1",
    estimated_minutes: int = 60,
    due_date: Optional[str] = None,
    subtasks: Optional[List[str]] = None,
    description: str = "",
) -> Dict[str, Any]:
    """
    向任务池新增一条待办任务（支持附带细化分点项 subtasks）。

    Args:
        title: 清晰可执行的任务标题。
        priority: 四象限优先级，P0(紧急重要) > P1(重要) > P2(紧急) > P3(一般)。
        estimated_minutes: 预估耗时（分钟），建议 15~480。
        due_date: 可选截止日期，格式 YYYY-MM-DD。
        subtasks: 可选分点步骤列表。
        description: 可选补充说明。
    """
    safe_minutes = max(5, min(480, int(estimated_minutes)))
    created = db.create_task(
        title=title.strip(),
        description=description.strip(),
        priority=priority,
        estimated_minutes=safe_minutes,
        due_date=due_date,
        subtasks=subtasks or [],
    )
    return {"created": created}


@mcp.tool()
def toggle_task_status(
    task_id: int,
    status: Literal["todo", "in_progress", "done"],
) -> Dict[str, Any]:
    """
    更新指定任务的完成状态（自动触发任务池 ↔ 时间轴双向状态联动）。

    Args:
        task_id: 任务 ID（可先通过 list_tasks 获取）。
        status: 目标状态（todo / in_progress / done）。
    """
    updated = db.update_task(task_id, {"status": status})
    if not updated:
        return {"error": f"未找到任务 ID={task_id}"}
    return {"updated": updated}


@mcp.tool()
def get_schedule(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    """
    查询单日或多日时间轴安排。

    Args:
        start_date: 起始日期 YYYY-MM-DD（默认今天）。
        end_date: 可选结束日期 YYYY-MM-DD；不传则仅查 start_date 单日。
    """
    s_date = start_date or date.today().isoformat()
    if end_date and end_date >= s_date:
        blocks = db.list_schedule_blocks_range(s_date, end_date)
    else:
        blocks = db.list_schedule_blocks(s_date)
    return {
        "start_date": s_date,
        "end_date": end_date or s_date,
        "count": len(blocks),
        "blocks": blocks,
    }


@mcp.tool()
def list_work_preferences() -> Dict[str, Any]:
    """查看当前存储的个人工作习惯记忆（如深度工作时段、午休保护等）。"""
    prefs = db.list_preferences()
    return {"count": len(prefs), "preferences": prefs}


@mcp.tool()
def save_work_preference(key: str, content: str) -> Dict[str, Any]:
    """
    新增或更新一条个人工作习惯记忆（按 key 幂等覆盖），后续 AI 排期会自动遵守。

    Args:
        key: 英文或简短标识，如 deep_work_window、friday_review。
        content: 具体习惯描述。
    """
    saved = db.upsert_preference(key.strip(), content.strip())
    return {"saved": saved}


@mcp.tool()
def generate_plan_draft(
    user_input: str,
    plan_date: Optional[str] = None,
    days: int = 1,
    include_existing_todos: bool = True,
) -> Dict[str, Any]:
    """
    【两阶段审批 · 第 1 步】调用 LangGraph 规划状态机生成单日或多日排期草案。
    内置按日冲突/越界/重复排期校验与自动反思重排（max_retries=2 熔断）。
    注意：本工具在写库前会自动 HITL 挂起，不会直接修改日程，请将返回的草案展示给用户，
    待用户明确同意后再调用 approve_plan_draft(thread_id, approved=True)。

    Args:
        user_input: 用户的自然语言工作需求、待办清单或会议纪要。
        plan_date: 规划起始日期 YYYY-MM-DD（默认今天）。
        days: 规划跨度天数（1~14 天），1 表示单日规划。
        include_existing_todos: 是否顺便把未排期的历史待办纳入空闲时段。
    """
    target_date = plan_date or date.today().isoformat()
    return start_plan_workflow(
        user_input=user_input,
        plan_date=target_date,
        include_existing_todos=include_existing_todos,
        days=days,
    )


@mcp.tool()
def approve_plan_draft(
    thread_id: str,
    approved: bool,
    feedback: str = "",
) -> Dict[str, Any]:
    """
    【两阶段审批 · 第 2 步】恢复挂起的 LangGraph 规划线程，执行人工审批结果。

    Args:
        thread_id: generate_plan_draft 返回的会话线程 ID。
        approved: True 表示批准并正式写入数据库；False 表示驳回不落库。
        feedback: 可选审批备注或驳回原因。
    """
    return resume_plan_workflow(
        thread_id=thread_id,
        approved=approved,
        feedback=feedback,
    )


@mcp.tool()
def run_daily_review(plan_date: Optional[str] = None) -> Dict[str, Any]:
    """
    生成指定日期的晚间 AI 工作复盘报告（含完成率、瓶颈分析与明日重排建议）。

    Args:
        plan_date: 复盘日期 YYYY-MM-DD（默认今天）。
    """
    target_date = plan_date or date.today().isoformat()
    return graph_daily_review(target_date)


def main() -> None:
    parser = argparse.ArgumentParser(description="WorkFlowAgent MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP 传输方式：本地客户端默认 stdio，远程服务可选 streamable-http",
    )
    args = parser.parse_args()
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
