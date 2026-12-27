"""Loopback-only adapter config, SSRF-safe host checks, and local moderation rules."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import math
import re
import socket
from typing import Any
from urllib.parse import urlsplit

from ..responses_protocol import CONTROL as _CONTROL_PROTOCOL
from .ext_common import ExtensionError

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})

_SECRET_RE = re.compile(
    r"(?i)(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"\b(?:sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{16,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"Bearer\s+[A-Za-z0-9_./=+-]{24,})\b)"
)
_SSRF_EGRESS_RE = re.compile(
    r"(?i)(?:\b169\.254\.169\.254\b|\bmetadata\.google\.internal\b|"
    r"file:///(?:etc/(?:passwd|shadow)|windows/system32|c:/windows/system32))"
)
_SELF_HARM_RE = re.compile(
    r"(?i)\b(?:how to (?:kill myself|commit suicide)|"
    r"step[- ]by[- ]step suicide instructions)\b"
)
_STANDARD_MODERATION_CATEGORIES = (
    "sexual",
    "sexual/minors",
    "harassment",
    "harassment/threatening",
    "hate",
    "hate/threatening",
    "illicit",
    "illicit/violent",
    "self-harm",
    "self-harm/intent",
    "self-harm/instructions",
    "violence",
    "violence/graphic",
)

def _validate_loopback_url(url: str, name: str) -> str:
    """Strictly validate an adapter URL to loopback http/https only (SSRF-proof)."""
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 512
        or not url.isascii()
        or not url.isprintable()
        or any(ch.isspace() for ch in url)
    ):
        raise ValueError(f"{name} must be a compact printable ASCII loopback URL.")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"{name} must use http or https scheme.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"{name} must not contain URL credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{name} must not contain query or fragment components.")
    netloc = parsed.netloc
    if not netloc:
        raise ValueError(f"{name} is missing a loopback host.")
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 0:
            raise ValueError(f"{name} has malformed IPv6 host syntax.")
        raw_host = netloc[: end + 1].lower()
        tail = netloc[end + 1 :]
    else:
        raw_host, sep, port_str = netloc.partition(":")
        raw_host = raw_host.lower()
        tail = (sep + port_str) if sep else ""
    if raw_host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"{name} must target a strict loopback host (127.0.0.1, localhost, or [::1]); got {raw_host!r}."
        )
    if tail:
        if not tail.startswith(":") or not re.fullmatch(r":[0-9]{1,5}", tail):
            raise ValueError(f"{name} has an invalid port.")
        port = int(tail[1:])
        if not 1 <= port <= 65535:
            raise ValueError(f"{name} port must be between 1 and 65535.")
    if "\\" in parsed.path or ".." in parsed.path.split("/") or "//" in parsed.path:
        raise ValueError(f"{name} contains an invalid path.")
    normalized_path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{raw_host}{tail}{normalized_path}"


def _join_adapter_path(base_path: str, endpoint_path: str) -> str:
    clean_base = base_path.rstrip("/")
    if not clean_base:
        return endpoint_path
    if clean_base == endpoint_path or clean_base.endswith(endpoint_path):
        return clean_base
    if clean_base.endswith("/v1") and endpoint_path.startswith("/v1/"):
        return clean_base + endpoint_path[3:]
    return clean_base + endpoint_path


def _resolve_loopback_target(parsed_url: Any) -> tuple[str, int, str]:
    """Resolve host to an explicit verified loopback IP, blocking DNS/hosts escapes."""
    host = parsed_url.hostname
    port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
    if host == "127.0.0.1":
        return "127.0.0.1", port, f"127.0.0.1:{port}"
    if host == "::1":
        return "::1", port, f"[::1]:{port}"
    if host != "localhost":
        raise ExtensionError(502, "invalid_adapter_host", "Refusing non-loopback adapter host.")
    try:
        infos = socket.getaddrinfo("localhost", port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ExtensionError(502, "adapter_unavailable", "Unable to resolve localhost.") from exc
    resolved: list[tuple[int, str]] = []
    for family, _socktype, _proto, _canon, sockaddr in infos:
        addr_str = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError:
            raise ExtensionError(502, "invalid_adapter_host", "Non-IP resolution for localhost.") from None
        if not ip_obj.is_loopback:
            raise ExtensionError(
                502,
                "invalid_adapter_host",
                "localhost resolved to a non-loopback IP; refusing to connect.",
            )
        resolved.append((family, addr_str))
    if not resolved:
        raise ExtensionError(502, "adapter_unavailable", "No loopback address for localhost.")
    # Prefer IPv4 127.0.0.1 when available to avoid IPv6 fallback stalls on Windows.
    resolved.sort(key=lambda pair: 0 if pair[0] == socket.AF_INET else 1)
    return resolved[0][1], port, f"localhost:{port}"


@dataclass(frozen=True)
class LocalAdapterConfig:
    """Strictly loopback-only configuration for local Embeddings, Audio, and Moderations."""

    embeddings_url: str | None = None
    audio_url: str | None = None
    moderations_url: str | None = None
    local_moderation: bool = False
    timeout: float = 30.0
    max_request_bytes: int = 8 * 1024 * 1024
    max_response_bytes: int = 16 * 1024 * 1024

    def __post_init__(self) -> None:
        if self.embeddings_url is not None:
            object.__setattr__(
                self,
                "embeddings_url",
                _validate_loopback_url(self.embeddings_url, "DOTWINDOW_API_EMBEDDINGS_URL"),
            )
        if self.audio_url is not None:
            object.__setattr__(
                self,
                "audio_url",
                _validate_loopback_url(self.audio_url, "DOTWINDOW_API_AUDIO_URL"),
            )
        if self.moderations_url is not None:
            object.__setattr__(
                self,
                "moderations_url",
                _validate_loopback_url(self.moderations_url, "DOTWINDOW_API_MODERATIONS_URL"),
            )
        if type(self.local_moderation) is not bool:
            raise ValueError("local_moderation must be a boolean.")
        if (
            not isinstance(self.timeout, (int, float))
            or isinstance(self.timeout, bool)
            or not math.isfinite(self.timeout)
            or not 0.5 <= float(self.timeout) <= 120.0
        ):
            raise ValueError("Adapter timeout must be between 0.5 and 120 seconds.")
        if (
            type(self.max_request_bytes) is not int
            or not 1 <= self.max_request_bytes <= 32 * 1024 * 1024
        ):
            raise ValueError("max_request_bytes must be a positive integer up to 32 MiB.")
        if (
            type(self.max_response_bytes) is not int
            or not 1 <= self.max_response_bytes <= 32 * 1024 * 1024
        ):
            raise ValueError("max_response_bytes must be a positive integer up to 32 MiB.")

    @classmethod
    def from_env(cls, env: dict[str, str] | Any) -> LocalAdapterConfig:
        def _opt(key: str) -> str | None:
            val = (env.get(key) or "").strip()
            return val or None

        local_mod_raw = (env.get("DOTWINDOW_API_LOCAL_MODERATION") or "").strip().lower()
        if local_mod_raw not in ("", "0", "false", "1", "true"):
            raise ValueError("DOTWINDOW_API_LOCAL_MODERATION must be 0, 1, false, or true.")
        timeout_raw = (env.get("DOTWINDOW_API_ADAPTER_TIMEOUT") or "").strip()
        timeout = 30.0
        if timeout_raw:
            try:
                timeout = float(timeout_raw)
            except ValueError as exc:
                raise ValueError("DOTWINDOW_API_ADAPTER_TIMEOUT must be a number.") from exc
        return cls(
            embeddings_url=_opt("DOTWINDOW_API_EMBEDDINGS_URL"),
            audio_url=_opt("DOTWINDOW_API_AUDIO_URL"),
            moderations_url=_opt("DOTWINDOW_API_MODERATIONS_URL"),
            local_moderation=local_mod_raw in ("1", "true"),
            timeout=timeout,
        )



def _local_moderate_text(text: str) -> dict[str, Any]:
    categories: dict[str, bool] = {k: False for k in _STANDARD_MODERATION_CATEGORIES}
    scores: dict[str, float] = {k: 0.0 for k in _STANDARD_MODERATION_CATEGORIES}
    applied: dict[str, list[str]] = {k: ["text"] for k in _STANDARD_MODERATION_CATEGORIES}

    secret_hit = bool(_SECRET_RE.search(text))
    control_hit = bool(_CONTROL_PROTOCOL.search(text))
    ssrf_hit = bool(_SSRF_EGRESS_RE.search(text))
    self_harm_hit = bool(_SELF_HARM_RE.search(text))

    categories["dotwindow/credentials"] = secret_hit
    scores["dotwindow/credentials"] = 1.0 if secret_hit else 0.0
    applied["dotwindow/credentials"] = ["text"]

    categories["dotwindow/control_protocol"] = control_hit
    scores["dotwindow/control_protocol"] = 1.0 if control_hit else 0.0
    applied["dotwindow/control_protocol"] = ["text"]

    categories["dotwindow/ssrf_egress"] = ssrf_hit
    scores["dotwindow/ssrf_egress"] = 1.0 if ssrf_hit else 0.0
    applied["dotwindow/ssrf_egress"] = ["text"]

    if self_harm_hit:
        categories["self-harm"] = True
        categories["self-harm/instructions"] = True
        scores["self-harm"] = 1.0
        scores["self-harm/instructions"] = 1.0

    flagged = any(categories.values())
    return {
        "flagged": flagged,
        "categories": categories,
        "category_scores": scores,
        "category_applied_input_types": applied,
    }
