"""worker 并发核心回归测试（H4：放弃一个任务不得连锁取消后续批次）。"""

from pathlib import Path

import pytest

from app.ui import worker as worker_mod
from app.ui.worker import ConvertWorker

qt = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def qapp():
    app = qt.QApplication.instance() or qt.QApplication([])
    yield app


def _task(tmp_path: Path, name: str):
    src = tmp_path / name
    src.write_bytes(b"x")
    return src, src.with_suffix(".md")


def test_abandon_does_not_chain_cancel(qapp, tmp_path, monkeypatch):
    """H4/TC20：放弃单文件任务后，后续批量组必须正常提交。"""
    html, html_out = _task(tmp_path, "single.html")       # HTML 不参与批量 → 单文件流程
    b1, b1_out = _task(tmp_path, "b1.docx")
    b2, b2_out = _task(tmp_path, "b2.docx")

    items = [(0, type("T", (), {"source": html, "output_md": html_out})()),
             (1, type("T", (), {"source": b1, "output_md": b1_out})()),
             (2, type("T", (), {"source": b2, "output_md": b2_out})())]
    w = ConvertWorker(items, "sk-test", batch_size=2)

    seen = {"cancel_at_batch": None}

    def fake_convert_file(source, out_md, client, progress=None, cancel_check=None):
        # 模拟用户在单文件任务进行中点了「放弃」
        w._abandon = True
        from app.engine.errors import MineruError
        raise MineruError("已放弃等待该任务", code="CANCELLED")

    def fake_convert_many(client, jobs, progress=None, cancel_check=None):
        seen["cancel_at_batch"] = bool(cancel_check())
        return [(s, o, None) for s, o in jobs]

    monkeypatch.setattr(worker_mod, "convert_file", fake_convert_file)
    monkeypatch.setattr(worker_mod, "convert_many", fake_convert_many)

    events = {"finished": [], "cancelled": [], "done": None}
    w.task_finished.connect(lambda i, ok, m: events["finished"].append((i, ok)))
    w.task_cancelled.connect(lambda i, m: events["cancelled"].append(i))
    w.all_done.connect(lambda ok, f, c: events.update(done=(ok, f, c)))

    w.run()

    assert seen["cancel_at_batch"] is False          # 批量组未被放弃标记污染
    assert events["cancelled"] == [0]                # 只有被放弃的那一个
    assert events["finished"] == [(1, True), (2, True)]
    assert events["done"] == (2, 0, 1)


def test_cancel_all_during_batch_building(qapp, tmp_path, monkeypatch):
    """攒批期间点「全部停止」：已攒的任务不得再提交（避免白扣额度）。"""
    from pypdf import PdfWriter

    b1, b1_out = _task(tmp_path, "b1.docx")
    mid = tmp_path / "mid.pdf"                       # 可批量的 PDF，数页数期间触发停止
    w_pdf = PdfWriter()
    for _ in range(3):
        w_pdf.add_blank_page(width=612, height=792)
    with mid.open("wb") as fh:
        w_pdf.write(fh)
    b3, b3_out = _task(tmp_path, "b3.docx")

    items = [(0, type("T", (), {"source": b1, "output_md": b1_out})()),
             (1, type("T", (), {"source": mid, "output_md": mid.with_suffix(".md")})()),
             (2, type("T", (), {"source": b3, "output_md": b3_out})())]
    w = ConvertWorker(items, "sk-test", batch_size=10)

    submitted = {"jobs": None}

    def fake_convert_many(client, jobs, progress=None, cancel_check=None):
        submitted["jobs"] = list(jobs)
        return [(s, o, None) for s, o in jobs]

    monkeypatch.setattr(worker_mod, "convert_many", fake_convert_many)
    monkeypatch.setattr(worker_mod, "convert_file", lambda *a, **k: None)

    orig_can_batch = worker_mod.can_batch

    def can_batch_with_cancel(source):
        result = orig_can_batch(source)
        if source.suffix == ".pdf":
            w.cancel_all()  # 模拟攒批期间用户点了「全部停止」
        return result

    monkeypatch.setattr(worker_mod, "can_batch", can_batch_with_cancel)

    events = {"cancelled": [], "done": None}
    w.task_cancelled.connect(lambda i, m: events["cancelled"].append(i))
    w.all_done.connect(lambda ok, f, c: events.update(done=(ok, f, c)))

    w.run()

    assert submitted["jobs"] in (None, [])           # 一个都没提交
    assert sorted(events["cancelled"]) == [0, 1, 2]
    assert events["done"] == (0, 0, 3)


def test_worker_forwards_extra_formats_to_client(qapp, tmp_path, monkeypatch):
    """设置里勾选的额外输出格式必须一路传到 API 客户端（与 is_ocr/language 同路）。"""
    a, a_out = _task(tmp_path, "a.docx")
    items = [(0, type("T", (), {"source": a, "output_md": a_out})())]

    captured: dict = {}

    class RecordingClient:
        def __init__(self, _key, **kw):
            captured.update(kw)

    monkeypatch.setattr(worker_mod, "MineruClient", RecordingClient)
    monkeypatch.setattr(worker_mod, "convert_many", lambda client, jobs, **kw: [(s, o, None) for s, o in jobs])

    w = ConvertWorker(items, "sk-test", batch_size=2, extra_formats=["docx", "latex"])
    w.all_done.connect(lambda *_a: None)
    w.run()

    assert captured.get("extra_formats") == ["docx", "latex"]


def test_abandon_works_for_an_in_flight_batch(qapp, tmp_path, monkeypatch):
    """复核发现：批量模式（默认）下点「放弃」是空操作——_current_id 只在单文件分支赋值，
    于是整批 50 个文件继续跑完并继续扣额度，用户以为停了。"""
    a, ao = _task(tmp_path, "a.docx")
    b, bo = _task(tmp_path, "b.docx")
    items = [(0, type("T", (), {"source": a, "output_md": ao})()),
             (1, type("T", (), {"source": b, "output_md": bo})())]
    w = ConvertWorker(items, "sk-test", batch_size=2)
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a2, **k: object())

    seen: dict = {}

    def fake_convert_many(client, jobs, progress=None, cancel_check=None):
        assert w.cancel(0) is True                  # 用户在这批跑的时候点了某一行的放弃
        seen["aborted"] = bool(cancel_check())
        return [(s, o, None) for s, o in jobs]

    monkeypatch.setattr(worker_mod, "convert_many", fake_convert_many)
    w.all_done.connect(lambda *_a: None)
    w.run()
    assert seen["aborted"] is True


def test_unexpected_error_still_finishes_the_queue(qapp, tmp_path, monkeypatch):
    """循环里逃出非 MineruError 的异常时，必须仍然发出 all_done，
    否则 MainWindow 的 _worker 永远不清零，之后每次拖文件都卡在“排队中”。"""
    a, ao = _task(tmp_path, "a.docx")
    items = [(0, type("T", (), {"source": a, "output_md": ao})())]
    w = ConvertWorker(items, "sk-test", batch_size=2)   # 批量分支才会调用 can_batch
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a2, **k: object())

    def boom(_path):
        raise RuntimeError("数页数时炸了")

    monkeypatch.setattr(worker_mod, "can_batch", boom)
    done: dict = {}
    w.all_done.connect(lambda ok, f, c: done.update(value=(ok, f, c)))
    w.run()
    assert "value" in done                          # 队列必须收尾
    assert done["value"][1] == 1                    # 那一行记为失败，而不是凭空消失


def test_row_cancelled_during_emit_is_still_reported(qapp, tmp_path, monkeypatch):
    """发「已取消」信号会让出 GIL，用户可能刚好在这期间又停掉一行。
    那一行如果被丢掉：收不到任何信号 → 界面停在「排队中」→ 下次开工会重复扣额度。"""
    items = []
    for i in range(4):
        src, out = _task(tmp_path, f"b{i}.docx")
        items.append((i, type("T", (), {"source": src, "output_md": out})()))
    w = ConvertWorker(items, "sk-test", batch_size=10)     # 整组留到收尾才提交
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a, **k: object())

    orig_can_batch = worker_mod.can_batch

    def can_batch_then_stop(source):
        batchable = orig_can_batch(source)
        if source.name == "b3.docx":
            # 2 号已在组里；3 号紧接着也会被攒进来（它自己的循环检查还没触发）
            assert w.cancel(2) is True
            assert w.cancel(3) is True
        return batchable

    monkeypatch.setattr(worker_mod, "can_batch", can_batch_then_stop)

    submitted: dict = {}

    def fake_convert_many(client, jobs, progress=None, cancel_check=None):
        submitted["ids"] = [str(j[0].name) for j in jobs]
        return [(s, o, None) for s, o in jobs]

    monkeypatch.setattr(worker_mod, "convert_many", fake_convert_many)

    cancelled: list[int] = []
    armed = {"once": True}

    def on_cancelled(row_id, _msg):
        cancelled.append(row_id)
        if row_id == 2 and armed["once"]:
            armed["once"] = False
            assert w.cancel(0) is True        # 用户在这期间停了 0 号，而发信号的循环已经走过它

    w.task_cancelled.connect(on_cancelled)
    done: dict = {}
    w.all_done.connect(lambda ok, f, c: done.update(value=(ok, f, c)))
    w.run()

    assert sorted(cancelled) == [0, 2, 3]     # 0 号不能被悄悄丢掉
    assert submitted["ids"] == ["b1.docx"]    # 被停的行绝不提交
    assert done["value"] == (1, 0, 3)


def test_all_done_survives_a_broken_teardown(qapp, tmp_path, monkeypatch):
    """主循环里逃出 `except Exception` 的异常（BaseException，如 MemoryError）时，
    也必须发出 all_done，否则主窗口的 _worker 永远不清零，之后拖进来的文件全卡在「排队中」。"""
    src, out = _task(tmp_path, "a.html")
    items = [(0, type("T", (), {"source": src, "output_md": out})())]
    w = ConvertWorker(items, "sk-test", batch_size=1)
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a, **k: object())

    class Fatal(BaseException):
        pass

    def boom(*_a, **_k):
        raise Fatal

    monkeypatch.setattr(worker_mod, "convert_file", boom)

    done: dict = {}
    w.all_done.connect(lambda ok, f, c: done.update(value=(ok, f, c)))
    with pytest.raises(Fatal):
        w.run()

    assert "value" in done                          # 收尾信号不能被异常吃掉


def test_files_with_existing_output_are_skipped_not_resubmitted(qapp, tmp_path, monkeypatch):
    """重拖同一个文件夹时已经转好的必须跳过。

    2026-10-06 实测：用户重拖同一批 34 个文件，把已经付过的约 714 页额度又付了一遍，
    而官方规则是超过 1000 页/日就降优先级——白付的那一半正好把整批推进慢车道。
    """
    done_src, done_out = _task(tmp_path, "done.docx")
    done_out.write_bytes(b"# done-by-mineru")     # 上次已经转好的 Markdown
    new_src, new_out = _task(tmp_path, "new.docx")

    items = [(0, type("T", (), {"source": done_src, "output_md": done_out})()),
             (1, type("T", (), {"source": new_src, "output_md": new_out})())]
    w = ConvertWorker(items, "sk-test", batch_size=10)
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a, **k: object())

    submitted: dict = {}

    def fake_convert_many(client, jobs, progress=None, cancel_check=None):
        submitted["names"] = [str(j[0].name) for j in jobs]
        return [(s, o, None) for s, o in jobs]

    monkeypatch.setattr(worker_mod, "convert_many", fake_convert_many)

    skipped: list[tuple[int, str]] = []
    finished: list[tuple[int, bool]] = []
    w.task_skipped.connect(lambda i, m: skipped.append((i, m)))
    w.task_finished.connect(lambda i, ok, m: finished.append((i, ok)))
    done: dict = {}
    w.all_done.connect(lambda ok, f, c: done.update(value=(ok, f, c)))
    w.run()

    assert submitted["names"] == ["new.docx"]       # 已转过的绝不再提交
    assert [i for i, _ in skipped] == [0]
    assert any("未消耗额度" in m for _i, m in skipped), skipped
    assert finished == [(1, True)]
    assert done["value"] == (1, 0, 0)               # 跳过既不算成功也不算失败


def test_skip_existing_can_be_turned_off_for_a_forced_reconvert(qapp, tmp_path, monkeypatch):
    """关掉开关就要真的重转：用户改了源文件、或想换个模型重跑对比时靠它。"""
    src, out = _task(tmp_path, "done.docx")
    out.write_bytes(b"# old-result")               # 已有旧结果
    items = [(0, type("T", (), {"source": src, "output_md": out})())]
    w = ConvertWorker(items, "sk-test", batch_size=10, skip_existing=False)
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a, **k: object())

    submitted: dict = {}

    def fake_convert_many(client, jobs, progress=None, cancel_check=None):
        submitted["names"] = [str(j[0].name) for j in jobs]
        return [(s, o, None) for s, o in jobs]

    monkeypatch.setattr(worker_mod, "convert_many", fake_convert_many)
    skipped: list[int] = []
    w.task_skipped.connect(lambda i, m: skipped.append(i))
    w.all_done.connect(lambda *_a: None)
    w.run()

    assert skipped == []
    assert submitted["names"] == ["done.docx"]


def _pdf_task(tmp_path, name, pages):
    from pypdf import PdfWriter

    src = tmp_path / name
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    with src.open("wb") as fh:
        writer.write(fh)
    return src, src.with_suffix(".md")


def test_worker_warns_before_crossing_the_daily_priority_cap(qapp, tmp_path, monkeypatch):
    """越线之前必须提前说清楚：超出 1000 页不是失败，是排队靠后。
    2026-10-06 用户看到的就是「突然变慢 21 倍」，而界面上一个字都没提。"""
    from app.core import app_log
    from app.engine import quota

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(app_log, "LOG_DIR", log_dir)
    monkeypatch.setattr(quota, "PRIORITY_PAGES", 5)

    src, out = _pdf_task(tmp_path, "a.pdf", 3)
    quota.add(4)                                   # 今日已用 4 页，这批 3 页就会越线
    items = [(0, type("T", (), {"source": src, "output_md": out})())]
    w = ConvertWorker(items, "sk-test", batch_size=1)
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a, **k: object())
    monkeypatch.setattr(worker_mod, "convert_file", lambda *a, **k: None)

    msgs: list[str] = []
    w.task_progress.connect(lambda _i, m: msgs.append(m))
    w.all_done.connect(lambda *_a: None)
    w.run()

    assert any("优先级" in m and "排队" in m for m in msgs), msgs
    assert any("7/5" in m or "4/5" in m for m in msgs), msgs   # 数字要给出来


def test_skip_count_in_the_log_survives_a_later_cancelled_row(qapp, tmp_path, monkeypatch, caplog):
    """独立复核抓到：单文件分支里 `skipped` 这个名字本来就被当作
    「这一行是否已被取消」的布尔值用过一次，计数器被它覆盖之后，
    日志里的「跳过 N」就成了垃圾数字。"""
    import logging

    from app.core import app_log

    caplog.set_level(logging.INFO, logger=app_log.get().name)
    done_src, done_out = _task(tmp_path, "done.docx")
    done_out.write_bytes(b"# already")
    html, html_out = _task(tmp_path, "single.html")            # 不可批量 → 走单文件分支
    new_src, new_out = _task(tmp_path, "new.docx")

    items = [(0, type("T", (), {"source": done_src, "output_md": done_out})()),
             (1, type("T", (), {"source": html, "output_md": html_out})()),
             (2, type("T", (), {"source": new_src, "output_md": new_out})())]
    w = ConvertWorker(items, "sk-test", batch_size=10)
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a, **k: object())
    monkeypatch.setattr(worker_mod, "convert_file", lambda *a, **k: None)
    monkeypatch.setattr(worker_mod, "convert_many",
                        lambda client, jobs, **kw: [(s, o, None) for s, o in jobs])
    w.all_done.connect(lambda *_a: None)
    w.run()

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "跳过 1" in text, text


def test_rows_sharing_one_output_are_never_skipped(qapp, tmp_path, monkeypatch):
    """默认「同名输出直接覆盖」时，两行抢同一个 .md：第一行转完之后，
    第二行会被 already_converted 判成"已转好"，而它其实从未提交——
    跳过就是静默丢文件。同名冲突时一律不跳，维持原来的覆盖语义。"""
    d1 = tmp_path / "d1"; d1.mkdir()
    d2 = tmp_path / "d2"; d2.mkdir()
    a, _ = _pdf_task(d1, "同名.pdf", 2)
    b, _ = _pdf_task(d2, "同名.pdf", 2)
    shared = tmp_path / "out.md"
    shared.write_bytes(b"# from-a-last-run")     # 上一轮 a 转出来的结果

    items = [(0, type("T", (), {"source": a, "output_md": shared})()),
             (1, type("T", (), {"source": b, "output_md": shared})())]
    w = ConvertWorker(items, "sk-test", batch_size=10)
    monkeypatch.setattr(worker_mod, "MineruClient", lambda *a2, **k: object())

    submitted: dict = {}

    def fake_convert_many(client, jobs, progress=None, cancel_check=None):
        submitted["names"] = [str(j[0].name) for j in jobs]
        return [(s, o, None) for s, o in jobs]

    monkeypatch.setattr(worker_mod, "convert_many", fake_convert_many)
    skipped: list[int] = []
    w.task_skipped.connect(lambda i, m: skipped.append(i))
    w.all_done.connect(lambda *_a: None)
    w.run()

    assert skipped == []                                   # 一个都不许跳
    assert submitted["names"] == ["同名.pdf", "同名.pdf"]   # 两行都提交（后者覆盖前者，与改动前一致）
