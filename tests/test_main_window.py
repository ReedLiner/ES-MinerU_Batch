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
