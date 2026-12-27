"""Authenticated loopback native gateway. The only dispatch target is its verified desktop scheduler."""
import hashlib
import hmac
import json
import os
import queue
import re
import sqlite3
import threading
import time
from dataclasses import replace as _dc_replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from ..children import AUTO as CHILD_AUTO
from ..children import MODELS as CHILD_MODELS_MAP
from ..children import choices as child_choices
from ..children import default as child_default
from ..responses_protocol import MODEL, Invalid, compact, completed, response
from ..responses_sdk import chat_frames
from .bridge import prepare
from .capabilities import parse_native_controls
from .cursors import StreamJournal
from .files import MAX_MULTIPART, FileError, Files
from .http_request import HttpMessages, json_error
from .lifecycle import ForegroundWait, set_deadline, start_execution
from .official import OfficialRouteError
from .outbox import Outbox, preparation
from .outbox import digest as queue_digest
from .pdf import PdfError, resolve_pdf_input
from .resources import NativeResources, ResourceError
from .response_events import response_frames
from .runtime import NativeRuntime, sanitize_error_message
from .scheduler import PRIORITIES, ScheduleError
from .streaming import (
    Delivery,
    EventStream,
    failed_response,
    progressive,
    progressive_eligible,
)
from .usage_estimate import input_tokens_response

_SUPPORTED_CHILD_MODELS = tuple(m for m in CHILD_MODELS_MAP if m != CHILD_AUTO)
_SUPPORTED_CHILD_SET = frozenset(_SUPPORTED_CHILD_MODELS)
class _WsTurnHeaders:
    """Expose only safe handshake headers to individual WebSocket turns (never Idempotency-Key)."""

    def __init__(self, headers):
        self._ua = headers.get("User-Agent") if headers is not None else None

    def get(self, key, default=None):
        if isinstance(key, str) and key.lower() == "user-agent" and self._ua is not None:
            return self._ua
        return default

    def get_all(self, _key, default=None):
        return default if default is not None else []


_AGENT_META_LOCK = threading.Lock()
AGENT_META_MAX_BYTES = 4 * 1024 * 1024


def _emit_agent_meta(pending, msg):
    import sys as _sys

    lp = getattr(pending, "log_agent_meta_path", None)
    with _AGENT_META_LOCK:
        if _sys.stderr is not None:  # pythonw.exe has no console by default.
            _sys.stderr.write(msg)
            _sys.stderr.flush()
        if lp is not None:
            try:
                if lp.exists() and lp.stat().st_size >= AGENT_META_MAX_BYTES:
                    try:
                        os.replace(lp, lp.with_name(lp.name + ".1"))
                    except OSError:
                        pass
                with lp.open("a", encoding="utf-8") as f:
                    f.write(msg)
            except OSError:
                pass


def _emit_agent_timeout(pending, call, rid):
    if not getattr(pending, "log_agent_meta", False):
        return
    lease = getattr(call, "native_lease", None)
    lane = getattr(lease, "lane", None) if lease is not None else None
    cancel_requested = bool(getattr(call, "cancel_requested", False))
    try:
        status = pending.status(getattr(pending, "owner_scope", None), rid)
        cancel_requested = bool(status.get("cancel_requested"))
    except Exception:
        pass
    lane_part = f" lane={lane}" if lane else ""
    execution_scope = "execution" if lease is not None else "queue"
    _emit_agent_meta(
        pending,
        f"[{time.strftime('%H:%M:%S')}] [agent-meta-timeout] rid={rid}{lane_part} "
        f"scope={execution_scope} cancel_requested={cancel_requested}\n",
    )


def _format_duplicate_message(detail, *, stateless=False, redact=None):
    base = (
        "Request already admitted; the stateless result is not replayed."
        if stateless
        else "Request already admitted; original result may be unavailable."
    )
    if not isinstance(detail, dict):
        return base
    stage = detail.get("stage")
    held = detail.get("held")
    taken = detail.get("taken")
    rid = detail.get("id")
    outcome = detail.get("outcome") or {}
    orig_status = outcome.get("status")
    orig_code = outcome.get("code")
    orig_msg = sanitize_error_message(outcome.get("message", ""), redact=redact)
    diag = outcome.get("diag") if isinstance(outcome.get("diag"), dict) else None
    reason = diag.get("reason") if diag else None
    retry_block = detail.get("retry_block")
    parts = [f"stage={stage}", f"held={str(bool(held)).lower()}"]
    if taken is not None:
        parts.append(f"taken={str(bool(taken)).lower()}")
    if orig_status is not None:
        parts.append(f"status={orig_status}")
    if orig_code:
        parts.append(f"code={orig_code}")
    elif stage == "failed" and not outcome:
        parts.append("code=unavailable")
    if reason:
        parts.append(f"reason={reason}")
    if retry_block:
        parts.append(f"retry={retry_block}")
    if rid:
        parts.insert(0, f"id={rid}")
    if stage == "failed":
        lead = "Request already admitted; prior attempt failed"
    elif stage == "cancelled":
        lead = "Request already admitted; prior attempt was cancelled"
    elif stage == "completed":
        lead = "Request already admitted and completed; stateless result is not replayed" if stateless else "Request already admitted and completed"
    elif stage in ("queued", "reserved", "dispatch_intent", "sent", "taken", "uncertain"):
        lead = "Request already admitted and still in progress"
    else:
        lead = "Request already admitted"
    msg = f"{lead} ({', '.join(parts)})"
    if orig_msg and stage in ("failed", "cancelled", "incomplete"):
        msg += f": {orig_msg}"
    else:
        msg += "."
    return msg


def _log_duplicate_meta(pending, detail, *, key_src, branch, redact=None):
    if not getattr(pending, "log_agent_meta", False):
        return
    d = detail if isinstance(detail, dict) else {}
    outcome = d.get("outcome") or {}
    diag = outcome.get("diag") if isinstance(outcome.get("diag"), dict) else None
    msg = sanitize_error_message(outcome.get("message", ""), redact=redact)
    extra = f" msg={msg!r}" if msg else ""
    if diag is not None:
        extra += f" diag={diag}"
    _emit_agent_meta(
        pending,
        f"[{time.strftime('%H:%M:%S')}] [agent-meta-dup] "
        f"rid={d.get('id')} stage={d.get('stage')} held={d.get('held')} taken={d.get('taken')} "
        f"orig_status={outcome.get('status')} orig_code={outcome.get('code')} "
        f"retry_block={d.get('retry_block')} retry_count={d.get('retry_count', 0)} "
        f"key_src={key_src} branch={branch}{extra}\n",
    )


def _st_view(st):
    # No text, request payload, speculative content or usage in an outstanding job snapshot.
    status = st["status"]
    return {"id":st["id"], "object":"response", "created_at":st["created_at"], "model":MODEL,
            "status":status, "background":True, "output":[], "usage":None, "metadata":{},
            "error":({"code":"server_error", "message":"The stored background job failed."}
                     if status=="failed" else None)}


def _parse_child_models(value):
    if value is False or value is None or value == () or value == "":
        return ()
    if value is True:
        return _SUPPORTED_CHILD_MODELS
    if isinstance(value, str):
        raw = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (tuple, list, set, frozenset)):
        raw = list(value)
    else:
        raise ValueError("child_models must be a bool, comma string, or sequence of model names.")
    if not raw:
        return ()
    ordered = []
    seen = set()
    for item in raw:
        if not isinstance(item, str) or item not in _SUPPORTED_CHILD_SET:
            raise ValueError(f"Unsupported Dot child model: {item!r}")
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def parity_options_from_env(env):
    """Parse opt-in native API parity flags from environment (all default off)."""

    def bool_flag(flag):
        value = env.get(flag, "0")
        if value not in ("0", "1"):
            raise ValueError(f"{flag} must be 0 or 1.")
        return value == "1"

    child_raw = env.get("DOTWINDOW_API_CHILD_MODELS", "0").strip()
    if child_raw in ("", "0"):
        child_models = False
    elif child_raw == "1":
        child_models = True
    else:
        child_models = _parse_child_models(child_raw)

    from .extensions import LocalAdapterConfig

    local_adapters = LocalAdapterConfig.from_env(env)
    local_moderation = local_adapters.local_moderation
    has_adapter_cfg = bool(
        local_adapters.embeddings_url
        or local_adapters.audio_url
        or local_adapters.moderations_url
        or local_moderation
    )
    return {
        "full_parity": bool_flag("DOTWINDOW_API_FULL_PARITY"),
        "compat_hints": bool_flag("DOTWINDOW_API_COMPAT_HINTS"),
        "allow_declared_functions": bool_flag("DOTWINDOW_API_ALLOW_DECLARED_FUNCTIONS"),
        "estimate_usage": bool_flag("DOTWINDOW_API_ESTIMATE_USAGE"),
        "local_compact": bool_flag("DOTWINDOW_API_LOCAL_COMPACT"),
        "child_models": child_models,
        "allow_history_media": bool_flag("DOTWINDOW_API_HISTORY_MEDIA"),
        "progressive_parts": bool_flag("DOTWINDOW_API_PROGRESSIVE_PARTS"),
        "websocket": bool_flag("DOTWINDOW_API_WEBSOCKET"),
        "extensions": bool_flag("DOTWINDOW_API_EXTENSIONS"),
        "local_adapters": local_adapters if has_adapter_cfg else None,
        "local_moderation": local_moderation,
        "local_title_bypass": bool_flag("DOTWINDOW_API_LOCAL_TITLE_BYPASS"),
    }


def start_native(
    port,
    token,
    *,
    allowed_functions=(),
    lanes=("A",),
    resource_path=None,
    scheduler_path=None,
    files_path=None,
    official_access=None,
    codex_text=False,
    pdf_wheel=None,
    native_timeout=90,
    queue_timeout=None,
    per_owner=8,
    codex_functions=False,
    codex_agent=None,
    profile=None,
    compat_hints=False,
    allow_declared_functions=False,
    estimate_usage=False,
    local_compact=False,
    child_models=False,
    allow_history_media=False,
    progressive_parts=False,
    websocket=False,
    extensions=False,
    local_adapters=None,
    local_moderation=False,
    full_parity=False,
    local_title_bypass=False,
):
    if not isinstance(token,str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
        raise ValueError("Set DOTWINDOW_API_TOKEN to a random URL-safe token (43 to 128 characters).")
    if official_access is not None and not official_access.bound_to(token):
        raise ValueError("Official route is not bound to this server configuration.")
    for flag_name, flag_val in (
        ("compat_hints", compat_hints),
        ("allow_declared_functions", allow_declared_functions),
        ("estimate_usage", estimate_usage),
        ("local_compact", local_compact),
        ("allow_history_media", allow_history_media),
        ("progressive_parts", progressive_parts),
        ("websocket", websocket),
        ("extensions", extensions),
        ("local_moderation", local_moderation),
        ("full_parity", full_parity),
        ("local_title_bypass", local_title_bypass),
    ):
        if type(flag_val) is not bool:
            raise ValueError(f"{flag_name} must be a boolean.")
    if full_parity:
        compat_hints = True
        allow_declared_functions = True
        estimate_usage = True
        local_compact = True
        allow_history_media = True
        websocket = True
        extensions = True
        if child_models is False:
            child_models = True
    enabled_child_models = _parse_child_models(child_models)
    enabled_child_set = frozenset(enabled_child_models)
    parity_sse = bool(
        compat_hints
        or allow_declared_functions
        or estimate_usage
        or local_compact
        or enabled_child_models
        or allow_history_media
        or progressive_parts
        or websocket
        or extensions
        or full_parity
    )
    harness_mode = os.environ.get("DOTWINDOW_API_HARNESS_TEXT") == "1"
    astra = "gpt-6.2-astra"
    if harness_mode or codex_agent:
        base_models = (MODEL, astra)
    else:
        base_models = (MODEL,)
    models = tuple(dict.fromkeys((*base_models, *enabled_child_models)))
    if codex_agent is not None:
        from .agent_turn import AgentConfig
        if not isinstance(codex_agent, AgentConfig):
            raise ValueError("Codex agent requires explicit startup policy.")
        if harness_mode or allowed_functions or codex_functions or codex_text or official_access:
            raise ValueError("Use a dedicated loopback instance for Codex agent preview.")
    effective_profile_models = frozenset()
    if profile is not None:
        from .profiles import Profile

        if not isinstance(profile, Profile) or codex_agent is not None:
            raise ValueError("Use one explicit Codex desktop profile.")
        if (
            profile.backend != "dot"
            or profile.client != "codex_desktop"
            or official_access is not None
            or harness_mode
            or allowed_functions
            or codex_functions
            or codex_text
        ):
            raise ValueError("The desktop profile only permits the configured Dot route.")
        codex_agent = profile.tools
        if profile.transport == "child" and enabled_child_models:
            effective_profile_models = profile.models | enabled_child_set
            models = tuple(dict.fromkeys((*sorted(profile.models), *enabled_child_models)))
        else:
            effective_profile_models = profile.models
            models = tuple(sorted(profile.models))
    if harness_mode and (allowed_functions or codex_functions or codex_text):
        raise ValueError("Use Harness chat separately from client function and Codex profiles.")
    if type(native_timeout) is not int or not 30 <= native_timeout <= 600:
        raise ValueError("Native timeout must be 30 to 600 seconds.")
    if queue_timeout is not None and (
        type(queue_timeout) is not int or not native_timeout <= queue_timeout <= 3600
    ):
        raise ValueError("Queue timeout must be an integer between native_timeout and 3600 seconds.")
    if type(per_owner) is not int or not 1 <= per_owner <= 32:
        raise ValueError("per_owner must be an integer between 1 and 32.")
    if codex_functions and (codex_text or not allowed_functions):
        raise ValueError("Codex functions require an allowlist and text-only mode off.")
    if pdf_wheel is not None and not files_path:
        raise ValueError("Local PDF text extraction requires explicitly enabled Files storage.")
    resources = NativeResources(resource_path)
    from .tools import make_tool_scope
    scope = resources.scope(token)
    tool_scope = make_tool_scope(scope, resource_path)
    streams = StreamJournal(resources.ledger)
    allowed = frozenset(allowed_functions)
    files = Files(files_path) if files_path else None
    decoding = threading.BoundedSemaphore(2)
    journal = None
    lineage = None
    if codex_agent is not None:
        from .agent_history import CallJournal
        from .session_ledger import SessionLedger

        journal = CallJournal(ledger=resources.ledger, ttl=86400 if resource_path else 3600)
        lineage = SessionLedger(resources.ledger)

    def open_stream(call,rid):
        initial=response(call,"queued")
        initial.update(background=True,store=True,metadata=dict(call.native_ctx.meta))
        streams.create(scope,rid,initial,resumable=call.request.stream)

    def finish(call, status, obj):
        ctx = call.native_ctx
        if status != 200:
            resources.abort(ctx)
            return status, obj
        try:
            if ctx.wire == "chat":
                chat_usage = getattr(call, "_chat_usage", None)
                chat = chat_frames(call, obj, False, usage=chat_usage)[0]
                call.native_chat = resources.finish(ctx,chat,route=call.route)
            else:
                if call.native_background:
                    obj = {**obj, "background":True}
                obj = resources.finish(ctx,obj,route=call.route)
                if getattr(call, "agent_turn", None) is not None:
                    branch, history, _ = call.agent_turn
                    if not call.route or tuple(call.route[:2]) != call.agent_route:
                        return 409, json_error("lane_changed", "The verified agent route changed.")
                    call.agent_frames = response_frames(obj)
                    actions = [item for item in obj["output"] if item["type"] in {
                        "function_call", "custom_tool_call",
                    }]
                    if actions:
                        lineage.publish(scope, call, actions)
                        jbase = getattr(call, "agent_journal_base", None)
                        jscope = (jbase + call.agent_route) if jbase is not None else branch
                        journal.record(jscope, history, actions)
                if call.native_background and call.request.stream:
                    streams.commit(scope,call.native_rid,obj)
            return status,obj
        except ResourceError as exc:
            if exc.status>=500 or exc.code in {"storage_limit","storage_full"}:
                raise
            return exc.status, json_error(exc.code,str(exc),exc.param)

    def reserve(call):
        start_execution(call)
        if lineage is not None:
            lineage.reserve(scope, call)

    def terminal(call, state):
        if lineage is not None:
            lineage.finish(scope, call, state)

    pending = NativeRuntime(
        scheduler_path or ":memory:",
        lanes=lanes,
        on_finish=finish,
        on_reserve=reserve,
        on_terminal=terminal,
        redactor=token,
        per_owner=per_owner,
    )
    pending.session_ledger = lineage
    pending.owner_scope = scope
    pending.desktop_profile = profile
    queue_policy = queue_digest([
        sorted(allowed), sorted(models), codex_text, codex_functions, harness_mode,
        sorted(codex_agent.allowed) if codex_agent else None,
        sorted(codex_agent.parallel_safe) if codex_agent else None,
        [profile.transport, profile.allow_chat, profile.allow_store] if profile else None,
        compat_hints, allow_declared_functions, estimate_usage, allow_history_media,
        bool(files_path), bool(pdf_wheel), bool(resource_path), native_timeout, queue_timeout,
    ])
    shutdown_event = threading.Event()
    ext = None
    if extensions or local_adapters is not None or local_moderation:
        from .extensions import LocalAdapterConfig, LocalExtensions

        if local_adapters is None:
            adapter_cfg = LocalAdapterConfig(local_moderation=local_moderation)
        elif local_moderation and not getattr(local_adapters, "local_moderation", False):
            adapter_cfg = _dc_replace(local_adapters, local_moderation=True)
        else:
            adapter_cfg = local_adapters

        def _run_batch_generation(owner, endpoint, line_body):
            if endpoint not in ("/v1/responses", "/v1/chat/completions"):
                raise Invalid("Unsupported batch endpoint.", "unsupported_parameter")
            if not isinstance(line_body, dict):
                raise Invalid("Batch request body must be a JSON object.", "invalid_body")
            if line_body.get("stream"):
                raise Invalid("Streaming is not supported inside batch jobs.", "unsupported_parameter")
            if line_body.get("background"):
                raise Invalid("Background mode is not supported inside batch jobs.", "unsupported_parameter")
            wire = "chat" if endpoint == "/v1/chat/completions" else "responses"
            chat = wire == "chat"
            raw = dict(line_body)
            controls = None
            used_controls = False
            child = None
            child_label = None
            effort = None
            if compat_hints or enabled_child_models or estimate_usage:
                lifecycle = {
                    k: raw[k]
                    for k in ("store", "metadata", "conversation", "previous_response_id")
                    if k in raw
                }
                to_parse = {k: v for k, v in raw.items() if k not in lifecycle}
                if enabled_child_models and to_parse.get("model") in enabled_child_set:
                    cleaned, controls = parse_native_controls(
                        to_parse,
                        chat,
                        compat_hints=compat_hints,
                        allow_child_models=True,
                        estimate_usage=estimate_usage,
                    )
                    child_label = cleaned["model"]
                    effort = controls.reasoning_effort or child_default(child_label)
                    if effort not in child_choices(child_label):
                        raise Invalid(
                            f"Unsupported reasoning effort for {child_label}.",
                            "unsupported_parameter",
                        )
                    child = dict(model=child_label, effort=effort)
                    cleaned["model"] = MODEL
                else:
                    cleaned, controls = parse_native_controls(
                        to_parse,
                        chat,
                        compat_hints=compat_hints,
                        allow_child_models=bool(enabled_child_models),
                        estimate_usage=estimate_usage,
                    )
                used_controls = True
                raw = {**cleaned, **lifecycle}
            ctx, obj = resources.prepare(owner, wire, raw)
            try:
                if wire == "responses" or allow_history_media:
                    obj = resolve_pdf_input(
                        files, owner, obj, wheel=pdf_wheel,
                        chat=chat, allow_inline_data=allow_history_media,
                    )
                    if files:
                        obj = files.resolve_images(
                            owner, obj, chat=chat, allow_history=allow_history_media,
                        )
                if ctx.parent and not ctx.parent_route:
                    raise Invalid("Cannot verify original route ownership.", "invalid_continuation", 409)
                call = prepare(
                    obj,
                    wire,
                    allowed,
                    tool_scope,
                    ctx.parent_route,
                    allow_declared=allow_declared_functions,
                    allow_fenced=compat_hints,
                    allow_detail_hints=allow_history_media,
                    native_controls=controls,
                    already_normalized=used_controls,
                )
                if child:
                    child["alias"] = "astra_" + call.id[-12:]
                    call.astra_child = child
                    call.request.review = f"{child_label} / {effort}\n" + call.request.review
                set_deadline(call, native_timeout, queue_timeout)
                if estimate_usage:
                    call._estimate_usage = True
                    call._usage_body = line_body
                    call._include_usage = False
                call.native_ctx = ctx
                digest = hashlib.sha256(compact(line_body).encode("utf-8")).hexdigest()
                kwargs = {"lanes": (ctx.parent_route[0],)} if ctx.parent_route else {}
                _rid, inserted = pending.admit(
                    call,
                    owner=owner,
                    operation=wire,
                    key=None,
                    digest=digest,
                    background=False,
                    size=len(compact(line_body).encode("utf-8")),
                    **kwargs,
                )
                if not inserted:
                    resources.abort(ctx)
                    ctx = None
                    raise Invalid("Duplicate batch item.", "duplicate_request", 409)
                call.reply.add_done_callback(lambda _, c=ctx: resources.abort(c))
                ctx = None
            except BaseException:
                resources.abort(ctx)
                raise
            outcome = ForegroundWait(
                pending, owner, call, closed=shutdown_event, on_timeout=_emit_agent_timeout
            ).wait()
            if outcome is None:
                return 503, json_error("server_shutdown", "Server is shutting down.")
            status, result = outcome
            if status != 200:
                return status, result
            return status, (call.native_chat if wire == "chat" else result)

        ext = LocalExtensions(
            resources.ledger,
            files,
            run_generation=_run_batch_generation,
            adapters=adapter_cfg,
        )
    def read_committed(lease):
        """Read only the original owner's result on the exact physical route."""
        kind = "responses" if lease.id.startswith("resp_") else "chat"
        pending.status(scope, lease.id)
        with resources.ledger.transaction() as db:
            record = resources.ledger.get(db, scope, kind, lease.id)
        final = record.get("result") or {}
        if final.get("id") != lease.id or record.get("route") != [lease.lane, lease.generation, lease.mid]:
            return None
        status = final.get("status", "completed" if kind == "chat" else None)
        if status not in {"completed", "failed", "cancelled", "incomplete"}:
            return None
        if kind == "responses" and final.get("background"):
            _, resumable = streams.initial(scope, lease.id)
            if resumable:
                streams.commit(scope, lease.id, final)
        return status

    if resources.ledger:
        pending.read_committed = read_committed
        try:
            for lease in pending.scheduler.outstanding():
                try:
                    status = read_committed(lease)
                    if status:
                        pending.recover_terminal(lease.lane, lease.generation, lease.mid, status)
                except (ResourceError, ScheduleError):
                    continue  # Missing proof never authorizes ACK or resend.
            if lineage is not None:
                for turn in lineage.turns(scope):
                    response_id = turn.response_id
                    if turn.state not in {"admitted", "reserved"}:
                        continue
                    try:
                        state = pending.status(scope, response_id)["stage"]
                    except ScheduleError:
                        continue
                    if state in {"completed", "failed", "cancelled", "incomplete"}:
                        lineage.finish(scope, call=response_id, state=state)
        except BaseException:
            pending.close()
            resources.close()
            raise

    class GenerationPreparer(HttpMessages):
        def require_listener(self):
            """Cold-start recovery has no client connection. Handler checks live requests."""

        def _prepare_generation(self, wire, body, *, headers=None, owner_scope=None, allow_ws_streaming=False,
                                restoring=None):
            eff_scope = owner_scope if owner_scope is not None else scope
            req_headers = headers if headers is not None else self.headers
            if profile is not None and body.get("model") not in effective_profile_models:
                raise Invalid("Select a model enabled for this desktop profile.",
                              "model_not_found", 404)
            self._codex_agent = codex_agent is not None and wire == "responses"
            if codex_agent is not None and wire != "responses":
                if not (profile is not None and profile.allow_chat):
                    raise Invalid("This preview instance only accepts Responses generation.",
                                  "profile_mismatch", 400)
            bg = body.get("background", False)
            if type(bg) is not bool or ("background" in body and wire != "responses"):
                raise Invalid("Only Responses supports boolean background.", "unsupported_parameter")
            if bg and (not resource_path or body.get("store", True) is not True):
                raise Invalid("Background requires explicitly enabled local storage.", "storage_disabled")
            canonical = hashlib.sha256(compact(body).encode("utf-8")).hexdigest()
            keys = req_headers.get_all("Idempotency-Key") or []
            levels = req_headers.get_all("X-DotWindow-Priority") or []
            if len(levels) > 1 or levels and levels[0] not in PRIORITIES:
                raise Invalid("Use low, normal or high.", "invalid_priority")
            priority = PRIORITIES.index(levels[0]) if levels else None
            if len(keys) > 1:
                raise Invalid("Duplicate Idempotency-Key.", "invalid_idempotency_key")
            if keys and not bg and restoring is None:
                restoring = pending.reconnect(eff_scope, wire, keys[0], canonical)
            if restoring is not None and (restoring.data.policy != queue_policy
                                          or restoring.operation != wire
                                          or not set(restoring.lanes) <= set(lanes)):
                raise ScheduleError("queue_policy_changed")
            original_id = restoring.call_id if restoring else None
            raw = dict(body)
            raw.pop("background", None)
            if bg:
                raw["store"] = True
            chat = wire == "chat"
            # Save canonical client references, not expanded attachment bytes, in resource history.
            from .codex_text import prepare_functions, prepare_text, selected
            self._codex_text = selected(codex_text, req_headers.get("User-Agent"), wire)
            self._codex_functions = selected(codex_functions, req_headers.get("User-Agent"), wire)
            text_call = prepare_text(body) if self._codex_text else None
            if text_call is not None and original_id:
                text_call.id = original_id
            if self._codex_functions:
                text_call = prepare_functions(body, allowed, tool_scope, call_id=original_id)
            controls = None
            used_controls = False
            child = None
            effort = None
            child_label = None
            if self._codex_agent:
                from .agent_turn import prepare_agent
                verified = getattr(pending, "verified_generations", {})
                candidates = tuple((l, verified[l]) for l in lanes if verified.get(l))
                if not candidates:
                    raise Invalid("No verified route available for agent preview.",
                                  "bridge_unavailable", 503)
                self._agent_budget_hint = body.get("max_output_tokens") is not None
                agent_input = (
                    {**body, "store": False}
                    if profile is not None and profile.allow_store and body.get("store") is True and resource_path
                    else dict(body)
                )
                if compat_hints:
                    _compat_only = (
                        "temperature", "top_p", "frequency_penalty", "presence_penalty",
                        "seed", "prompt_cache_retention", "service_tier", "truncation",
                        "user", "safety_identifier",
                    )
                    ignored_names = set()
                    probe = {k: agent_input[k] for k in _compat_only if k in agent_input}
                    if probe:
                        probe_body = {"model": MODEL, "input": "ok", **probe}
                        _, probe_controls = parse_native_controls(
                            probe_body, False, compat_hints=True,
                            allow_child_models=False, estimate_usage=False,
                        )
                        controls = probe_controls
                        ignored_names.update(probe_controls.ignored_parameters)
                        for k in probe:
                            agent_input.pop(k, None)
                    if "stream_options" in agent_input:
                        so_body = {
                            "model": MODEL,
                            "input": "ok",
                            "stream": agent_input.get("stream", False),
                            "stream_options": agent_input["stream_options"],
                        }
                        _, so_controls = parse_native_controls(
                            so_body, False, compat_hints=True,
                            allow_child_models=False, estimate_usage=estimate_usage,
                        )
                        if so_controls.include_usage:
                            self._usage_estimated = True
                        agent_input.pop("stream_options", None)
                    if "metadata" in agent_input:
                        meta_val = agent_input.pop("metadata")
                        if meta_val is not None:
                            if (
                                not isinstance(meta_val, dict)
                                or len(meta_val) > 16
                                or any(
                                    not isinstance(mk, str)
                                    or not 1 <= len(mk) <= 64
                                    or not isinstance(mv, str)
                                    or len(mv) > 512
                                    for mk, mv in meta_val.items()
                                )
                            ):
                                exc = Invalid(
                                    "metadata must be a mapping of up to 16 bounded string pairs.",
                                    "invalid_value",
                                    400,
                                )
                                exc.param = "metadata"
                                raise exc
                            if meta_val:
                                ignored_names.add("metadata")
                    if ignored_names:
                        self._compat_ignored = ", ".join(sorted(ignored_names))
                typed = resolve_pdf_input(
                    files, eff_scope, agent_input, wheel=pdf_wheel,
                    chat=False, allow_inline_data=allow_history_media,
                )
                if files:
                    typed = files.resolve_images(
                        eff_scope, typed, chat=False, allow_history=allow_history_media,
                    )
                agent_allowed = None
                if profile is not None:
                    agent_allowed = effective_profile_models
                elif enabled_child_models:
                    agent_allowed = frozenset({MODEL, astra, *enabled_child_models})
                def _emit_meta(_msg):
                    _emit_agent_meta(pending, _msg)
                try:
                    text_call = prepare_agent(
                        typed, codex_agent, journal, eff_scope, bearer=token,
                        call_id=original_id,
                        candidates=candidates,
                        desktop=bool(
                            getattr(pending, "desktop_priority", False)
                            or (profile is not None and profile.transport == "child")
                        ),
                        allowed_models=agent_allowed,
                        allow_fenced=compat_hints,
                    )
                except Invalid as _exc:
                    if _exc.status in (400, 403, 404, 409, 413):
                        self._no_retry = True
                    if getattr(pending, "log_agent_meta", False):
                        _bk = "key" if body.get("prompt_cache_key") else "derived"
                        _diag = getattr(_exc, "diag", None)
                        _emit_meta(
                            f"[{time.strftime('%H:%M:%S')}] [agent-meta-err] "
                            f"status={_exc.status} code={_exc.code} param={getattr(_exc, 'param', None)} "
                            f"branch={_bk} cands={[l for l, _ in candidates]} diag={_diag}\n"
                        )
                    raise
                if profile is not None and profile.transport == "project_v2":
                    from .project_route import prepare as prepare_project

                    if (codex_agent.allowed != {"functions.exec"} or codex_agent.parallel_safe
                            or any(entry.qualified_name != "functions.exec" or entry.kind != "custom"
                                   for entry in text_call.agent_turn[2].entries)):
                        raise Invalid("PROJECT_V2 permits only the client functions.exec transport.",
                                      "unsupported_tool", 400)
                    text_call = prepare_project(text_call)
                self._desktop_images = bool(text_call.photos and getattr(pending, "desktop_priority", False))
                self._dup_branch = "key" if body.get("prompt_cache_key") else "derived"
                if getattr(pending, "log_agent_meta", False):
                    _b, _h, _c = text_call.agent_turn
                    _tools = [e.qualified_name for e in _c.entries]
                    _excl = list(_c.excluded)
                    _hdr_keys = req_headers.get_all("Idempotency-Key") or []
                    _meta_key_src = (
                        "header"
                        if _hdr_keys
                        else ("derived" if getattr(text_call, "native_codex_key", None) else "none")
                    )
                    _line = (
                        f"[{time.strftime('%H:%M:%S')}] [agent-meta] model={body.get('model')} "
                        f"effort={(body.get('reasoning') or {}).get('effort') if isinstance(body.get('reasoning'), dict) else None} "
                        f"stream={body.get('stream', False)} choice={_c.choice} "
                        f"tools={len(_tools)}:{_tools} excluded={len(_excl)}:{_excl} "
                        f"items={len(_h.items)} photos={len(text_call.photos)} "
                        f"bytes={len(text_call.agent_prompt.encode('utf-8'))} "
                        f"branch={self._dup_branch} key_src={_meta_key_src}\n"
                    )
                    _emit_meta(_line)
                    def _log_done(fut, _emit=_emit_meta, _call=text_call, _tok=token):
                        try:
                            _st, _obj = fut.result()
                            _err_obj = (_obj.get("error") or {}) if isinstance(_obj, dict) else {}
                            _err = _err_obj.get("code") if isinstance(_err_obj, dict) else None
                            _out = [
                                (it.get("type"), it.get("name"))
                                for it in (_obj.get("output") or ())
                                if isinstance(it, dict)
                            ] if isinstance(_obj, dict) else []
                            _rst = _obj.get("status") if isinstance(_obj, dict) else None
                            _rid = getattr(_call, "native_rid", None)
                            _diag = getattr(_call, "last_error_diag", None)
                            _lease = getattr(_call, "native_lease", None)
                            _lane_tag = _lease.lane if _lease is not None else None
                            _adm = getattr(_call, "native_admitted_at", None)
                            _res = getattr(_call, "native_reserved_at", None)
                            _qms = (
                                int(max(0.0, _res - _adm) * 1000)
                                if _adm is not None and _res is not None
                                else None
                            )
                            _extra = f" rid={_rid}" if _rid else ""
                            if _lane_tag:
                                _extra += f" lane={_lane_tag}"
                            if _qms is not None:
                                _extra += f" queue_ms={_qms}"
                            _rstat = getattr(_call, "resume_status", None)
                            if _rstat == "hit":
                                _extra += f" resume=hit saved_bytes={int(getattr(_call, 'resume_saved_bytes', 0) or 0)}"
                            elif _rstat == "miss":
                                _extra += f" resume=miss resume_miss={getattr(_call, 'resume_miss_reason', None) or 'unknown'}"
                            if _st >= 400 or _rst in ("failed", "cancelled", "incomplete") or _err is not None or _diag is not None:
                                _msg = sanitize_error_message(
                                    _err_obj.get("message", "") if isinstance(_err_obj, dict) else "",
                                    redact=_tok,
                                )
                                if _msg:
                                    _extra += f" msg={_msg!r}"
                                if _diag is not None:
                                    _extra += f" diag={_diag}"
                            _emit(
                                f"[{time.strftime('%H:%M:%S')}] [agent-meta-done] status={_st} rstatus={_rst} err={_err} output={_out}{_extra}\n"
                            )
                        except Exception:
                            pass
                    text_call.reply.add_done_callback(_log_done)
            self._cache_hint = "prompt_cache_key" in raw
            if harness_mode and wire == "responses" and raw.get("model") == astra:
                if bg or raw.get("store", False) is not False or raw.get("previous_response_id"):
                    raise Invalid("Astra requires stateless input.", "unsupported_parameter")
                opts = raw.get("reasoning") or {}
                effort = opts.get("effort") or "medium" if isinstance(opts, dict) else None
                valid_astra_efforts = tuple(child_choices(astra))
                if effort not in valid_astra_efforts:
                    raise Invalid(
                        f"Choose {', '.join(valid_astra_efforts[:-1])} or {valid_astra_efforts[-1]}.",
                        "unsupported_parameter",
                    )
                child = dict(model=astra, effort=effort)
                child_label = astra
                raw["model"] = MODEL
                if "reasoning" in raw:
                    if not isinstance(raw["reasoning"], dict):
                        raise Invalid("Expected reasoning object.", "invalid_request")
                    raw["reasoning"] = dict(opts)
                    raw["reasoning"].pop("effort", None)
                    if not raw["reasoning"]:
                        del raw["reasoning"]
            if harness_mode and wire == "responses":
                from .capabilities import harness_text
                adapted = harness_text(raw)
                self._harness_chat = adapted is not raw
                self._ignored_hints = ", ".join(sorted(raw.keys() - adapted.keys()))
                raw = adapted
            if (
                text_call is None
                and not self._harness_chat
                and (compat_hints or enabled_child_models or estimate_usage)
            ):
                lifecycle = {
                    k: raw[k]
                    for k in ("store", "metadata", "conversation", "previous_response_id")
                    if k in raw
                }
                to_parse = {k: v for k, v in raw.items() if k not in lifecycle}
                if enabled_child_models and to_parse.get("model") in enabled_child_set:
                    cleaned, controls = parse_native_controls(
                        to_parse,
                        chat,
                        compat_hints=compat_hints,
                        allow_child_models=True,
                        estimate_usage=estimate_usage,
                    )
                    child_label = cleaned["model"]
                    effort = controls.reasoning_effort or child_default(child_label)
                    if effort not in child_choices(child_label):
                        raise Invalid(
                            f"Unsupported reasoning effort for {child_label}.",
                            "unsupported_parameter",
                        )
                    child = dict(model=child_label, effort=effort)
                    cleaned["model"] = MODEL
                else:
                    cleaned, controls = parse_native_controls(
                        to_parse,
                        chat,
                        compat_hints=compat_hints,
                        allow_child_models=bool(enabled_child_models),
                        estimate_usage=estimate_usage,
                    )
                used_controls = True
                if controls.ignored_parameters:
                    self._compat_ignored = ", ".join(controls.ignored_parameters)
                raw = {**cleaned, **lifecycle}
            ctx, obj = resources.prepare(eff_scope, wire, raw)
            try:
                if text_call is None and (wire == "responses" or allow_history_media):
                    obj = resolve_pdf_input(
                        files, eff_scope, obj, wheel=pdf_wheel,
                        chat=chat, allow_inline_data=allow_history_media,
                    )
                    if files:
                        obj = files.resolve_images(
                            eff_scope, obj, chat=chat, allow_history=allow_history_media,
                        )
                if ctx.parent and not ctx.parent_route:
                    raise Invalid("Cannot verify original route ownership.", "invalid_continuation", 409)
                call = (
                    text_call
                    if text_call is not None
                    else prepare(
                        obj,
                        wire,
                        allowed,
                        tool_scope,
                        ctx.parent_route,
                        allow_declared=allow_declared_functions,
                        allow_fenced=compat_hints,
                        allow_detail_hints=allow_history_media,
                        native_controls=controls,
                        already_normalized=used_controls,
                        call_id=original_id,
                    )
                )
                if child:
                    child["alias"] = "astra_" + call.id[-12:]
                    call.astra_child = child
                    call.request.review = f"{child_label} / {effort}\n" + call.request.review
                if not bg:
                    set_deadline(call, native_timeout, queue_timeout)
                if getattr(self, "_harness_chat", False):
                    call.request.review = (
                        "Harness 仅聊天，未启用客户端工具和提示缓存。未应用的参数："
                        + (self._ignored_hints or "无")
                        + "。\n"
                        + call.request.review
                    )
                if estimate_usage:
                    self._usage_estimated = True
                    call._estimate_usage = True
                    call._usage_body = body
                    call._include_usage = bool(controls is not None and controls.include_usage)
                call.native_ctx = ctx
                key = keys[0] if keys else getattr(call, "native_codex_key", None)
                if not keys and key and not bg and restoring is None:
                    saved = pending.reconnect(eff_scope, wire, key, canonical)
                    if saved:
                        # Derived keys are known only after validation. Compile
                        # again with the original ID embedded in tool prompts.
                        resources.abort(ctx)
                        ctx = None
                        return self._prepare_generation(wire, body, headers=headers, owner_scope=owner_scope,
                                                        allow_ws_streaming=allow_ws_streaming, restoring=saved)
                self._key_src = (
                    "header"
                    if keys
                    else ("derived" if getattr(call, "native_codex_key", None) else "none")
                )
                kwargs = {}
                if ctx.parent_route:
                    kwargs["lanes"] = (ctx.parent_route[0],)
                if bg:
                    kwargs["on_admit"] = open_stream
                if self._codex_agent:
                    branch, history, catalog = call.agent_turn
                    if local_title_bypass and not restoring:
                        from .agent_turn import maybe_local_title

                        _title_out = maybe_local_title(
                            body,
                            history,
                            catalog,
                            enabled=True,
                            desktop_priority=bool(getattr(pending, "desktop_priority", False)),
                            store=bool(body.get("store", False)),
                            background=bool(bg),
                            has_explicit_idempotency_key=bool(keys),
                            output_schema=getattr(call.request, "output_schema", None),
                            redact=token,
                        )
                        if _title_out is not None:
                            resp_obj = completed(call, _title_out)
                            call._local_bypass = "title"
                            call.agent_frames = response_frames(resp_obj)
                            call.reply.set_result((200, resp_obj))
                            if getattr(pending, "log_agent_meta", False):
                                _emit_agent_meta(
                                    pending,
                                    f"[{time.strftime('%H:%M:%S')}] [agent-meta-local-title] "
                                    f"bypassed=true rid={call.id} bytes={len(_title_out.encode('utf-8'))}\n",
                                )
                            resources.abort(ctx)
                            ctx = None
                            return None, call, call.id, True, False, False, None
                    kwargs["lanes"] = (
                        (call.agent_route[0],)
                        if call.agent_route
                        else tuple(l for l, _ in call.agent_candidates)
                    )
                    max_out = body.get("max_output_tokens")
                    if (
                        getattr(pending, "desktop_priority", False)
                        and not history.result_digests
                        and (
                            not catalog.entries
                            or catalog.choice == "none"
                            or (type(max_out) is int and max_out <= 4096)
                        )
                    ):
                        call.native_auxiliary = True
                        call.native_not_before = time.monotonic() + 0.55

                    def admit_agent(_call, _rid, branch=branch, history=history):
                        jbase = getattr(_call, "agent_journal_base", None)
                        jscope = (jbase + _call.agent_route) if jbase is not None else branch
                        jscopes = getattr(_call, "agent_journal_scopes", None) or None
                        journal.admit(jscope, history, scopes=jscopes)
                        lineage.begin(eff_scope, _call)

                    kwargs["on_admit"] = admit_agent
                    if (
                        not bg
                        and not keys
                        and getattr(pending, "desktop_priority", False)
                    ):
                        kwargs["allow_retry_unclaimed"] = True
                        kwargs["allow_retry_failed"] = True
                delta_queue = None
                use_progressive = (
                    progressive_parts and not bg and not self._codex_agent
                    and (call.request.stream or allow_ws_streaming) and progressive_eligible(call)
                )
                if use_progressive:
                    # At most 31 partial parts plus the final wake-up marker.
                    delta_queue = queue.Queue(maxsize=32)
                    call.on_text_delta = delta_queue.put_nowait
                    call.reply.add_done_callback(lambda _done: delta_queue.put_nowait(None))
                elif progressive_parts and call.request.stream and not bg:
                    self._streaming_header = "buffered"
                call.native_request_at = self._request_at
                call.native_received_at = self._received_at
                self.require_listener()
                if restoring:
                    if self._codex_agent:
                        turn = lineage.get(eff_scope, restoring.id)
                        if (not turn or turn.state not in ("admitted", "reserved")
                                or turn.history_digest != call.agent_turn[1].digest):
                            raise ScheduleError("queue_history_changed")
                    rid, inserted = pending.restore(eff_scope, restoring, call)
                else:
                    if pending.scheduler.durable and (bg or key):
                        verified = getattr(pending, "verified_generations", {})
                        pins = {l: verified[l] for l in kwargs.get("lanes", lanes) if l in verified}
                        if ctx.parent_route:
                            pins = {ctx.parent_route[0]: ctx.parent_route[1]}
                        kwargs["outbox"] = Outbox(body, queue_policy, pins, preparation(call),
                                                pending.scheduler.clock() + max(0, call.deadline - time.monotonic()))
                    rid, inserted = pending.admit(
                        call, owner=eff_scope, operation=wire, key=key, digest=canonical,
                        background=bg, size=self._body_size, priority=priority, **kwargs,
                    )
                self._admitted_native = True
                if not inserted:
                    try:
                        self._dup_detail = pending.admission_detail(eff_scope, rid)
                    except Exception:
                        self._dup_detail = None
                    resources.abort(ctx)
                    ctx = None
                else:
                    if getattr(call, "native_retry_of", None) and getattr(pending, "log_agent_meta", False):
                        _emit_agent_meta(
                            pending,
                            f"[{time.strftime('%H:%M:%S')}] [agent-meta-retry] "
                            f"rid={rid} orig_rid={call.native_retry_of} "
                            f"attempt={getattr(call, 'native_retry_attempt', 1)} "
                            f"key_src={self._key_src} branch={self._dup_branch}\n",
                        )
                    call.reply.add_done_callback(lambda _, c=ctx: resources.abort(c))
                    ctx = None
                return ctx, call, rid, inserted, bg, use_progressive, delta_queue
            except BaseException:
                resources.abort(ctx)
                raise

    class Handler(GenerationPreparer, BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def require_listener(self):
            # A keep-alive or WebSocket from an earlier listener stays retired
            # even after a new listener binds the same address.
            if self.server is not server._listener:
                self._no_retry = True
                raise Invalid("API listener stopped. Reconnect after enabling the API.", "api_disabled", 503)

        def read_body(self, limit, raw=False):
            body = super().read_body(limit, raw=raw)
            self.require_listener()
            return body

        def require(self):
            hosts = self.headers.get_all("Host") or []
            port_str = str(self.server.server_port)
            allowed_hosts = {
                f"127.0.0.1:{port_str}",
                f"localhost:{port_str}",
                f"[::1]:{port_str}",
            }
            if len(hosts) != 1 or hosts[0].lower() not in allowed_hosts or "Origin" in self.headers:
                raise Invalid("Only local non-browser requests are accepted.", "forbidden", 403)
            lengths = self.headers.get_all("Content-Length") or []
            tes = self.headers.get_all("Transfer-Encoding") or []
            if lengths and tes:
                self.close_connection = True
                raise Invalid(
                    "Conflicting Content-Length and Transfer-Encoding headers.",
                    "invalid_body",
                )
            if tes and (len(tes) != 1 or tes[0].strip().lower() != "chunked"):
                self.close_connection = True
                raise Invalid("Only Transfer-Encoding: chunked is supported.", "invalid_body")
            auth = self.headers.get_all("Authorization") or []
            self._official = bool(len(auth)==1 and official_access is not None and official_access.matches(auth[0]))
            if len(auth)!=1 or (not self._official and not hmac.compare_digest(auth[0].encode(),("Bearer "+token).encode())):
                raise Invalid("Valid local bearer token required.","invalid_api_key",401)
            ids = self.headers.get_all("X-Client-Request-Id") or []
            if ids:
                if len(ids)!=1 or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}",ids[0]):
                    raise Invalid("Invalid X-Client-Request-Id.","invalid_request_id")
                self.client_id = ids[0]
            if not self.path.startswith("/v1/") or self.path.startswith("//") or len(self.path)>4096:
                raise Invalid("Unknown endpoint.","not_found",404)
            self.require_listener()

        def journal_stream(self,rid,after):
            # Validate the capability, resource ownership and cursor before HTTP 200.
            if not streams.slots.acquire(False):
                raise Invalid("Too many concurrent stream subscribers.","busy",429)
            try:
                cursor=after
                delivery = Delivery(pending, scope, rid)
                def batch(wait):
                    st=pending.status(scope,rid)
                    if not st["background"]:
                        raise Invalid("No resumable background stream.","not_found",404)
                    if st["stage"] in {"completed","incomplete"}:
                        resources.dispatch(scope,"GET","/v1/responses/"+rid)
                    frames,sealed=streams.read(scope,rid,cursor,wait)
                    if not sealed and st["stage"] in {"failed","cancelled"}:
                        streams.commit(scope,rid,self.saved_or_pending(rid))
                        frames,sealed=streams.read(scope,rid,cursor)
                    return frames,sealed
                frames,sealed=batch(0)
                self.send_response(200)
                self.send_header("Content-Type","text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                try:
                    while True:
                        for frame in frames:
                            self.wfile.write(("event: "+frame["type"]+"\ndata: "+json.dumps(frame,
                                ensure_ascii=True,allow_nan=False,separators=(",",":"))+"\n\n").encode("ascii"))
                            cursor=frame["sequence_number"]
                            delivery.frame(frame["type"], frame)
                        if not frames and not sealed:
                            self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        if sealed:
                            if frames and frames[-1]["type"] == "response.completed":
                                delivery.finish()
                            break
                        frames,sealed=batch(3)
                except (OSError,ResourceError,ScheduleError):
                    # A disconnect/deletion ends only this stream, not the background job.
                    self.close_connection=True
            finally:
                streams.slots.release()

        def route(self):
            self.require()
            method=self.command
            parts=urlsplit(self.path)
            if parts.scheme or parts.netloc or parts.fragment:
                raise Invalid("Unknown endpoint.","not_found",404)
            path=parts.path
            if self._official:
                official_access.handle(self,method,path,parts.query)
                return
            if method == "GET" and path == "/v1/responses" and not parts.query and websocket:
                from .ws import is_websocket_upgrade

                if is_websocket_upgrade(self.headers):
                    if self.headers.get("Content-Length", "0") != "0" or "Transfer-Encoding" in self.headers:
                        raise Invalid("No body is allowed on WebSocket upgrade.", "invalid_body")
                    self._handle_responses_websocket()
                    return
            is_file=path=="/v1/files" or path.startswith("/v1/files/")
            is_ext = ext is not None and ext.owns_path(path)
            ext_raw = bool(is_ext and ext.wants_raw_body(method, path))
            generation=method=="POST" and path in ("/v1/responses","/v1/chat/completions")
            is_input_tokens = method == "POST" and path == "/v1/responses/input_tokens" and estimate_usage
            is_compact = method == "POST" and path == "/v1/responses/compact" and local_compact
            if (generation or is_input_tokens or is_compact) and parts.query:
                raise Invalid("Unknown create query parameter.","unsupported_parameter")
            if method=="GET" and not parts.query and path in ["/v1/models"]+[f"/v1/models/{m}" for m in models]:
                model={"id":path.split("/")[-1],"object":"model","created":0,"owned_by":"dot-window"}
                available = bool(getattr(pending,"verified_lanes",lanes))
                if path != "/v1/models" and not available:
                    raise Invalid("No verified direct lane is available.","model_not_found",404)
                self.write(200,{"object":"list","data":[dict(model,id=m) for m in models] if available else []} if path=="/v1/models" else model)
                return
            if is_file and not files:
                raise Invalid("File storage is not enabled for this instance.","files_disabled",404)
            if method=="GET" and re.fullmatch(r"/v1/responses/resp_[a-f0-9]{32}",path):
                if self.headers.get("Content-Length","0")!="0" or "Transfer-Encoding" in self.headers:
                    raise Invalid("No body is allowed on this operation.","invalid_body")
                if self.background_op(path,method,None,parts.query):
                    return
            if not decoding.acquire(False):
                raise Invalid("Concurrent request decode budget is full.","busy",429)
            ctx=None
            try:
                if method=="POST":
                    body=self.read_body(MAX_MULTIPART if (is_file or ext_raw) else 5000000,raw=(is_file or ext_raw))
                    self._received_at = pending.scheduler.clock()
                    receipt = re.fullmatch(r"/v1/dotwindow/receipts/((?:resp_|chatcmpl-)[a-f0-9]{32})", path)
                    if receipt:
                        if parts.query or body != {}:
                            raise Invalid("Expected an empty receipt.", "invalid_body")
                        pending.client_receipt(scope, receipt[1])
                        self.write(200, {"received": True})
                        return
                else:
                    if self.headers.get("Content-Length","0")!="0" or "Transfer-Encoding" in self.headers:
                        raise Invalid("No body is allowed on this operation.","invalid_body")
                    body=None
                if is_file:
                    result=files.dispatch(scope,method,self.path,body,self.headers.get("Content-Type"))
                    if result is None:
                        raise Invalid("Unknown files endpoint.","not_found",404)
                    self.write(*result)
                    return
                if is_ext:
                    result = ext.dispatch(scope, method, self.path, body, self.headers.get("Content-Type"))
                    if result is None:
                        raise Invalid("Unknown extensions endpoint.", "not_found", 404)
                    self.write(*result)
                    return
                if is_input_tokens:
                    if not isinstance(body, dict):
                        raise Invalid("Expected a JSON object.", "invalid_body")
                    self._usage_estimated = True
                    self.write(200, input_tokens_response(body))
                    return
                if is_compact:
                    if not isinstance(body, dict):
                        raise Invalid("Expected a JSON object.", "invalid_body")
                    self._local_compact = True
                    self.write(200, resources.compact_local(body))
                    return
                if not generation:
                    if self.background_op(path,method,body,parts.query):
                        return
                    result=resources.dispatch(scope,method,self.path,body)
                    if result is None:
                        raise Invalid("Unknown endpoint.","not_found",404)
                    self.write(*result)
                    return
                if not isinstance(body,dict):
                    raise Invalid("Expected a JSON object.","invalid_body")
                wire="chat" if path=="/v1/chat/completions" else "responses"
                prepared = self._prepare_generation(wire, body)
                ctx, call, rid, inserted, bg, use_progressive, delta_queue = prepared
                if not inserted:
                    if not bg:
                        if self._codex_agent:
                            self._no_retry = True
                            _log_duplicate_meta(
                                pending,
                                self._dup_detail,
                                key_src=self._key_src,
                                branch=self._dup_branch,
                                redact=token,
                            )
                            raise Invalid(
                                _format_duplicate_message(
                                    self._dup_detail, stateless=True, redact=token
                                ),
                                "duplicate_request",
                                409,
                            )
                        existing=resources.dispatch(scope,"GET",f"{path}/{rid}")
                        if existing:
                            self.write(*existing)
                        else:
                            raise Invalid(
                                _format_duplicate_message(
                                    self._dup_detail, stateless=False, redact=token
                                ),
                                "duplicate_request",
                                409,
                            )
                        return
            finally:
                resources.abort(ctx)
                decoding.release()
            if bg:
                if call.request.stream:
                    self.journal_stream(rid,-1)
                    return
                self.write_background(rid, self.saved_or_pending(rid))
                return
            delivery = Delivery(pending, scope, getattr(call, "native_rid", None))
            waiter = ForegroundWait(
                pending, scope, call, connection=self.connection, on_timeout=_emit_agent_timeout
            )
            if self._codex_agent and call.request.stream:
                EventStream(self, delivery).agent(waiter)
                return
            if use_progressive:
                EventStream(self, delivery).progressive(waiter, wire, delta_queue)
                return
            outcome = waiter.wait()
            if outcome is None:
                self.close_connection = True
                return
            status, obj = outcome
            if status!=200:
                self.write(status,obj)
            elif not call.request.stream:
                _hdrs = {"X-DotWindow-Local-Bypass": call._local_bypass} if getattr(call, "_local_bypass", None) else None
                self.write(status,call.native_chat if wire=="chat" else obj, extra_headers=_hdrs)
                pending.written(scope, delivery.rid, single=True)
            elif wire=="chat":
                chat_usage = getattr(call, "_chat_usage", None)
                include_usage = bool(getattr(call, "_include_usage", False))
                EventStream(self, delivery).frames(
                    wire,
                    ((None, v) for v in chat_frames(call, obj, True, usage=chat_usage, include_usage=include_usage)),
                )
            else:
                EventStream(self, delivery).frames(wire, response_frames(obj, include_in_progress=parity_sse))

        def _handle_responses_websocket(self):
            from .ws import handle_responses_ws

            active_call = None
            closed = threading.Event()
            active_lock = threading.Lock()
            ws_headers = _WsTurnHeaders(self.headers)

            def on_create(payload, send_event):
                nonlocal active_call
                self.require_listener()
                if not isinstance(payload, dict):
                    raise Invalid("Expected a JSON object.", "invalid_body")
                self._reset_request_state()
                self._request_at = pending.scheduler.clock()
                self._body_size = len(compact(payload).encode("utf-8"))
                self._received_at = pending.scheduler.clock()
                ws_body = {**payload, "stream": True}
                if ws_body.get("background"):
                    raise Invalid("Background mode is not supported over WebSocket.", "unsupported_parameter")
                ctx, call, _rid, inserted, _bg, use_progressive, delta_queue = self._prepare_generation(
                    "responses", ws_body, headers=ws_headers, owner_scope=scope, allow_ws_streaming=True,
                )
                try:
                    if not inserted:
                        self._no_retry = True
                        if self._codex_agent:
                            _log_duplicate_meta(
                                pending,
                                self._dup_detail,
                                key_src=self._key_src,
                                branch=self._dup_branch,
                                redact=token,
                            )
                        raise Invalid(
                            _format_duplicate_message(
                                self._dup_detail, stateless=True, redact=token
                            ),
                            "duplicate_request",
                            409,
                        )
                finally:
                    resources.abort(ctx)
                with active_lock:
                    active_call = call
                seq = 0
                delivery = Delivery(pending, scope, getattr(call, "native_rid", None))

                def emit(kind, item):
                    nonlocal seq
                    send_event({"type": kind, "sequence_number": seq, **item})
                    if not closed.is_set():
                        delivery.frame(kind, item)
                        if kind == "response.completed":
                            delivery.finish()
                    seq += 1

                waiter = ForegroundWait(pending, scope, call, closed=closed, on_timeout=_emit_agent_timeout)
                try:
                    if use_progressive:
                        progressive(waiter, "responses", delta_queue, emit)
                        return
                    outcome = waiter.wait()
                    if outcome is None:
                        return
                    status, result = outcome
                    if status != 200:
                        result = failed_response(call, status, result)
                    for kind, item in response_frames(result, include_in_progress=True):
                        emit(kind, item)
                except OSError:
                    waiter.disconnect()
                    raise
                finally:
                    with active_lock:
                        active_call = None

            def on_cancel(response_id):
                self.require_listener()
                with active_lock:
                    call = active_call
                result = pending.cancel_foreground(scope, call, response_id)
                cancelled = result["stage"] == "cancelled"
                return {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "code": "response_cancelled" if cancelled else "response_cancel_requested",
                        "message": f"Cancellation requested for {response_id}.",
                        "param": "response_id",
                    },
                }

            handle_responses_ws(self, on_create=on_create, on_cancel=on_cancel, closed_event=closed)

        def write_background(self, rid, value):
            self.write(200, value)
            if value.get("status") == "completed":
                pending.written(scope, rid, single=True)

        def saved_or_pending(self,rid):
            st=pending.status(scope,rid)
            if not st["background"]:
                raise Invalid("No background response with this ID.","not_found",404)
            if st["stage"] in {"completed","incomplete","failed","cancelled"}:
                try:
                    return resources.dispatch(scope,"GET","/v1/responses/"+rid)[1]
                except ResourceError as exc:
                    if exc.status!=404 or st["stage"] in {"completed","incomplete"}:
                        raise
            initial,_=streams.initial(scope,rid)
            view=_st_view(st)
            return {**initial,"status":view["status"],"error":view["error"]}

        def background_op(self,path,method,body,query):
            match=re.fullmatch(r"/v1/responses/(resp_[a-f0-9]{32})(/cancel)?",path)
            if not match:
                return False
            rid,action=match.groups()
            if method=="DELETE" and not action and not query:
                try:
                    st=pending.status(scope,rid)
                except ScheduleError:
                    return False
                if st["background"] and st["stage"] in {"failed","cancelled"}:
                    try:
                        resources.dispatch(scope,"GET","/v1/responses/"+rid)
                    except ResourceError as exc:
                        if exc.status!=404:
                            raise
                        streams.delete_unstored(scope,rid)
                        self.write(200,{"id":rid,"object":"response.deleted","deleted":True})
                        return True
                return False
            if method=="POST" and action:
                if query or body not in ({},None):
                    raise Invalid("Unexpected cancellation parameters.","invalid_body")
                self.saved_or_pending(rid)  # owner, visibility and expiry before mutation
                pending.cancel(scope,rid)
                self.write(200,self.saved_or_pending(rid))
                return True
            if not action and method=="GET":
                try:
                    st=pending.status(scope,rid)
                except ScheduleError:
                    return False
                if not st["background"]:
                    return False
                query_items=parse_qsl(query,keep_blank_values=True,strict_parsing=True,max_num_fields=4)
                q=dict(query_items)
                if len(q)!=len(query_items) or set(q)-{"stream","starting_after"} or q.get("stream","false") not in {"true","false"}:
                    raise Invalid("Unsupported retrieve query.","unsupported_parameter")
                val=self.saved_or_pending(rid)
                if q.get("stream")=="true":
                    after=q.get("starting_after","-1")
                    if not re.fullmatch(r"-1|[0-9]{1,9}",after):
                        raise Invalid("Invalid resume cursor.","invalid_cursor")
                    self.journal_stream(rid,int(after))
                elif "starting_after" in q:
                    raise Invalid("A resume cursor requires stream=true.","unsupported_parameter")
                else:
                    self.write_background(rid, val)
                return True
            return False

        def handle_route(self):
            self._reset_request_state()
            self._request_at = pending.scheduler.clock()
            try:
                self.route()
            except (Invalid,ResourceError,ScheduleError,FileError,OfficialRouteError,PdfError) as exc:
                self.write(exc.status,json_error(exc.code,str(exc),getattr(exc,"param",None)))
            except sqlite3.Error:
                self.write(503,json_error("storage_unavailable","Protected local storage is unavailable."))
            except (ValueError,RecursionError,UnicodeError):
                self.write(400,json_error("invalid_body","Invalid or excessively nested request."))
            except OSError:
                pass

        do_POST=do_GET=do_DELETE=handle_route

    class Listener(ThreadingHTTPServer):
        daemon_threads=True
        # Windows SO_REUSEADDR could bind over a different live listener.
        allow_reuse_address = os.name != "nt"
        # Bound accepted socket threads separately from authenticated decode and work queues.
        # On saturation discard the fresh socket without reading credentials or holding a thread.
        request_queue_size=32
        connections=threading.BoundedSemaphore(48)

        def process_request(self, request, client_address):
            if not self.connections.acquire(False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request,client_address)
            except BaseException:
                self.connections.release()
                raise

        def process_request_thread(self,request,client_address):
            try:
                super().process_request_thread(request,client_address)
            finally:
                self.connections.release()

    class Server:
        """Own one runtime across any number of loopback listener lifetimes."""

        RequestHandlerClass = Handler

        def __init__(self):
            self.server_address = ("127.0.0.1", port)
            self._listener = None
            self._lock = threading.RLock()

        @property
        def server_port(self):
            return self.server_address[1]

        @property
        def enabled(self):
            return self._listener is not None

        def set_enabled(self, enabled):
            if type(enabled) is not bool:
                raise ValueError("enabled must be a boolean.")
            with self._lock:
                if enabled == self.enabled:
                    return
                if not enabled:
                    listener, self._listener = self._listener, None
                    listener.shutdown()
                    listener.server_close()
                    return
                if shutdown_event.is_set():
                    raise OSError("API service already closed.")
                listener = Listener(self.server_address, self.RequestHandlerClass)
                self.server_address = listener.server_address
                self._listener = listener
                try:
                    threading.Thread(
                        target=listener.serve_forever, kwargs={"poll_interval": 0.025},
                        daemon=True, name="DotWindow-native-HTTP",
                    ).start()
                except BaseException:
                    self._listener = None
                    listener.server_close()
                    raise

        def shutdown(self):
            self.set_enabled(False)

        def server_close(self):
            with self._lock:
                if shutdown_event.is_set():
                    return
                shutdown_event.set()
                self.shutdown()
                if ext is not None:
                    ext.close(wait=True)
                streams.close()
                pending.close()
                resources.close()

    server = Server()
    try:
        for rid in pending.load_waiting(scope):
            try:
                saved = pending.scheduler.queued_payload(scope, rid)
                if saved.data.policy != queue_policy or not set(saved.lanes) <= set(lanes):
                    continue  # Keep the original job for the correct configuration.
                initial, resumable = streams.initial(scope, rid)
                if (initial.get("id") != rid or initial.get("status") != "queued"
                        or resumable != bool(saved.data.body.get("stream"))):
                    raise ScheduleError("queue_history_changed")
                decoder = GenerationPreparer()
                decoder._reset_request_state()
                decoder._request_at = decoder._received_at = saved.created
                decoder._body_size = saved.size
                decoder._prepare_generation(saved.operation, saved.data.body, headers=_WsTurnHeaders({}),
                                            restoring=saved)
            except (Invalid, ResourceError, ScheduleError, FileError, PdfError, ValueError):
                pending.reject_waiting(rid)
        server.set_enabled(True)
    except BaseException:
        server.server_close()
        raise
    return server,pending
