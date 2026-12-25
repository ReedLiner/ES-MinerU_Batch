import os
from pathlib import Path

import pytest
from pypdf import PdfWriter

from app.engine import convert as convert_mod
from app.engine.convert import (
    already_converted,
    can_batch,
    chunk_size_for,
    convert_file,
    convert_many,
    count_pdf_pages,
    is_large_pdf,
    plan_chunks,
)
from app.engine.errors import MineruError


class FakeBatchClient:
    """记录每次批量调用，并把每个输出写成占位内容。"""

    def __init__(self):
        self.batches: list[list[tuple[Path, Path]]] = []

    def convert_batch(self, jobs, progress=None, cancel_check=None):
        jobs = list(jobs)
        self.batches.append(jobs)
        results = []
        for src, out in jobs:
            out = Path(out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text("batched", encoding="utf-8")
            results.append((src, out, None))
        return results


class FakeClient:
    """记录调用并按 page_ranges 写标记内容，模拟 MineruClient.convert。"""

    def __init__(self):
        self.calls: list[dict] = []
        self.extra_formats: list[str] = []

    def convert(self, source, out_md, page_ranges=None, progress=None, cancel_check=None,
                write_sidecars=True):
        source = Path(source)
        out_md = Path(out_md)
        self.calls.append({
            "source": source,
            "out_md": out_md,
            "page_ranges": page_ranges,
            "cancel_check": cancel_check,
            "write_sidecars": write_sidecars,
        })
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(f"content-{page_ranges or 'full'}", encoding="utf-8")


class RejectingBatchClient(FakeClient):
    """提交阶段被拒（未上传任何文件），单文件转换正常。"""

    def __init__(self):
        super().__init__()
        self.batch_calls = 0

    def convert_batch(self, jobs, progress=None, cancel_check=None):
        self.batch_calls += 1
        raise MineruError(
            'field "files.data_id" cannot exceed 128 characters', code="BATCH_REJECTED"
        )


class UploadFailClient(FakeClient):
    """已进入上传阶段后失败：不能降级重试，否则会重复提交、重复扣额度。"""

    def convert_batch(self, jobs, progress=None, cancel_check=None):
        raise MineruError("上传失败：连接中断", code="NETWORK")


class FlakyClient(FakeClient):
    """前 N 次调用抛“临时故障”，用于验证分段重试。"""

    def __init__(self, fail_times: int = 1):
        super().__init__()
        self.fail_times = fail_times

    def convert(self, *args, **kwargs):
        if self.fail_times > 0:
            self.fail_times -= 1
            self.calls.append({"page_ranges": kwargs.get("page_ranges"), "failed": True})
            raise MineruError("临时故障", code="NETWORK")
        return super().convert(*args, **kwargs)


class ServerFailClient(FakeClient):
    """前 N 次调用模拟服务端判定任务失败（parsing failed），用于验证分段重试。"""

    def __init__(self, fail_times: int = 1):
        super().__init__()
        self.fail_times = fail_times

    def convert(self, *args, **kwargs):
        if self.fail_times > 0:
            self.fail_times -= 1
            self.calls.append({"page_ranges": kwargs.get("page_ranges"), "failed": True})
            raise MineruError("转换失败：MinerU 解析失败，请稍后重试", code="SERVER_FAILED")
        return super().convert(*args, **kwargs)


def _make_pdf(path: Path, pages: int) -> Path:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=612, height=792)
    with path.open("wb") as fh:
        w.write(fh)
    return path


def test_plan_chunks():
    assert plan_chunks(199) == [(1, 199)]
    assert plan_chunks(200) == [(1, 200)]
    assert plan_chunks(201) == [(1, 200), (201, 201)]
    assert plan_chunks(601) == [(1, 200), (201, 400), (401, 600), (601, 601)]


def test_count_pdf_pages(tmp_path):
    assert count_pdf_pages(_make_pdf(tmp_path / "a.pdf", 3)) == 3


def test_non_pdf_single_pass(tmp_path):
    src = tmp_path / "报告.docx"
    src.write_bytes(b"x")
    client = FakeClient()
    out = convert_file(src, tmp_path / "报告.md", client)
    assert out == tmp_path / "报告.md"
    assert len(client.calls) == 1
    assert client.calls[0]["page_ranges"] is None


def test_small_pdf_single_pass(tmp_path):
    src = _make_pdf(tmp_path / "小.pdf", 10)
    client = FakeClient()
    convert_file(src, tmp_path / "小.md", client)
    assert len(client.calls) == 1
    assert client.calls[0]["page_ranges"] is None


def test_large_pdf_chunks_and_merges(tmp_path):
    src = _make_pdf(tmp_path / "大.pdf", 201)
    client = FakeClient()
    messages = []
    convert_file(src, tmp_path / "大.md", client, progress=messages.append)

    assert [c["page_ranges"] for c in client.calls] == ["1-200", "201-201"]
    assert (tmp_path / "大.md").read_text(encoding="utf-8") == "content-1-200\n\ncontent-201-201"
    # 分段文件合并后已清理
    assert not list(tmp_path.glob("*.part*.md"))
    assert any("第 1/2 段" in m for m in messages)
    assert any("第 2/2 段" in m for m in messages)


def test_chunked_pdf_says_extra_formats_were_skipped(tmp_path):
    """勾选了额外输出格式、拖进来的却是超 200 页的 PDF：分段请求拿不到整份副格式。
    不能一声不吭——用户会以为 Word 文件藏在哪个角落里。"""
    src = _make_pdf(tmp_path / "大.pdf", 201)
    client = FakeClient()
    client.extra_formats = ["docx", "html"]
    messages = []
    convert_file(src, tmp_path / "大.md", client, progress=messages.append)

    assert all(c["write_sidecars"] is False for c in client.calls)
    assert any("额外输出格式" in m for m in messages), messages


def test_chunked_pdf_stays_quiet_without_extra_formats(tmp_path):
    src = _make_pdf(tmp_path / "静.pdf", 201)
    messages = []
    convert_file(src, tmp_path / "静.md", FakeClient(), progress=messages.append)
    assert not any("额外输出格式" in m for m in messages), messages


def test_resume_skips_finished_parts(tmp_path):
    src = _make_pdf(tmp_path / "续.pdf", 201)
    part1 = tmp_path / "续.part1.md"
    part1.write_text("content-1-200", encoding="utf-8")
    client = FakeClient()
    convert_file(src, tmp_path / "续.md", client)

    assert len(client.calls) == 1
    assert client.calls[0]["page_ranges"] == "201-201"
    assert (tmp_path / "续.md").read_text(encoding="utf-8") == "content-1-200\n\ncontent-201-201"


def test_chunk_size_for():
    assert chunk_size_for(500) == 200
    assert chunk_size_for(700) == 150
    assert chunk_size_for(1200) == 100


def test_chunk_failure_retries_once(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(convert_mod, "_SLEEP", lambda s: sleeps.append(s))
    src = _make_pdf(tmp_path / "r.pdf", 201)
    client = FlakyClient(fail_times=1)
    convert_file(src, tmp_path / "r.md", client)
    # 第 1 段失败后自动重试一次（先退避 ≥2s），再继续第 2 段
    assert [c["page_ranges"] for c in client.calls] == ["1-200", "1-200", "201-201"]
    assert sleeps and sleeps[0] >= 2


def test_chunk_server_failure_is_retried_once(tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(convert_mod, "_SLEEP", lambda s: sleeps.append(s))
    src = _make_pdf(tmp_path / "r.pdf", 201)
    client = ServerFailClient(fail_times=1)
    out = convert_file(src, tmp_path / "r.md", client)
    # 服务端偶发 "parsing failed" 与网络抖动同等对待：退避后只重试失败的这一段
    assert [c["page_ranges"] for c in client.calls] == ["1-200", "1-200", "201-201"]
    assert sleeps and sleeps[0] >= 2
    assert out.read_bytes() == b"content-1-200\n\ncontent-201-201"
    assert not list(tmp_path.glob("r.part*.md"))  # 合并后分段文件已清理


def test_chunk_server_failure_gives_up_after_one_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(convert_mod, "_SLEEP", lambda s: None)
    src = _make_pdf(tmp_path / "r.pdf", 201)
    client = ServerFailClient(fail_times=9)
    with pytest.raises(MineruError, match="解析失败") as ei:
        convert_file(src, tmp_path / "r.md", client)
    assert len(client.calls) == 2  # 1 次 + 1 次重试，绝不无限重试
    assert ei.value.code == "SERVER_FAILED"
    assert not (tmp_path / "r.md").exists()  # 没有合并出半份结果


def test_small_pdf_server_failure_is_not_retried(tmp_path):
    """护栏：重试范围只扩大到分段任务，普通单文件遇服务端失败仍不重试。"""
    src = _make_pdf(tmp_path / "s.pdf", 20)
    client = ServerFailClient(fail_times=9)
    with pytest.raises(MineruError, match="解析失败"):
        convert_file(src, tmp_path / "s.md", client)
    assert len(client.calls) == 1


def test_page_count_cached(tmp_path):
    """M8：同一 PDF 多次询问页数只解析一次。"""
    src = _make_pdf(tmp_path / "c.pdf", 10)
    convert_mod._page_count_cached.cache_clear()
    assert count_pdf_pages(src) == 10
    assert can_batch(src) is True
    assert count_pdf_pages(src) == 10
    info = convert_mod._page_count_cached.cache_info()
    assert info.misses == 1 and info.hits >= 2


def test_chunk_failure_gives_up(tmp_path):
    src = _make_pdf(tmp_path / "r.pdf", 201)
    client = FlakyClient(fail_times=9)
    with pytest.raises(MineruError):
        convert_file(src, tmp_path / "r.md", client)
    assert len(client.calls) == 2  # 1 次 + 1 次重试


def test_can_batch(tmp_path):
    small = _make_pdf(tmp_path / "small.pdf", 10)
    big = _make_pdf(tmp_path / "big.pdf", 201)
    doc = tmp_path / "d.docx"; doc.write_bytes(b"x")
    html = tmp_path / "p.html"; html.write_bytes(b"<p>x</p>")
    broken = tmp_path / "broken.pdf"; broken.write_bytes(b"not a pdf")

    assert can_batch(small) is True
    assert can_batch(doc) is True
    assert can_batch(big) is False          # 需要分段，单独转换
    assert can_batch(html) is False         # 需 MinerU-HTML 模型
    assert can_batch(broken) is False       # 页数读不出，交给单文件流程给出明确报错


def test_is_large_pdf(tmp_path):
    assert is_large_pdf(_make_pdf(tmp_path / "big.pdf", 201)) is True
    assert is_large_pdf(_make_pdf(tmp_path / "s.pdf", 10)) is False
    d = tmp_path / "d.docx"; d.write_bytes(b"x")
    assert is_large_pdf(d) is False


def test_convert_many_splits_batches(tmp_path):
    client = FakeBatchClient()
    jobs = [(tmp_path / f"{i}.pdf", tmp_path / f"{i}.md") for i in range(51)]
    convert_many(client, jobs)
    assert [len(b) for b in client.batches] == [50, 1]
    assert (tmp_path / "50.md").exists()


def test_convert_many_falls_back_to_single_when_batch_rejected(tmp_path):
    """整批被拒（如某文件名超长）时，自动改为逐个转换，不连累同批其它文件。"""
    a = tmp_path / "a.docx"; a.write_bytes(b"x")
    b = tmp_path / "b.docx"; b.write_bytes(b"x")
    client = RejectingBatchClient()
    results = convert_many(client, [(a, tmp_path / "a.md"), (b, tmp_path / "b.md")])
    assert client.batch_calls == 1
    assert len(client.calls) == 2  # 已降级为逐个转换
    assert [e for _, _, e in results] == [None, None]
    assert (tmp_path / "a.md").exists() and (tmp_path / "b.md").exists()


def test_convert_many_does_not_fall_back_after_upload(tmp_path):
    """上传阶段之后的失败不应再逐个重试，避免同一文件被提交两次。"""
    a = tmp_path / "a.docx"; a.write_bytes(b"x")
    client = UploadFailClient()
    with pytest.raises(MineruError):
        convert_many(client, [(a, tmp_path / "a.md")])
    assert client.calls == []  # 没有重复提交


def test_empty_part_is_reconverted(tmp_path):
    # 上次崩溃残留的 0 字节分段文件不能算“已完成”
    src = _make_pdf(tmp_path / "e.pdf", 201)
    (tmp_path / "e.part1.md").write_bytes(b"")
    client = FakeClient()
    convert_file(src, tmp_path / "e.md", client)
    assert [c["page_ranges"] for c in client.calls] == ["1-200", "201-201"]


def test_progress_callback_optional(tmp_path):
    src = _make_pdf(tmp_path / "a.pdf", 3)
    convert_file(src, tmp_path / "a.md", FakeClient())  # 不传 progress 不报错


def test_sidecars_only_for_whole_file_jobs(tmp_path):
    """分段转换的每一段都不要写副格式：a.part1.docx 既无法合并，又是留在输出目录里的垃圾。"""
    small = tmp_path / "s.docx"
    small.write_bytes(b"x")
    c1 = FakeClient()
    convert_file(small, tmp_path / "s.md", c1)
    assert c1.calls[0]["write_sidecars"] is True

    big = _make_pdf(tmp_path / "b.pdf", 201)
    c2 = FakeClient()
    convert_file(big, tmp_path / "b.md", c2)
    assert [c["write_sidecars"] for c in c2.calls] == [False, False]


def test_merge_failure_keeps_existing_md(tmp_path):
    """合并中途出错不能把上一次的好文件截断成半截——用户分不清那是成品还是残品。"""
    from app.engine.convert import _merge

    out = tmp_path / "a.md"
    out.write_bytes(b"OLD GOOD CONTENT")
    parts = [tmp_path / "a.part1.md", tmp_path / "a.part2.md"]
    parts[0].write_bytes(b"NEW PART 1")
    # parts[1] 故意不存在 → 合并必然失败
    with pytest.raises(MineruError):
        _merge(parts, out)
    assert out.read_bytes() == b"OLD GOOD CONTENT"
    assert not list(tmp_path.glob("*.tmp"))


def test_merge_success_leaves_no_tmp(tmp_path):
    from app.engine.convert import _merge

    out = tmp_path / "a.md"
    parts = [tmp_path / "a.part1.md", tmp_path / "a.part2.md"]
    parts[0].write_bytes(b"ONE")
    parts[1].write_bytes(b"TWO")
    _merge(parts, out)
    assert out.read_bytes() == b"ONE\n\nTWO"
    assert not list(tmp_path.glob("*.tmp"))


def test_cancel_check_forwarded(tmp_path):
    src = tmp_path / "f.docx"
    src.write_bytes(b"x")
    client = FakeClient()
    flag = lambda: False  # noqa: E731
    convert_file(src, tmp_path / "f.md", client, cancel_check=flag)
    assert client.calls[0]["cancel_check"] is flag


def test_cancel_between_chunks_keeps_parts(tmp_path):
    src = _make_pdf(tmp_path / "k.pdf", 201)
    client = FakeClient()
    state = {"checks": 0}

    def cancel_check():
        state["checks"] += 1
        return state["checks"] > 1

    with pytest.raises(MineruError) as ei:
        convert_file(src, tmp_path / "k.md", client, cancel_check=cancel_check)
    assert ei.value.code == "CANCELLED"
    # 第 1 段已转换并保留（可续跑），第 2 段未开始，最终 md 未生成
    assert (tmp_path / "k.part1.md").exists()
    assert not (tmp_path / "k.part2.md").exists()
    assert not (tmp_path / "k.md").exists()


def test_already_converted_requires_output_at_least_as_new_as_source(tmp_path):
    """输出比源文件旧 = 源文件后来改过，必须重转，不能拿旧 Markdown 冒充新结果。"""
    src = tmp_path / "a.pdf"
    src.write_bytes(b"new")
    out = tmp_path / "a.md"
    out.write_bytes(b"# old")
    old = src.stat().st_mtime - 3600
    os.utime(out, (old, old))
    assert already_converted(src, out) is False
    fresh = src.stat().st_mtime + 10
    os.utime(out, (fresh, fresh))
    assert already_converted(src, out) is True


def test_already_converted_rejects_missing_and_empty(tmp_path):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    assert already_converted(src, tmp_path / "gone.md") is False
    empty = tmp_path / "a.md"
    empty.write_bytes(b"")                       # 0 字节通常是上次被强杀的残骸
    assert already_converted(src, empty) is False


def test_already_converted_is_false_when_the_source_cannot_be_read(tmp_path):
    """源文件 stat 都不到的时候绝不能标成「已跳过」——那等于让用户的文件悄悄消失。
    返回 False 把它交给正常流程，那里有「文件不存在或无法访问」的明确报错。"""
    out = tmp_path / "a.md"
    out.write_bytes(b"# ok")
    assert already_converted(tmp_path / "gone.pdf", out) is False
    locked = tmp_path / "子目录不存在" / "b.pdf"
    assert already_converted(locked, out) is False
