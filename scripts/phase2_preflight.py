"""Offline-safe Phase 2/3 Worker deployment preflight and readiness verifier.

Never mutates live site bindings, never deploys to cloud/Cloudflare/ChatGPT Sites,
never contacts live port 8765 or external APIs, and never prints secrets/tokens.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

REQUIRED_WORKER_FLAGS = (
    "apiTextVersion",
    "replyPartsVersion",
    "replyPartial",
    "replyBatch",
    "replyBatchVersion",
    "batchVersion",
    "cancelVersion",
    "pairVersion",
)
REQUIRED_WORKER_TOOLS = (
    "bridge_take",
    "bridge_reply",
    "bridge_reply_part",
    "bridge_check_b",
)
AUTH_FILE_NAME = "DotWindow-A项目授权.txt"
AUTH_FILE_MARKERS = (
    "bridge.chat.a",
    "bridge_take",
    "bridge_reply",
    "WB_CHILD_V1",
    "PROJECT_V2",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_node(args: list[str], *, cwd: Path, timeout: int = 45) -> dict:
    node = shutil.which("node")
    if not node:
        return {
            "ok": False,
            "returncode": -1,
            "error": "node_not_found",
            "stdout": "",
            "stderr": "Node.js executable not found in PATH.",
        }
    try:
        proc = subprocess.run(
            [node, *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "returncode": -1,
            "error": "timeout",
            "stdout": (exc.stdout or "")[-2000:],
            "stderr": f"Timed out after {timeout}s",
        }
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-2000:],
    }


def check_worker_capabilities(repo_root: Path) -> dict:
    worker_path = repo_root / "site" / "worker" / "index.js"
    if not worker_path.is_file():
        return {
            "ok": False,
            "exists": False,
            "path": "site/worker/index.js",
            "sha256": None,
            "flags": {flag: False for flag in REQUIRED_WORKER_FLAGS},
            "missing_flags": list(REQUIRED_WORKER_FLAGS),
            "tools": {tool: False for tool in REQUIRED_WORKER_TOOLS},
            "missing_tools": list(REQUIRED_WORKER_TOOLS),
        }
    source = worker_path.read_text(encoding="utf-8")
    flags = {
        flag: bool(re.search(rf"\b{re.escape(flag)}\b", source))
        for flag in REQUIRED_WORKER_FLAGS
    }
    tools = {
        tool: bool(re.search(rf'["\']{re.escape(tool)}["\']', source))
        for tool in REQUIRED_WORKER_TOOLS
    }
    missing_flags = [f for f, present in flags.items() if not present]
    missing_tools = [t for t, present in tools.items() if not present]
    return {
        "ok": not missing_flags and not missing_tools,
        "exists": True,
        "path": "site/worker/index.js",
        "sha256": _sha256_file(worker_path),
        "bytes": worker_path.stat().st_size,
        "flags": flags,
        "missing_flags": missing_flags,
        "tools": tools,
        "missing_tools": missing_tools,
    }


def check_site_build(repo_root: Path) -> dict:
    site_dir = repo_root / "site"
    build_script = site_dir / "scripts" / "build.mjs"
    worker_file = site_dir / "worker" / "index.js"
    example_manifest = site_dir / "hosting.example.json"
    package_json = site_dir / "package.json"
    drizzle_dir = site_dir / "drizzle"

    missing = [
        rel
        for rel, path in (
            ("site/scripts/build.mjs", build_script),
            ("site/worker/index.js", worker_file),
            ("site/hosting.example.json", example_manifest),
            ("site/package.json", package_json),
        )
        if not path.is_file()
    ]
    migrations = sorted(p.name for p in drizzle_dir.glob("*.sql")) if drizzle_dir.is_dir() else []
    if not migrations:
        missing.append("site/drizzle/*.sql")
    if missing:
        return {
            "ok": False,
            "missing_files": missing,
            "migrations": migrations,
            "syntax_checks": {},
            "dry_run_bundle": {"ok": False, "error": "missing_source_files"},
        }

    syntax_build = _run_node(["--check", str(build_script)], cwd=repo_root)
    syntax_worker = _run_node(["--check", str(worker_file)], cwd=repo_root)

    bundle_result: dict = {"ok": False}
    try:
        manifest_data = json.loads(example_manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "missing_files": [],
            "migrations": migrations,
            "syntax_checks": {
                "build_mjs": syntax_build["ok"],
                "worker_index_js": syntax_worker["ok"],
            },
            "dry_run_bundle": {"ok": False, "error": f"invalid_example_manifest: {exc}"},
        }

    with tempfile.TemporaryDirectory(prefix="dotwindow-site-preflight-") as tmp:
        stage = Path(tmp) / "site"
        (stage / "scripts").mkdir(parents=True)
        (stage / "worker").mkdir(parents=True)
        (stage / ".openai").mkdir(parents=True)
        (stage / "drizzle").mkdir(parents=True)

        shutil.copy2(build_script, stage / "scripts" / "build.mjs")
        shutil.copy2(worker_file, stage / "worker" / "index.js")
        shutil.copy2(package_json, stage / "package.json")
        for sql_name in migrations:
            shutil.copy2(drizzle_dir / sql_name, stage / "drizzle" / sql_name)

        synthetic_manifest = dict(manifest_data)
        synthetic_manifest["project_id"] = "preflight-dry-run-fixture-0000"
        (stage / ".openai" / "hosting.json").write_text(
            json.dumps(synthetic_manifest, indent=2), encoding="utf-8"
        )

        run_res = _run_node(["scripts/build.mjs"], cwd=stage)
        built_worker = stage / "dist" / "server" / "index.js"
        built_manifest = stage / "dist" / ".openai" / "hosting.json"
        source_sha = _sha256_file(worker_file)
        built_sha = _sha256_file(built_worker) if built_worker.is_file() else None
        manifest_valid = False
        if built_manifest.is_file():
            try:
                parsed = json.loads(built_manifest.read_text(encoding="utf-8"))
                manifest_valid = (
                    parsed.get("project_id") == "preflight-dry-run-fixture-0000"
                    and parsed.get("d1") == "DB"
                    and "mcp" in (parsed.get("capabilities") or [])
                    and not parsed.get("static")
                )
            except (OSError, ValueError):
                manifest_valid = False

        bundle_ok = (
            run_res["ok"]
            and built_worker.is_file()
            and built_manifest.is_file()
            and built_sha == source_sha
            and manifest_valid
        )
        bundle_result = {
            "ok": bundle_ok,
            "returncode": run_res["returncode"],
            "worker_sha256_matches": built_sha == source_sha,
            "manifest_valid": manifest_valid,
            "stdout": run_res["stdout"].strip(),
            "stderr": run_res["stderr"].strip(),
        }

    overall = syntax_build["ok"] and syntax_worker["ok"] and bundle_result["ok"]
    return {
        "ok": overall,
        "missing_files": [],
        "migrations": migrations,
        "migration_count": len(migrations),
        "syntax_checks": {
            "build_mjs": syntax_build["ok"],
            "worker_index_js": syntax_worker["ok"],
        },
        "dry_run_bundle": bundle_result,
    }


def check_site_tests(repo_root: Path) -> dict:
    test_file = repo_root / "tests" / "site.mjs"
    if not test_file.is_file():
        return {
            "ok": False,
            "executed": False,
            "pass_groups": 0,
            "error": "tests/site.mjs not found",
        }
    res = _run_node(["tests/site.mjs"], cwd=repo_root, timeout=60)
    pass_lines = [
        line.strip()
        for line in res["stdout"].splitlines()
        if "PASS" in line
    ]
    return {
        "ok": res["ok"] and len(pass_lines) > 0,
        "executed": True,
        "returncode": res["returncode"],
        "pass_groups": len(pass_lines),
        "pass_lines": pass_lines,
        "stderr": res["stderr"].strip(),
    }


def check_channel_a_auth(repo_root: Path, workspace_root: Path) -> dict:
    candidates = [
        workspace_root / AUTH_FILE_NAME,
        repo_root / AUTH_FILE_NAME,
    ]
    found = next((p for p in candidates if p.is_file()), None)
    if found is None:
        return {
            "ok": False,
            "exists": False,
            "expected_filename": AUTH_FILE_NAME,
            "searched_dirs": [str(workspace_root), str(repo_root)],
            "markers": {m: False for m in AUTH_FILE_MARKERS},
            "missing_markers": list(AUTH_FILE_MARKERS),
        }
    text = found.read_text(encoding="utf-8", errors="replace")
    markers = {marker: (marker in text) for marker in AUTH_FILE_MARKERS}
    missing_markers = [m for m, present in markers.items() if not present]
    return {
        "ok": not missing_markers,
        "exists": True,
        "filename": found.name,
        "location": "workspace_root" if found.parent == workspace_root else "repo_root",
        "bytes": found.stat().st_size,
        "sha256_prefix": _sha256_file(found)[:16],
        "markers": markers,
        "missing_markers": missing_markers,
    }


def build_operator_checklist(
    worker_caps: dict, build_check: dict, auth_check: dict
) -> list[dict]:
    worker_sha = (worker_caps.get("sha256") or "unavailable")[:16]
    migrations = build_check.get("migrations") or []
    auth_hint = (
        f"Send contents of {AUTH_FILE_NAME} (located in {auth_check.get('location')})"
        if auth_check.get("exists")
        else f"Create or restore {AUTH_FILE_NAME} in workspace root before authorizing channel A"
    )
    return [
        {
            "step": 1,
            "phase": "live_worker_deployment",
            "title": "Deploy updated private ChatGPT Site Worker (never rotate WINDOW_WRAP)",
            "actions": [
                f"Copy site/worker/index.js (sha256:{worker_sha}...) and all {len(migrations)} SQL migrations ({', '.join(migrations) or 'site/drizzle/*.sql'}) into your private Site checkout.",
                "Verify .openai/hosting.json keeps your real private project_id, d1='DB', capabilities=['mcp'], and visibility='private/self-only'.",
                "Keep existing WINDOW_HASH and WINDOW_WRAP secrets untouched (rotating WINDOW_WRAP invalidates stored encrypted hooks/receipts).",
                "Run `node scripts/build.mjs` in the private Site checkout and deploy dist/server/index.js + dist/.openai/hosting.json.",
                "After publishing, run Setup.cmd and select 检查已部署版本 or run python -m windowbridge.worker_check. This checks capabilities without consuming a reply.",
            ],
        },
        {
            "step": 2,
            "phase": "channel_a_authorization",
            "title": "Authorize channel A in-place (keep existing binding, zero rebind)",
            "actions": [
                auth_hint,
                "Send the rule update in the existing channel A Dot conversation without unsubscribing or creating a new binding.",
                "Confirm channel A explicitly acknowledges bridge.chat.a, bridge_take, bridge_reply, bridge_reply_part, WB_CHILD_V1, and PROJECT_V2 rules.",
                "Confirm channel A stays verified (passes >= 2) and completes a single-lane smoke turn before enabling multi-lane or reply-parts flags.",
            ],
        },
        {
            "step": 3,
            "phase": "channel_b_ten_turn_validation",
            "title": "Validate channel B independently across 10 consecutive turns before A+B overlap",
            "actions": [
                "Confirm channel B is bound to a separate Dot conversation from channel A (no conversation_reused or conversation_mismatch).",
                "Confirm channel A forwards bridge.chat.b wake-up reminders ('查收窗桥 B') and channel B calls bridge_check_b() -> bridge_reply() cleanly.",
                "Run 10 consecutive single-lane turns on DOTWINDOW_API_LANE=B (0 timeouts, 0 missed pickups, stable median pickup latency).",
                "Only after 10/10 passes on B, enable DOTWINDOW_API_LANES=A,B; Scheduler multi-lane cooldown automatically shields interactive turns if B later stalls.",
            ],
        },
        {
            "step": 4,
            "phase": "l2_acceptance_signoff",
            "title": "Run offline dry-run baseline followed by operator-authorized L2 live acceptance",
            "actions": [
                "Run `.\\.venv\\Scripts\\python.exe -B -m scripts.native_l2_runner --dry-run --json` and confirm all L0/L1 offline scenarios pass.",
                "Start DotWindow with operator-approved flags (e.g. DOTWINDOW_API_FULL_PARITY=1, DOTWINDOW_API_PROGRESSIVE_PARTS=1, DOTWINDOW_API_REPLY_PARTS=1).",
                "Run `.\\.venv\\Scripts\\python.exe -B -m scripts.native_l2_runner --live --base-url http://127.0.0.1:8765/v1 --confirm-live --json` and archive the sanitized L2 receipt.",
            ],
        },
    ]


def run_preflight(
    repo_root: Path | None = None,
    workspace_root: Path | None = None,
    *,
    run_site_tests: bool = True,
) -> dict:
    resolved_repo = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[1]
    )
    resolved_workspace = (
        Path(workspace_root).resolve()
        if workspace_root is not None
        else resolved_repo.parent
    )

    worker_caps = check_worker_capabilities(resolved_repo)
    build_check = check_site_build(resolved_repo)
    site_tests = (
        check_site_tests(resolved_repo)
        if run_site_tests
        else {"ok": True, "executed": False, "skipped": True, "pass_groups": 0}
    )
    auth_check = check_channel_a_auth(resolved_repo, resolved_workspace)
    checklist = build_operator_checklist(worker_caps, build_check, auth_check)

    overall_ok = bool(
        worker_caps["ok"]
        and build_check["ok"]
        and site_tests["ok"]
        and auth_check["ok"]
    )
    return {
        "schema_version": 1,
        "kind": "phase2_worker_preflight",
        "mode": "offline_preflight",
        "live_deployment_performed": False,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "ok": overall_ok,
        "checks": {
            "site_tests": site_tests,
            "site_build": build_check,
            "worker_capabilities": worker_caps,
            "channel_a_auth_file": auth_check,
        },
        "operator_checklist": checklist,
    }


def format_human_report(receipt: dict) -> str:
    checks = receipt["checks"]
    lines = [
        "=== DotWindow Phase 2/3 Offline Preflight ===",
        f"Status: {'PASS' if receipt['ok'] else 'FAIL'} (offline only; live_deployment_performed={receipt['live_deployment_performed']})",
        "",
        f"1. Worker tests (node tests/site.mjs): {'PASS' if checks['site_tests']['ok'] else 'FAIL'}"
        + (
            f" ({checks['site_tests'].get('pass_groups', 0)} groups)"
            if checks["site_tests"].get("executed")
            else " (skipped)"
        ),
        f"2. Site build dry-run (site/scripts/build.mjs): {'PASS' if checks['site_build']['ok'] else 'FAIL'}"
        + f" (migrations={checks['site_build'].get('migration_count', 0)})",
        f"3. Worker capability flags (site/worker/index.js): {'PASS' if checks['worker_capabilities']['ok'] else 'FAIL'}",
    ]
    for flag, present in checks["worker_capabilities"]["flags"].items():
        lines.append(f"   - {flag}: {'OK' if present else 'MISSING'}")
    auth = checks["channel_a_auth_file"]
    lines.append(
        f"4. Channel A authorization file ({AUTH_FILE_NAME}): {'PASS' if auth['ok'] else 'FAIL'}"
        + (f" ({auth.get('location')}, {auth.get('bytes')} bytes)" if auth.get("exists") else " (not found)")
    )
    lines.append("")
    lines.append("=== Actionable Operator Checklist ===")
    for item in receipt["operator_checklist"]:
        lines.append(f"[{item['step']}] {item['title']}")
        for action in item["actions"]:
            lines.append(f"    - {action}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON preflight receipt.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Path to dotwindow repository root (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        default=None,
        help="Path to workspace root containing DotWindow-A项目授权.txt.",
    )
    parser.add_argument(
        "--skip-site-tests",
        action="store_true",
        help="Skip executing `node tests/site.mjs` (for isolated unit testing).",
    )
    args = parser.parse_args(argv)
    receipt = run_preflight(
        repo_root=args.repo_root,
        workspace_root=args.workspace_root,
        run_site_tests=not args.skip_site_tests,
    )
    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        print(format_human_report(receipt))
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
