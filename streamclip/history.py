"""Generate the executable's offline release history from its user-visible changelog."""
from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path


def version_key(value: str) -> tuple[int, int, int]:
    """两段式版本均晚于旧日期版，各自按数字排序。"""
    if not isinstance(value, str):
        raise ValueError("不支持的版本号")
    version = value.removeprefix("v")
    current = re.fullmatch(r"([1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,5})", version)
    if current:
        return 1, int(current[1]), int(current[2])
    legacy = re.fullmatch(r"([0-9]{4}\.[0-9]{2}\.[0-9]{2})(?:\.([0-9]{1,6}))?", version)
    if legacy:
        day = date.fromisoformat(legacy[1].replace(".", "-"))
        return 0, day.toordinal(), int(legacy[2] or 0)
    raise ValueError("不支持的版本号")


def release_history(changelog: Path) -> list[dict[str, str]]:
    history: list[dict[str, str]] = []
    previous: tuple[int, ...] | None = None
    for section in re.split(r"^## ", changelog.read_text(encoding="utf-8"), flags=re.MULTILINE)[1:]:
        title, _, body = section.partition("\n")
        match = re.fullmatch(r"v([0-9.]+)(?: \(([0-9]{4}-[0-9]{2}-[0-9]{2})\))?", title.strip())
        if not match:
            raise ValueError(f"无效的版本标题：{title}")
        version, published = match.groups()
        order = version_key(version)
        if (published is not None) != (order[0] == 1):
            raise ValueError(f"两段式版本须单独标注发布日期，如 v1.1 (2026-12-12)：{title}")
        day = date.fromisoformat(published) if published else date.fromordinal(order[1])
        summary = body.strip().split("\n\n", 1)[0].strip()
        if not summary or (previous is not None and previous <= order):
            raise ValueError(f"版本缺少摘要或顺序重复：{title}")
        history.append({"version": version, "date": day.isoformat(), "summary": summary})
        previous = order
    if not history:
        raise ValueError("发布历史为空")
    return history


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(json.dumps(release_history(Path(sys.argv[1])), ensure_ascii=False), encoding="utf-8")
