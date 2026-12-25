"""MinerU 精准解析 API 客户端。

移植自 mineru skill（_common.py / mineru.py 的本地文件分支），行为 1:1：
创建批量任务 → PUT 上传 → 轮询 → 下载 ZIP → 仅抽取 full.md。
"""

from __future__ import annotations

import os
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

import requests

from app.core import app_log
from app.core.config import MAX_BATCH_FILES
from app.engine import quota
from app.engine.errors import (
    MineruError,
    friendly_message,
    redact,
    server_failure_message,
)

API_BASE = "https://mineru.net/api/v4"
MAX_FILE_SIZE = 200 * 1024 * 1024  # 200 MB（MinerU 在线上限）

_POLL_INITIAL = 2.0
_POLL_MAX = 15.0
_UPLOAD_CHUNK = 8 * 1024 * 1024
_RETRY_TIMES = 2             # 网络类失败额外重试次数
_RETRY_TIMES_RATE = 6        # 限流（429）多试几次：官方是"每分钟"限流，预算必须跨得过 60 秒
_RETRY_INITIAL = 1.0         # 退避起始秒数
_RETRY_CAP = 30.0            # 单次退避上限
_RETRY_CAP_RATE = 60.0       # 限流退避上限（对齐一分钟窗口）

# 官方实测：/file-urls/batch 每分钟最多 50 个链接，超了直接 429（且返回体是裸字符串）
APPLY_WINDOW = 60.0
APPLY_LIMIT = 50

# 服务端暂时性故障（官方建议“稍后再试”）：与网络抖动同等对待，退避重试
_TRANSIENT_CODES = {"-10001", "-60007", "-60009", "-60010"}
# 单个文件的参数性拒绝（文件名超长、格式不支持）：只有这类才值得降级为逐个提交
_DEGRADE_CODES = {"-500", "-10002", "-60002"}
_RETRYABLE = {"NETWORK", "RATE_LIMIT", "HTTP_5XX", "BAD_RESPONSE"} | _TRANSIENT_CODES
_POLL_FAIL_TOLERANCE = 3     # 还没拿到任何任务记录时，连续空响应/瞬断达到该次数才判失败
_SCRATCH_MAX_AGE = 3600.0    # 临时文件老于此长度才当垃圾：更新的可能是在途任务的半成品

_SLEEP = time.sleep  # 测试可替换

DEFAULT_PARAMS = {
    "enable_formula": True,
    "enable_table": True,
}

ProgressCb = Callable[[str], None]
CancelCheck = Callable[[], bool]

HTML_EXTS = (".html", ".htm")

# 请求 extra_formats 后 zip 里的实际文件名（2026-09-18 实测），-> 落盘时用的扩展名
SIDECAR_FILES = {
    "docx": ("full.docx", ".docx"),
    "html": ("full.html", ".html"),
    "latex": ("full.tex", ".tex"),
}


class MineruClient:
    def __init__(
        self,
        token: str,
        base: str = API_BASE,
        session: requests.Session | None = None,
        timeout: int = 1800,
        is_ocr: bool = False,
        language: str = "ch",
        extra_formats: list[str] | None = None,
    ):
        key = (token or "").strip()
        if not key:
            raise ValueError("API Key 不能为空")
        self._token = key
        self._base = base.rstrip("/")
        self._session = session or requests.Session()
        self._timeout = timeout
        self._is_ocr = bool(is_ocr)
        self._language = language or "ch"
        self._extra_formats = [f for f in (extra_formats or []) if f in SIDECAR_FILES]
        self._apply_times: list[float] = []   # 最近申请上传链接的时刻（限流用）

    @property
    def extra_formats(self) -> list[str]:
        """本客户端请求的额外输出格式；分段转换不支持，界面据此提示用户。"""
        return list(self._extra_formats)

    # ---------- 主流程 ----------

    def convert(
        self,
        source: Path,
        out_md: Path,
        page_ranges: str | None = None,
        progress: ProgressCb | None = None,
        cancel_check: CancelCheck | None = None,
        write_sidecars: bool = True,
    ) -> None:
        source = Path(source)
        out_md = Path(out_md)
        if cancel_check and cancel_check():
            raise MineruError("已取消该任务", code="CANCELLED")
        try:
            size = source.stat().st_size
        except OSError as exc:
            raise MineruError(
                f"文件不存在或无法访问：{source.name}",
                friendly=f"文件无法访问：{source.name}（可能已被移动、删除，或被其他程序占用）",
            ) from exc
        if size > MAX_FILE_SIZE:
            raise MineruError(f"文件 {source.name} 超过 200MB", code="-60005")
        _ensure_output_dir(out_md.parent)

        # 申请链接与上传阶段失败可安全重试（任务尚未开始，不产生额外额度）
        batch_id, raw_upload_url = self._retry(
            lambda: self._create_batch(source, page_ranges, write_sidecars, progress), cancel_check
        )
        upload_url = _require_https(raw_upload_url, "上传")
        _report(progress, "上传文件中…")
        self._retry(lambda: self._upload(upload_url, source), cancel_check)
        # 上传成功 = 服务端已经拿到这一份，页数从这一刻起开始计费。
        # 放在这里而不是调用方，是为了"提交前就被拒"的情况不入账。
        quota.book(source, page_ranges)
        _report(progress, "MinerU 转换中…")
        data = self._poll_batch(batch_id, cancel_check, progress=progress)

        records = _records(data)
        record = records[0] if records else {}
        if record.get("err_msg"):
            raise MineruError(f"转换失败：{server_failure_message(record['err_msg'])}")
        zip_url = record.get("full_zip_url") or data.get("full_zip_url")
        if not zip_url:
            raise MineruError("任务完成但未返回下载地址")
        zip_url = _require_https(zip_url, "结果下载")

        tmp_zip = out_md.with_suffix(".zip.tmp")
        try:
            self._retry(lambda: self._download(zip_url, tmp_zip), cancel_check)
            _extract_full_md(tmp_zip, out_md)
            if write_sidecars:
                _extract_sidecars(tmp_zip, out_md, self._extra_formats, progress)
        finally:
            _safe_unlink(tmp_zip)

    def _retry(self, op, cancel_check: CancelCheck | None = None):
        """对网络/限流/5xx 做指数退避重试；业务错误（额度/鉴权等）立即抛出。

        429 优先按服务端 Retry-After 头等待。
        """
        delay = _RETRY_INITIAL
        attempt = 0
        while True:
            if cancel_check and cancel_check():
                raise MineruError("已取消该任务", code="CANCELLED")
            try:
                return op()
            except MineruError as exc:
                if exc.code not in _RETRYABLE:
                    raise
                max_extra = _RETRY_TIMES_RATE if exc.code == "RATE_LIMIT" else _RETRY_TIMES
                if attempt >= max_extra:
                    raise
                base = getattr(exc, "retry_after", None) or delay
                cap = _RETRY_CAP_RATE if exc.code == "RATE_LIMIT" else _RETRY_CAP
                _SLEEP(min(base, cap))
                delay = min(delay * 2, cap)
                attempt += 1

    def _throttle_applies(self, count: int, progress: ProgressCb | None = None,
                          now: float | None = None) -> None:
        """申请上传链接前自我限速。

        官方实测：/file-urls/batch 每分钟最多 50 个链接，超了回 429。
        与其撞上去再退避，不如自己错开——逐个转换的大文件夹最容易踩。
        重试的每一次都算一次申请：429/5xx 说明请求真的到过服务端，占了额度。
        """
        now = time.monotonic() if now is None else now
        self._apply_times = [t for t in self._apply_times if now - t < APPLY_WINDOW]
        # 睡到窗口里腾出足够名额为止：只睡一次的话醒来仍可能超限（那就是真 429）
        while self._apply_times and len(self._apply_times) + count > APPLY_LIMIT:
            wait = APPLY_WINDOW - (now - self._apply_times[0]) + 0.2
            _report(progress, f"MinerU 限流保护（每分钟最多 {APPLY_LIMIT} 个），稍等 {int(wait)} 秒…")
            _SLEEP(wait)
            now += wait
            self._apply_times = [t for t in self._apply_times if now - t < APPLY_WINDOW]
        self._apply_times.extend([now] * count)

    def convert_batch(
        self,
        jobs: list[tuple[Path, Path]],
        progress: ProgressCb | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> list[tuple[Path, Path, str | None]]:
        """一次提交多个文件（≤50）：批量申请链接 → 逐个上传 → 一次轮询 → 逐个写 md。

        返回 [(source, out_md, 错误原因|None), ...]，顺序与入参一致；
        单个文件失败只影响它自己，同批其它文件照常输出。
        注意：HTML 文件不参与批量（需专用模型），由调用方单独走 convert()。
        """
        if not jobs:
            return []
        if len(jobs) > MAX_BATCH_FILES:
            raise ValueError(f"单批最多 {MAX_BATCH_FILES} 个文件，收到 {len(jobs)} 个")

        sources: list[Path] = []
        for src, out_md in jobs:
            source = Path(src)
            try:
                if source.stat().st_size > MAX_FILE_SIZE:
                    raise MineruError(f"文件 {source.name} 超过 200MB", code="-60005")
            except OSError as exc:
                raise MineruError(
                    f"文件不存在或无法访问：{source.name}",
                    friendly=f"文件无法访问：{source.name}（可能已被移动、删除，或被其他程序占用）",
                ) from exc
            _ensure_output_dir(Path(out_md).parent)
            sources.append(source)

        try:
            batch_id, raw_urls = self._retry(
                lambda: self._create_batch_many(sources, progress), cancel_check
            )
        except MineruError as exc:
            # 只有“某个文件的参数被拒”才降级为逐个提交（此时尚未上传，不额外扣额度）。
            # 额度用尽 / Key 失效 / 服务端暂时不可用等一律原样抛出：
            # 把它们当 BATCH_REJECTED 会让整组文件再逐个提交一遍，纯属白打请求。
            if exc.code not in _DEGRADE_CODES:
                raise
            raise MineruError(
                redact(str(exc)), code="BATCH_REJECTED", friendly=friendly_message(exc)
            ) from exc
        if len(raw_urls) < len(sources):
            raise MineruError("申请到的上传链接数量不足", code="BATCH_REJECTED")
        urls = [_require_https(u, "上传") for u in raw_urls[: len(sources)]]

        total = len(sources)
        for i, (url, src) in enumerate(zip(urls, sources), start=1):
            if cancel_check and cancel_check():
                raise MineruError("已取消该任务", code="CANCELLED")
            _report(progress, f"上传文件 {i}/{total}…")
            self._retry(lambda u=url, s=src: self._upload(u, s), cancel_check)
        for src in sources:                   # 全部上传完才开始计费性的轮询
            quota.book(src)

        _report(progress, f"MinerU 转换中（{total} 个文件）…")
        # 边完成边收割：谁先转完谁先落盘，不等最慢的那个。
        # 批量场景下单个文件失败/超时只影响它自己（fail_fast=False）。
        errors = self._harvest_while_polling(batch_id, sources, jobs, cancel_check, progress)
        return [(src, out_md, errors.get(i)) for i, (src, out_md) in enumerate(jobs)]

    def _harvest_while_polling(
        self,
        batch_id: str,
        sources: list[Path],
        jobs: list[tuple[Path, Path]],
        cancel_check: CancelCheck | None = None,
        progress: ProgressCb | None = None,
    ) -> dict[int, str]:
        """轮询的同时逐个收割，返回 {批内序号: 错误原因}；成功的文件不在结果里。

        两条规则必须同时成立，所以只能有一处轮询实现：
        1) 配对只认 data_id；整轮都没带 data_id 才允许按位置兜底。部分缺失时兜底
           会把 A 的 Markdown 写给 B 且两边都报成功（静默错文件）。
        2) 超时/未完成只交代没转完的那几个——已完成的必须先落盘，否则整批重跑
           等于把已经付过的额度再付一遍。
        """
        errors: dict[int, str] = {}
        handled: set[int] = set()
        timed_out = False
        started = time.time()
        # data_id 的格式只有 _data_id_for 一处定义，这里按它反查，不再自己解析一遍
        by_data_id = {_data_id_for(i): i for i in range(len(sources))}

        def pair_index(rec: dict, records: list[dict], position: int) -> int | None:
            key = rec.get("data_id")
            if key:
                return by_data_id.get(key)
            # 流式收割之后，"这轮没有 data_id"不再等于"这轮就是全批"：
            # 只回一条记录时按位置兜底会把 B 的 Markdown 写给 A，且两边都报成功。
            # 所以位置兜底额外要求「这一轮的记录条数正好等于本批文件数」。
            if (not any(r.get("data_id") for r in records)
                    and len(records) == len(sources) and position < len(sources)):
                return position
            return None

        try:
            for data in self._poll_rounds(batch_id, cancel_check, fail_fast=False, progress=progress):
                records = _records(data)
                for position, rec in enumerate(records):
                    idx = pair_index(rec, records, position)
                    if idx is None or idx in handled:
                        continue
                    state = rec.get("state")
                    if state == "failed":
                        handled.add(idx)
                        raw = rec.get("err_msg") or ""
                        err = server_failure_message(raw) or "unknown"
                        errors[idx] = f"转换失败：{err}"
                        # 原文一起留：服务端给的是英文，翻译后的文案不足以定位
                        app_log.get().error(
                            "批次 %s 第 %d 件 %s 失败：%s（+%.0fs）",
                            batch_id, idx + 1, sources[idx].name, redact(raw) or err,
                            time.time() - started)
                    elif state == "done":
                        handled.add(idx)
                        errors[idx] = self._harvest_one(rec, jobs[idx], cancel_check, progress)
                        took = time.time() - started
                        if errors[idx] is None:
                            del errors[idx]
                            app_log.get().info(
                                "批次 %s 第 %d 件 %s 完成（+%.0fs）",
                                batch_id, idx + 1, sources[idx].name, took)
                        else:
                            app_log.get().error(
                                "批次 %s 第 %d 件 %s 服务端已完成但收割失败：%s（+%.0fs）",
                                batch_id, idx + 1, sources[idx].name, redact(errors[idx]), took)
        except MineruError as exc:
            if exc.code != "TIMEOUT":
                raise
            timed_out = True

        leftovers = [sources[i].name for i in range(len(sources)) if i not in handled]
        for idx in range(len(sources)):
            if idx in handled:
                continue
            errors[idx] = (
                "转换超时未完成（MinerU 可能仍在解析，稍后单独重试这一个文件）"
                if timed_out else "未返回结果"
            )
        if leftovers:
            app_log.get().error(
                "批次 %s %s：%s", batch_id,
                "超时仍未完成" if timed_out else "没有返回结果", "、".join(leftovers))
        return errors

    def _harvest_one(self, rec: dict, job: tuple[Path, Path],
                     cancel_check: CancelCheck | None = None,
                     progress: ProgressCb | None = None) -> str | None:
        """下载并写出一个已完成的任务；返回错误原因，None 表示成功。"""
        _src, out_md = job
        try:
            zip_url = _require_https(rec.get("full_zip_url") or "", "结果下载")
            tmp_zip = out_md.with_suffix(".zip.tmp")
            try:
                self._retry(lambda z=zip_url, t=tmp_zip: self._download(z, t), cancel_check)
                _extract_full_md(tmp_zip, out_md)
                _extract_sidecars(tmp_zip, out_md, self._extra_formats, progress)
            finally:
                _safe_unlink(tmp_zip)
        except MineruError as exc:
            if exc.code == "CANCELLED":
                raise           # 放弃必须整批交代，不能被咽成"某一个文件失败了"
            # 原始原因也要留一份（脱敏后）：只写人话文案的话，事后根本查不出
            # 是签名过期、连接被断还是磁盘写不进去。
            app_log.get().warning("收割失败 %s：%s", out_md.name, redact(str(exc)))
            return friendly_message(exc)
        except Exception as exc:  # 任何一个文件的意外失败都不能带走整批
            app_log.get().exception("批量中该件未预期错误 %s：%s", out_md.name, exc)
            return f"未预期错误：{exc}"
        return None

    # ---------- 各步骤 ----------

    def _create_batch_many(self, sources: list[Path], progress: ProgressCb | None = None) -> tuple[str, list[str]]:
        # data_id 用批内序号，保证唯一、短小，用于把结果精确配对回源文件
        files = [
            {"name": s.name, "is_ocr": self._is_ocr, "data_id": _data_id_for(i)}
            for i, s in enumerate(sources)
        ]
        self._throttle_applies(len(files), progress)
        # 批量任务统一走 vlm（HTML 不参与批量）
        payload = {
            "files": files,
            "model_version": "vlm",
            "language": self._language,
            **DEFAULT_PARAMS,
        }
        if self._extra_formats:
            payload["extra_formats"] = self._extra_formats
        body = self._post("/file-urls/batch", payload)
        data = body.get("data") or {}
        batch_id = data.get("batch_id")
        urls = data.get("file_urls") or []
        if not batch_id or not urls:
            raise MineruError(f"申请上传链接失败: {redact(str(body))}")
        app_log.get().info("批次 %s 提交 %d 个文件", batch_id, len(sources))
        return batch_id, urls

    def _create_batch(
        self, source: Path, page_ranges: str | None, write_sidecars: bool = True,
        progress: ProgressCb | None = None,
    ) -> tuple[str, str]:
        # 同样不使用文件名作 data_id，避免长文件名触发 128 字符限制
        files = [{"name": source.name, "is_ocr": self._is_ocr, "data_id": _data_id_for(0)}]
        if page_ranges:
            files[0]["page_ranges"] = page_ranges
        self._throttle_applies(len(files), progress)
        # 官方要求：HTML 文件必须使用 MinerU-HTML 模型
        model = "MinerU-HTML" if source.suffix.lower() in HTML_EXTS else "vlm"
        payload = {
            "files": files,
            "model_version": model,
            "language": self._language,
            **DEFAULT_PARAMS,
        }
        # 官方文档：extra_formats 对 HTML 源文件无效，别白要；
        # 分段任务不写副格式，也不该请求（每段都白跑一次格式转换）。
        if self._extra_formats and write_sidecars and model != "MinerU-HTML":
            payload["extra_formats"] = self._extra_formats
        body = self._post("/file-urls/batch", payload)
        data = body.get("data") or {}
        batch_id = data.get("batch_id")
        urls = data.get("file_urls") or []
        if not batch_id or not urls:
            raise MineruError(f"申请上传链接失败: {redact(str(body))}")
        app_log.get().info("批次 %s 提交 1 个文件：%s", batch_id, source.name)
        return batch_id, urls[0]

    def _upload(self, url: str, source: Path) -> None:
        def _stream():
            with source.open("rb") as fh:
                while chunk := fh.read(_UPLOAD_CHUNK):
                    yield chunk

        try:
            resp = self._session.put(url, data=_stream(), timeout=300)
        except requests.RequestException as exc:
            raise MineruError(
                f"上传失败：{redact(str(exc))}", code="NETWORK",
                friendly=f"上传文件失败（网络）：{redact(str(exc))}",
            ) from exc
        except PermissionError as exc:
            raise MineruError(
                f"本地文件无法读取：{exc}",
                code="LOCAL_ERROR",
                friendly=f"文件无法读取：{source.name}（无权限或被其他程序占用），请检查后重试。",
            ) from exc
        except OSError as exc:
            # 文件被占用/被删除等本地读取失败：不是网络问题，不进入网络重试
            raise MineruError(
                f"读取文件失败：{exc}",
                code="LOCAL_ERROR",
                friendly=f"读取文件失败：{source.name}（{exc}）",
            ) from exc
        if resp.status_code == 429:
            raise _rate_limit_error(resp, "上传")
        if resp.status_code >= 500:
            raise MineruError(f"上传失败 HTTP {resp.status_code}", code="HTTP_5XX")
        if resp.status_code >= 400:
            raise MineruError(f"上传失败 HTTP {resp.status_code}")

    def _poll_batch(
        self,
        batch_id: str,
        cancel_check: CancelCheck | None = None,
        fail_fast: bool = True,
        progress: ProgressCb | None = None,
    ) -> dict[str, Any]:
        """轮询到终态并返回最后一轮数据（单文件流程用；批量走 _harvest_while_polling）。"""
        last: dict[str, Any] = {}
        for data in self._poll_rounds(batch_id, cancel_check, fail_fast=fail_fast, progress=progress):
            last = data
        return last

    def _poll_rounds(
        self,
        batch_id: str,
        cancel_check: CancelCheck | None = None,
        fail_fast: bool = True,
        progress: ProgressCb | None = None,
    ):
        """轮询的唯一实现，每轮 yield 一次 data。

        单文件（等终态）和批量（边完成边收割）都必须走这里：同一条退避/容错规则
        写两遍必然会漂。fail_fast=True 时任一失败立即抛错；批量传 False，
        失败记录交给调用方按文件粒度判定。
        """
        started = time.time()
        delay = _POLL_INITIAL
        net_failures = 0
        seen_records = False
        last_msg = ""
        last_states: dict[str, str] = {}
        # 让给消费者的时间（批量是边收边下载）不算进超时表：那张表衡量的是
        # "服务端多久没把这一批转完"，把本地下载算进去会把慢文件推成假超时。
        handed_over = 0.0

        def elapsed() -> float:
            return time.time() - started - handed_over

        while True:
            if cancel_check and cancel_check():
                raise MineruError("已放弃等待该任务", code="CANCELLED")
            try:
                body = self._get(f"/extract-results/batch/{batch_id}")
            except MineruError as exc:
                # H1：轮询期瞬断不等同任务失败，连续多次才放弃
                if exc.code not in _RETRYABLE:
                    raise
                net_failures += 1
                if net_failures >= _POLL_FAIL_TOLERANCE:
                    raise
                _SLEEP(min(delay, _POLL_MAX))
                continue
            data = body.get("data") or {}
            records = _records(data)
            if not records:
                # 一条记录都没有：batch_id 可能还没登记，不能干等到 1800s 超时。
                # 但已经见过记录之后再回空不能判整批死刑——文件都已上传、额度已扣，
                # 放弃就是白付一次钱再让用户重投，所以那种情况轮到总超时为止。
                if not seen_records:
                    net_failures += 1
                    if net_failures >= _POLL_FAIL_TOLERANCE:
                        raise MineruError(
                            "MinerU 没有返回该批次的任何任务记录", code="NO_RECORDS",
                            friendly="MinerU 这次没有回传任务状态，请稍后重试这个文件。",
                        )
                elif elapsed() >= self._timeout:
                    raise MineruError(f"转换超时（>{self._timeout}s）", code="TIMEOUT")
                _SLEEP(min(delay, _POLL_MAX))
                delay = min(delay * 1.5, _POLL_MAX)
                continue
            seen_records = True
            net_failures = 0
            states = [r.get("state") for r in records]
            for rec in records:
                # 状态跃迁全部留痕：整批卡住时，唯一能回答"卡在哪个文件、卡在哪个状态"
                # 的就是这几行（2026-10-06 排查时就缺这个）。
                key = str(rec.get("data_id") or rec.get("name") or "?")
                state = str(rec.get("state") or "?")
                if last_states.get(key) != state:
                    app_log.get().info(
                        "批次 %s %s：%s → %s（+%.0fs）",
                        batch_id, key, last_states.get(key, "新登记"), state,
                        elapsed())
                    last_states[key] = state
            msg = _progress_message(records)
            if msg and msg != last_msg:
                last_msg = msg
                _report(progress, msg)
            _handover = time.time()
            yield data
            handed_over += time.time() - _handover
            if records and all(s == "done" for s in states):
                return
            # 任一失败立即报错，避免空转到超时（仅单文件；批量按文件粒度判定）
            failed = next((r for r in records if r.get("state") == "failed"), None)
            if failed is not None:
                if fail_fast:
                    err = failed.get("err_msg") or "unknown"
                    raise MineruError(f"转换失败：{server_failure_message(err)}", code="SERVER_FAILED")
                if all(s in ("done", "failed") for s in states):
                    return
            if elapsed() >= self._timeout:
                raise MineruError(f"转换超时（>{self._timeout}s）", code="TIMEOUT")
            _SLEEP(min(delay, _POLL_MAX))
            delay = min(delay * 1.5, _POLL_MAX)

    def _download(self, url: str, dest: Path) -> None:
        try:
            with self._session.get(url, timeout=300) as resp:
                if resp.status_code == 429:
                    raise _rate_limit_error(resp, "下载")
                if resp.status_code >= 500:
                    raise MineruError(f"下载结果失败 HTTP {resp.status_code}", code="HTTP_5XX")
                if resp.status_code >= 400:
                    raise MineruError(f"下载结果失败 HTTP {resp.status_code}")
                dest.write_bytes(resp.content)
        except requests.RequestException as exc:
            raise MineruError(
                f"下载结果失败：{redact(str(exc))}", code="NETWORK"
            ) from exc
        except OSError as exc:
            raise MineruError(
                f"写入临时文件失败：{exc}（磁盘空间不足或目标路径不可写）"
            ) from exc

    # ---------- HTTP 基础 ----------

    def _post(self, path: str, payload: dict) -> dict:
        try:
            resp = self._session.post(
                self._base + path, headers=self._headers(), json=payload, timeout=60
            )
        except requests.RequestException as exc:
            raise MineruError(f"网络请求失败：{redact(str(exc))}", code="NETWORK") from exc
        return self._check(resp)

    def _get(self, path: str) -> dict:
        try:
            resp = self._session.get(self._base + path, headers=self._headers(), timeout=60)
        except requests.RequestException as exc:
            raise MineruError(f"网络请求失败：{redact(str(exc))}", code="NETWORK") from exc
        return self._check(resp)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"}

    @staticmethod
    def _check(resp) -> dict:
        if resp.status_code < 400:
            try:
                body = resp.json()
            except ValueError:
                return {}
            if not isinstance(body, dict):
                # 实测该服务会返回裸 JSON 字符串（如 "You have exceeded the 50 files/min limit..."）
                raise MineruError(
                    f"MinerU 返回内容无法识别：{redact(str(body))[:200]}", code="BAD_RESPONSE"
                )
            code = body.get("code")
            if code not in (0, "0", None, ""):
                msg = body.get("msg") or body.get("message") or ""
                raise MineruError(
                    f"MinerU 错误 code={code}：{redact(str(msg))}", code=str(code)
                )
            return body
        if resp.status_code in (401, 403):
            raise MineruError(f"鉴权失败 (HTTP {resp.status_code})", code=str(resp.status_code))
        if resp.status_code == 429:
            raise _rate_limit_error(resp, "请求")
        if resp.status_code >= 500:
            raise MineruError(
                f"MinerU 服务错误 HTTP {resp.status_code}：{redact(resp.text[:200])}",
                code="HTTP_5XX",
            )
        raise MineruError(f"MinerU HTTP {resp.status_code}：{redact(resp.text[:200])}")


# ---------- 模块级辅助 ----------

def _records(data: dict) -> list[dict]:
    records = data.get("extract_result") or []
    if isinstance(records, dict):
        records = [records]
    return records


def _progress_message(records: list[dict]) -> str:
    """把官方进度字段变成人话；尚无可用信息时返回空串（调用方保持上一次文案）。"""
    if not records:
        return ""
    if len(records) == 1:
        prog = records[0].get("extract_progress") or {}
        done, total = prog.get("extracted_pages"), prog.get("total_pages")
        if isinstance(done, int) and total:
            return f"MinerU 转换中：已解析 {done}/{total} 页"
        return ""
    finished = sum(1 for r in records if r.get("state") in ("done", "failed"))
    if not finished:
        return ""
    return f"MinerU 转换中：已完成 {finished}/{len(records)} 个文件"


def _data_id_for(index: int) -> str:
    """批内唯一的 data_id。

    不使用文件名：MinerU 限制 data_id ≤ 128 字符（中文按字节计），
    长文件名会触发整批拒绝。改用固定短序号，长度可控且全 ASCII。
    """
    return f"f{index + 1}"


def _rate_limit_error(resp, what: str) -> MineruError:
    exc = MineruError(f"{what}触发限流（HTTP 429）", code="RATE_LIMIT")
    try:
        exc.retry_after = max(1.0, float(resp.headers.get("Retry-After")))
    except (TypeError, ValueError):
        exc.retry_after = None
    return exc


def _safe_unlink(path: Path) -> None:
    """删除临时文件；失败也不掩盖真正的错误（Windows 上常被占用）。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _scratch_paths(out_md: Path) -> list[Path]:
    """一个输出路径名下的全部临时文件：a.md.tmp / a.zip.tmp / a.docx.tmp …"""
    out_md = Path(out_md)
    targets = [out_md, out_md.with_suffix(".zip")]
    targets += [out_md.with_suffix(ext) for _member, ext in SIDECAR_FILES.values()]
    return [p.with_name(p.name + ".tmp") for p in targets]


def clean_stale_scratch(out_md: Path) -> None:
    """清掉上次进程被强杀留下的残骸。尽力而为，不报错。

    只删足够老的：同一个输出路径可能正被另一行使用（同名碰撞时用户可以选择
    「覆盖」），刚写下的 a.zip.tmp 是在途任务的半成品，不是垃圾。
    """
    now = time.time()
    for stale in _scratch_paths(out_md):
        try:
            if now - stale.stat().st_mtime < _SCRATCH_MAX_AGE:
                continue
            stale.unlink(missing_ok=True)
        except OSError:
            pass


def _ensure_output_dir(directory: Path) -> None:
    """建输出目录；路径非法/过长/只盘等一律转成 MineruError（引擎只往外抛这一种）。"""
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise MineruError(
            f"无法创建输出目录：{exc}",
            friendly=f"输出位置无法写入（{directory}）：路径可能太长、含非法字符或磁盘只读/已满。",
        ) from exc


def _require_https(url: Any, what: str) -> str:
    """只允许 https 地址，避免把文件内容发到非加密/内网地址。"""
    if not isinstance(url, str) or not url.startswith("https://"):
        raise MineruError(f"{what}地址不是 https，已拒绝：{url}")
    return url


def _write_zip_member(zf: zipfile.ZipFile, name: str, dest: Path) -> None:
    """原子写出 zip 内的单个文件：先写 .tmp 再 os.replace，崩溃不会留截断成品。"""
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        with zf.open(name) as src, tmp.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        os.replace(tmp, dest)
    except Exception as exc:
        # BadZipFile（成员 CRC 损坏）不是 OSError，不一起兜底就会逃出错误边界
        _safe_unlink(tmp)
        raise MineruError(f"写入 {dest.name} 失败：{exc}（目标路径不可写、磁盘已满或结果包损坏）") from exc


def _extract_full_md(zip_path: Path, out_md: Path) -> None:
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            candidates = [n for n in names if n.endswith("full.md") or n.endswith("full_markdown.md")]
            if not candidates:
                raise MineruError(
                    f"结果包中没有 Markdown，包含：{names[:10]}{'...' if len(names) > 10 else ''}"
                )
            _write_zip_member(zf, candidates[0], out_md)
    except zipfile.BadZipFile as exc:
        raise MineruError(f"结果包损坏：{exc}") from exc
    except OSError as exc:
        # 结果包被人抢先删了（同名输出的另一行在清理临时文件）等情况：
        # 引擎对外只抛 MineruError，裸异常会绕过所有错误文案
        raise MineruError(f"读取结果包失败：{exc}") from exc


def _extract_sidecars(zip_path: Path, out_md: Path, formats: list[str],
                      progress: ProgressCb | None = None) -> None:
    """把请求过的额外格式写到 md 旁边（a.md → a.docx）。

    服务端没给出某个格式时静默跳过：副格式缺失不该把已经成功的转换判为失败。
    目标已存在时也跳过并说明原因——.md 是程序自己的产物，覆盖是既定语义；
    但 a.html / a.docx 很可能就是用户自己的文件，绝不能悄悄盖掉。
    任何异常都归一化成 MineruError，交给调用方按“单个文件失败”处理，
    否则一个坏 zip 会把同批其余 49 个文件一起带走。
    """
    if not formats:
        return
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            for fmt in formats:
                member, ext = SIDECAR_FILES[fmt]
                found = next((n for n in names if n == member or n.endswith("/" + member)), None)
                if not found:
                    continue
                dest = out_md.with_suffix(ext)
                if dest.exists():
                    _report(progress, f"未覆盖已存在的 {dest.name}（如需重新生成请先移开它）")
                    app_log.get().warning(
                        "额外输出格式 %s 未生成：%s 已存在，未覆盖", fmt, dest.name)
                    continue
                _write_zip_member(zf, found, dest)
    except MineruError:
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        raise MineruError(f"读取副格式失败：{exc}") from exc


def _report(progress: ProgressCb | None, msg: str) -> None:
    if progress:
        progress(msg)
