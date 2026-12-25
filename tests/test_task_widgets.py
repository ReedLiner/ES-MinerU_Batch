"""任务行宽度回归：长中文输出路径不得把「取消/放弃/打开」按钮挤出可视区。

复核实测：15px 字体 + 长路径时行宽 1282px，而视口只有 730px。
"""

from pathlib import Path

import pytest
from PySide6.QtCore import QPoint

qt = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture()
def qapp():
    app = qt.QApplication.instance() or qt.QApplication([])
    from app.ui.theme import APP_QSS

    app.setStyleSheet(APP_QSS)
    return app


@pytest.fixture()
def win(qapp, tmp_path, monkeypatch):
    from app.core import config
    from app.ui.main_window import MainWindow

    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    # 这些用例只看布局：_on_paths 会自动起队列，没 Key 时会弹模态框把测试卡死
    monkeypatch.setattr(MainWindow, "_start_worker", lambda self: None)
    window = MainWindow()
    window.resize(760, 520)
    window.show()
    for _ in range(5):
        qapp.processEvents()
    yield window
    window.close()


def _make_files(base: Path) -> list[Path]:
    """一个很现实的长路径：用户文档 / 中文专辑目录 / 超长中英混排文件名。"""
    deep = base / "工作资料" / "2026年度" / "香港法律专辑（MinerU）"
    deep.mkdir(parents=True, exist_ok=True)
    names = [
        "香港法律第 457 章《刑事罪行条例》Offences Against the Person "
        "Ordinance Cap 457 final v3 修订版.pdf",
        "2026 年度财务报告 Annual Report.pdf",
    ]
    out = []
    for name in names:
        f = deep / name
        f.write_bytes(b"x")
        out.append(f)
    return out


def test_rows_never_overflow_the_list_viewport(win, qapp, tmp_path):
    files = _make_files(tmp_path)
    win._on_paths(files)
    for _ in range(5):
        qapp.processEvents()

    assert len(win._rows) == len(files)
    viewport = win.task_list.viewport().width()
    for row in win._rows:
        assert row.width() <= viewport, f"行宽 {row.width()} > 视口 {viewport}"
    assert win.task_list.horizontalScrollBar().maximum() == 0


def test_action_buttons_stay_visible_with_long_progress_text(win, qapp, tmp_path):
    files = _make_files(tmp_path)
    win._on_paths(files)
    row = win._rows[0]
    row.set_busy()
    row.set_status("MinerU 转换中：已解析 40/120 页")
    for _ in range(5):
        qapp.processEvents()

    btn = next(b for b in row.findChildren(qt.QPushButton) if b.text() == "放弃")
    right_edge = btn.mapTo(win.task_list.viewport(), QPoint(btn.width(), btn.height() // 2)).x()
    assert right_edge <= win.task_list.viewport().width()


def test_elided_label_keeps_full_text_available(qapp, tmp_path):
    """省略只是显示手段：完整路径必须还能从 tooltip 拿到。"""
    from app.ui.task_widgets import ElidedLabel

    long_text = "C:\\Users\\admin\\Documents\\工作资料\\2026年度\\某个很长的目录名\\报告.md"
    label = ElidedLabel(long_text)
    label.resize(120, 24)
    label.show()
    for _ in range(3):
        qapp.processEvents()
    assert label.width() == 120
    assert len(label.text()) < len(long_text)      # 真的省略了
    assert label.minimumSizeHint().width() <= 60   # 不会把父布局撑爆


def _bare_row(tmp_path):
    from app.core.collect import ConvertTask
    from app.ui.task_widgets import TaskRow

    src = tmp_path / "报告.pdf"
    src.write_bytes(b"x")
    task = ConvertTask(source=src, output_md=tmp_path / "报告.md", stem="报告")
    return TaskRow(task, 0)


def test_cancelled_row_is_not_revived_by_late_start_signal(qapp, tmp_path):
    """用户点了取消，但 worker 里已排队的 task_started 还在路上——不能把行翻回"转换中"。"""
    row = _bare_row(tmp_path)
    row.set_cancelled("已取消（尚未提交给 MinerU，不消耗额度）")
    row.set_busy()
    assert row.status == "已取消"
    assert row.status_label.text() == "已取消"


def test_cancelled_row_ignores_late_progress_text(qapp, tmp_path):
    row = _bare_row(tmp_path)
    row.set_cancelled("已取消")
    row.set_status("MinerU 转换中：已解析 5/12 页")
    assert row.status_label.text() == "已取消"


def test_finished_row_is_not_revived(qapp, tmp_path):
    row = _bare_row(tmp_path)
    row.set_done(True)
    row.set_busy()
    assert row.status == "完成"
    row.set_done(False)
    assert row.status == "完成"   # 终态之间也不互相覆盖


def test_name_label_widens_again_when_the_window_grows(win, qapp, tmp_path):
    """省略只是显示手段：窗口放大后文件名必须重新展开。
    如果标签把省略后的文本当成自己的文本，sizeHint 只会跟着变小、再也涨不回来。"""
    files = _make_files(tmp_path)
    win._on_paths(files)
    win.resize(700, 520)
    for _ in range(5):
        qapp.processEvents()

    label = win._rows[0].name_label
    narrow_width = label.width()
    narrow_text = label.text()
    full = files[0].name
    assert narrow_text != full                      # 窄窗口下确实省略了

    win.resize(1600, 520)
    for _ in range(5):
        qapp.processEvents()

    assert label.width() > narrow_width
    assert label.text() == full                     # 变宽后回到完整文件名


def test_skipped_row_is_terminal_but_still_opens_the_folder(qapp, tmp_path):
    """「已跳过」是终态：迟到的在途信号不能把它翻回转换中；
    但输出文件是真实存在的，所以「打开」按钮要给——用户要能去看那份旧结果。"""
    from app.core.collect import ConvertTask
    from app.ui.task_widgets import TaskRow

    src = tmp_path / "a.docx"
    src.write_bytes(b"x")
    out = tmp_path / "a.md"
    out.write_bytes(b"# done")
    row = TaskRow(ConvertTask(src, out, src.stem), 1)

    row.set_skipped("已跳过：输出已存在，未消耗额度")
    assert row.status == "已跳过"
    assert not row.open_btn.isHidden()
    assert row.cancel_btn.isHidden() and row.abandon_btn.isHidden()

    row.set_busy()                                  # 迟到的 task_started
    row.set_status("MinerU 转换中…")                 # 迟到的 progress
    assert row.status == "已跳过"
