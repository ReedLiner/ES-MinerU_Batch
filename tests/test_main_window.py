"""主窗口退出/取消时序的回归测试。"""

import pytest

qt = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture()
def qapp():
    return qt.QApplication.instance() or qt.QApplication([])


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    from app.core import config

    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    return tmp_path / "config.json"


class FakeWorker:
    def __init__(self):
        self.cancelled = False

    def isRunning(self):
        return True

    def cancel_all(self):
        self.cancelled = True


class _Sig:
    def __init__(self):
        self.slots = []

    def connect(self, fn):
        self.slots.append(fn)

    def emit(self, *args):
        for fn in self.slots:
            fn(*args)


class RecordingWorker:
    """假 worker：只记录主窗口有没有把每个信号接上、参数传了什么。"""

    def __init__(self, items, key, parent=None, **kw):
        self.items = list(items)
        self.kw = kw
        self.task_started = _Sig()
        self.task_progress = _Sig()
        self.task_finished = _Sig()
        self.task_cancelled = _Sig()
        self.task_skipped = _Sig()
        self.all_done = _Sig()

    def start(self):
        pass


def test_skipped_rows_are_wired_counted_and_clearable(qapp, cfg, tmp_path, monkeypatch):
    """「已跳过」是一行新的终态：主窗口必须接上信号、把开关传到 worker、
    在总结里单独交代，并且允许「清空已完成」把它收掉。"""
    from app.ui import main_window as md

    monkeypatch.setattr(md, "load_key", lambda: "sk-test")
    monkeypatch.setattr(md, "ConvertWorker", RecordingWorker)
    win = md.MainWindow()

    src = tmp_path / "a.docx"
    src.write_bytes(b"x")
    (tmp_path / "a.md").write_bytes(b"# done")
    win._on_paths([src])

    worker = win._worker
    assert isinstance(worker, RecordingWorker)
    assert worker.kw.get("skip_existing") is True          # 设置要一路传到 worker
    row = win._rows[0]
    worker.task_skipped.emit(row.row_id, "已跳过：输出已存在，未消耗额度")
    assert row.status == "已跳过"
    assert win.overall.value() == 1                        # 总进度要往前走，否则卡在 0/N

    win._on_all_done(0, 0, 0)
    assert "跳过 1" in win.summary.text()
    win._clear_finished()
    assert win._rows == []


def test_summary_shows_todays_page_estimate(qapp, cfg, tmp_path, monkeypatch):
    """跑完必须当场看到今天用了多少页：官方 1000 页/日那条线只能靠这里提醒。"""
    from app.core import app_log
    from app.engine import quota
    from app.ui import main_window as md

    monkeypatch.setattr(app_log, "LOG_DIR", tmp_path / "logs")
    win = md.MainWindow()
    quota.add(1200)

    win._on_all_done(3, 0, 0)

    assert "今日 1200/1000 页" in win.summary.text()
    assert "控制台" in win.summary.text()          # 要说明这是本机估算


def test_file_picker_offers_every_supported_extension(qapp, cfg):
    """过滤器漏扩展名就是「拖得进、点不进」（.gif 之前就漏了）。
    判据：过滤器必须由 SUPPORTED_EXTS 生成，而不是另抄一份清单。"""
    from app.core.collect import SUPPORTED_EXTS
    from app.ui.main_window import PICKER_FILTER

    for ext in sorted(SUPPORTED_EXTS):
        assert f"*{ext}" in PICKER_FILTER, ext


def test_close_prompts_before_cancelling_everything(qapp, cfg, monkeypatch):
    """复核发现：closeEvent 先 cancel_all() 再弹「确定退出吗」。
    用户选『不退出』时整条队列已经被清空，且无法恢复——不可逆的用户数据丢失。"""
    from PySide6.QtGui import QCloseEvent

    from app.ui import main_window as md

    win = md.MainWindow()
    worker = FakeWorker()
    win._worker = worker
    seen = {}

    def fake_question(*_args, **_kwargs):
        seen["cancelled_at_prompt"] = worker.cancelled
        return qt.QMessageBox.StandardButton.No

    monkeypatch.setattr(md.QMessageBox, "question", staticmethod(fake_question))
    event = QCloseEvent()
    event.accept()
    win.closeEvent(event)

    assert seen["cancelled_at_prompt"] is False   # 问之前不许动队列
    assert worker.cancelled is False              # 选了“不退出”就必须什么都没被取消
    assert event.isAccepted() is False            # 窗口保留


def test_queuing_files_sweeps_their_stale_scratch_files(qapp, tmp_path, monkeypatch):
    """上次被强杀留下的 报告.zip.tmp，重新拖入时就该清掉。

    否则那一天额度用完（根本没转换成），垃圾会永远留在用户文件夹里。
    """
    from app.core import config
    from app.ui.main_window import MainWindow

    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(MainWindow, "_start_worker", lambda self: None)

    src = tmp_path / "报告.pdf"
    src.write_bytes(b"x")
    stale_zip = tmp_path / "报告.zip.tmp"
    stale_zip.write_bytes(b"junk")
    stale_md = tmp_path / "报告（MinerU）" / "x.zip.tmp"
    stale_md.parent.mkdir(exist_ok=True)
    stale_md.write_bytes(b"junk")
    _make_it_old(stale_zip)
    _make_it_old(stale_md)

    win = MainWindow()
    win._on_paths([src])
    qapp.processEvents()

    assert not stale_zip.exists()
    assert stale_md.exists()      # 只扫本次排队文件的同名残骸，绝不清整个目录
    win.close()


def _make_it_old(path) -> None:
    """残骸是"上次强杀留下的"，判定条件就是文件已经躺了很久；
    刚写下的 .tmp 可能是队列里另一行（同名输出走「覆盖」）的半成品。"""
    import os
    import time

    stamp = time.time() - 7200
    os.utime(path, (stamp, stamp))
