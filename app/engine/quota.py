"""本机按日页数账本。

官方规则：每个账号每天 1000 页最高优先级解析额度，**超过的部分优先级降低**
（不是拒绝，所以症状是"突然变慢"而不是"报错"）。2026-10-06 的实测就是
同一批 34 个文件：额度内 84 秒，越过 1000 页之后 30 分钟没跑完。

必须说清楚这是**本机估算**，不是官方数字：
- Word / PPT / Excel 在本地读不出页数，只能记成「算不出」，不编数字；
- 官方数以 mineru.net 控制台为准，界面文案要这么写。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.core import app_log
from app.core.collect import is_image

PRIORITY_PAGES = 1000      # 官方额度（无商业化收费计划，买不到更多）
LEDGER_NAME = "pages.json"


@dataclass(frozen=True)
class Estimate:
    """一批待提交文件的页数估算。unknown = 本机算不出页数的文件个数。"""

    pages: int
    unknown: int = 0


def path() -> Path:
    return app_log.log_path().parent / LEDGER_NAME


def _load() -> dict:
    try:
        data = json.loads(path().read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):    # ValueError 含 JSONDecodeError 与 UnicodeDecodeError
        return {}
    return data if isinstance(data, dict) else {}


def _today() -> str:
    return date.today().isoformat()


def used_today(unknown_only: bool = False) -> int:
    """今天已经记下的页数（或「算不出页数」的文件个数）。跨天自动归零。"""
    data = _load()
    if data.get("date") != _today():
        return 0
    key = "unknown" if unknown_only else "pages"
    try:
        return max(int(data.get(key, 0) or 0), 0)
    except (TypeError, ValueError):
        return 0


def add(pages: int, unknown: int = 0) -> int:
    """累加今天的用量并返回累计值。原子写：临时文件 + os.replace。"""
    data = _load()
    same_day = data.get("date") == _today()

    def _int(field: str) -> int:
        try:
            return max(int(data.get(field, 0) or 0), 0) if same_day else 0
        except (TypeError, ValueError):
            return 0

    total = _int("pages") + max(int(pages), 0)
    _write({
        "date": _today(),
        "pages": total,
        "unknown": _int("unknown") + max(int(unknown), 0),
    })
    return total


def _write(data: dict) -> None:
    """落盘，失败重试一次。

    Windows 上 GUI 线程可能正好在读同一个文件（共享冲突会让 os.replace 失败），
    一次失败就把整组页数丢掉，账本会越算越不准。
    """
    for attempt in (1, 2):
        try:
            _write_once(data)
            return
        except OSError as exc:
            if attempt == 2:
                app_log.get().warning(
                    "页数账本写入失败（重试后仍失败，这部分页数没计入本机估算）：%s", exc)
            else:
                time.sleep(0.2)


def _write_once(data: dict) -> None:
    directory = path().parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(directory), prefix=".pages-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        fd = -1     # fdopen 的 with 已关闭句柄，避免二次 close 误伤复用的句柄号
        os.replace(tmp, path())
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        Path(tmp).unlink(missing_ok=True)


def pages_of(source: Path) -> int | None:
    """本机能不能算出这个文件的页数；算不出返回 None（不猜）。"""
    from app.engine.convert import count_pdf_pages   # 延迟导入：convert 反过来要用 client

    source = Path(source)
    if is_image(source):
        return 1
    if source.suffix.lower() != ".pdf":
        return None          # Word/PPT/Excel 本地读不出页数，记为「算不出」而不是编一个数
    try:
        return count_pdf_pages(source)
    except Exception:
        # 读不出页数的 PDF 会在正常流程里给出明确报错，这里不能跟着炸
        return None


def range_pages(page_ranges: str | None) -> int | None:
    """把 "201-288" 这样的页码区间算成页数；算不出返回 None。

    分段转换提交的就是区间，服务端也只按这段计费，
    所以按段记账既不会漏、也不会把整份页数记两遍。
    """
    text = (page_ranges or "").strip()
    if not text or "," in text:
        return None
    parts = text.split("-")
    try:
        if len(parts) == 1:
            return int(parts[0]) if int(parts[0]) > 0 else None
        start, end = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    return end - start + 1 if 0 < start <= end else None


def book(source: Path, page_ranges: str | None = None) -> None:
    """记一次「已经为这个文件花掉的页」。算不出就只记「算不出」。

    调用时机是**上传成功之后**：提交阶段就被拒（额度尽、Key 失效、参数拒）
    时一个字节都没发出去，记了就会让账本越记越虚、之后整天误报越线。
    """
    pages = range_pages(page_ranges)
    if pages is None:
        pages = pages_of(source)
    if pages is None:
        add(0, unknown=1)
    else:
        add(pages)


def estimate(sources: list[Path]) -> Estimate:
    pages = 0
    unknown = 0
    for src in sources:
        count = pages_of(src)
        if count is None:
            unknown += 1
        else:
            pages += count
    return Estimate(pages=pages, unknown=unknown)


def over_budget_note(upcoming_pages: int, unknown: int = 0) -> str | None:
    """越线时给人话提示；还没越线返回 None（不打扰）。"""
    used = used_today()
    if used + upcoming_pages <= PRIORITY_PAGES:
        return None
    tail = f"；另有 {unknown} 个文件本机算不出页数" if unknown else ""
    return (
        f"本机估算今日已用 {used}/{PRIORITY_PAGES} 页，本批约 {upcoming_pages} 页已超出。"
        f"超出部分 MinerU 会降低优先级（不是失败，是排队靠后）{tail}。"
        "官方数以 mineru.net 控制台为准。"
    )
