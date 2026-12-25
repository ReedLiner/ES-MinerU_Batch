"""转换编排：非 PDF / 小 PDF 直转；大 PDF 分段转换后合并。

断点续跑：已存在的 .partN.md 直接跳过（成功的转换不会留下分段文件，
所以已完成的文件重拖 = 完整重转 + 覆盖，见设计文档 5.3）。
"""

from __future__ import annotations

import os
import time
from functools import lru_cache
from pathlib import Path
from typing import Callable

from app.core.config import MAX_BATCH_FILES
from app.engine.client import HTML_EXTS, MineruClient, ProgressCb
from app.engine.errors import MineruError, friendly_message

CHUNK_SIZE = 200  # MinerU 单次任务页数上限
# SERVER_FAILED：服务端偶发 "parsing failed"，重投一次多半能过；文件本身有问题时一次也够止损
_RETRY_CODES = ("NETWORK", "TIMEOUT", "-60006", "SERVER_FAILED")  # 分段失败后值得重试的错误
CHUNK_RETRY_WAIT = 2.0  # 分段重试前先等一会（M2：避免立即提交全新任务）

_SLEEP = time.sleep  # 测试可替换


def can_batch(source: Path) -> bool:
    """能否参与批量提交。

    排除：HTML（需专用模型）、>200 页的 PDF（需分段）、
    以及页数读不出的 PDF（交给单文件流程，给出本地可读的明确报错）。
    """
    source = Path(source)
    suffix = source.suffix.lower()
    if suffix in HTML_EXTS:
        return False
    if suffix != ".pdf":
        return True
    try:
        pages = count_pdf_pages(source)
    except MineruError:
        return False
    return pages <= CHUNK_SIZE


def already_converted(source: Path, out_md: Path) -> bool:
    """这个文件是不是已经转好了（可以跳过、不必再花一次额度）。

    三个条件同时成立才算：输出存在、非空、且不早于源文件——
    输出比源文件旧说明文件后来改过，拿旧 Markdown 交差就是静默给错内容。
    任何一侧读不到都返回 False：宁可重转一次，也不能把没转的文件标成"已跳过"
    让用户以为它成功了；真正的读取失败会由转换流程给出明确报错。
    """
    try:
        src_mtime = Path(source).stat().st_mtime
        st = Path(out_md).stat()
    except OSError:
        return False
    return st.st_size > 0 and st.st_mtime >= src_mtime


def plan_chunks(pages: int, size: int = CHUNK_SIZE) -> list[tuple[int, int]]:
    if pages < 1:
        raise ValueError("页数必须 >= 1")
    return [(s, min(s + size - 1, pages)) for s in range(1, pages + 1, size)]


def chunk_size_for(pages: int) -> int:
    """页数越多，单段越小，降低一次失败的重试成本。"""
    if pages > 1000:
        return 100
    if pages > 600:
        return 150
    return CHUNK_SIZE


def count_pdf_pages(path: Path) -> int:
    """统计 PDF 页数（按 路径+mtime+大小 缓存，避免同一文件重复解析，M8）。"""
    try:
        st = path.stat()
    except OSError as exc:
        raise MineruError(
            f"无法读取 PDF 页数（文件不存在或无法访问）：{exc}",
        ) from exc
    return _page_count_cached(str(path), st.st_mtime_ns, st.st_size)


@lru_cache(maxsize=512)
def _page_count_cached(path_str: str, _mtime: int, _size: int) -> int:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise MineruError("缺少 pypdf 依赖，无法统计 PDF 页数") from exc
    try:
        return len(PdfReader(path_str).pages)
    except Exception as exc:
        raise MineruError(f"无法读取 PDF 页数（文件可能损坏或加密）：{exc}") from exc


def is_large_pdf(source: Path) -> bool:
    """是否需要分段（>200 页的 PDF）；读不出页数时按“不需要”处理，由转换流程报错。"""
    source = Path(source)
    if source.suffix.lower() != ".pdf":
        return False
    try:
        return count_pdf_pages(source) > CHUNK_SIZE
    except MineruError:
        return False


def convert_many(
    client: MineruClient,
    jobs: list[tuple[Path, Path]],
    progress: ProgressCb | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> list[tuple[Path, Path, str | None]]:
    """批量转换：自动按每批 ≤50 个文件切分提交。

    返回 [(source, out_md, 错误原因|None)]，顺序与入参一致。
    """
    jobs = [(Path(s), Path(o)) for s, o in jobs]
    results: list[tuple[Path, Path, str | None]] = []
    for i in range(0, len(jobs), MAX_BATCH_FILES):
        chunk = jobs[i : i + MAX_BATCH_FILES]
        try:
            results.extend(
                client.convert_batch(chunk, progress=progress, cancel_check=cancel_check)
            )
        except MineruError as exc:
            # 仅在"提交阶段被拒"时降级（此时还没上传任何文件，不会重复扣额度）；
            # 已进入上传/轮询后的失败必须原样抛出，避免同一文件被提交两次
            if exc.code != "BATCH_REJECTED":
                raise
            _report(progress, f"批量提交失败：{exc}；改为逐个转换…")
            results.extend(_convert_one_by_one(client, chunk, progress, cancel_check))
    return results


def _convert_one_by_one(
    client: MineruClient,
    jobs: list[tuple[Path, Path]],
    progress: ProgressCb | None,
    cancel_check: Callable[[], bool] | None,
) -> list[tuple[Path, Path, str | None]]:
    results: list[tuple[Path, Path, str | None]] = []
    for src, out_md in jobs:
        try:
            convert_file(src, out_md, client, progress=progress, cancel_check=cancel_check)
        except MineruError as exc:
            results.append((src, out_md, friendly_message(exc)))
        except Exception as exc:  # 兜底
            results.append((src, out_md, f"未预期错误：{exc}"))
        else:
            results.append((src, out_md, None))
    return results


def convert_file(
    source: Path,
    out_md: Path,
    client: MineruClient,
    progress: ProgressCb | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> Path:
    source = Path(source)
    out_md = Path(out_md)

    if source.suffix.lower() != ".pdf":
        client.convert(source, out_md, progress=progress, cancel_check=cancel_check)
        return out_md

    pages = count_pdf_pages(source)
    if pages <= CHUNK_SIZE:
        client.convert(source, out_md, progress=progress, cancel_check=cancel_check)
        return out_md

    chunks = plan_chunks(pages, chunk_size_for(pages))
    parts = [out_md.parent / f"{out_md.stem}.part{i}.md" for i in range(1, len(chunks) + 1)]
    total = len(chunks)
    # H3 加固：清理上次崩溃可能遗留的孤立分段临时文件
    for orphan in out_md.parent.glob(f"{out_md.stem}.part*.md.tmp"):
        try:
            orphan.unlink()
        except OSError:
            pass
    for i, ((s, e), part) in enumerate(zip(chunks, parts), start=1):
        if cancel_check and cancel_check():
            raise MineruError("已取消该任务", code="CANCELLED")
        if _part_done(part):
            _report(progress, f"{source.name}：第 {i}/{total} 段已完成，跳过")
            continue
        _report(progress, f"{source.name}：转换第 {i}/{total} 段（第 {s}-{e} 页）")
        try:
            client.convert(
                source, part, page_ranges=f"{s}-{e}", cancel_check=cancel_check, write_sidecars=False
            )
        except MineruError as exc:
            if exc.code not in _RETRY_CODES:
                raise
            _report(progress, f"{source.name}：第 {i}/{total} 段失败，重试一次…")
            _SLEEP(CHUNK_RETRY_WAIT)  # M2：退避后再提交，避免立即重发
            client.convert(
                source, part, page_ranges=f"{s}-{e}", cancel_check=cancel_check, write_sidecars=False
            )

    _merge(parts, out_md)
    for part in parts:
        part.unlink(missing_ok=True)
    _report(progress, f"{source.name}：完成（{pages} 页，{total} 段合并）")
    if client.extra_formats:
        # 分段请求额外格式只拿得到该段的内容，宁可明说没有，也不给半份
        _report(
            progress,
            f"{source.name}：分段转换不支持额外输出格式，只生成了 Markdown",
        )
    return out_md


def _part_done(part: Path) -> bool:
    """分段文件存在且非空才算完成（0 字节通常是上次崩溃的残留）。"""
    try:
        return part.exists() and part.stat().st_size > 0
    except OSError:
        return False


def _merge(parts: list[Path], out_md: Path) -> None:
    """原子合并：先写 .tmp 再替换。中途失败绝不能把上一次的好文件截断成半截。"""
    tmp = out_md.with_name(out_md.name + ".tmp")
    try:
        with tmp.open("wb") as dst:
            for idx, part in enumerate(parts):
                if idx:
                    dst.write(b"\n\n")
                dst.write(part.read_bytes())
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, out_md)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise MineruError(f"合并分段失败：{exc}。分段文件已保留，重试可续跑。") from exc


def _report(progress: Callable[[str], None] | None, msg: str) -> None:
    if progress:
        progress(msg)
