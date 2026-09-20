"""字体配置必须只有一个来源，否则样式表会悄悄盖掉 app.setFont（历史上就踩过这个坑）。"""

import re

import pytest
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from app.ui import theme


@pytest.fixture()
def qapp():
    return QApplication.instance() or QApplication([])


def test_font_constants_are_the_declared_choice():
    assert theme.FONT_PIXEL_SIZE == 15
    assert theme.FONT_FAMILIES[0] == "Times New Roman"
    assert "SimSun" in theme.FONT_FAMILIES
    assert "Microsoft YaHei UI" in theme.FONT_FAMILIES  # 生僻字的兜底


def test_stylesheet_is_generated_from_the_same_constants():
    """样式表里的 font-family / font-size 必须来自常量，不能各写一份。"""
    fam = ", ".join(f'"{f}"' for f in theme.FONT_FAMILIES)
    assert f"font-family: {fam}" in theme.APP_QSS
    assert f"font-size: {theme.FONT_PIXEL_SIZE}px;" in theme.APP_QSS


def test_body_size_in_stylesheet_comes_from_the_constant():
    """全局 * 规则里的字号必须等于 FONT_PIXEL_SIZE，否则它会盖掉 app.setFont。"""
    body = re.search(r"\*\s*\{[^}]*?font-size:\s*(\d+)px", theme.APP_QSS)
    assert body is not None
    assert int(body.group(1)) == theme.FONT_PIXEL_SIZE


def test_small_print_size_is_a_constant():
    assert theme.SMALL_FONT_SIZE == theme.FONT_PIXEL_SIZE - 2


def test_drop_zone_hint_uses_the_small_print_constant(qapp):
    """拖拽区那行说明以前写死 11px，在 100% 缩放的电脑上糊得最明显。"""
    from app.ui.task_widgets import DropZone

    assert f"font-size:{theme.SMALL_FONT_SIZE}px" in DropZone().text()
    assert "11px" not in DropZone().text()


def test_apply_font_uses_the_same_constants(qapp):
    from app.main import _apply_font

    app = QApplication.instance()
    _apply_font(app)
    font = app.font()
    assert font.families()[0] == theme.FONT_FAMILIES[0]
    assert font.pixelSize() == theme.FONT_PIXEL_SIZE
    assert QFont.Weight.Normal <= font.weight() <= QFont.Weight.Bold
