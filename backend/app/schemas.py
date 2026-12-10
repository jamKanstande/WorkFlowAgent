"""Pydantic 数据契约（DTO）定义：统一规范前后端接口与 LLM 结构化输出格式。"""

from typing import List, Literal, Optional
from pydantic import BaseModel, Field

# 四象限优先级：P0(紧急重要) > P1(重要不紧急) > P2(紧急不重要) > P3(一般)
PriorityType = Literal["P0", "P1", "P2", "P3"]
TaskStatusType = Literal["todo", "in_progress", "done"]


class TaskCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = ""
    subtasks: List[str] = Field(default_factory=list)
    priority: PriorityType = "P1"
    estimated_minutes: int = Field(default=60, ge=5, le=480)
    due_date: Optional[str] = None  # YYYY-MM-DD
    tags: List[str] = Field(default_factory=list)


class TaskUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    subtasks: Optional[List[str]] = None
    priority: Optional[PriorityType] = None
    status: Optional[TaskStatusType] = None
    estimated_minutes: Optional[int] = Field(default=None, ge=5, le=480)
    due_date: Optional[str] = None
    tags: Optional[List[str]] = None


class TaskOut(BaseModel):
    id: int
    title: str
    description: str
    subtasks: List[str] = Field(default_factory=list)
    priority: PriorityType
    status: TaskStatusType
    estimated_minutes: int
    due_date: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class ScheduleBlockCreate(BaseModel):
    task_id: Optional[int] = None
    title: str
    plan_date: str  # YYYY-MM-DD
    start_time: str  # HH:MM
    end_time: str  # HH:MM
    priority: PriorityType = "P1"
    rationale: str = ""
    subtasks: List[str] = Field(default_factory=list)


class ScheduleBlockOut(ScheduleBlockCreate):
    id: int
    status: Literal["planned", "done", "cancelled"] = "planned"


class PreferenceItem(BaseModel):
    key: str
    content: str
    updated_at: Optional[str] = None


class PreferenceCreate(BaseModel):
    key: str = Field(..., min_length=1, max_length=60)
    content: str = Field(..., min_length=1, max_length=500)


# --- Agent 规划与复盘相关模型 ---

class ProposedTask(BaseModel):
    """AI 从自然语言输入中拆解出的单条待办任务草案。"""

    title: str = Field(description="清晰可执行的任务标题")
    description: str = Field(default="", description="补充说明或交付物")
    subtasks: List[str] = Field(
        default_factory=list,
        description="具体任务的分点执行项列表（保留用户输入中的分点细节或拆解出的具体步骤）",
    )
    priority: PriorityType = Field(description="优先级: P0紧急重要, P1重要不紧急, P2紧急不重要, P3一般")
    estimated_minutes: int = Field(description="预估耗时(分钟)，15的倍数，如30/45/60/90")
    due_date: Optional[str] = Field(default=None, description="建议完成日期 YYYY-MM-DD")
    tags: List[str] = Field(default_factory=list, description="标签，如 编码/会议/沟通/学习")


class ProposedBlock(BaseModel):
    task_title: str = Field(description="对应任务标题")
    plan_date: str = Field(default="", description="该时间块所属日期 YYYY-MM-DD（多日规划时必填）")
    start_time: str = Field(description="开始时间 HH:MM (24小时制)")
    end_time: str = Field(description="结束时间 HH:MM (24小时制)")
    priority: PriorityType = Field(default="P1")
    rationale: str = Field(description="排在这个时间段的理由")
    subtasks: List[str] = Field(
        default_factory=list,
        description="该时间块内需要完成的具体分点项（与对应任务的 subtasks 保持一致）",
    )


class PlanRequest(BaseModel):
    user_input: str = Field(..., min_length=1, description="自然语言工作需求、待办清单或会议纪要")
    plan_date: str = Field(..., description="规划起始日期 YYYY-MM-DD")
    days: int = Field(default=1, ge=1, le=14, description="规划跨度天数（1~14天），1 表示单日规划")
    include_existing_todos: bool = True


class TraceStep(BaseModel):
    node: str
    summary: str
    status: Literal["done", "waiting_approval", "error"] = "done"


class PlanDraftResponse(BaseModel):
    """LangGraph 规划流程返回给前端的草案与执行轨迹（包含 HITL 挂起状态与反思重试次数）。"""

    thread_id: str
    plan_date: str
    end_date: str = ""
    days: int = 1
    status: Literal["waiting_approval", "committed", "rejected"]
    analysis_summary: str
    proposed_tasks: List[ProposedTask]
    proposed_blocks: List[ProposedBlock]
    conflicts_detected: List[str] = Field(default_factory=list)
    retry_count: int = Field(default=0, description="本次规划触发冲突自动反思重排的次数")
    traces: List[TraceStep] = Field(default_factory=list)


class ApprovePlanRequest(BaseModel):
    """前端人工审批（Human-in-the-Loop）提交的确认或驳回请求。"""

    thread_id: str
    approved: bool
    feedback: str = ""
    edited_blocks: Optional[List[ProposedBlock]] = None


class DailyReviewRequest(BaseModel):
    plan_date: str


class DailyReviewResponse(BaseModel):
    plan_date: str
    completion_rate: float
    completed_count: int
    total_count: int
    summary: str
    bottlenecks: List[str]
    tomorrow_suggestions: List[str]
