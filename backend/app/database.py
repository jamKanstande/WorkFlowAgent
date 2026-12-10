"""SQLite 数据访问层：负责任务、日程时间块与个人习惯记忆的持久化。"""

import json
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.config import settings


def get_conn() -> sqlite3.Connection:
    """获取 SQLite 连接，并启用 Row 工厂以便按列名读取字段。"""
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """初始化表结构、执行轻量级字段迁移，并写入默认工作习惯记忆。"""
    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            subtasks TEXT DEFAULT '[]',
            priority TEXT DEFAULT 'P1',
            status TEXT DEFAULT 'todo',
            estimated_minutes INTEGER DEFAULT 60,
            due_date TEXT,
            tags TEXT DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS schedule_blocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER,
            title TEXT NOT NULL,
            plan_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            priority TEXT DEFAULT 'P1',
            rationale TEXT DEFAULT '',
            subtasks TEXT DEFAULT '[]',
            status TEXT DEFAULT 'planned',
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE SET NULL
        )
        """
    )

    # 兼容已有数据库：若旧表缺少 subtasks 字段则自动补齐
    for table in ("tasks", "schedule_blocks"):
        cur.execute(f"PRAGMA table_info({table})")
        cols = {row["name"] for row in cur.fetchall()}
        if "subtasks" not in cols:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN subtasks TEXT DEFAULT '[]'")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS user_preferences (
            key TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    # 预置几条实用的个人工作习惯记忆（可在前端随时增删改）
    now = datetime.now().isoformat(timespec="seconds")
    default_prefs = [
        ("deep_work_window", "上午 09:00-11:30 精力最集中，优先安排高难度编码或核心方案设计，尽量不排琐碎沟通。"),
        ("lunch_break", "12:00-13:30 为午休时间，不要安排任何工作任务。"),
        ("buffer_rule", "两个连续任务之间尽量保留 10-15 分钟缓冲，避免日程过满导致连锁延期。"),
    ]
    for k, v in default_prefs:
        cur.execute(
            "INSERT OR IGNORE INTO user_preferences (key, content, updated_at) VALUES (?, ?, ?)",
            (k, v, now),
        )

    conn.commit()
    conn.close()


def _parse_json_list(raw: Any) -> List[str]:
    """安全反序列化存储在 SQLite TEXT 字段中的 JSON 字符串列表。"""
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw or "[]")
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _row_to_task(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["tags"] = _parse_json_list(d.get("tags"))
    d["subtasks"] = _parse_json_list(d.get("subtasks"))
    return d


def _row_to_block(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["subtasks"] = _parse_json_list(d.get("subtasks"))
    return d


def list_tasks(status: Optional[str] = None) -> List[Dict[str, Any]]:
    """查询任务列表：默认按 进行中 -> 待办 -> 已完成，再按优先级升序排列。"""
    conn = get_conn()
    cur = conn.cursor()
    if status:
        cur.execute("SELECT * FROM tasks WHERE status = ? ORDER BY priority ASC, id DESC", (status,))
    else:
        cur.execute("SELECT * FROM tasks ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'todo' THEN 1 ELSE 2 END, priority ASC, id DESC")
    rows = [_row_to_task(r) for r in cur.fetchall()]
    conn.close()
    return rows


def create_task(
    title: str,
    description: str = "",
    priority: str = "P1",
    estimated_minutes: int = 60,
    due_date: Optional[str] = None,
    tags: Optional[List[str]] = None,
    subtasks: Optional[List[str]] = None,
) -> Dict[str, Any]:
    now = datetime.now().isoformat(timespec="seconds")
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO tasks (title, description, subtasks, priority, status, estimated_minutes, due_date, tags, created_at, updated_at)
        VALUES (?, ?, ?, ?, 'todo', ?, ?, ?, ?, ?)
        """,
        (
            title,
            description,
            json.dumps(subtasks or [], ensure_ascii=False),
            priority,
            estimated_minutes,
            due_date,
            json.dumps(tags or [], ensure_ascii=False),
            now,
            now,
        ),
    )
    task_id = cur.lastrowid
    conn.commit()
    cur.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
    task = _row_to_task(cur.fetchone())
    conn.close()
    return task


def update_task(task_id: int, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not fields:
        return get_task(task_id)
    conn = get_conn()
    cur = conn.cursor()
    updates = []
    values = []
    for k, v in fields.items():
        if v is None:
            continue
        if k in ("tags", "subtasks"):
            v = json.dumps(v, ensure_ascii=False)
        updates.append(f"{k} = ?")
        values.append(v)
    if not updates:
        conn.close()
        return get_task(task_id)
    updates.append("updated_at = ?")
    values.append(datetime.now().isoformat(timespec="seconds"))
    values.append(task_id)
    cur.execute(f"UPDATE tasks SET {', '.join(updates)} WHERE id = ?", values)

    # 双向状态联动：任务完成/恢复时，同步更新关联的时间块状态
    new_status = fields.get("status")
    if new_status == "done":
        cur.execute(
            "UPDATE schedule_blocks SET status = 'done' WHERE task_id = ? AND status != 'cancelled'",
            (task_id,),
        )
    elif new_status in ("todo", "in_progress"):
        cur.execute(
            "UPDATE schedule_blocks SET status = 'planned' WHERE task_id = ? AND status = 'done'",
            (task_id,),
        )

    conn.commit()
    cur.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
    row = cur.fetchone()
    conn.close()
    return _row_to_task(row) if row else None


def get_task(task_id: int) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
    row = cur.fetchone()
    conn.close()
    return _row_to_task(row) if row else None


def delete_task(task_id: int) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def list_schedule_blocks(plan_date: str) -> List[Dict[str, Any]]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM schedule_blocks WHERE plan_date = ? ORDER BY start_time ASC, id ASC",
        (plan_date,),
    )
    rows = [_row_to_block(r) for r in cur.fetchall()]
    conn.close()
    return rows


def list_schedule_blocks_range(start_date: str, end_date: str) -> List[Dict[str, Any]]:
    """按闭区间 [start_date, end_date] 查询多日日程时间块，用于多日计划冲突校验与去重。"""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT * FROM schedule_blocks
        WHERE plan_date >= ? AND plan_date <= ?
        ORDER BY plan_date ASC, start_time ASC, id ASC
        """,
        (start_date, end_date),
    )
    rows = [_row_to_block(r) for r in cur.fetchall()]
    conn.close()
    return rows


def create_schedule_block(
    title: str,
    plan_date: str,
    start_time: str,
    end_time: str,
    priority: str = "P1",
    rationale: str = "",
    task_id: Optional[int] = None,
    subtasks: Optional[List[str]] = None,
) -> Dict[str, Any]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO schedule_blocks (task_id, title, plan_date, start_time, end_time, priority, rationale, subtasks, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned')
        """,
        (task_id, title, plan_date, start_time, end_time, priority, rationale, json.dumps(subtasks or [], ensure_ascii=False)),
    )
    block_id = cur.lastrowid
    conn.commit()
    cur.execute("SELECT * FROM schedule_blocks WHERE id = ?", (block_id,))
    row = _row_to_block(cur.fetchone())
    conn.close()
    return row


def update_schedule_block_status(block_id: int, status: str) -> Optional[Dict[str, Any]]:
    """更新单个时间块状态，并与关联的任务池记录做双向完成状态联动。"""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE schedule_blocks SET status = ? WHERE id = ?", (status, block_id))
    cur.execute("SELECT * FROM schedule_blocks WHERE id = ?", (block_id,))
    row = cur.fetchone()

    if row and row["task_id"] is not None:
        task_id = row["task_id"]
        now = datetime.now().isoformat(timespec="seconds")
        if status == "done":
            # 当该任务关联的所有有效时间块都已完成时，自动把任务池里的任务标为 done
            cur.execute(
                "SELECT COUNT(*) AS cnt FROM schedule_blocks WHERE task_id = ? AND status = 'planned'",
                (task_id,),
            )
            if cur.fetchone()["cnt"] == 0:
                cur.execute("UPDATE tasks SET status = 'done', updated_at = ? WHERE id = ?", (now, task_id))
        elif status == "planned":
            # 时间块被恢复为未完成时，若任务池里是 done，则同步恢复为 todo
            cur.execute(
                "UPDATE tasks SET status = 'todo', updated_at = ? WHERE id = ? AND status = 'done'",
                (now, task_id),
            )

    conn.commit()
    conn.close()
    return _row_to_block(row) if row else None


def delete_schedule_block(block_id: int) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM schedule_blocks WHERE id = ?", (block_id,))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def list_preferences() -> List[Dict[str, Any]]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT key, content, updated_at FROM user_preferences ORDER BY key ASC")
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def upsert_preference(key: str, content: str) -> Dict[str, Any]:
    """新增或更新单条个人工作习惯记忆（按 key 幂等覆盖）。"""
    now = datetime.now().isoformat(timespec="seconds")
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO user_preferences (key, content, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET content = excluded.content, updated_at = excluded.updated_at
        """,
        (key, content, now),
    )
    conn.commit()
    conn.close()
    return {"key": key, "content": content, "updated_at": now}


def delete_preference(key: str) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM user_preferences WHERE key = ?", (key,))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted
