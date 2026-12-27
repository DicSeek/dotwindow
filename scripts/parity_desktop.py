"""Local parity preview entry; never auto-installs, upgrades, or rewrites the old launcher."""

import argparse
import http.client
import json
import os
import secrets
import sqlite3
import sys
from pathlib import Path


def diagnostics(override=None):
    from windowbridge import __version__
    from windowbridge.api.policy import desktop_lanes
    from windowbridge.config import profile_info

    info = profile_info()
    try:
        configured = desktop_lanes(Path(info["path"]), override)
    except (OSError, sqlite3.Error, ValueError):
        configured = ()
    build_id = "source checkout"
    if getattr(sys, "frozen", False):
        import re

        try:
            raw = (
                (Path(sys.executable).parent / "build-id.txt")
                .read_text(encoding="ascii")
                .strip()
            )
            build_id = (
                raw
                if re.fullmatch(r"DotWindow-AgentPreview-[0-9a-f]{16}", raw)
                else "unverified"
            )
        except OSError:
            build_id = "unverified"
    print(
        json.dumps(
            {
                "product": "DotWindow-AgentPreview",
                "build_id": build_id,
                "base_version": __version__,
                "stage": "preview",
                "local_only": True,
                "streaming": "buffered",
                "official_route": False,
                "configured_lane": ",".join(configured) or None,
                "desktop_routing": (
                    f"single-lane {configured[0]} queue" if len(configured) == 1
                    else "multi-lane queue" if configured else "invalid configuration"
                ),
                "agent_capabilities": "explicit local allowlist; client runs tools",
                "data_dir": info["path"],
                "data_dir_source": info["source"],
                "split_data_dir_warning": info["split_detected"],
                "live_state": "not inspected",
                "signed": False,
            },
            ensure_ascii=True,
        )
    )


def smoke():
    # No profile(), DPAPI, real tokens, saved queues or live channel. All data volatile.
    for key in list(os.environ):
        if key.startswith("DOTWINDOW_") or key == "OPENAI_API_KEY":
            del os.environ[key]
    import jsonschema

    from windowbridge.api.http import start_native

    jsonschema.Draft202012Validator.check_schema({"type": "string"})
    key = secrets.token_urlsafe(36)
    from windowbridge.api.agent_turn import AgentConfig

    srv, _pending = start_native(
        0, key, codex_agent=AgentConfig(frozenset({"fixture.echo"}))
    )
    try:
        port = srv.server_address[1]
        if srv.server_address[0] != "127.0.0.1" or port == 8765:
            raise RuntimeError("isolated smoke port unavailable")
        http = http_client(port, None)
        good = http_client(port, key)
        model_ids = [item["id"] for item in good[1].get("data", [])]
        if http[0] != 401 or good[0] != 200 or "gpt-6.2-astra" not in model_ids:
            raise RuntimeError("bearer/model smoke failed")
        print(
            json.dumps(
                {
                    "smoke": "ok",
                    "address": "127.0.0.1",
                    "ephemeral_port": port,
                    "unauth": http[0],
                    "models_authenticated": good[0],
                    "transport": "offline",
                    "profile": "codex_agent",
                    "models": model_ids,
                    "dot_dispatches": 0,
                }
            )
        )
    finally:
        srv.shutdown()
        srv.server_close()


def http_client(port, key):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(
            "GET",
            "/v1/models",
            headers=({"Authorization": "Bearer " + key} if key else {}),
        )
        r = conn.getresponse()
        return r.status, json.loads(r.read(65536))
    finally:
        conn.close()


def desktop_session(parser):
    """Use the existing session only. Never initialize or replace a pairing."""
    from windowbridge.config import profile
    from windowbridge.protect import ProtectionError, unprotect

    try:
        with (profile() / "native-local-session.dpapi").open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError
        token = unprotect(raw).decode("ascii")
        if not token or not token.isprintable() or " " in token:
            raise ValueError
        return token
    except (OSError, ProtectionError, ValueError):
        parser.error(
            "Cannot read the local desktop session (native-local-session.dpapi). "
            "Use the paired Windows account or restore its backup. Run --diagnose to check the data directory."
        )


def run(argv=None):
    if not getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import multiprocessing

    multiprocessing.freeze_support()
    p = argparse.ArgumentParser(description=__doc__)
    pick = p.add_mutually_exclusive_group()
    for name in ("desktop", "project", "diagnose", "smoke", "self-test", "agent", "compat-chat"):
        pick.add_argument("--" + name, action="store_true")
    p.add_argument(
        "--api-auto-approve",
        action="store_true",
        help="No duplicate window prompt; never changes Codex policy.",
    )
    p.add_argument(
        "--full-parity",
        action="store_true",
        help="Enable DOTWINDOW_API_FULL_PARITY=1 and DOTWINDOW_API_FILES=1 on --desktop.",
    )
    p.add_argument(
        "--progressive-parts",
        action="store_true",
        help="Enable DOTWINDOW_API_PROGRESSIVE_PARTS=1 on --desktop (plain-text only).",
    )
    p.add_argument(
        "--pdf-wheel",
        default=None,
        help="Optional absolute path to a local pypdf/pypdfium2 wheel on --desktop --full-parity.",
    )
    p.add_argument(
        "--lanes",
        default=None,
        help="Override desktop API lanes for this launch only (saved desktop preference or A).",
    )
    p.add_argument(
        "--local-title-bypass",
        action="store_true",
        help="Opt-in local deterministic reply for Codex title-generation aux requests.",
    )
    args = p.parse_args(argv)
    if args.lanes is not None and not (args.desktop or args.diagnose):
        p.error("--lanes requires --desktop or --diagnose")
    if args.api_auto_approve and not (args.agent or args.compat_chat):
        p.error("choose an API mode first")
    if args.desktop:
        # Explicit local startup mode. No request header can enable client tools.
        from windowbridge import workspace
        from windowbridge.api.policy import desktop_lanes
        from windowbridge.config import profile, profile_info
        from windowbridge.project_cli import TOOLS
        for k in list(os.environ):
            if k.startswith(("DOTWINDOW_", "OPENAI_")):
                del os.environ[k]
        info = profile_info()
        print(f"[DotWindow] Data dir ({info['source']}): {info['path']}")
        if info["split_detected"]:
            print(
                f"[DotWindow] [WARN] Split chats.sqlite3 detected! direct={info['direct_path']} cached={info['cached_path']}",
                file=sys.stderr,
            )
        try:
            lane_list = ",".join(desktop_lanes(profile(), args.lanes))
        except (ValueError, OSError, sqlite3.Error) as exc:
            p.error(f"Cannot load desktop API lanes: {exc}")
        local_token = desktop_session(p)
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
        os.environ.update(
            DOTWINDOW_API_LANES=lane_list,
            DOTWINDOW_API_TIMEOUT="300",
            DOTWINDOW_API_QUEUE_TIMEOUT="900",
            DOTWINDOW_API_CODEX_AGENT="1",
            DOTWINDOW_API_CODEX_AGENT_TOOLS=TOOLS + extra_tools,
            DOTWINDOW_API_CODEX_AGENT_PARALLEL=parallel_safe,
            DOTWINDOW_API_OFFICIAL="0",
            DOTWINDOW_API_LOG_META="1",
        )
        if args.full_parity:
            os.environ["DOTWINDOW_API_FULL_PARITY"] = "1"
            os.environ["DOTWINDOW_API_FILES"] = "1"
            if args.pdf_wheel:
                os.environ["DOTWINDOW_API_PDF_WHEEL"] = args.pdf_wheel
        if args.progressive_parts:
            os.environ["DOTWINDOW_API_PROGRESSIVE_PARTS"] = "1"
        if args.local_title_bypass:
            os.environ["DOTWINDOW_API_LOCAL_TITLE_BYPASS"] = "1"
        sys.argv[1:] = ["--api", "--api-auto-approve"]
        return workspace.main(desktop_token=local_token)
    if args.project:
        from windowbridge import workspace
        from windowbridge.project_cli import TOOLS, Project
        for k in list(os.environ):
            if k.startswith(("DOTWINDOW_", "OPENAI_")):
                del os.environ[k]
        os.environ.update(DOTWINDOW_API_LANE="A", DOTWINDOW_API_TIMEOUT="300",
                          DOTWINDOW_API_CODEX_AGENT="1", DOTWINDOW_API_CODEX_AGENT_TOOLS=TOOLS,
                          DOTWINDOW_API_TRANSPORT="project_v2", DOTWINDOW_API_OFFICIAL="0")
        sys.argv[1:] = ["--api", "--api-auto-approve"]
        return workspace.main(project=Project())
    if args.smoke:
        return smoke()
    if not (args.self_test or args.agent or args.compat_chat):
        return diagnostics(args.lanes)
    from windowbridge import workspace

    if args.self_test:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        sys.argv[1:] = ["--self-test"]
        return workspace.main()

    # Only on the operator's explicit live launch; never print, copy or change a secret.
    token = os.environ.get("DOTWINDOW_API_TOKEN", "")
    if not token and args.compat_chat:
        token = desktop_session(p)
    if not token:
        p.error(
            "set a dedicated DOTWINDOW_API_TOKEN for the agent client; do not reuse the ordinary chat credential"
        )
    keep = (
        {"DOTWINDOW_API_CODEX_AGENT_TOOLS", "DOTWINDOW_API_CODEX_AGENT_PARALLEL"}
        if args.agent
        else set()
    )
    for k in list(os.environ):
        if k.startswith(("DOTWINDOW_", "OPENAI_")) and k not in keep:
            del os.environ[k]
    os.environ.update(
        DOTWINDOW_API_TOKEN=token,
        DOTWINDOW_API_LANE="A",
        DOTWINDOW_API_TIMEOUT="300",
        DOTWINDOW_API_OFFICIAL="0",
    )
    if args.agent:
        if not os.environ.get("DOTWINDOW_API_CODEX_AGENT_TOOLS", "").strip():
            p.error(
                "declare exact permitted tool paths in DOTWINDOW_API_CODEX_AGENT_TOOLS first"
            )
        # No silent fallback to chat in an incomplete developer checkout.
        from windowbridge.api import agent_turn  # noqa: F401

        os.environ["DOTWINDOW_API_CODEX_AGENT"] = "1"
    else:
        os.environ["DOTWINDOW_API_HARNESS_TEXT"] = "1"
    sys.argv[1:] = ["--api"] + (["--api-auto-approve"] if args.api_auto_approve else [])
    return workspace.main()


if __name__ == "__main__":
    run()
