"""设置对话框的输出格式勾选与读写往返（防止界面与配置字段脱节）。"""

import pytest

from app.core import config
from app.core.config import DEFAULT_SETTINGS, EXTRA_FORMATS, load_settings, save_settings

qt = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture()
def qapp():
    app = qt.QApplication.instance() or qt.QApplication([])
    yield app


@pytest.fixture()
def cfg_path(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    return path


def test_dialog_offers_every_declared_format(qapp, cfg_path):
    from app.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    assert set(dlg.format_checks) == set(EXTRA_FORMATS)


def test_dialog_checks_saved_formats(qapp, cfg_path):
    from app.ui.settings_dialog import SettingsDialog

    save_settings({**DEFAULT_SETTINGS, "extra_formats": ["docx"]})
    dlg = SettingsDialog()
    assert dlg.format_checks["docx"].isChecked()
    assert not dlg.format_checks["latex"].isChecked()


def test_dialog_roundtrips_skip_existing(qapp, cfg_path):
    """界面上没有开关的设置等于没有：用户想强制重转时必须能关掉「跳过已转换」。"""
    from app.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    assert dlg.skip_check.isChecked()                  # 默认开：省额度
    dlg.skip_check.setChecked(False)
    dlg._save()
    assert load_settings()["skip_existing"] is False

    again = SettingsDialog()
    assert not again.skip_check.isChecked()
    again.skip_check.setChecked(True)
    again._save()
    assert load_settings()["skip_existing"] is True


def test_dialog_save_writes_checked_formats(qapp, cfg_path):
    from app.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    dlg.format_checks["latex"].setChecked(True)
    dlg.format_checks["html"].setChecked(True)
    dlg._save()
    assert load_settings()["extra_formats"] == ["html", "latex"]


def test_dialog_content_is_scrollable(qapp, cfg_path):
    """内容必须装在 QScrollArea 里：否则小屏幕上"保存/关闭"会被顶到屏幕外。"""
    from PySide6.QtWidgets import QScrollArea

    from app.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    assert dlg.findChild(QScrollArea) is not None


def test_dialog_never_taller_than_the_screen(qapp, cfg_path):
    from PySide6.QtWidgets import QApplication

    from app.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    available = QApplication.primaryScreen().availableGeometry().height()
    assert dlg.maximumHeight() <= available


def test_save_button_stays_visible_when_squeezed(qapp, cfg_path):
    """模拟 1080p@200% 那种逻辑高只有 ~540 的小屏：把对话框压扁后按钮仍要在窗口内。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QPushButton, QScrollArea

    from app.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    dlg.resize(517, 420)
    dlg.show()
    for _ in range(6):
        qapp.processEvents()

    save = next(b for b in dlg.findChildren(QPushButton) if b.text() == "保存")
    top_left = save.mapTo(dlg, QPoint(0, 0))
    assert top_left.y() >= 0
    assert top_left.y() + save.height() <= dlg.height()
    # 内容装不下时必须能滚
    assert dlg.findChild(QScrollArea).verticalScrollBar().maximum() > 0


def test_dialog_opens_tall_enough_for_its_content(qapp, cfg_path):
    """装了滚动区之后，初始高度退回 layout 的 sizeHint（比内容矮一截）：
    正常屏幕上一打开就是半空，还得手动拖大。内容装得下时不该出滚动条。"""
    from PySide6.QtWidgets import QApplication, QScrollArea

    from app.ui.settings_dialog import SettingsDialog

    dlg = SettingsDialog()
    scroll = dlg.findChild(QScrollArea)
    need = scroll.widget().sizeHint().height()
    available = (dlg.screen() or QApplication.primaryScreen()).availableGeometry().height()
    if need + 80 > available:
        pytest.skip("屏幕高度本来就装不下，出滚动条是对的")

    dlg.show()
    for _ in range(6):
        qapp.processEvents()

    assert scroll.viewport().height() >= need
    assert scroll.verticalScrollBar().maximum() == 0
