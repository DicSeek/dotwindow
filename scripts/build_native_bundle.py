"""Combine the two local Windows builds, with one checked Python/Qt runtime."""

import argparse
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

if __package__:
    from . import build_codex_parity as preview, build_windows as desktop
else:
    import build_codex_parity as preview
    import build_windows as desktop


def members(data, prefix):
    files = {}
    names = set()
    with ZipFile(BytesIO(data)) as z:
        for info in z.infolist():
            if info.orig_filename != info.filename or not info.filename.startswith(prefix):
                raise ValueError("Unexpected ZIP root")
            name = info.filename[len(prefix):]
            if (name.casefold() in names or "\\" in name or ":" in name
                    or any(not p or p.startswith(".") or p.rstrip(" .") != p for p in name.split("/"))):
                raise ValueError("Invalid or duplicate ZIP member")
            names.add(name.casefold())
            files[name] = z.read(info)
    return files


def verify_runtime(ordinary, agent):
    names = {n for n in ordinary if n.startswith("_internal/")}
    if "_internal/python313.dll" not in names or names != {n for n in agent if n.startswith("_internal/")}:
        raise ValueError("The runtime manifests differ")
    for name in names:
        if ordinary[name] == agent[name]:
            continue
        # PyInstaller may order the same bytecode files differently between runs.
        if (name != "_internal/base_library.zip"
                or members(ordinary[name], "") != members(agent[name], "")):
            raise ValueError(f"The runtimes differ at {name}")


def additions(agent, data):
    wheels = {n: agent["pdf-runtime/" + n] for n in preview.PDF_FILES}
    if preview.digest_files(wheels) != preview.INPUT_HASHES["pdf-runtime"]:
        raise ValueError("PDF runtime differs from the pinned input")
    if agent["pdf-runtime/pdf.py"] != data["windowbridge/api/pdf.py"]:
        raise ValueError("Wrong PDF helper version")
    (render,) = [n for n in wheels if n.startswith("pypdfium2-")]
    exe = "DotWindow-AgentPreview.exe"
    launcher = (
        '@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n'
        'cd /d "%~dp0" || exit /b 2\r\n'
        f'"%~dp0{exe}" --desktop --full-parity --progressive-parts '
        f'--pdf-wheel "%~dp0pdf-runtime\\{render}"\r\n'
        'set "rc=%errorlevel%"\r\nif not "%rc%"=="0" pause\r\nexit /b %rc%\r\n'
    )
    files = {"pdf-runtime/" + n: b for n, b in wheels.items()}
    for name in (exe, "01-Diagnostics.cmd", "02-Offline-Smoke.cmd", "pdf-runtime/pdf.py", "build-id.txt"):
        files[name] = agent[name]
    files["Start-DotWindow-NativeAPI.cmd"] = launcher.encode("ascii")
    files["Native-API.zh-CN.txt"] = (
        "窗桥 · Native API 便携版\r\n\r\n"
        "完整解压文件夹。普通聊天打开 DotWindow.exe，首次配置请读 Start.html。\r\n"
        "使用桌面 API 需在原 Windows 用户下已有本机桌面配对。站点配对不能替代桌面配对。\r\n"
        "01-Diagnostics.cmd 显示数据目录和通道。02-Offline-Smoke.cmd 用临时端口离线检查。\r\n"
        "确认原任务和回执已核对，正常退出旧服务并备份数据。首次启动可能升级调度库。\r\n"
        "Start-DotWindow-NativeAPI.cmd 启动桌面 API，沿用桌面通道设置，未设置时使用 A。\r\n"
        "此入口自动转发本机获准的请求，启用 Files、PDF 和渐进回复。仅供可信客户端使用。\r\n"
        "请勿同时启动多个 8765 服务，也不要复制或分享本机凭据。\r\n"
        "build-id.txt 标识桌面 API，desktop-build-id.txt 标识普通聊天版。程序未签名。\r\n"
    ).encode("utf-8-sig")
    return files


def combine(public_zip, preview_dir, out):
    version, shared = desktop.collect()
    data = preview.sources()
    product = "DotWindow-AgentPreview-" + preview.digest_files(data)[:16]
    if (preview_dir / "INCOMPLETE").exists():
        raise ValueError("Incomplete preview")
    meta = json.loads((preview_dir / "evidence.json").read_bytes())
    binary = (preview_dir / "windows-x64.zip").read_bytes()
    if meta["product"] != product or meta["windows_sha256"] != preview.sha(binary):
        raise ValueError("Wrong preview build")
    agent = members(binary, product + "/")
    packed = public_zip.read_bytes()
    checked = public_zip.with_name(public_zip.name + ".sha256").read_text("ascii").split()
    if checked != [preview.sha(packed), public_zip.name]:
        raise ValueError("Wrong public ZIP checksum")
    ordinary = members(packed, "DotWindow/")
    public_id = f"DotWindow-v{version}-" + desktop.fingerprint(shared)[:16]
    if (ordinary["build-id.txt"].decode().strip() != public_id
            or agent["build-id.txt"].decode().strip() != product):
        raise ValueError("Source IDs do not match these packages")
    verify_runtime(ordinary, agent)
    notices = {n: v for n, v in ordinary.items() if n.startswith("notices/") and n != "notices/README.txt"}
    if notices != {n: v for n, v in agent.items() if n.startswith("notices/") and n != "notices/README.txt"}:
        raise ValueError("Mismatched runtime notices")
    # Only include the expected files. Never sweep files from existing installations.
    known = {n for n in shared if n.startswith(("docs/", "site/"))}
    known.update(("desktop.py", "LICENSE", "README.md", "README.zh-CN.md", "SECURITY.md", "CHANGELOG.md"))
    if any(ordinary[n] != shared[n] for n in known) or ordinary["GUIDE.md"] != shared["docs/GUIDE.md"]:
        raise ValueError("Public documentation or Site files differ from source")
    known.update(("DotWindow.exe", "Setup.cmd", "Guide.html", "Start.html", "GUIDE.md", "build-id.txt"))
    if {n for n in ordinary if not n.startswith(("_internal/", "notices/"))} != known:
        raise ValueError("Unexpected desktop file list")
    ordinary["desktop-build-id.txt"] = ordinary.pop("build-id.txt")
    extra = additions(agent, data)
    if ordinary.keys() & extra.keys():
        raise ValueError("Duplicate desktop component")
    ordinary.update(extra)
    folder = out / "portable/DotWindow"
    folder.mkdir(parents=True, exist_ok=False)
    preview.stage(ordinary, folder)
    archive = out / f"DotWindow-v{version}-Native-API-Parity-Windows-x64.zip"
    count = desktop.pack(folder, archive)
    payload = archive.read_bytes()
    if members(payload, "DotWindow/") != ordinary:
        raise ValueError("Reopened Native API ZIP differs from its inputs")
    sha = preview.sha(payload)
    preview.write_new(out / (archive.name + ".sha256"), f"{sha}  {archive.name}\n".encode())
    return {"files": count, "product": product, "desktop": public_id, "sha256": sha}


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--public-zip", type=Path, required=True)
    args.add_argument("--preview", type=Path, required=True)
    args.add_argument("--out", type=Path, required=True)
    options = args.parse_args()
    print(json.dumps(combine(options.public_zip, options.preview, options.out.resolve())))
