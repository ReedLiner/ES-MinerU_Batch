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
