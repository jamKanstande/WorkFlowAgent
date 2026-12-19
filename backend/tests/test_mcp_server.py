"""
MCP Server 端到端协议测试（真实 stdio JSON-RPC 通信）

测试内容：
1. 以标准 MCP stdio 子进程方式拉起 backend/mcp_server.py；
2. 通过官方 mcp ClientSession 完成握手（initialize）；
3. 验证 tools/list 暴露了全部 9 个标准工具，resources/list 暴露了 workflow://today；
4. 验证 read_resource("workflow://today") 与 tools/call（create_task -> toggle_task_status）正常读写；
5. 自动清理测试插入的数据，不污染用户的本地任务库。
"""

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app import database as db  # noqa: E402


async def run_mcp_e2e_test() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND_DIR)

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(BACKEND_DIR / "mcp_server.py")],
        env=env,
    )

    created_task_id = None
    try:
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # 1. 验证 MCP Tools 发现
                tools_resp = await session.list_tools()
                tool_names = {t.name for t in tools_resp.tools}
                expected_tools = {
                    "list_tasks",
                    "create_task",
                    "toggle_task_status",
                    "get_schedule",
                    "list_work_preferences",
                    "save_work_preference",
                    "generate_plan_draft",
                    "approve_plan_draft",
                    "run_daily_review",
                }
                missing = expected_tools - tool_names
                assert not missing, f"缺少预期 MCP 工具: {missing}"
                print(f"[PASS] tools/list 发现 {len(tool_names)} 个工具: {sorted(tool_names)}")

                # 2. 验证 MCP Resource 发现与读取
                res_resp = await session.list_resources()
                res_uris = {str(r.uri) for r in res_resp.resources}
                assert "workflow://today" in res_uris, f"未发现 workflow://today 资源: {res_uris}"
                today_content = await session.read_resource("workflow://today")
                assert len(today_content.contents) > 0
                print("[PASS] resources/read workflow://today 读取成功")

                # 3. 验证真实 MCP Tool 调用：create_task -> toggle_task_status
                create_res = await session.call_tool(
                    "create_task",
                    {
                        "title": "__MCP_E2E_SMOKE_TEST__",
                        "priority": "P2",
                        "estimated_minutes": 30,
                        "subtasks": ["MCP 协议握手验证", "MCP 工具调用验证"],
                    },
                )
                payload = json.loads(create_res.content[0].text)
                created_task_id = payload["created"]["id"]
                assert payload["created"]["subtasks"] == ["MCP 协议握手验证", "MCP 工具调用验证"]

                toggle_res = await session.call_tool(
                    "toggle_task_status",
                    {"task_id": created_task_id, "status": "done"},
                )
                toggle_payload = json.loads(toggle_res.content[0].text)
                assert toggle_payload["updated"]["status"] == "done"
                print(f"[PASS] tools/call create_task & toggle_task_status 端到端调用成功 (task_id={created_task_id})")
    finally:
        # 清理冒烟测试产生的临时任务，保持本地数据库干净
        if created_task_id is not None:
            db.delete_task(created_task_id)


if __name__ == "__main__":
    asyncio.run(run_mcp_e2e_test())
