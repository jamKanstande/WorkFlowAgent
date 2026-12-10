"""
LangGraph 冲突自动反思重排（Self-Reflection）与熔断防死锁（Circuit Breaker）单元测试。
通过 Mock Gemini 结构化输出，离线、零成本验证两条核心分支逻辑。
"""

from unittest.mock import patch

from app.agent import planner_graph as pg
from app.schemas import ProposedBlock, ProposedTask


class _FakeStructuredLLM:
    """模拟 with_structured_output 返回的按顺序吐出结果的假模型。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def invoke(self, messages):
        self.calls.append(messages)
        return self._responses.pop(0)


class _FakeBaseLLM:
    def __init__(self, responses):
        self.structured = _FakeStructuredLLM(responses)

    def with_structured_output(self, _schema):
        return self.structured


def _make_output(blocks):
    return pg.LLMPlanOutput(
        analysis_summary="测试排期摘要",
        proposed_tasks=[
            ProposedTask(title="任务A", priority="P0", estimated_minutes=90, subtasks=["步骤1"]),
            ProposedTask(title="任务B", priority="P1", estimated_minutes=60, subtasks=["步骤2"]),
        ],
        proposed_blocks=blocks,
    )


def test_self_healing_resolves_conflict_on_retry():
    """场景 1：第 1 次返回时间重叠，触发反思重排后第 2 次自愈成功。"""
    bad_plan = _make_output([
        ProposedBlock(task_title="任务A", start_time="09:00", end_time="10:30", priority="P0", rationale="上午优先"),
        ProposedBlock(task_title="任务B", start_time="10:00", end_time="11:00", priority="P1", rationale="故意重叠"),
    ])
    good_plan = _make_output([
        ProposedBlock(task_title="任务A", start_time="09:00", end_time="10:30", priority="P0", rationale="上午优先"),
        ProposedBlock(task_title="任务B", start_time="10:45", end_time="11:45", priority="P1", rationale="避开冲突"),
    ])

    fake_llm = _FakeBaseLLM([bad_plan, good_plan])
    with patch.object(pg, "_get_llm", return_value=fake_llm):
        res = pg.start_plan_workflow("测试自愈", "2099-01-01", include_existing_todos=False)

    nodes = [t["node"] for t in res["traces"]]
    assert res["retry_count"] == 1, f"期望重试 1 次，实际 {res['retry_count']}"
    assert res["conflicts_detected"] == [], f"自愈后不应有冲突，实际 {res['conflicts_detected']}"
    assert "reflect_replan" in nodes and "self_healing_ok" in nodes, f"轨迹异常: {nodes}"
    # 确认第 2 次调用的 HumanMessage 中确实注入了冲突反思指令
    second_human_msg = fake_llm.structured.calls[1][1].content
    assert "冲突反思重排指令" in second_human_msg
    print("[PASS] 场景 1：冲突自动反思重排自愈成功！轨迹:", " -> ".join(nodes))


def test_circuit_breaker_prevents_infinite_loop():
    """场景 2：模型反复返回冲突方案时，必须在 max_retries=2 时熔断并交由人工审批。"""
    always_bad = _make_output([
        ProposedBlock(task_title="任务A", start_time="09:00", end_time="10:30", priority="P0", rationale="冲突"),
        ProposedBlock(task_title="任务B", start_time="09:30", end_time="11:00", priority="P1", rationale="冲突"),
    ])

    fake_llm = _FakeBaseLLM([always_bad, always_bad, always_bad])
    with patch.object(pg, "_get_llm", return_value=fake_llm):
        res = pg.start_plan_workflow("测试熔断", "2099-01-02", include_existing_todos=False)

    nodes = [t["node"] for t in res["traces"]]
    assert res["retry_count"] == pg.DEFAULT_MAX_RETRIES, f"期望熔断于 {pg.DEFAULT_MAX_RETRIES} 次，实际 {res['retry_count']}"
    assert len(res["conflicts_detected"]) > 0, "熔断后应保留冲突提示交由人工决策"
    assert "circuit_breaker" in nodes and "human_approval_gate" in nodes, f"轨迹异常: {nodes}"
    assert len(fake_llm.structured.calls) == pg.DEFAULT_MAX_RETRIES + 1
    print("[PASS] 场景 2：熔断防死锁验证成功！轨迹:", " -> ".join(nodes))


def test_duplicate_scheduled_task_is_filtered_and_guarded():
    """场景 3：当日已排期任务会被上下文过滤；若模型仍强行重复排期，护栏会拦截并触发自愈重排。"""
    existing_blocks = [
        {"id": 1, "task_id": 101, "title": "吃透 6 道面试题", "start_time": "09:00", "end_time": "10:30", "priority": "P0", "status": "planned"}
    ]
    raw_todos = [
        {"id": 101, "title": "吃透 6 道面试题", "priority": "P0", "estimated_minutes": 90, "status": "todo"},
        {"id": 102, "title": "补充单元测试", "priority": "P1", "estimated_minutes": 45, "status": "todo"},
    ]

    # 1) 验证 load_context_node 会过滤掉已排期的 #101，只保留未排期的 #102
    with patch.object(pg.db, "list_schedule_blocks", return_value=existing_blocks), \
         patch.object(pg.db, "list_tasks", side_effect=[raw_todos, []]), \
         patch.object(pg.db, "list_preferences", return_value=[]):
        ctx = pg.load_context_node({"plan_date": "2099-01-03", "include_existing_todos": True, "traces": []})
        remaining_ids = [t["id"] for t in ctx["existing_tasks"]]
        assert remaining_ids == [102], f"应过滤已排期任务 101，实际保留 {remaining_ids}"

    # 2) 验证即便模型忽略 Prompt 强行重复排期，validate_conflicts_node 也能拦截并触发反思重排
    dup_plan = _make_output([
        ProposedBlock(task_title="吃透 6 道面试题", start_time="14:00", end_time="15:30", priority="P0", rationale="误重复"),
        ProposedBlock(task_title="新任务C", start_time="16:00", end_time="17:00", priority="P1", rationale="正常新任务"),
    ])
    fixed_plan = _make_output([
        ProposedBlock(task_title="新任务C", start_time="16:00", end_time="17:00", priority="P1", rationale="去掉重复后"),
    ])
    fake_llm = _FakeBaseLLM([dup_plan, fixed_plan])
    with patch.object(pg, "_get_llm", return_value=fake_llm), \
         patch.object(pg.db, "list_schedule_blocks", return_value=existing_blocks), \
         patch.object(pg.db, "list_tasks", return_value=[]), \
         patch.object(pg.db, "list_preferences", return_value=[]):
        res = pg.start_plan_workflow("安排新任务C", "2099-01-03", include_existing_todos=True)

    assert res["retry_count"] == 1, f"期望触发 1 次去重自愈重排，实际 {res['retry_count']}"
    assert res["conflicts_detected"] == [], f"自愈后应无重复冲突，实际 {res['conflicts_detected']}"
    assert [b["task_title"] for b in res["proposed_blocks"]] == ["新任务C"]
    print("[PASS] 场景 3：已排期任务过滤 + 重复排期护栏拦截自愈验证成功！")


def test_multi_day_planning_and_per_day_conflict_guard():
    """场景 4：多日计划（3 天）支持不同日期同时段不冲突，且能拦截越界日期并自动自愈重排。"""
    # 第 1 次故意把任务B排到了越界日期 2099-02-10
    out_of_range_plan = _make_output([
        ProposedBlock(task_title="任务A", plan_date="2099-02-01", start_time="09:00", end_time="10:30", priority="P0", rationale="Day1"),
        ProposedBlock(task_title="任务B", plan_date="2099-02-10", start_time="09:00", end_time="10:30", priority="P1", rationale="日期越界"),
    ])
    # 第 2 次反思后改到 2099-02-02 09:00-10:30（与 Day1 同时段，但不同日期，不应冲突）
    valid_multi_day_plan = _make_output([
        ProposedBlock(task_title="任务A", plan_date="2099-02-01", start_time="09:00", end_time="10:30", priority="P0", rationale="Day1"),
        ProposedBlock(task_title="任务B", plan_date="2099-02-02", start_time="09:00", end_time="10:30", priority="P1", rationale="Day2"),
    ])

    fake_llm = _FakeBaseLLM([out_of_range_plan, valid_multi_day_plan])
    with patch.object(pg, "_get_llm", return_value=fake_llm), \
         patch.object(pg.db, "list_schedule_blocks_range", return_value=[]), \
         patch.object(pg.db, "list_tasks", return_value=[]), \
         patch.object(pg.db, "list_preferences", return_value=[]):
        res = pg.start_plan_workflow("3 天学习计划", "2099-02-01", include_existing_todos=False, days=3)

    assert res["days"] == 3 and res["end_date"] == "2099-02-03"
    assert res["retry_count"] == 1, f"期望日期越界触发 1 次自愈重排，实际 {res['retry_count']}"
    assert res["conflicts_detected"] == [], f"不同日期同时段不应报冲突，实际 {res['conflicts_detected']}"
    assert [b["plan_date"] for b in res["proposed_blocks"]] == ["2099-02-01", "2099-02-02"]
    print("[PASS] 场景 4：多日计划日期越界拦截自愈 + 跨日同时段独立校验验证成功！")


if __name__ == "__main__":
    test_self_healing_resolves_conflict_on_retry()
    test_circuit_breaker_prevents_infinite_loop()
    test_duplicate_scheduled_task_is_filtered_and_guarded()
    test_multi_day_planning_and_per_day_conflict_guard()
