"""拖拽区与任务行控件。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.core.collect import ConvertTask
from app.ui import theme


def _elide(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class ElidedLabel(QLabel):
    """按像素省略的标签。

    QLabel 的最小宽度 = 整段文字的宽度，一条长中文路径就能把整行撑出可视区，
    把右边的「放弃 / 打开」按钮挤出屏幕；按字符数省略又算不准中文字形的宽度。
    完整文本仍通过 tooltip 提供（见 TaskRow）。
    """

    MIN_WIDTH = 40

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._full = text or ""

    def setText(self, text: str) -> None:  # noqa: N802 - Qt 命名
        self._full = text or ""
        QLabel.setText(self, self._elide())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        QLabel.setText(self, self._elide())

    def minimumSizeHint(self):
        hint = QLabel.minimumSizeHint(self)
        hint.setWidth(self.MIN_WIDTH)
        return hint

    def sizeHint(self):
        """按完整文本给宽度。

        标签里存的是省略后的文本，QLabel 的 hint 会跟着缩；hint 一缩，布局就再也
        不会把这个标签还回原来的宽度——放大窗口后文件名仍然带省略号。
        """
        hint = QLabel.sizeHint(self)
        hint.setWidth(self.fontMetrics().horizontalAdvance(self._full) + 2 * self.margin())
        return hint

    def _elide(self) -> str:
        width = max(self.width(), self.MIN_WIDTH)
        return self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, width)


class DropZone(QLabel):
    paths_dropped = Signal(list)

    def __init__(self):
        super().__init__(
            "把文件或文件夹拖到这里<br>"
            f"<span style='font-size:{theme.SMALL_FONT_SIZE}px; color:#8e8b82;'>"
            "PDF / Word / PPT / Excel / 图片 / HTML · 超过 200 页自动分段转换"
            "</span>"
        )
        self.setObjectName("dropZone")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumHeight(110)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            self._hover(True)
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self._hover(False)

    def dropEvent(self, event):
        self._hover(False)
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.paths_dropped.emit(paths)

    def _hover(self, on: bool) -> None:
        self.setProperty("hover", "true" if on else "false")
        self.style().unpolish(self)
        self.style().polish(self)


class TaskRow(QWidget):
    cancel_requested = Signal(int)
    open_requested = Signal(int)

    def __init__(self, task: ConvertTask, row_id: int):
        super().__init__()
        self.task = task
        self.row_id = row_id
        self.status = "排队中"
        self._terminal = False   # 已取消/完成/失败后不再被任何在途信号改写
        self.setObjectName("taskRow")
        self.setMinimumHeight(60)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)

        top = QHBoxLayout()
        name = ElidedLabel(task.source.name)
        name.setToolTip(str(task.source))
        self.name_label = name
        top.addWidget(name)
        top.addStretch(1)
        self.status_label = ElidedLabel("排队中")
        self.status_label.setObjectName("statusLabel")
        top.addWidget(self.status_label)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setObjectName("rowBtn")
        self.cancel_btn.setFixedHeight(26)
        self.cancel_btn.setToolTip("取消该任务（尚未提交给 MinerU，不消耗额度）")
        self.cancel_btn.clicked.connect(lambda: self.cancel_requested.emit(self.row_id))
        top.addWidget(self.cancel_btn)
        self.abandon_btn = QPushButton("放弃")
        self.abandon_btn.setObjectName("rowBtn")
        self.abandon_btn.setFixedHeight(26)
        self.abandon_btn.setToolTip("放弃等待该任务（MinerU 服务端可能仍会完成转换并消耗额度）")
        self.abandon_btn.clicked.connect(lambda: self.cancel_requested.emit(self.row_id))
        self.abandon_btn.hide()
        top.addWidget(self.abandon_btn)
        self.open_btn = QPushButton("打开")
        self.open_btn.setObjectName("rowBtn")
        self.open_btn.setFixedHeight(26)
        self.open_btn.setToolTip("打开输出文件所在文件夹")
        self.open_btn.clicked.connect(lambda: self.open_requested.emit(self.row_id))
        self.open_btn.hide()
        top.addWidget(self.open_btn)
        layout.addLayout(top)

        bottom = QHBoxLayout()
        output = ElidedLabel(str(task.output_md))
        output.setObjectName("subtle")
        output.setToolTip(str(task.output_md))
        bottom.addWidget(output)
        bottom.addStretch(1)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1)
        self.bar.setValue(0)
        self.bar.setFixedWidth(140)
        self.bar.setFixedHeight(10)
        self.bar.setTextVisible(False)
        bottom.addWidget(self.bar)
        layout.addLayout(bottom)

    def set_status(self, text: str) -> None:
        if self._terminal:
            return          # 已取消/完成的行不能被在途的进度文案改写
        self.status_label.setText(text)

    def _set_state(self, state: str | None) -> None:
        self.status_label.setProperty("state", state)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    def set_busy(self) -> None:
        if self._terminal:
            return          # 用户已取消，不能被迟到的 task_started 翻回"转换中"
        self.status = "转换中"
        self.status_label.setText("转换中")
        self._set_state(None)
        self.bar.setRange(0, 0)
        self.cancel_btn.hide()
        self.abandon_btn.show()

    def set_done(self, ok: bool) -> None:
        if self._terminal:
            return
        self._terminal = True
        self.status = "完成" if ok else "失败"
        self.status_label.setText(self.status)
        self._set_state("done" if ok else "failed")
        self.bar.setRange(0, 1)
        self.bar.setValue(1)
        self.cancel_btn.hide()
        self.abandon_btn.hide()
        self.open_btn.setVisible(ok)
        if not ok:
            self.bar.setProperty("failed", True)
            self.style().unpolish(self.bar)
            self.style().polish(self.bar)

    def set_cancelled(self, msg: str) -> None:
        if self._terminal:
            return
        self._terminal = True
        self.status = "已取消"
        self.status_label.setText("已取消")
        self._set_state("cancelled")
        self.setToolTip(msg)
        self.bar.setRange(0, 1)
        self.bar.setValue(0)
        self.cancel_btn.hide()
        self.abandon_btn.hide()
        self.open_btn.hide()

    def set_skipped(self, msg: str) -> None:
        """已跳过：输出早就在磁盘上，这一轮没提交、没花额度。

        与「已取消」的区别必须看得见——文件是好的，所以「打开」要给；
        进度条走满但不报失败，避免用户以为出了错。
        """
        if self._terminal:
            return
        self._terminal = True
        self.status = "已跳过"
        self.status_label.setText("已跳过")
        self._set_state("skipped")
        self.setToolTip(msg)
        self.bar.setRange(0, 1)
        self.bar.setValue(1)
        self.cancel_btn.hide()
        self.abandon_btn.hide()
        self.open_btn.show()
