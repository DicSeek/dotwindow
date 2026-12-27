"""Interactive, project-scoped Windows launcher for the unmodified Codex CLI."""
import hashlib
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from .config import profile
from .protect import protect, unprotect

EFFORTS = ("low", "medium", "high", "xhigh")
MODES = ("read-only", "workspace-write")
TOOLS = "functions.exec,functions.wait,functions.request_user_input_async,functions.apply_patch,functions.exec_command,functions.write_stdin,exec_command,write_stdin,apply_patch"


def locate():
    # Never pick a codex.exe dropped in the selected project or working directory.
    local = Path(os.environ["LOCALAPPDATA"]) / "OpenAI" / "Codex" / "bin"
    installed = list(local.glob("*/codex.exe"))
    if installed:
        return max(installed, key=lambda p: p.stat().st_mtime_ns).resolve()
    for entry in os.get_exec_path():
        if Path(entry).is_absolute() and Path(entry).resolve() != Path.cwd():
            hit = shutil.which("codex.exe", path=entry)
            if hit and Path(hit).is_absolute() and Path(hit).resolve().parent == Path(entry).resolve():
                return Path(hit).resolve()
    raise FileNotFoundError("未找到原版 codex.exe，请先安装 Codex CLI。")


def project_home(root, project, mode, effort):
    if mode not in MODES or effort not in EFFORTS:
        raise ValueError("无效的权限或推理设置")
    project = project.resolve(strict=True)
    if not project.is_dir() or project == project.parent or root.resolve().is_relative_to(project) or project.is_relative_to(root.resolve()):
        raise ValueError("请选择单独的项目目录，不能包含窗桥配置目录。")
    key = hashlib.sha256(os.path.normcase(str(project)).encode()).hexdigest()
    return root / "agent-projects" / key / mode / effort


def credential(home):
    home.mkdir(parents=True, exist_ok=True)
    path = home / "local.dpapi"
    if not path.exists():
        blob = protect(secrets.token_urlsafe(36).encode("ascii"))
        with path.open("xb") as f:
            f.write(blob)
    token = unprotect(path.read_bytes()).decode("ascii")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{48}", token):
        raise ValueError("项目令牌无效，已停止启动。")
    return token


def command(exe, home, project, mode, effort, token, resume=False, port=8765):
    if mode not in MODES or effort not in EFFORTS:
        raise ValueError("invalid project profile")
    client = home / "client"
    client.mkdir(parents=True, exist_ok=True)
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith(
        ("CODEX_", "OPENAI_", "DOTWINDOW_", "_PYI_", "PYTHON", "ANTHROPIC_"))}
    env.update(CODEX_HOME=str(client), DW_PROJECT_SESSION=token, NO_PROXY="127.0.0.1,localhost")
    overrides = [
        'model_provider="windowbridge"',
        'model_providers.windowbridge.name="DotWindow A"',
        f'model_providers.windowbridge.base_url="http://127.0.0.1:{port}/v1"',
        'model_providers.windowbridge.env_key="DW_PROJECT_SESSION"',
        'model_providers.windowbridge.wire_api="responses"',
        'model_providers.windowbridge.request_max_retries=0',
        'model_providers.windowbridge.stream_max_retries=0',
        'model_providers.windowbridge.stream_idle_timeout_ms=360000',
        'shell_environment_policy.exclude=["DW_PROJECT_SESSION"]',
        f'model_reasoning_effort="{effort}"',
        'analytics.enabled=false', 'feedback.enabled=false', 'check_for_update_on_startup=false',
        'windows.sandbox="elevated"',
    ]
    args = [str(exe)]
    for value in overrides:
        args.extend(["-c", value])
    args.extend(["-C", str(project), "-m", "gpt-6.2-astra", "-s", mode, "-a", "on-request"])
    if resume:
        args.append("resume")
    return args, env


class Project:
    process = None

    def setup(self):
        from PySide6.QtWidgets import (
            QCheckBox,
            QComboBox,
            QDialog,
            QFileDialog,
            QFormLayout,
            QLabel,
            QMessageBox,
            QPushButton,
        )
        try:
            self.exe = locate()
        except OSError as exc:
            QMessageBox.warning(None, "Codex", str(exc))
            return False
        dialog = QDialog()
        dialog.setWindowTitle("窗桥开发助手  ·  GPT-6.2 Astra")
        dialog.setFixedWidth(550)
        dialog.setStyleSheet("""
            QDialog { background:white; }
            QLabel#title { font-size:20px; font-weight:600; color:#18304f; }
            QLabel#note { font-size:13px; color:#455776; padding:10px; background:#eff5fe; border-radius:8px; }
            QPushButton { padding:10px; background:#f1f4f8; color:#2059ad; }
            QPushButton:hover { background:#dfebfc; }
            QPushButton#launch { background:#2266d5; color:white; text-align:center; font-weight:600; }
            QPushButton#launch:hover { background:#1857b9; }
            QPushButton#launch:disabled { background:#dfe6f0; color:#52637c; }
        """)
        form = QFormLayout(dialog)
        form.setContentsMargins(24, 24, 24, 24)
        form.setSpacing(16)
        heading = QLabel("通道 A   /   本机 Codex CLI")
        heading.setObjectName("title")
        form.addRow(heading)
        folder = QPushButton("选择项目文件夹…")
        form.addRow("工作目录", folder)
        def choose():
            path = QFileDialog.getExistingDirectory(dialog, "选择可信项目")
            if path:
                self.project = Path(path).resolve()
                folder.setText(str(self.project) if len(path) < 42 else "…" + str(self.project)[-40:])
                folder.setToolTip(str(self.project))
                launch.setEnabled(True)
        folder.clicked.connect(choose)
        modes = QComboBox()
        modes.addItems(["只读检查", "允许修改工作区"])
        form.addRow("执行权限", modes)
        efforts = QComboBox()
        efforts.addItems(EFFORTS)
        efforts.setCurrentIndex(1)
        form.addRow("推理强度", efforts)
        resume = QCheckBox("从本项目同权限、同强度的历史会话中选择")
        form.addRow(resume)
        notice = QLabel("启动后，你在终端发送的任务、项目上下文和工具结果会经 A 传给模型。"
                        "请仅选择可信项目，避免包含密钥。窗桥不重复审批，Codex 保留自身权限检查。"
                        "会话保存在本机，退出前请先结束终端任务。")
        notice.setObjectName("note")
        notice.setWordWrap(True)
        form.addRow(notice)
        launch = QPushButton("启动 Codex")
        launch.setObjectName("launch")
        launch.setEnabled(False)
        launch.clicked.connect(dialog.accept)
        form.addRow(launch)
        if not dialog.exec():
            return False
        self.mode = MODES[modes.currentIndex()]
        self.effort = efforts.currentText()
        self.resume = resume.isChecked()
        try:
            self.home = project_home(profile(), self.project, self.mode, self.effort)
            self.token = credential(self.home)
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(None, "启动失败", str(exc))
            return False
        return True

    def attach(self, window):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QMessageBox
        self.window = window
        window.project_cli = self
        self.title = f"窗桥  ·  {self.project.name}  /  {self.mode}  /  {self.effort}"
        window.setWindowTitle(self.title + "  ·  等待通道 A")
        self.timer = QTimer(window)
        def ready():
            if self.available():
                self.timer.stop()
                self.open(self.resume)
        self.timer.timeout.connect(ready)
        self.timer.start(400)
        def timeout():
            if self.timer.isActive():
                self.timer.stop()
                QMessageBox.information(window, "等待通道 A", "A 尚未就绪。请检查绑定和在途消息，空闲后点右上角 … 打开 Codex。")
        QTimer.singleShot(30000, window, timeout)

    def available(self):
        w = self.window
        return (w.native_api.enabled and w.native_api.verified("A") and not w.native_api.is_held("A")
                and w.available("A", native=True) and
                w.states["A"].get("sessionBound") is True and not w.native_api.paused)

    def open(self, resume=False):
        from PySide6.QtWidgets import QMessageBox
        self.timer.stop()
        if self.process and self.process.poll() is None:
            QMessageBox.information(self.window, "Codex", "项目终端已打开。请先退出当前终端会话。")
            return
        if not self.available():
            QMessageBox.information(self.window, "Codex", "请等待 A 验证、绑定且空闲，确认 API 已开启并接单。")
            return
        try:
            args, env = command(self.exe, self.home, self.project, self.mode, self.effort, self.token, resume)
            if getattr(sys, "frozen", False):
                import ctypes
                ctypes.windll.kernel32.SetDllDirectoryW(None)
            try:
                self.process = subprocess.Popen(args, cwd=self.project, env=env,
                    creationflags=subprocess.CREATE_NEW_CONSOLE)
            finally:
                if getattr(sys, "frozen", False):
                    ctypes.windll.kernel32.SetDllDirectoryW(sys._MEIPASS)
            self.window.setWindowTitle(self.title + "  ·  A 自动转发")
            check_startup(self.window, self.process)
        except OSError as exc:
            QMessageBox.warning(self.window, "Codex 启动失败", str(exc))


def check_startup(window, process):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox
    def check():
        if process.poll() not in (None, 0):
            QMessageBox.warning(window, "Codex 已退出", f"退出码 {process.returncode}。请检查 CLI 和沙箱配置，或从 … 新建会话。")
    QTimer.singleShot(3000, window, check)
