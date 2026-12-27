"""Windows portable entry point. Reuse the existing Windows user profile."""

import hashlib
import multiprocessing
import os
from pathlib import Path
import sys
from concurrent.futures import Future
from threading import Thread

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QVBoxLayout,
)

from windowbridge import __version__, config, workspace
from windowbridge.worker_check import check_worker


class Pairing(QDialog):
    def __init__(self, folder):
        super().__init__()
        self.folder = folder
        self.setWindowTitle(f"窗桥 · DotWindow {__version__}   |   私人站点配置")
        self.setMinimumWidth(540)
        self.resize(620, 395)
        self.setStyleSheet("""
            QDialog {background:#f9fbfd}
            QWidget {font:10pt 'Microsoft YaHei UI'; color:#162940}
            QLabel#title {font:600 17pt 'Microsoft YaHei UI'}
            QLabel#description {color:#43596e}
            QLineEdit, QPushButton {background:white; border:1px solid #c7d3e0;
                border-radius:7px; padding:10px}
            QLineEdit:focus, QPushButton:focus {border-color:#245ac9}
            QPushButton:hover {background:#eff4ff}
            QPushButton:disabled {background:#eef2f6; color:#586e88}
            QPushButton[primary="true"] {background:#2057bf; color:white; border-color:#2057bf}
            QPushButton[primary="true"]:hover {background:#16479f}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 28)
        layout.setSpacing(12)
        self.title = QLabel("连接自己的 Dot")
        self.title.setObjectName("title")
        self.description = QLabel("请先按离线指南创建仅自己可见的站点，再填写站点地址和服务凭据。")
        self.description.setObjectName("description")
        self.description.setWordWrap(True)
        self.host = QLineEdit()
        self.host.setAccessibleName("私人站点根地址")
        self.host.setPlaceholderText("https://….chatgpt.site")
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.Password)
        self.token.setAccessibleName("站点服务凭据")
        self.token.setPlaceholderText("仅填写凭据本身，去掉 Bearer 前缀")
        self.save = QPushButton("加密保存并生成配对摘要")
        self.save.setProperty("primary", True)
        self.save.clicked.connect(self.submit)
        self.form = (QLabel("私人站点根地址"), self.host, QLabel("站点服务凭据"), self.token, self.save)
        self.digest = QLineEdit()
        self.digest.setReadOnly(True)
        self.digest.setAccessibleName("WINDOW_HASH 配对摘要")
        self.digest.setStyleSheet("font:10pt Consolas")
        self.copy = QPushButton("复制配对摘要")
        self.copy.clicked.connect(self.copy_digest)
        self.open_client = QPushButton("打开窗桥")
        self.open_client.setProperty("primary", True)
        self.open_client.clicked.connect(self.accept)
        self.check = QPushButton("检查已部署版本")
        self.check.clicked.connect(self.check_site)
        self.check_timer = QTimer(self)
        self.check_timer.timeout.connect(self.finish_check)
        self.check_result = None
        self.status = QLabel("凭据仅保存在本机，由当前 Windows 用户加密保护。")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        guide = QPushButton("打开离线指南")
        guide.clicked.connect(self.open_guide)
        for widget in (self.title, self.description, *self.form, self.digest, self.copy, self.status):
            layout.addWidget(widget)
        layout.addStretch()
        actions = QHBoxLayout()
        actions.addWidget(guide)
        actions.addStretch()
        actions.addWidget(self.check)
        actions.addWidget(self.open_client)
        layout.addLayout(actions)
        self.paired_controls = (self.digest, self.copy, self.check, self.open_client)
        for widget in self.paired_controls:
            widget.hide()
        if config.settings().exists():
            try:
                host, _, key = config.load_site()
                self.paired(host, hashlib.sha256(key.encode()).hexdigest())
            except Exception:
                for widget in self.form:
                    widget.hide()
                self.title.setText("无法读取原有配对")
                self.description.setText("请使用最初配对的 Windows 用户打开，或从备份恢复配置。")
                self.status.setText("已保留现有配置。请勿删除或覆盖原文件。")
                self.resize(self.width(), 235)

    def open_guide(self):
        try:
            os.startfile(self.folder / "Start.html")
        except OSError:
            self.status.setText("无法打开指南，请确认已完整解压，并手动打开 Start.html。")

    def paired(self, host, digest):
        self.token.clear()
        for widget in self.form:
            widget.hide()
        self.title.setText("已保存本机配对")
        self.description.setText(f"站点地址为 https://{host}。首次配对请将下方摘要填入站点的 WINDOW_HASH。")
        self.digest.setText(digest)
        self.digest.setCursorPosition(0)
        self.status.setText("完成指南中的站点配置后可检查部署版本。检查只读取版本和能力，不发送消息。")
        for widget in self.paired_controls:
            widget.show()
        self.open_client.setDefault(True)
        self.resize(self.width(), 345)

    def copy_digest(self):
        QApplication.clipboard().setText(self.digest.text())
        self.status.setText("已复制 WINDOW_HASH 配对摘要。")

    def submit(self):
        try:
            host = config.site_host(self.host.text())
            token = config.check_token(self.token.text())
        except ValueError:
            self.status.setText("请核对站点根地址，并填写不含空格的站点服务凭据。")
            return
        answer = QMessageBox.question(
            self, "核对站点", f"确认这是你自己的私人站点？\nhttps://{host}",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            self.paired(host, config.install(host, token))
        except FileExistsError:
            self.status.setText("已有配对配置，请重新打开配置窗口查看摘要。")
        except Exception:
            self.status.setText("保存失败。请检查当前 Windows 用户的文件权限和磁盘空间。")

    def check_site(self):
        if self.check_result is not None:
            return
        self.check.setEnabled(False)
        self.status.setText("正在核对私人站点版本…")
        future = self.check_result = Future()

        def check():
            future.set_result(check_worker())

        Thread(target=check, daemon=True).start()
        self.check_timer.start(100)

    def finish_check(self):
        if self.check_result is None or not self.check_result.done():
            return
        self.check_timer.stop()
        self.status.setText(self.check_result.result()[1])
        self.check_result = None
        self.check.setEnabled(True)


def main():
    multiprocessing.freeze_support()
    if sys.argv[1:] == ["--self-test"]:
        return workspace.main()
    if sys.argv[1:] == ["--setup"] or not config.settings().exists():
        app = QApplication.instance() or QApplication(sys.argv)
        app.setStyle("Fusion")
        frozen = getattr(sys, "frozen", False)
        dialog = Pairing(Path(sys.executable if frozen else __file__).resolve().parent)
        if dialog.exec():
            if frozen:
                os.startfile(sys.executable)
            else:
                import subprocess

                subprocess.Popen([sys.executable, "-B", "-m", "windowbridge.workspace"], cwd=dialog.folder)
        return
    return workspace.main()


if __name__ == "__main__":
    main()
