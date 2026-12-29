"""Build the source ZIP from a fixed public file list. No Git or Site access."""

import argparse
import hashlib
import io
import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = [
    ".gitattributes",
    ".github/workflows/checks.yml",
    ".gitignore",
    "CHANGELOG.md",
    "desktop.py",
    "DotWindow.cmd",
    "LICENSE",
    "README.md",
    "README.zh-CN.md",
    "SECURITY.md",
    "docs/DEVELOPMENT.md",
    "docs/EN.md",
    "docs/GUIDE.md",
    "docs/SETUP.md",
    "docs/images/chat.png",
    "docs/images/new-chat.png",
    "requirements.txt",
    "scripts/build_windows.py",
    "scripts/release.py",
    "site/drizzle/0000_probe.sql",
    "site/drizzle/0001_event_checks.sql",
    "site/drizzle/0002_window.sql",
    "site/drizzle/0003_owner.sql",
    "site/drizzle/0004_channels.sql",
    "site/drizzle/0005_pool.sql",
    "site/hosting.example.json",
    "site/package.json",
    "site/scripts/build.mjs",
    "site/worker/index.js",
    "tests/site.mjs",
    "tests/test_agents.py",
    "tests/test_assistant_center.py",
    "tests/test_api_listener.py",
    "tests/test_api_management.py",
    "tests/test_chatview.py",
    "tests/test_config.py",
    "tests/test_history.py",
    "tests/test_images.py",
    "tests/test_latency.py",
    "tests/test_workspace.py",
    "windowbridge/__init__.py",
    "windowbridge/agents.py",
    "windowbridge/assistant_center.py",
    "windowbridge/assistant_jobs.py",
    "windowbridge/channel_pool.py",
    "windowbridge/project_session.py",
    "windowbridge/project_tools.py",
    "windowbridge/children.py",
    "windowbridge/config.py",
    "windowbridge/composer.py",
    "windowbridge/chatview.py",
    "windowbridge/conversations.py",
    "windowbridge/history.py",
    "windowbridge/protect.py",
    "windowbridge/safe_regex.py",
    "windowbridge/tray.py",
    "windowbridge/workspace.py",
    "windowbridge/worker_check.py",
    "docs/ADVANCED-API.md",
    "docs/CODEX-API.md",
    "docs/CODEX-AGENT-PARITY-ACCEPTANCE.zh-CN.md",
    "docs/CODEX-AGENT-PARITY-PLAN.zh-CN.md",
    "docs/CODEX-NATIVE-TEXT.md",
    "docs/NATIVE-API-ACCEPTANCE.zh-CN.md",
    "docs/NATIVE-API-PARITY-PROGRESS.zh-CN.md",
    "docs/NATIVE-API-RESOURCES.zh-CN.md",
    "docs/NATIVE-API-SCHEDULER.zh-CN.md",
    "docs/NATIVE-API.md",
    "docs/OFFICIAL-ROUTE.zh-CN.md",
    "docs/DOT-CODEX-DESKTOP-PARITY-PLAN.zh-CN.md",
    "docs/DOT-CODEX-DESKTOP-CAPABILITY-MATRIX.zh-CN.md",
    "docs/OPENAI-NATIVE-API-PLAN.zh-CN.md",
    "docs/PDF-TEXT-PROOF.md",
    "docs/RESPONSES-API-PROPOSAL.md",
    "docs/RESPONSES-API.md",
    "docs/SDK-API.md",
    "scripts/codex_inert_mcp.py",
    "scripts/native_b01_offline.py",
    "scripts/native_bench_offline.py",
    "scripts/native_codex_probe.py",
    "scripts/native_l2_runner.py",
    "scripts/native_live_ab.py",
    "scripts/native_s01_offline.py",
    "scripts/native_soak_offline.py",
    "scripts/native_start_offline.py",
    "scripts/native_w01_native.py",
    "scripts/native_w01_node.cjs",
    "scripts/native_w01_offline.py",
    "scripts/parity_desktop.py",
    "scripts/phase2_preflight.py",
    "tests/contract/OPENAI-SNAPSHOT-LICENSE.txt",
    "tests/contract/README.md",
    "tests/contract/codex_desktop_contract.json",
    "tests/contract/generate_m0_fixture.py",
    "tests/contract/m0-openapi.json.gz",
    "tests/contract/sdk_matrix.cjs",
    "tests/contract/sdk_matrix.py",
    "tests/test_agent_lifecycle.py",
    "tests/test_codex_coding_parity.py",
    "tests/test_native_capabilities.py",
    "tests/test_native_codex_text.py",
    "tests/test_native_compat_params.py",
    "tests/test_native_contract.py",
    "tests/test_native_cursors.py",
    "tests/test_native_dispatch.py",
    "tests/test_native_files.py",
    "tests/test_native_http_parity.py",
    "tests/test_native_lifecycle.py",
    "tests/test_native_media_resources_parity.py",
    "tests/test_native_metrics.py",
    "tests/test_native_official.py",
    "tests/test_native_pdf.py",
    "tests/test_native_progressive_stream.py",
    "tests/test_native_recovery.py",
    "tests/test_native_reply_parts.py",
    "tests/test_native_resources.py",
    "tests/test_native_scheduler.py",
    "tests/test_native_scheduler_sdk_retry.py",
    "tests/test_native_tools.py",
    "tests/test_native_tools_parity.py",
    "tests/test_native_tools_sdk.py",
    "tests/test_native_ws_extensions.py",
    "tests/test_phase2_ops.py",
    "tests/test_project_cli.py",
    "tests/test_receipt_extraction.py",
    "tests/test_release.py",
    "tests/test_resume_and_title.py",
    "tests/test_retry_observability.py",
    "tests/test_capacity.py",
    "tests/test_desktop_m1.py",
    "tests/test_m3_long_tasks.py",
    "tests/test_m4_mcp_subagents.py",
    "tests/test_m5_multimodal_capabilities.py",
    "tests/test_responses_advanced.py",
    "tests/test_responses_advanced_admission.py",
    "tests/test_responses_api.py",
    "tests/test_responses_codex_fixture.py",
    "tests/test_responses_codex_profile.py",
    "tests/test_responses_images.py",
    "tests/test_responses_proposal.py",
    "tests/test_responses_schema.py",
    "tests/test_responses_schema_diagnostics.py",
    "tests/test_responses_sdk.py",
    "tests/test_responses_sdk_memory.py",
    "tests/test_shared_lane.py",
    "tests/test_send_poll_and_tray.py",
    "tests/test_single_lane_a_queue.py",
    "tests/test_taken_deadline_and_rotation.py",
    "windowbridge/api/bridge.py",
    "windowbridge/api/agent_history.py",
    "windowbridge/api/agent_turn.py",
    "windowbridge/api/capabilities.py",
    "windowbridge/api/capacity.py",
    "windowbridge/api/codex_text.py",
    "windowbridge/api/cursors.py",
    "windowbridge/api/desktop.py",
    "windowbridge/api/ext_adapters.py",
    "windowbridge/api/ext_common.py",
    "windowbridge/api/extensions.py",
    "windowbridge/api/files.py",
    "windowbridge/api/history_summary.py",
    "windowbridge/api/http.py",
    "windowbridge/api/http_request.py",
    "windowbridge/api/ledger.py",
    "windowbridge/api/lifecycle.py",
    "windowbridge/api/management.py",
    "windowbridge/api/metrics.py",
    "windowbridge/api/outbox.py",
    "windowbridge/api/official.py",
    "windowbridge/api/official_gateway.py",
    "windowbridge/api/pdf.py",
    "windowbridge/api/policy.py",
    "windowbridge/api/project_programs.py",
    "windowbridge/api/project_route.py",
    "windowbridge/api/profiles.py",
    "windowbridge/api/queue_dialog.py",
    "windowbridge/api/resources.py",
    "windowbridge/api/response_events.py",
    "windowbridge/api/runtime.py",
    "windowbridge/api/scheduler.py",
    "windowbridge/api/session_ledger.py",
    "windowbridge/api/streaming.py",
    "windowbridge/api/tool_catalog.py",
    "windowbridge/api/tools.py",
    "windowbridge/api/usage_estimate.py",
    "windowbridge/api/workspace_controller.py",
    "windowbridge/api/ws.py",
    "windowbridge/persistent.py",
    "windowbridge/project_cli.py",
    "tests/test_project_route.py",
    "windowbridge/responses_advanced.py",
    "windowbridge/responses_api.py",
    "windowbridge/responses_codex.py",
    "windowbridge/responses_codex_fixture.py",
    "windowbridge/responses_images.py",
    "windowbridge/responses_protocol.py",
    "windowbridge/responses_schema.py",
    "windowbridge/responses_sdk.py",
    "windowbridge/responses_sdk_memory.py",
]


_TEST_HOSTS = {
    "tests/test_config.py": {"a", "a.", "demo.test", "example", "fixture", "other", "sample"},
    "tests/test_latency.py": {"test"},
}
_PRIVATE = re.compile(
    r"appg(?:prj|dep)_[a-z0-9_-]{16,}|whsec_[a-z0-9+/]{24,}|[a-z]:[\\/](?:Users|Temp|codex)[\\/]"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|sk-(?:proj-)?[a-z0-9_-]{32,}"
    r"|github_pat_[a-z0-9_]{24,}|gh[pors]_[a-z0-9]{24,}",
    re.IGNORECASE,
)
_BINDING_ID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)


def check_public_text(name, text):
    """Reject deployment identities in both source manifests, without echoing them."""
    if _PRIVATE.search(text) or (name.endswith(".md") and _BINDING_ID.search(text)):
        raise ValueError(f"Check private identifiers in {name}")
    allowed = _TEST_HOSTS.get(name, ())
    for host in re.findall(r"([a-z0-9.-]{1,254})\.chatgpt\.site\b", text, re.IGNORECASE | re.ASCII):
        if host.lower() not in allowed:
            raise ValueError(f"Check private Site address in {name}")


def source_bytes(name, data):
    """Check text shared by both builds and normalize checkout line endings."""
    if name.endswith((".png", ".gz")):
        return data
    check_public_text(name, data.decode("utf-8"))
    data = data.replace(b"\r\n", b"\n")
    return data.replace(b"\n", b"\r\n") if name.endswith(".cmd") else data


def collect():
    if len(PUBLIC) != len({n.casefold() for n in PUBLIC}):
        raise ValueError("Duplicate Windows source path")
    missing = {p.relative_to(ROOT).as_posix() for p in (ROOT / "windowbridge").rglob("*.py")} - set(PUBLIC)
    if missing:
        raise ValueError(f"Unlisted runtime modules: {sorted(missing)}")
    files = {}
    for name in PUBLIC:
        path = ROOT / name
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            raise ValueError(f"Missing or redirected source file: {name}")
        data = source_bytes(name, path.read_bytes())
        if path.suffix == ".md":
            text = data.decode("utf-8")
            for target in re.findall(r"\]\(([^)]+)\)", text):
                if target.startswith(("https://", "#")):
                    continue
                rel = (path.parent / target.split("#", 1)[0]).resolve().relative_to(ROOT).as_posix()
                if rel not in PUBLIC and not any(n.startswith(rel + "/") for n in PUBLIC):
                    raise ValueError(f"Broken link in {name}: {target}")
        files[name] = data
    version = json.loads(files["site/package.json"])["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Invalid version")
    for name in (
        "windowbridge/__init__.py",
        "README.md",
        "CHANGELOG.md",
        "site/worker/index.js",
    ):
        if version.encode() not in files[name]:
            raise ValueError(f"Check version in {name}")
    if (
        json.loads(files["site/hosting.example.json"])["project_id"]
        != "REPLACE_WITH_YOUR_SITE_ID"
    ):
        raise ValueError("The public hosting template must not identify a Site")
    return version, files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="validate the ZIP in memory"
    )
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    options = parser.parse_args()
    version, files = collect()
    folder = f"DotWindow-v{version}"
    buf = io.BytesIO()
    with ZipFile(buf, "w") as archive:
        for name, data in sorted(files.items()):
            meta = ZipInfo(f"{folder}/{name}", (2000, 1, 1, 0, 0, 0))
            meta.create_system = 3
            meta.external_attr = 0o100644 << 16
            archive.writestr(meta, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    with ZipFile(buf) as archive:
        if archive.testzip() or len(archive.namelist()) != len(PUBLIC):
            raise ValueError("Archive verification failed")
        for name, data in files.items():
            if archive.read(f"{folder}/{name}") != data:
                raise ValueError(f"Archive mismatch: {name}")
    payload = buf.getvalue()
    filename = folder + "-source-MIT.zip"
    checksum = hashlib.sha256(payload).hexdigest() + "  " + filename
    if not options.check:
        options.out.mkdir(parents=True, exist_ok=True)
        (options.out / filename).write_bytes(payload)
        (options.out / (filename + ".sha256")).write_text(
            checksum + "\n", "ascii", newline="\n"
        )
    print(f"Verified {len(files)} public files")
    print(checksum)


if __name__ == "__main__":
    main()
