"""One Windows user, one private Site. Never take a credential on the command line."""

import getpass
import hashlib
import json
import os
import re
import secrets
import sys
import warnings
from pathlib import Path

from .protect import ProtectionError, protect, unprotect


MSIX_PACKAGE_FAMILY = "OpenAI.Codex_2p2nqsd0c76g0"


def profile_info():
    """Describe physical DotWindow data directories and MSIX split-database state."""
    local = Path(os.environ["LOCALAPPDATA"])
    direct = local / "DotWindow"
    # Windows redirects LocalAppData writes by packaged Codex processes.
    # Use the physical path in both launch contexts so the single-instance
    # server, locks, history and protected settings share one identity.
    cached = local / "Packages" / MSIX_PACKAGE_FAMILY / "LocalCache" / "Local" / "DotWindow"
    stored = cached / "site.dpapi"
    use_cached = False
    if stored.is_file():
        native = direct / "site.dpapi"
        try:
            if not native.is_file() or native.samefile(stored):
                use_cached = True
        except OSError:
            pass
    selected = cached if use_cached else direct
    direct_db = direct / "chats.sqlite3"
    cached_db = cached / "chats.sqlite3"
    direct_has_db = direct_db.is_file()
    cached_has_db = cached_db.is_file()
    split_detected = False
    if direct_has_db and cached_has_db:
        try:
            split_detected = not direct_db.samefile(cached_db)
        except OSError:
            split_detected = True
    return {
        "path": str(selected),
        "source": "msix_cache" if use_cached else "direct",
        "direct_path": str(direct),
        "cached_path": str(cached),
        "msix_family": MSIX_PACKAGE_FAMILY,
        "direct_has_db": direct_has_db,
        "cached_has_db": cached_has_db,
        "split_detected": split_detected,
    }


def profile():
    return Path(profile_info()["path"])


def settings():
    return profile() / "site.dpapi"


def site_host(value):
    # Only accept a bare Sites origin. Never accept ports, userinfo or redirects.
    value = value.strip().lower().removeprefix("https://").removesuffix("/")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(value) > 253 or not re.fullmatch(rf"(?:{label}\.)+chatgpt\.site", value):
        raise ValueError("请使用自己的 https://…chatgpt.site 根地址。")
    return value


def check_token(value):
    if not isinstance(value, str) or not re.fullmatch("[!-~]+", value):
        raise ValueError("凭据不能为空，不能包含空格或控制字符。")
    return value


def load_site():
    stored = json.loads(unprotect(settings().read_bytes()))
    return (
        site_host(stored["host"]),
        check_token(stored["token"]),
        check_token(stored["key"]),
    )


def install(host, token):
    host = site_host(host)
    key = secrets.token_urlsafe(32)
    blob = protect(
        json.dumps({"host": host, "token": check_token(token), "key": key}).encode()
    )
    path = settings()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as out:
        out.write(blob)
    return hashlib.sha256(key.encode()).hexdigest()


def main():
    if settings().exists():
        host, _, key = load_site()
        print(f"已配置 {host}。保留原有凭据。")
        digest = hashlib.sha256(key.encode()).hexdigest()
    else:
        host = site_host(input("本人私有 Sites 地址 > "))
        print(
            f"凭据仅用于 https://{host}。请核对域名，输入该站点的服务凭据，不含 Bearer 前缀。"
        )
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("站点服务凭据（隐藏输入）> ")
        digest = install(host, token)
    print(
        "请在这个私人站点的 Secrets 中配置以下摘要。另需独立生成 WINDOW_WRAP，详见 docs/SETUP.md。"
    )
    print("WINDOW_HASH=" + digest)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("已取消。")
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        EOFError,
        ProtectionError,
        getpass.GetPassWarning,
    ) as exc:
        sys.exit(
            f"配置失败（{type(exc).__name__}）。请检查站点地址、终端和 Windows 用户权限。"
        )
