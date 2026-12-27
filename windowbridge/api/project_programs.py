"""Explicit fixture operation allowlist translated to client-executed JavaScript."""

import base64
import json
import re


STEP = re.compile(r"[a-z0-9]{12}\Z")
PREFIX = "// DW_PROJECT_OPERATION_V1 "
MAX_READ_OFFSET = 10 * 1024 * 1024
READ_CHUNK_BYTES = 65_536
MAX_WRITE_BYTES = 256 * 1024


def _exec(command):
    return "text(await tools.exec_command(" + json.dumps({"cmd": command}, ensure_ascii=False) + "));"


def _quote_path(value):
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("Expected bounded project path.")
    return "'" + value.replace("'", "''") + "'"


def _ps_utf8(value):
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("Expected bounded project text.")
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}'))"


def _path(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 260
        or any(char in value for char in ":\\\x00\r\n")
        or value.startswith("/")
        or value.endswith("/")
    ):
        raise ValueError("Only an ordinary relative fixture filename is permitted.")
    segments = value.split("/")
    if len(segments) > 12:
        raise ValueError("Only an ordinary relative fixture filename is permitted.")
    for segment in segments:
        if (
            not segment
            or segment in (".", "..")
            or segment.startswith(".")
            or segment.endswith((" ", "."))
            or any(
                word in segment.lower()
                for word in ("secret", "token", "credential", "password")
            )
        ):
            raise ValueError("Only an ordinary relative fixture filename is permitted.")
    return value


def program(action):
    if not isinstance(action, dict):
        raise ValueError("Project action object required.")
    if not isinstance(action.get("step"), str) or not STEP.fullmatch(action["step"]):
        raise ValueError("Invalid project step.")
    op = action.get("op")
    source = None
    if op == "read":
        if set(action) - {"step", "op", "path", "offset"}:
            raise ValueError("This fixture supports only a bounded read.")
        offset = action.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= MAX_READ_OFFSET:
            raise ValueError("Read offset must be a bounded non-negative integer.")
        quoted = _quote_path(_path(action.get("path")))
        if offset == 0:
            source = _exec("Get-Content -Raw -Encoding utf8 -LiteralPath " + quoted)
        else:
            source = _exec(
                f"$p = Join-Path (Get-Location).ProviderPath {quoted}; "
                f"$b = [IO.File]::ReadAllBytes($p); "
                f"if ($b.Length -le {offset}) {{ '' }} else {{ "
                f"[Text.Encoding]::UTF8.GetString($b, {offset}, [Math]::Min({READ_CHUNK_BYTES}, $b.Length - {offset})) }}"
            )
    elif op == "create":
        if set(action) != {"step", "op", "path", "new"} or not isinstance(action["new"], str):
            raise ValueError("Invalid create fixture operation.")
        if len(action["new"].encode("utf-8")) > MAX_WRITE_BYTES:
            raise ValueError("Project operation exceeds the supported input budget.")
        quoted = _quote_path(_path(action.get("path")))
        source = _exec(
            f"$p = Join-Path (Get-Location).ProviderPath {quoted}; "
            f"[IO.File]::WriteAllText($p, {_ps_utf8(action['new'])}, [Text.UTF8Encoding]::new($false))"
        )
    elif op == "replace":
        if set(action) != {"step", "op", "path", "old", "new"} or not all(
            isinstance(action[key], str) and action[key] for key in ("old", "new")
        ):
            raise ValueError("Invalid replace fixture operation.")
        if (
            len(action["old"].encode("utf-8")) > MAX_WRITE_BYTES
            or len(action["new"].encode("utf-8")) > MAX_WRITE_BYTES
        ):
            raise ValueError("Project operation exceeds the supported input budget.")
        quoted = _quote_path(_path(action.get("path")))
        source = _exec(
            f"$p = Join-Path (Get-Location).ProviderPath {quoted}; "
            f"$u = [Text.UTF8Encoding]::new($false); "
            f"$s = [IO.File]::ReadAllText($p, $u); "
            f"$o = {_ps_utf8(action['old'])}; "
            f"$n = {_ps_utf8(action['new'])}; "
            f"if (($s.Split(@($o), [StringSplitOptions]::None).Count - 1) -ne 1) {{ "
            f"if (-not $o.Contains(\"`r\") -and $s.Contains(\"`r`n\")) {{ "
            f"$o2 = $o.Replace(\"`n\", \"`r`n\"); $n2 = $n.Replace(\"`n\", \"`r`n\"); "
            f"if (($s.Split(@($o2), [StringSplitOptions]::None).Count - 1) -eq 1) {{ $o = $o2; $n = $n2 }} "
            f"else {{ throw 'Expected one exact match' }} }} "
            f"else {{ throw 'Expected one exact match' }} }}; "
            f"[IO.File]::WriteAllText($p, $s.Replace($o, $n), $u)"
        )
    elif op == "check":
        if set(action) != {"step", "op", "name"}:
            raise ValueError("Invalid check fixture operation.")
        commands = {
            "fixture red-green-build": "python -B build.py",
            "python unittest": "python -B -m unittest -v",
        }
        command = commands.get(action.get("name"))
        if command is None:
            raise ValueError("Check is not in the explicit fixture allowlist.")
        source = _exec(command)
    if source is None:
        raise ValueError("Only explicit fixture read, create, replace or check operations are allowed.")
    return PREFIX + json.dumps(action, ensure_ascii=False, separators=(",", ":")) + "\n" + source


def operation(source):
    if not isinstance(source, str) or not source.startswith(PREFIX):
        raise ValueError("Missing verified project operation metadata.")
    line = source[len(PREFIX):].split("\n", 1)[0]
    action = json.loads(line)
    if not isinstance(action, dict) or program(action) != source:
        raise ValueError("Invalid project operation metadata.")
    return action
