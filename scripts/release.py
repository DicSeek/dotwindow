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
    "scripts/release.py",
    "site/drizzle/0000_probe.sql",
    "site/drizzle/0001_event_checks.sql",
    "site/drizzle/0002_window.sql",
    "site/drizzle/0003_owner.sql",
    "site/drizzle/0004_channels.sql",
    "site/hosting.example.json",
    "site/package.json",
    "site/scripts/build.mjs",
    "site/worker/index.js",
    "tests/site.mjs",
    "tests/test_agents.py",
    "tests/test_config.py",
    "tests/test_history.py",
    "tests/test_images.py",
    "tests/test_latency.py",
    "tests/test_workspace.py",
    "windowbridge/__init__.py",
    "windowbridge/agents.py",
    "windowbridge/project_session.py",
    "windowbridge/project_tools.py",
    "windowbridge/children.py",
    "windowbridge/config.py",
    "windowbridge/composer.py",
    "windowbridge/conversations.py",
    "windowbridge/history.py",
    "windowbridge/protect.py",
    "windowbridge/workspace.py",
]


def collect():
    files = {}
    for name in PUBLIC:
        path = ROOT / name
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            raise ValueError(f"Missing or redirected source file: {name}")
        data = path.read_bytes()
        if path.suffix != ".png":
            text = data.decode("utf-8").replace("\r\n", "\n")
            if re.search(
                r"appgprj_[a-z0-9]{16,}|whsec_[a-zA-Z0-9+/]{24,}|[A-Z]:\\(?:Users|Temp)\\",
                text,
            ):
                raise ValueError(f"Check private identifiers in {name}")
            if path.suffix == ".md":
                for target in re.findall(r"\]\(([^)]+)\)", text):
                    if target.startswith("https://"):
                        continue
                    rel = (path.parent / target).resolve().relative_to(ROOT).as_posix()
                    if rel not in PUBLIC and not any(
                        n.startswith(rel + "/") for n in PUBLIC
                    ):
                        raise ValueError(f"Broken link in {name}: {target}")
            if path.suffix == ".cmd":
                text = text.replace("\n", "\r\n")
            data = text.encode("utf-8")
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
