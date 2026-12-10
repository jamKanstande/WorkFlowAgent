"""FastAPI 入口：暴露任务/日程/习惯记忆 CRUD 与 LangGraph Agent 编排接口。"""

from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app import database as db
from app.agent.planner_graph import resume_plan_workflow, run_daily_review, start_plan_workflow
from app.config import settings
from app.schemas import (
    ApprovePlanRequest,
    DailyReviewRequest,
    DailyReviewResponse,
    PlanDraftResponse,
    PlanRequest,
    PreferenceCreate,
    PreferenceItem,
    ScheduleBlockCreate,
    ScheduleBlockOut,
    TaskCreate,
    TaskOut,
    TaskUpdate,
)

app = FastAPI(
    title="WorkFlowAgent API",
    description="个人智能工作规划助手（LangGraph + Gemini + HITL 审批流）",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup() -> None:
    db.init_db()


@app.get("/api/health")
def health():
    """健康检查：供前端确认后端连通性及当前 Gemini API Key 配置状态。"""
    api_configured = bool(settings.google_api_key and settings.google_api_key != "your_google_api_key_here")
    return {
        "status": "ok",
        "model": settings.gemini_model,
        "api_configured": api_configured,
        "workday": f"{settings.workday_start}-{settings.workday_end}",
    }


# --- Tasks CRUD ---

@app.get("/api/tasks", response_model=List[TaskOut])
def get_tasks(status: Optional[str] = None):
    return db.list_tasks(status)


@app.post("/api/tasks", response_model=TaskOut)
def create_task(payload: TaskCreate):
    return db.create_task(**payload.model_dump())


@app.patch("/api/tasks/{task_id}", response_model=TaskOut)
def patch_task(task_id: int, payload: TaskUpdate):
    updated = db.update_task(task_id, payload.model_dump(exclude_unset=True))
    if not updated:
        raise HTTPException(status_code=404, detail="任务不存在")
    return updated


@app.delete("/api/tasks/{task_id}")
def remove_task(task_id: int):
    if not db.delete_task(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"deleted": True}


# --- Schedule Blocks CRUD ---

@app.get("/api/schedule", response_model=List[ScheduleBlockOut])
def get_schedule(plan_date: str):
    return db.list_schedule_blocks(plan_date)


@app.post("/api/schedule", response_model=ScheduleBlockOut)
def add_schedule_block(payload: ScheduleBlockCreate):
    return db.create_schedule_block(**payload.model_dump())


@app.patch("/api/schedule/{block_id}")
def update_block_status(block_id: int, status: str):
    if status not in {"planned", "done", "cancelled"}:
        raise HTTPException(status_code=400, detail="无效的状态值")
    updated = db.update_schedule_block_status(block_id, status)
    if not updated:
        raise HTTPException(status_code=404, detail="时间块不存在")
    return updated


@app.delete("/api/schedule/{block_id}")
def remove_schedule_block(block_id: int):
    if not db.delete_schedule_block(block_id):
        raise HTTPException(status_code=404, detail="时间块不存在")
    return {"deleted": True}


# --- User Preferences (轻量长期记忆) ---

@app.get("/api/preferences", response_model=List[PreferenceItem])
def get_preferences():
    return db.list_preferences()


@app.post("/api/preferences", response_model=PreferenceItem)
def save_preference(payload: PreferenceCreate):
    return db.upsert_preference(payload.key, payload.content)


@app.delete("/api/preferences/{key}")
def remove_preference(key: str):
    if not db.delete_preference(key):
        raise HTTPException(status_code=404, detail="偏好项不存在")
    return {"deleted": True}


# --- LangGraph Agent Workflows ---

@app.post("/api/agent/plan", response_model=PlanDraftResponse)
def agent_plan(payload: PlanRequest):
    """触发 LangGraph 规划状态机（支持 1~14 天跨度），生成排期草案并在落库前挂起等待审批。"""
    try:
        return start_plan_workflow(
            user_input=payload.user_input,
            plan_date=payload.plan_date,
            include_existing_todos=payload.include_existing_todos,
            days=payload.days,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"AI 规划失败: {str(e)}")


@app.post("/api/agent/approve", response_model=PlanDraftResponse)
def agent_approve(payload: ApprovePlanRequest):
    """人工审批入口（HITL）：恢复挂起的 thread_id，决定是否写入数据库。"""
    try:
        edited = [b.model_dump() for b in payload.edited_blocks] if payload.edited_blocks else None
        return resume_plan_workflow(
            thread_id=payload.thread_id,
            approved=payload.approved,
            feedback=payload.feedback,
            edited_blocks=edited,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"审批执行失败: {str(e)}")


@app.post("/api/agent/review", response_model=DailyReviewResponse)
def agent_daily_review(payload: DailyReviewRequest):
    """生成指定日期的晚间 AI 复盘报告与明日重排建议。"""
    try:
        return run_daily_review(payload.plan_date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成复盘失败: {str(e)}")
