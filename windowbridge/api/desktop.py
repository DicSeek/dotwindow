"""Local desktop API settings shared by the launcher and the workspace."""

import re

from ..project_cli import TOOLS
from ..protect import ProtectionError, unprotect

PORT = 8765


def read_desktop_session(folder):
    """Read an existing pairing without creating or replacing any credentials."""
    try:
        with (folder / "native-local-session.dpapi").open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError
        token = unprotect(raw).decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
            raise ValueError
        return token
    except (OSError, ProtectionError, ValueError):
        raise ValueError("无法读取本机 API 配对凭据，请使用配对时的 Windows 账户或恢复备份。") from None


def desktop_environment(
    lanes, *, full_parity=False, progressive_parts=False, pdf_wheel=None, local_title_bypass=False
):
    """Build isolated desktop settings for the selected lanes without changing the process."""
    extra_tools = (
        ",exec,wait,request_user_input_async,"
        "list_agent_models,send_message_to_user_async,clock__sleep,"
        "collaboration__list_agents,collaboration__wait_agent,"
        "collaboration__interrupt_agent,collaboration__spawn_agent,"
        "collaboration__send_message,collaboration__followup_task,"
        "web_search,mcp__cua_repl__js,mcp__cua_repl__js_reset,"
        "functions.list_agent_models,functions.send_message_to_user_async,"
        "clock.sleep,collaboration.list_agents,collaboration.wait_agent,"
        "collaboration.interrupt_agent,collaboration.spawn_agent,"
        "collaboration.send_message,collaboration.followup_task"
    )
    parallel_safe = (
        "list_agent_models,functions.list_agent_models,"
        "collaboration__list_agents,collaboration.list_agents,"
        "web_search"
    )
    env = {
        "DOTWINDOW_API_LANES": ",".join(lanes),
        "DOTWINDOW_API_TIMEOUT": "300",
        "DOTWINDOW_API_QUEUE_TIMEOUT": "900",
        "DOTWINDOW_API_CODEX_AGENT": "1",
        "DOTWINDOW_API_CODEX_AGENT_TOOLS": TOOLS + extra_tools,
        "DOTWINDOW_API_CODEX_AGENT_PARALLEL": parallel_safe,
        "DOTWINDOW_API_OFFICIAL": "0",
        "DOTWINDOW_API_LOG_META": "1",
    }
    if full_parity:
        env["DOTWINDOW_API_FULL_PARITY"] = "1"
        env["DOTWINDOW_API_FILES"] = "1"
        if pdf_wheel:
            env["DOTWINDOW_API_PDF_WHEEL"] = str(pdf_wheel)
    if progressive_parts:
        env["DOTWINDOW_API_PROGRESSIVE_PARTS"] = "1"
    if local_title_bypass:
        env["DOTWINDOW_API_LOCAL_TITLE_BYPASS"] = "1"
    return env


def open_native(window, folder, env, *, auto_approve=False, desktop_token=None, project=None):
    """Open the same authenticated service for a launcher or a local UI action."""
    from ..responses_api import start
    from .capacity import parse_dot_message_budget
    from .codex_text import enabled_flag
    from .http import parity_options_from_env
    from .official_gateway import OfficialAccess
    from .policy import Policy
    from .profiles import Profile
    from .scheduler import ScheduleError
    from .workspace_controller import NativeController

    def flag(name):
        value = env.get(name, "0")
        if value not in ("0", "1"):
            raise ValueError(f"{name} must be 0 or 1.")
        return value == "1"

    policy = Policy.from_env(env, auto_approve)
    budget = parse_dot_message_budget(env)
    parts = flag("DOTWINDOW_API_REPLY_PARTS")
    options = parity_options_from_env(env)
    token = project.token if project else desktop_token or env.get("DOTWINDOW_API_TOKEN", "")
    timeout = int(env.get("DOTWINDOW_API_TIMEOUT", "90"))
    raw_wait = env.get("DOTWINDOW_API_QUEUE_TIMEOUT", "").strip()
    wait = int(raw_wait) if raw_wait else (max(timeout, 900) if desktop_token else None)
    if project:
        journal = project.home / "journal.sqlite3"
    elif desktop_token:
        journal = folder / "desktop-agent-journal.sqlite3"
    else:
        journal = folder / "api-resources.sqlite3" if flag("DOTWINDOW_API_STORE") else None
    try:
        server, pending = start(
            PORT, token, native=True, codex_text=enabled_flag(env),
            official_access=OfficialAccess.from_env(env, token),
            lanes=policy.lanes, allowed_functions=policy.functions,
            resource_path=journal,
            files_path=folder / "api-files.sqlite3" if flag("DOTWINDOW_API_FILES") else None,
            native_timeout=timeout, queue_timeout=wait, per_owner=24 if desktop_token else 8,
            codex_functions=env.get("DOTWINDOW_API_CODEX_FUNCTIONS") == "1",
            profile=Profile.from_env(env), pdf_wheel=env.get("DOTWINDOW_API_PDF_WHEEL") or None,
            scheduler_path=folder / "api-jobs.sqlite3", **options,
        )
    except ScheduleError as exc:
        reason = {
            "scheduler_in_use": "调度库正由另一个实例使用。请先核对任务，正常退出原实例后再启动。",
            "not_scheduler_database": "调度库格式与此版本不兼容。请保留原文件，使用匹配的版本或停机备份。",
        }.get(exc.code, "无法恢复调度记录。请保留原文件并核对原任务。")
        raise ValueError(reason) from exc
    try:
        api = NativeController(
            window, pending, policy.lanes, auto_approve, policy.functions,
            parts or options["progressive_parts"], dot_message_max=budget,
            progressive_parts=options["progressive_parts"], server=server,
        )
        if env.get("DOTWINDOW_API_LOG_META") == "1":
            pending.log_agent_meta = True
            pending.log_agent_meta_path = folder / "agent-meta.log"
        if desktop_token:
            pending.desktop_priority = True
            api.continuations.ttl = max(1800, wait or 0)
        return api
    except BaseException:
        server.server_close()
        raise
