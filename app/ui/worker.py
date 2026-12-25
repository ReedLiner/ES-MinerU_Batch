"""后台转换线程：严格单并发顺序执行队列；支持批量提交、取消/放弃。"""

from __future__ import annotations

import os
import threading

from PySide6.QtCore import QThread, Signal

from app.core import app_log
from app.core.collect import ConvertTask
from app.engine import quota
from app.engine.client import MineruClient
from app.engine.convert import already_converted, can_batch, convert_file, convert_many
from app.engine.errors import MineruError, friendly_message, redact

NOT_SUBMITTED_MSG = "已取消（尚未提交给 MinerU，不消耗额度）"
SKIPPED_MSG = (
    "已跳过：输出已存在，未消耗额度。"
    "要重转请在设置里关掉「跳过已转换的文件」，或先删掉旧的 Markdown。"
)


class ConvertWorker(QThread):
    """items = [(行 ID, 任务), ...]；信号里的 id 对应 TaskRow.row_id。"""

    task_started = Signal(int)
    task_progress = Signal(int, str)
    task_finished = Signal(int, bool, str)
    task_cancelled = Signal(int, str)
    task_skipped = Signal(int, str)
    all_done = Signal(int, int, int)

    def __init__(
        self,
        items: list[tuple[int, ConvertTask]],
        key: str,
        parent=None,
        is_ocr: bool = False,
        language: str = "ch",
        batch_size: int = 1,
        extra_formats: list[str] | None = None,
        skip_existing: bool = True,
    ):
        super().__init__(parent)
        self._items = list(items)
        self._ids = {row_id for row_id, _ in self._items}
        self._key = key
        self._is_ocr = bool(is_ocr)
        self._language = language or "ch"
        self._batch_size = max(1, int(batch_size or 1))
        self._extra_formats = list(extra_formats or [])
        self._skip_existing = bool(skip_existing)
        self._current_id: int | None = None
        self._in_flight: set[int] = set()   # 批量组正在跑的行，用于「放弃」
        self._abandon = False
        self._stop_requested = False        # 一旦置位永不复位（见 flush_group 的竞态）
        self._cancelled_ids: set[int] = set()
        # 取消状态由 GUI 线程写、本线程读；跨线程 emit 会让出 GIL，
        # 「检查是否被取消」和「发布在途集合」必须原子完成，否则会出现
        # 一行既没提交也没被交代（界面停在「排队中」，下次开工重复扣额度）。
        self._lock = threading.Lock()

    def cancel(self, row_id: int) -> bool:
        """取消一个任务；正在转换的标记为放弃。返回 False 表示该行不归本 worker 管。"""
        with self._lock:
            if row_id not in self._ids:
                return False
            if row_id == self._current_id or row_id in self._in_flight:
                self._abandon = True        # 批量模式以前漏了这一支：点「放弃」会变成空操作
            else:
                self._cancelled_ids.add(row_id)
            return True

    def cancel_all(self) -> None:
        """全部停止：放弃当前任务，并取消本批尚未开始的所有任务。"""
        with self._lock:
            self._stop_requested = True
            self._abandon = True
            for row_id, _ in self._items:
                self._cancelled_ids.add(row_id)

    # ---------- 内部 ----------

    def _report(self, rows: list[tuple[int, ConvertTask]], msg: str) -> None:
        for row_id, _ in rows:
            self.task_progress.emit(row_id, msg)

    def _finish_rows(self, rows, ok: bool, msg: str) -> None:
        for row_id, task in rows:
            if ok:
                self.task_finished.emit(row_id, True, str(task.output_md))
            else:
                self.task_finished.emit(row_id, False, msg)

    def run(self) -> None:
        try:
            client = MineruClient(
                self._key,
                is_ocr=self._is_ocr,
                language=self._language,
                extra_formats=self._extra_formats,
            )
        except Exception as exc:
            # 构造失败也要收尾，否则主窗口会一直以为队列还在跑
            app_log.get().error("无法创建 MinerU 客户端：%s", exc)
            for row_id, _ in self._items:
                self.task_finished.emit(row_id, False, f"无法开始转换：{exc}")
            self.all_done.emit(0, len(self._items), 0)
            return

        ok = fail = cancelled = skipped = 0
        group: list[tuple[int, ConvertTask]] = []
        # 同一个输出路径被本队列里的两行抢（默认「同名覆盖」）时一律不跳过：
        # 第一行转完之后，第二行会被判成"已转好"，而它其实从未提交——那是静默丢文件。
        claimed: dict[str, int] = {}
        for _row_id, _task in self._items:
            _key = os.path.normcase(str(_task.output_md))
            claimed[_key] = claimed.get(_key, 0) + 1

        def flush_group() -> None:
            nonlocal ok, fail, cancelled
            if not group:
                return
            rows: list[tuple[int, ConvertTask]] = list(group)
            group.clear()
            # 被叫停的行绝不提交（避免白扣额度）。发「已取消」信号会让出 GIL，用户可能
            # 刚好在这期间又停掉别的行，所以要复查到没有新增为止；最后一次过滤和「发布
            # 在途集合」在同一把锁里完成，之后新到的取消必然走 _abandon 那一支。
            while True:
                with self._lock:
                    stopped = [p for p in rows
                               if self._stop_requested or p[0] in self._cancelled_ids]
                    stopped_ids = {rid for rid, _ in stopped}
                    rows = [p for p in rows if p[0] not in stopped_ids]
                    if not stopped:
                        # H4：清掉上一组的放弃标记，避免连锁误取消
                        self._abandon = False
                        self._in_flight = {rid for rid, _ in rows}
                        break
                for rid, _t in stopped:
                    cancelled += 1
                    self.task_cancelled.emit(rid, NOT_SUBMITTED_MSG)
            if not rows:
                return
            for row_id, _ in rows:
                self.task_started.emit(row_id)
            app_log.get().info("批量提交 %d 个文件", len(rows))
            est = quota.estimate([t.source for _, t in rows])
            note = quota.over_budget_note(est.pages, est.unknown)
            if note:
                self._report(rows, note)
                app_log.get().info("页数预算提示：%s", note)
            try:
                results = convert_many(
                    client,
                    [(t.source, t.output_md) for _, t in rows],
                    progress=lambda m: self._report(rows, m),
                    cancel_check=lambda: self._abandon,
                )
            except MineruError as exc:
                if exc.code == "CANCELLED":
                    cancelled += len(rows)
                    for row_id, _ in rows:
                        self.task_cancelled.emit(row_id, friendly_message(exc))
                else:
                    fail += len(rows)
                    app_log.get().error("批量转换失败：%s", redact(str(exc)))
                    self._finish_rows(rows, False, friendly_message(exc))
            except Exception as exc:  # 兜底
                fail += len(rows)
                app_log.get().exception("批量转换未预期错误：%s", exc)
                self._finish_rows(rows, False, f"未预期错误：{exc}")
            else:
                # 结果按文件粒度回写：失败只影响对应的行
                for (row_id, task), (_src, _out, err) in zip(rows, results):
                    if err:
                        fail += 1
                        app_log.get().error("批量中该件失败 %s：%s", task.source.name, redact(err))
                        self.task_finished.emit(row_id, False, err)
                    else:
                        ok += 1
                        self.task_finished.emit(row_id, True, str(task.output_md))
                # 兜底：结果条数不足时也要收尾，避免有行一直停在"转换中"
                if len(results) < len(rows):
                    for row_id, _ in rows[len(results):]:
                        fail += 1
                        self.task_finished.emit(row_id, False, "未返回结果")
            with self._lock:
                self._in_flight = set()

        try:
            for row_id, task in self._items:
                if row_id in self._cancelled_ids:
                    cancelled += 1
                    self.task_cancelled.emit(row_id, NOT_SUBMITTED_MSG)
                    continue

                if (self._skip_existing
                        and claimed[os.path.normcase(str(task.output_md))] == 1
                        and already_converted(task.source, task.output_md)):
                    # 重拖同一个文件夹是最容易白花钱的动作：官方 1000 页/日之后降优先级，
                    # 把付过的那一半再付一遍，整批就会突然变慢。
                    skipped += 1
                    app_log.get().info("跳过已转换：%s", task.output_md)
                    self.task_skipped.emit(row_id, SKIPPED_MSG)
                    continue

                try:
                    batchable = self._batch_size > 1 and can_batch(task.source)
                except Exception as exc:  # 分类失败只算这一个文件的错，不能带走整条队列
                    fail += 1
                    app_log.get().exception("无法分析文件 %s：%s", task.source.name, exc)
                    self.task_finished.emit(row_id, False, f"无法处理该文件：{exc}")
                    continue

                if batchable:
                    group.append((row_id, task))
                    if len(group) >= self._batch_size:
                        flush_group()
                    continue

                flush_group()  # 先提交已攒的可批量任务，再单独处理这一个
                with self._lock:
                    # 「还没开始就被取消」的判断和「登记当前行」要原子完成：
                    # 反序的话，这中间点「放弃」会被下面清标记的动作抹掉。
                    # 变量名不能叫 skipped——那是上面那个计数器，被布尔值覆盖过一次
                    # 之后，日志里的「跳过 N」就成了垃圾数字。
                    was_cancelled = row_id in self._cancelled_ids
                    if not was_cancelled:
                        self._abandon = False
                        self._current_id = row_id
                if was_cancelled:
                    cancelled += 1
                    self.task_cancelled.emit(row_id, NOT_SUBMITTED_MSG)
                    continue
                self.task_started.emit(row_id)
                app_log.get().info("开始转换：%s -> %s", task.source, task.output_md)
                est = quota.estimate([task.source])
                note = quota.over_budget_note(est.pages, est.unknown)
                if note:
                    self.task_progress.emit(row_id, note)
                    app_log.get().info("页数预算提示：%s", note)
                try:
                    convert_file(
                        task.source,
                        task.output_md,
                        client,
                        progress=lambda msg, i=row_id: self.task_progress.emit(i, msg),
                        cancel_check=lambda: self._abandon,
                    )
                except MineruError as exc:
                    if exc.code == "CANCELLED":
                        cancelled += 1
                        self.task_cancelled.emit(row_id, friendly_message(exc))
                    else:
                        fail += 1
                        app_log.get().error("转换失败 %s：%s", task.source.name, redact(str(exc)))
                        self.task_finished.emit(row_id, False, friendly_message(exc))
                except Exception as exc:  # 兜底，避免线程静默崩溃
                    fail += 1
                    app_log.get().exception("未预期错误 %s：%s", task.source.name, exc)
                    self.task_finished.emit(row_id, False, f"未预期错误：{exc}")
                else:
                    ok += 1
                    app_log.get().info("转换完成：%s", task.output_md)
                    self.task_finished.emit(row_id, True, str(task.output_md))
                finally:
                    self._current_id = None
        finally:
            # 收尾这一步再怎么出错都不能吞掉 all_done：主窗口的 _worker 不清零，
            # 之后每次拖进来的文件都会永远停在「排队中」。
            try:
                flush_group()
                app_log.get().info("队列结束：成功 %d / 失败 %d / 取消 %d / 跳过 %d",
                                   ok, fail, cancelled, skipped)
            except Exception:
                pass
            self._current_id = None
            self._in_flight = set()
            self.all_done.emit(ok, fail, cancelled)
