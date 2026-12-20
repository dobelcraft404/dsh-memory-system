#!/usr/bin/env python3
"""日记 MCP 工具的边界测试：连写不覆盖、路径隔离、列表分页、大小限制。"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from smoke_mcp import McpClient, check  # noqa: E402


def main() -> int:
    temp_root = Path(tempfile.mkdtemp(prefix="dsh-diary-mcp-"))
    client = McpClient(temp_root)
    try:
        client.request(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "diary-test", "version": "0.0.1"}},
        )
        client.notify("notifications/initialized")

        paths: list[str] = []
        for i in range(6):
            written, is_error = client.tool("diary_write", {"title": f"同秒连写 {i}", "content": f"第 {i} 篇，暗号-{i}-柚子。"})
            check(not is_error and written["ok"], f"第 {i + 1} 篇写入成功")
            paths.append(written["path"])
        check(len(set(paths)) == 6, "同一秒连续写入 6 篇得到 6 个不同文件，不覆盖")
        check(len(list((temp_root / "diary").rglob("*.md.dpapi"))) == 6, "磁盘上确有 6 个密文文件")

        for i, path in enumerate(paths):
            readback, is_error = client.tool("diary_read", {"entry": path})
            check(not is_error and readback["ok"] and f"暗号-{i}-柚子" in readback["content"], f"第 {i + 1} 篇可读回且正文正确")

        page, is_error = client.tool("diary_list", {"limit": 2})
        check(not is_error and page["ok"] and page["count"] == 2 and page["total"] == 6 and page["has_more"], "diary_list 分页信息正确")
        check(all("content" not in item for item in page["entries"]), "diary_list 不泄露正文")
        all_entries, is_error = client.tool("diary_list", {"limit": 100})
        check(not is_error and all_entries["count"] == 6 and not all_entries["has_more"], "diary_list 可取全部 6 条")

        bad_limit, is_error = client.tool("diary_list", {"limit": 0})
        check(is_error and bad_limit["error"]["code"] == "invalid_argument", "拒绝非法 limit")
        missing, is_error = client.tool("diary_read", {"entry": "不存在的日记标题"})
        check(is_error and missing["error"]["code"] == "diary_not_found", "缺失日记返回 diary_not_found")
        outside_abs, is_error = client.tool("diary_read", {"entry": str(temp_root / "archive" / "INDEX.md")})
        check(is_error and outside_abs["error"]["code"] == "path_outside_diary", "拒绝读取 diary 外的绝对路径")
        traversal, is_error = client.tool("diary_read", {"entry": "diary/../archive/INDEX.md"})
        check(is_error and traversal["error"]["code"] == "path_outside_diary", "拒绝 .. 目录穿越")
        not_diary, is_error = client.tool("diary_read", {"entry": "archive/INDEX.md"})
        check(is_error and not_diary["error"]["code"] == "diary_not_found", "diary/ 内不存在的相对路径返回 diary_not_found")
        huge, is_error = client.tool("diary_write", {"title": "太长", "content": "字" * 100000})
        check(is_error and huge["error"]["code"] == "content_too_large", "拒绝超过上限的正文")
        check(len(list((temp_root / "diary").rglob("*.md.dpapi"))) == 6, "被拒绝的写入没有落盘")

        print("\n日记 MCP 边界测试全部通过。")
        return 0
    finally:
        client.close()
        shutil.rmtree(temp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
