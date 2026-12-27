"""Freeze the public source manifest and verify an unsigned Windows x64 portable ZIP."""

import argparse
import hashlib
from importlib.metadata import distribution, version
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

if __package__:
    from .release import collect
else:
    from release import collect


NOTICES = ("Apache-2.0.txt", "GPL-3.0-only.txt", "LGPL-3.0-only.txt", "python.txt")
NOTICES_SHA = "3cf64c920be0698b4910eef15ce41b0a453d75ce08d4dc54efebac351dae7ecf"
PINS = {
    "PyInstaller": "6.22.3", "pyinstaller-hooks-contrib": "2026.11",
    "PySide6-Essentials": "6.12.1", "shiboken6": "6.12.1", "jsonschema": "4.25.1",
    "Markdown": "3.11.4",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(files):
    return digest("".join(f"{n} {digest(v)}\n" for n, v in sorted(files.items())).encode())


def store(root, name, content):
    target = root / name
    target.parent.mkdir(exist_ok=True, parents=True)
    with target.open("xb") as stream:
        stream.write(content)


def guides(data):
    import markdown

    setup = data["docs/SETUP.md"].decode()
    guide = data["docs/GUIDE.md"].decode()
    # The portable package uses the same instructions and migration warnings
    # as the source package, except for the two source-only launch steps.
    setup = setup[:setup.index("在项目根目录的 PowerShell")] + (
        "完整解压后打开 **DotWindow.exe**。首次启动会显示配对窗口。请保留同目录的 _internal 文件夹。\n\n"
    ) + setup[setup.index("在 Dot 里先确认"):]
    setup = setup[:setup.index("在项目根目录运行如下命令")] + (
        "回到配对窗口。如已关闭，运行 **Setup.cmd** 可重新查看摘要并检查站点版本。\n\n"
    ) + setup[setup.index("1. 输入本人站点"):]
    setup = setup.replace("在隐藏输入提示处", "在服务凭据输入框中").replace("复制配置工具输出的同名等号后面的", "复制配对窗口显示的")
    for file, title, body in (("Start.html", "首次配置", setup), ("Guide.html", "使用指南", guide)):
        body = (body.replace("(../", "(").replace("(SETUP.md)", "(Start.html)")
                .replace("(GUIDE.md)", "(Guide.html)").replace("(README.md)", "(README.zh-CN.md)"))
        article = markdown.markdown(body, extensions=["tables", "fenced_code"])
        html = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>{title} · DotWindow 窗桥</title><style>
body{{max-width:860px;padding:0 5vw;margin:2.5rem auto;color:#172f46;background:#fbfcfe;
font:16px/1.8 system-ui,sans-serif;overflow-wrap:anywhere}}a{{color:#174ea6}}h1,h2{{line-height:1.4}}
h2{{margin:2em 0 .6em;border-top:1px solid #d9e1ed;padding-top:1em}}li{{margin:.7em 0}}
table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #cfd9e7;padding:.65em;text-align:left}}
blockquote,pre,th{{background:#eef4fb}}pre,blockquote{{margin:1em 0;padding:1em;border-left:3px solid #4469a6}}
pre{{white-space:pre-wrap}}blockquote p{{margin:0}}code{{font-size:.94em}}nav{{color:#526684;font-size:.85em}}
</style><nav>DOTWINDOW　/　WINDOWS x64　·　<a href="Start.html">首次配置</a>　<a href="Guide.html">使用指南</a></nav>
<main>{article}</main></html>'''
        yield file, html.encode()


def include_notices(folder, source, app_version):
    texts = {name: (source / name).read_bytes() for name in NOTICES}
    if fingerprint(texts) != NOTICES_SHA:
        raise ValueError("Unexpected vendor notice contents")
    for name, data in texts.items():
        store(folder, name, data)
    store(folder, "README.txt", (
        f"DotWindow v{app_version}, Windows x64, unsigned. See LICENSE (MIT).\n"
        f"Source and launcher: DotWindow-v{app_version}-source-MIT.zip, desktop.py and scripts/build_windows.py.\n"
        "Qt, PySide6, and Shiboken6 6.12.1 are unmodified LGPLv3 dynamic libraries. You may replace them "
        "with compatible modified versions under _internal and reverse engineer to debug such changes.\n"
        "https://download.qt.io/archive/qt/6.12/6.12.1/submodules/\n"
        "https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.1-src/\n"
        "CPython 3.13, OpenSSL 3, SQLite and dependency notices are included.\n"
    ).encode())
    for name in ("jsonschema", "jsonschema-specifications", "referencing", "attrs", "rpds-py", "PyInstaller"):
        package = distribution(name)
        for item in package.files or ():
            if ".dist-info/" in str(item) and any(s in item.name.upper() for s in ("LICENSE", "COPYING", "NOTICE")):
                store(folder / name, item.name, Path(package.locate_file(item)).read_bytes())


def freeze(root, data, notices, app_version, env):
    source = root / "source"
    for name, content in data.items():
        store(source, name, content)
    command = [sys.executable, "-I", "-m", "PyInstaller", "--windowed", "--onedir", "--noupx",
               "--name", "DotWindow", "--paths", str(source), "--workpath", str(root / "work"),
               "--specpath", str(root), "--distpath", str(root / "dist"), "--log-level", "WARN"]
    for name in sorted(data):
        if name.startswith("windowbridge/") and name.endswith(".py") and not name.endswith("/__init__.py"):
            command.extend(("--hidden-import", name[:-3].replace("/", ".")))
    subprocess.run(command + ["desktop.py"], cwd=source, env=env, check=True, timeout=900)
    folder = root / "dist" / "DotWindow"
    for name, content in data.items():
        if name.startswith(("site/", "docs/")) or name in {
            "desktop.py", "LICENSE", "SECURITY.md", "README.md", "README.zh-CN.md", "CHANGELOG.md",
        }:
            store(folder, name, content)
    store(folder, "Setup.cmd", b'@echo off\r\nstart "" "%~dp0DotWindow.exe" --setup\r\n')
    store(folder, "GUIDE.md", data["docs/GUIDE.md"])
    store(folder, "build-id.txt", (f"DotWindow-v{app_version}-" + fingerprint(data)[:16] + "\n").encode())
    for name, content in guides(data):
        store(folder, name, content)
    include_notices(folder / "notices", notices, app_version)
    return folder


def pack(folder, archive):
    names = set()
    with ZipFile(archive, "x") as z:
        for path in sorted(folder.rglob("*")):
            if path.is_symlink() or path.resolve() != path:
                raise ValueError("Unexpected redirect in build output")
            if not path.is_file():
                continue
            name = path.relative_to(folder.parent).as_posix()
            if (name.casefold() in names
                    or path.name.casefold() in {"hosting.json", "credentials.json", "auth.json", "desktop.ini"}
                    or any(p.startswith(".") for p in name.split("/"))
                    or re.search(r"\.(?:db|sqlite3?|dpapi)(?:[-.]|$)", path.name, re.I)
                    or path.suffix.lower() in {".log", ".pem", ".key", ".lnk", ".pfx", ".p12", ".bak", ".env"}):
                raise ValueError(f"Unexpected build member: {name}")
            names.add(name.casefold())
            info = ZipInfo(name, (2000, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            z.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=6)
    return len(names)


def verify(archive, root, env, count):
    with ZipFile(archive) as z:
        if z.testzip() or len(z.namelist()) != count:
            raise ValueError("Invalid Windows ZIP")
        z.extractall(root / "clean")
    clean = root / "clean/DotWindow"
    required = ("Setup.cmd", "Start.html", "Guide.html", "LICENSE", "site/hosting.example.json",
                "_internal/python313.dll", "_internal/PySide6/plugins/platforms/qwindows.dll")
    if not all((clean / name).is_file() for name in required):
        raise ValueError("Missing desktop runtime or documentation")
    for name in ("Start.html", "Guide.html"):
        for url in re.findall(r'href="([^"]+)"', (clean / name).read_text(encoding="utf8")):
            if not url.startswith(("https://", "#")) and not (clean / url).exists():
                raise ValueError(f"Broken portable guide link in {name}: {url}")
    dummy = root / "profile"
    dummy.mkdir()
    env.update(QT_QPA_PLATFORM="offscreen", LOCALAPPDATA=str(dummy), APPDATA=str(dummy), USERPROFILE=str(dummy))
    env["PATH"] = os.pathsep.join((str(Path(env["SYSTEMROOT"]) / "System32"), env["SYSTEMROOT"]))
    exe = clean / "DotWindow.exe"
    binary = exe.read_bytes()
    offset = int.from_bytes(binary[60:64], "little")
    if binary[:2] != b"MZ" or binary[offset:offset+6] != b"PE\x00\x00\x64\x86":
        raise ValueError("Expected an AMD64 executable")
    subprocess.run([str(exe), "--self-test"], cwd=dummy, env=env, check=True, timeout=60)
    if list(dummy.rglob("*.sqlite*")) or list(dummy.rglob("*.dpapi")):
        raise ValueError("Offline self-test touched persistent storage")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--notices", required=True, type=Path, help="Pinned license text directory from Windows 1.3.2")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.version_info[:2] != (3, 13) or sys.maxsize < 2**32:
        raise RuntimeError("Windows CPython 3.13 x64 required")
    for dep, expected in PINS.items():
        if version(dep) != expected:
            raise RuntimeError(f"Expected {dep} {expected}")
    app_version, data = collect()
    filename = f"DotWindow-v{app_version}-Windows-x64.zip"
    if any((args.out / n).exists() for n in (filename, filename + ".sha256")):
        raise FileExistsError("Build into a fresh destination")
    with tempfile.TemporaryDirectory(prefix="dw-windows-") as temp:
        root = Path(temp).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("DOTWINDOW_", "PYTHON", "OPENAI_", "QT_"))}
        env["PYINSTALLER_CONFIG_DIR"] = str(root / "cache")
        folder = freeze(root, data, args.notices.resolve(), app_version, env)
        archive = root / filename
        count = pack(folder, archive)
        verify(archive, root, env, count)
        payload = archive.read_bytes()
        checksum = digest(payload)
        store(args.out, filename, payload)
        store(args.out, filename + ".sha256", f"{checksum}  {filename}\n".encode())
        print(json.dumps({"name": filename, "sha256": checksum, "files": count,
                          "sources": fingerprint(data), "offline_ui": "passed", "signed": False}))


if __name__ == "__main__":
    main()
