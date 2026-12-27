"""Build and smoke-test a *new* local parity preview; never install, switch, or deploy it."""

import argparse
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

if __package__:
    from .release import PUBLIC, source_bytes
else:
    from release import PUBLIC, source_bytes

ROOT = Path(__file__).resolve().parents[1]
# Require every preview-only input. Shared modules are listed once in release.PUBLIC.
EXTRA = [
    "scripts/build_codex_parity.py",
    "scripts/build_native_bundle.py",
    "scripts/codex_contract_snapshot.py",
    "scripts/codex_m4_mcp_isolation_probe.py",
    "scripts/codex_parity_live_nonce.py",
    "scripts/codex_parity_mcp.py",
    "scripts/codex_parity_probe.py",
    "scripts/codex_parity_score.py",
    "scripts/codex_project_v2_probe.py",
    "scripts/parity_official_fixture.py",
    "scripts/parity_repair_fixture.py",
    "scripts/parity_rollback_manifest.json",
    "tests/test_codex_parity_catalog.py",
    "tests/test_codex_parity_events.py",
    "tests/test_codex_parity_fixture_guards.py",
    "tests/test_codex_parity_history.py",
    "tests/test_codex_parity_http.py",
    "tests/test_codex_parity_project.py",
    "tests/test_codex_parity_reliability.py",
    "tests/test_codex_parity_score.py",
    "tests/test_parity_live_repair.py",
    "tests/test_native_bundle.py",
]
PDF_FILES = [
    "_asyncio.pyd",
    "_bz2.pyd",
    "_ctypes_test.pyd",
    "_ctypes.pyd",
    "_decimal.pyd",
    "_elementtree.pyd",
    "_hashlib.pyd",
    "_lzma.pyd",
    "_multiprocessing.pyd",
    "_overlapped.pyd",
    "_queue.pyd",
    "_socket.pyd",
    "_sqlite3.pyd",
    "_ssl.pyd",
    "_uuid.pyd",
    "_wmi.pyd",
    "_zoneinfo.pyd",
    "libcrypto-3.dll",
    "libffi-8.dll",
    "libssl-3.dll",
    "LICENSE.txt",
    "pyexpat.pyd",
    "pypdf-7.4.2-py3-none-any.whl",
    "pypdfium2-5.15.2-py3-none-win_amd64.whl",
    "python.exe",
    "python3.dll",
    "python313._pth",
    "python313.dll",
    "python313.zip",
    "select.pyd",
    "sqlite3.dll",
    "unicodedata.pyd",
    "vcruntime140_1.dll",
    "vcruntime140.dll",
    "zlib1.dll",
]
NOTICES = ["Apache-2.0.txt", "GPL-3.0-only.txt", "LGPL-3.0-only.txt", "python.txt"]
INPUT_HASHES = {
    "pdf-runtime": "329d5e6340492c8a6b42e6f6dfb5823e541bccfe2cccfe13ba8f98921c945ef9",
    "notices": "3cf64c920be0698b4910eef15ce41b0a453d75ce08d4dc54efebac351dae7ecf",
}
V4 = (
    ROOT.parent
    / "releases"
    / "Native-API-Harness-20261221"
    / "portable-v4"
    / "DotWindow"
)
KEY = re.compile(
    rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|(?:sk-(?:proj-)?|whsec_|appgprj_)[A-Za-z0-9_-]{32,}"
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest_files(data):
    return sha("".join(f"{n} {sha(b)}\n" for n, b in sorted(data.items())).encode())


def safe(base, rel):
    if any(part in (".", "..") for part in Path(rel).parts) or Path(rel).is_absolute():
        raise ValueError("invalid asset name")
    p = base / rel
    if not p.is_file() or p.resolve() != p.absolute() or p.is_symlink():
        raise ValueError(f"missing/redirected asset: {rel}")
    if (
        os.name == "nt"
        and p.stat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"redirected asset: {rel}")
    return p.read_bytes()


def sources():
    names = set(PUBLIC) | set(EXTRA)
    for p in (ROOT / "windowbridge").rglob("*.py"):
        if p.relative_to(ROOT).as_posix() not in names:
            raise ValueError(f"runtime not in approved manifest: {p.name}")
    data = {n: source_bytes(n, safe(ROOT, n)) for n in sorted(names)}
    for n, val in data.items():
        if n.endswith(
            (".py", ".js", ".mjs", ".md", ".json", ".cmd", ".txt")
        ) and KEY.search(val):
            raise ValueError(f"potential private credential in {n}; refusing build")
    return data


def archive(name, files):
    output = io.BytesIO()
    with ZipFile(output, "w") as z:
        for path, data in sorted(files.items()):
            i = ZipInfo(name + "/" + path, (2000, 1, 1, 0, 0, 0))
            i.create_system = 3
            i.external_attr = 0o100644 << 16
            z.writestr(i, data, compress_type=ZIP_DEFLATED, compresslevel=6)
    return output.getvalue()


def write_new(p, content):
    p.parent.mkdir(exist_ok=True, parents=True)
    with p.open("xb") as dst:
        dst.write(content)


def stage(data, dest):
    for n, val in data.items():
        write_new(dest / n, val)


def static_runtime(dest, baseline, data):
    for sub, names in (("pdf-runtime", PDF_FILES), ("notices", NOTICES)):
        copied = {n: safe(baseline / sub, n) for n in names}
        if digest_files(copied) != INPUT_HASHES[sub]:
            raise ValueError(
                "baseline " + sub + " differs from pinned, locally inspected v4 inputs"
            )
        stage(copied, dest / sub)
    write_new(dest / "pdf-runtime/pdf.py", data["windowbridge/api/pdf.py"])
    write_new(
        dest / "notices/README.txt",
        (
            b"DotWindow parity preview: unsigned local test build, MIT (see LICENSE). "
            b"Unmodified Qt/PySide/Shiboken 6.12.1 dynamic libraries can be replaced for debugging. "
            b"Sources: https://download.qt.io/archive/qt/6.12/6.12.1/submodules/ and "
            b"https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.1-src/. "
            b"CPython / LGPL / GPL / Apache license text enclosed. Optional PDF wheels include vendor notices.\n"
        ),
    )
    # Runtime dependencies' published notices only; never copy a package cache or personal config.
    from importlib.metadata import distribution

    for dep in (
        "jsonschema",
        "jsonschema-specifications",
        "referencing",
        "attrs",
        "rpds-py",
        "PyInstaller",
    ):
        d = distribution(dep)
        for f in d.files or ():
            if ".dist-info/" not in str(f) or not any(
                w in f.name.upper() for w in ("LICENSE", "COPYING", "NOTICE")
            ):
                continue
            q = Path(d.locate_file(f)).resolve(strict=True)
            write_new(dest / "notices" / dep / f.name, q.read_bytes())


def rollback_bundle(dest, v4, manifest, temporary):
    baseline = v4.parents[1]
    members = {}
    for name, expected in sorted(json.loads(manifest).items()):
        val = safe(baseline, name)
        if sha(val) != expected:
            raise ValueError("rollback baseline changed: " + name)
        members[name] = val
    for sub, names in (("pdf-runtime", PDF_FILES), ("notices", NOTICES)):
        assets = {n: safe(v4 / sub, n) for n in names}
        if digest_files(assets) != INPUT_HASHES[sub]:
            raise ValueError("rollback vendor inputs changed")
        members.update(
            {"portable-v4/DotWindow/" + sub + "/" + n: val for n, val in assets.items()}
        )
    prefix = "DotWindow-Rollback-Portable-v4"
    members["READ-FIRST.zh-CN.txt"] = (
        "本包是旧版程序和启动器的校验副本，不含用户数据。优先保留原启动器。\n"
        "不要在现有 8765 服务有进行中消息、未完成工具、未确认回执或未知写入时切换。\n"
        "仅在已正常关闭预览且上述事项核对完后，从本目录手动运行 py -3.13 -I -B start_harness.py。\n"
        "这会启动旧版 A 聊天模式，复用 Windows 当前用户已有的本机凭据及原窗桥免审批设置。\n"
        "不要重发结果不明的操作。未授权或无旧凭据时不应启动。\n"
    ).encode()
    file = dest / "rollback-v4.zip"
    write_new(file, archive(prefix, members))
    with ZipFile(file) as z:
        if z.testzip() or set(z.namelist()) != {prefix + "/" + k for k in members}:
            raise ValueError("invalid rollback archive")
        for n, v in members.items():
            if z.read(prefix + "/" + n) != v:
                raise ValueError("archive rollback mismatch")
        clean = temporary / "previous-unpack"
        z.extractall(clean)
    check = invoke(
        clean / prefix / "portable-v4/DotWindow/DotWindow.exe", "--self-test", clean
    )
    return sha(file.read_bytes()), len(members), check


def invoke(exe, switch, cwd):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("DOTWINDOW_", "OPENAI_", "PYTHON", "QT_"))
    }
    env["QT_QPA_PLATFORM"] = "offscreen"
    p = subprocess.run(
        [str(exe), switch], cwd=cwd, env=env, capture_output=True, timeout=60, check=False
    )
    if p.returncode:
        # emit failure class only; do not copy inherited machine/profile data into release evidence
        raise RuntimeError(
            f"clean package {switch} failed (exit {p.returncode}): "
            + p.stderr.decode(errors="replace")[-400:]
        )
    if switch == "--smoke":
        result = json.loads(p.stdout)
        if (
            result.get("smoke"),
            result.get("unauth"),
            result.get("models_authenticated"),
            result.get("dot_dispatches"),
        ) != ("ok", 401, 200, 0):
            raise RuntimeError("unexpected loopback evidence")
        return result
    return {"exit": p.returncode}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, help="new artifacts under this directory")
    ap.add_argument(
        "--windows",
        action="store_true",
        help="freeze installed pinned environment; no dependency downloads",
    )
    ap.add_argument(
        "--v4-runtime",
        type=Path,
        default=V4,
        help="immutable v4 vendor input; never modified",
    )
    args = ap.parse_args()
    data = sources()
    release = "DotWindow-AgentPreview-" + digest_files(data)[:16]
    if args.out is None:
        print(json.dumps({"source_files": len(data), "build_id": release, "writes": 0}))
        return
    out = args.out.resolve()
    if out == V4.resolve() or V4.resolve() in out.parents:
        raise ValueError("never write to the existing portable release")
    dest = out / release
    dest.mkdir(parents=True, exist_ok=False)
    write_new(dest / "INCOMPLETE", b"Not yet verified. Do not use.\n")
    src = archive(release, data)
    write_new(dest / "source.zip", src)
    evidence = {
        "product": release,
        "source_sha256": sha(src),
        "source_files": len(data),
        "switched": False,
    }
    if args.windows:
        from importlib.metadata import version

        if os.name != "nt" or sys.version_info[:2] != (3, 13):
            raise RuntimeError("Windows CPython 3.13 required")
        pins = {
            "pyinstaller": "6.22.3",
            "pyinstaller-hooks-contrib": "2026.11",
            "PySide6-Essentials": "6.12.1",
            "jsonschema": "4.25.1",
            "shiboken6": "6.12.1",
        }
        if any(version(k) != v for k, v in pins.items()):
            raise RuntimeError("build environment differs from pins")
        with tempfile.TemporaryDirectory(prefix="dw-parity-freeze-") as tmp:
            tmp = Path(tmp)
            staging = tmp / "sources"
            stage(data, staging)
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("DOTWINDOW_", "OPENAI_", "PYTHON"))
            }
            env["PYINSTALLER_CONFIG_DIR"] = str(tmp / "cache")
            cmd = [
                sys.executable,
                "-I",
                "-m",
                "PyInstaller",
                "--noupx",
                "--onedir",
                "--console",
                "--name",
                "DotWindow-AgentPreview",
                "--paths",
                str(staging),
                "--workpath",
                str(tmp / "work"),
                "--distpath",
                str(tmp / "dist"),
                "--specpath",
                str(tmp),
                "--log-level",
                "WARN",
            ]
            for file in sorted(data):
                if (
                    file.startswith("windowbridge/")
                    and file.endswith(".py")
                    and not file.endswith("/__init__.py")
                ):
                    cmd.extend(("--hidden-import", file[:-3].replace("/", ".")))
            subprocess.run(
                cmd + [str(staging / "scripts/parity_desktop.py")],
                cwd=staging,
                env=env,
                check=True,
                timeout=900,
            )
            portable = tmp / "dist" / "DotWindow-AgentPreview"
            static_runtime(portable, args.v4_runtime.resolve(), data)
            for n in (
                "LICENSE",
                "docs/CODEX-AGENT-PARITY-ACCEPTANCE.zh-CN.md",
                "docs/NATIVE-API-SCHEDULER.zh-CN.md",
            ):
                write_new(portable / n, data[n])
            write_new(portable / "build-id.txt", (release + "\n").encode())
            runnables = {
                "00-Codex-Desktop": "--desktop",
                "05-CLI-Project": "--project",
                "01-Diagnostics": "--diagnose",
                "02-Offline-Smoke": "--smoke",
                "03-Agent-Manual": "--agent",
                "04-Compat-Chat": "--compat-chat",
            }
            for name, flag in runnables.items():
                write_new(
                    portable / (name + ".cmd"),
                    (
                        '@echo off\r\nsetlocal\r\n"%~dp0DotWindow-AgentPreview.exe" '
                        + flag
                        + '\r\nset "rc=%errorlevel%"\r\npause\r\nexit /b %rc%\r\n'
                    ).encode("ascii"),
                )
            binary = {}
            for f in portable.rglob("*"):
                if f.is_file():
                    rel = f.relative_to(portable).as_posix()
                    if f.suffix.lower() in {
                        ".dpapi",
                        ".sqlite",
                        ".sqlite3",
                        ".db",
                        ".log",
                        ".env",
                        ".key",
                        ".pfx",
                    }:
                        raise ValueError("forbidden release file")
                    binary[rel] = safe(portable, rel)
            packed = archive(release, binary)
            write_new(dest / "windows-x64.zip", packed)
            # Re-open the written ZIP; members must be identical to the validated package before extraction.
            with ZipFile(dest / "windows-x64.zip") as z:
                if z.testzip() or set(z.namelist()) != {
                    release + "/" + k for k in binary
                }:
                    raise ValueError("invalid archive")
                for n, b in binary.items():
                    if z.read(release + "/" + n) != b:
                        raise ValueError("archive verification mismatch")
                extract = tmp / "fresh-unpack"
                z.extractall(extract)
            exe = extract / release / "DotWindow-AgentPreview.exe"
            evidence.update(
                windows_sha256=sha(packed),
                runtime_files=len(binary),
                build_dependencies=pins,
                python=sys.version.split()[0],
                clean_ui=invoke(exe, "--self-test", tmp),
                clean_http=invoke(exe, "--smoke", tmp),
                real_dot_tested=False,
            )
            digest, count, check = rollback_bundle(
                dest,
                args.v4_runtime.resolve(),
                data["scripts/parity_rollback_manifest.json"],
                tmp,
            )
            evidence.update(
                rollback_sha256=digest, rollback_files=count, rollback_offline_ui=check
            )
    write_new(
        dest / "evidence.json",
        json.dumps(evidence, indent=2, sort_keys=True).encode() + b"\n",
    )
    (dest / "INCOMPLETE").unlink()
    print(json.dumps(evidence, ensure_ascii=True))


if __name__ == "__main__":
    main()
