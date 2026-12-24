"""版本：发布日 + 递增的构建号，只在这里定义。pyproject.toml 与它一致（tests/test_version.py）。

发布时在 RELEASES 最前面加一行：日期是发布日，构建号加 1，再写一句这次改了什么。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

# (发布日, 构建号, 一句话说明)，新的在前。后台左下角点开能看到最近几条
RELEASES = [
    ("2026.12.22", 13, "定时检测可开关，工作台分组可折叠，配置长列表翻页，配置页对齐"),
    ("2026.12.22", 12, "后台改版：工作台、演练场、统计、配置"),
    ("2026.12.21", 11, "执行中补充的消息不丢，复盘进后台，结果卡片可点赞点踩"),
    ("2026.12.17", 10, "后台改为石墨灰主题并支持键盘操作"),
]
DATE, BUILD = RELEASES[0][0], RELEASES[0][1]


def text(date: str, build: int) -> str:
    return f"{date} · 构建 {build}"


TEXT = text(DATE, BUILD)   # 核心的版本：进程启动时载入的这一份


def on_disk(path: Path = Path(__file__)) -> list[tuple[str, int, str]]:
    """磁盘上这个文件现在写的 RELEASES。网页文件每次请求都从磁盘读，所以 Web 的版本看磁盘；读不出时用已载入的。"""
    try:
        m = re.search(r"^RELEASES = (\[.*?^\])", path.read_text(encoding="utf-8"), re.S | re.M)
        rows = [(str(d), int(b), str(note)) for d, b, note in ast.literal_eval(m.group(1))]
        return rows or RELEASES
    except (OSError, AttributeError, ValueError, SyntaxError, TypeError):
        return RELEASES


def info() -> dict:
    """后台「版本」对话框：核心和 Web 的版本及更新记录。版本不同表示服务尚未重启。"""
    disk = on_disk()
    web = text(disk[0][0], disk[0][1])
    return {"core": TEXT, "web": web, "stale": web != TEXT,
            "releases": [{"version": text(d, b), "note": note} for d, b, note in disk[:8]]}
