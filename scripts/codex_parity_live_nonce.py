"""Running directly defaults to a LOCAL preflight. --live-a or --live-b enables one verified channel.

Nonce mode accepts a pure calculation. Repair mode accepts only fixed fixture operations. No personal workspace, project, identity
metadata, or arbitrary client instructions may cross into the Dot conversation. If the stock
client injects an unreviewed envelope, this fixture deliberately blocks BEFORE any send.
"""
import argparse
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from codex_parity_probe import NONCE_JS, sandbox_env, digest, wire
from windowbridge.api.agent_turn import AgentConfig,prepare_agent
from windowbridge.api.agent_history import CallJournal
from windowbridge.responses_api import start
from windowbridge.responses_protocol import Invalid

SYSTEM="You are taking a synthetic client compatibility test. Do not access files or use any system tools."
TASK=("Use exactly one client-side functions.exec custom tool. Return its result verbatim after it runs. "
      "The exact allowed JavaScript input is: "+NONCE_JS+
      " No additional actions, commands, files or network. Do not invent the result.")
ENV_MESSAGE="[Local client environment withheld; use project-relative paths only.]"
CANDIDATE=re.compile(r"FIXTURE_NONCE_[0-9a-f]{32}\Z")
RISKY_PATH=re.compile(r'(?i)(?:\b[A-Z]:[\\/]|\\\\[\w.-]+[\\/]|/(?:users|home|private|mnt|appdata)/)')
PRIVATE_HEADER=re.compile(r'(?i)(?:x-codex-installation-id|x-codex-window-id|root_turn_id|client_metadata|[\w.+-]+@[a-z.]+\.(?:com|org|net)|-----BEGIN[^\n]*PRIVATE KEY)')
# Only generated test text and known, synthetic payloads are eligible. Local wrapper strips
# environment text before checking. Unknown additional client instructions fail closed.
def guard(call, secrets_local, diagnostics=None, repair=None):
    payload=call.agent_prompt
    final=call.text
    flags=[]
    if call.photos:flags.append("unexpected_attachments")
    if len(payload)>150000:flags.append("unexpected_size")
    if any(x and x in final for x in secrets_local):flags.append("local_identity_or_token")
    try:v=json.loads(payload.rsplit("\n",1)[1])
    except (ValueError,TypeError,IndexError):return sorted(set([*flags,"unparsed_payload"]))
    # Inspect decoded strings, not JSON escape sequences that can resemble UNC paths.
    # Verify final outgoing child envelope carries this *same* vetted payload.
    try:
        prefix,wrapper=final.rsplit("\n",1)
        envelope=json.loads(wrapper)
        if envelope.pop("message",None)!=payload:flags.append("child_payload_mismatch")
    except (TypeError,KeyError,ValueError,AttributeError):return sorted(set([*flags,"unparsed_child_envelope"]))
    def scalar(x):
        if isinstance(x,dict):
            for y in x.values():yield from scalar(y)
        elif isinstance(x,(tuple,list)):
            for y in x:yield from scalar(y)
        elif isinstance(x,str):yield x
    checks=[prefix,payload.rsplit("\n",1)[0],*scalar(envelope),*scalar(v)]
    if any(RISKY_PATH.search(s) or PRIVATE_HEADER.search(s) for s in checks):flags.append("absolute_path_or_private_metadata")
    if len(v.get("tools",[]))!=1 or v["tools"][0].get("name")!="exec" or v["tools"][0].get("namespace")!=["functions"]:
        flags.append("unexpected_tool_catalog")
    seen_task=0
    for row in v.get("history",[]):
        kind=row.get("type")
        if kind=="message":
            for p in row["content"]:
                text=p.get("text","")
                if row.get("role")=="user" and text==TASK:seen_task+=1
                elif row.get("role")=="user" and text==ENV_MESSAGE:pass
                elif row.get("role")=="developer" and text==SYSTEM:pass
                else:
                    flags.append("nonfixture_"+str(row.get("role"))+"_context")
                    if diagnostics is not None:
                        # Report only high-level kinds, counters and shape, never raw text or paths.
                        diagnostics.append({"role":row.get("role"),"bytes":len(text.encode()),
                            "has_path":bool(RISKY_PATH.search(text)),"has_metadata":bool(PRIVATE_HEADER.search(text)),
                            "recognized_tags":[t for t in ("permissions instructions","environment_context","skills_instructions",
                                "collaboration_mode","system_instructions","instructions","multi_agent_mode","plugins_instructions",
                                "model_instructions","developer","turn_aborted") if "<"+t in text[:800]]})
        elif kind=="instructions" and row.get("text")==SYSTEM:pass
        elif kind=="additional_tools" and type(row.get("declarations")) is str:pass
        elif repair and kind=="custom_tool_call" and row.get("input") in repair.actions:pass
        elif repair and kind=="custom_tool_call_output" and row.get("output") in repair.outputs:pass
        elif kind=="custom_tool_call" and row.get("input")==NONCE_JS:pass
        elif kind=="custom_tool_call_output":
            r=wire(row.get("output"))
            matches=re.findall(r"\bFIXTURE_NONCE_[0-9a-f]{32}\b",r)
            if len(r)>900 or len(matches)!=1:flags.append("unexpected_tool_result")
        else:flags.append("unexpected_history_kind")
    if seen_task!=1:flags.append("unexpected_user_task")
    return sorted(set(flags))


def exact_return(detail):
    try:
        rows=json.loads(detail)
        return len(rows)==1 and rows[0].get("type")=="custom_tool_call" and rows[0].get("namespace")=="functions" and rows[0].get("name")=="exec" and rows[0].get("input")==NONCE_JS
    except (TypeError,ValueError,KeyError):return False


# This is an explicit fixture projection, NOT part of the general server. The isolated
# real client first calls a local rejecting endpoint. Keep only a digest of its exact
# generated prefix, not its hidden instructions. The next invocation by the same
# executable must match byte for byte (only the random item IDs are excluded).
def fixture_shape(body):
    rows=body.get("input",[])
    if not isinstance(rows,list) or len(rows)>20:raise ValueError("fixture_shape")
    prefix=[];rest=[];dut=None;seen_task=False
    for row in rows:
        kind=row.get("type"); role=row.get("role")
        if kind in ("custom_tool_call","custom_tool_call_output"):
            rest.append(row);continue
        if rest: raise ValueError("unexpected_new_context")
        if kind=="additional_tools" and role=="developer" and not prefix:
            choices=[t for n in row.get("tools",[]) if n.get("type")=="namespace" and n.get("name")=="functions"
                     for t in n.get("tools",[]) if t.get("name")=="exec" and t.get("type")=="custom"]
            if len(choices)!=1:raise ValueError("exec_contract_missing")
            fmt=choices[0].get("format")
            if not isinstance(fmt,dict) or fmt.get("type")!="grammar" or fmt.get("syntax")!="lark":raise ValueError("changed_grammar")
            exact="\nstart: pragma_source | plain_source\npragma_source: PRAGMA_LINE NEWLINE SOURCE\nplain_source: SOURCE\n\nPRAGMA_LINE: /[ \\t]*\\/\\/ @exec:[^\\r\\n]*/\nNEWLINE: /\\r?\\n/\nSOURCE: /[\\s\\S]+/\n"
            if fmt.get("definition")!=exact:raise ValueError("changed_grammar")
            dut={"type":"custom","name":"exec","description":"Only the exact synthetic, no-system-access nonce expression in the user task is permitted.","format":fmt}
        elif kind=="message" and role in ("developer","user"):
            parts=row.get("content")
            if not isinstance(parts,list) or not parts or not all(isinstance(p,dict) and p.get("type")=="input_text" and isinstance(p.get("text"),str) for p in parts):
                raise ValueError("unexpected_message_shape")
            if role=="user":
                for part in parts:
                    if not seen_task and part["text"]==TASK:seen_task=True
                    elif not seen_task and re.fullmatch(r"(?s)\s*<environment_context>.*?</environment_context>\s*",part["text"]):pass
                    else:raise ValueError("unexpected_user_text")
        else:raise ValueError("unexpected_prefix_item")
        prefix.append({k:v for k,v in row.items() if k!="id"})
    if not seen_task or not dut:raise ValueError("incomplete_prefix")
    if body.get("instructions") not in (None,SYSTEM):raise ValueError("nonfixture_instructions")
    if body.get("tools") not in (None,[]):raise ValueError("nonfixture_top_tools")
    return digest(wire(prefix).encode()),dut,rest


def project(body,signature,repair=None):
    signature_now,tool,rest=fixture_shape(body)
    if not secrets.compare_digest(signature_now,signature):raise ValueError("generated_prefix_changed")
    result=[{"type":"message","role":"developer","content":[{"type":"input_text","text":SYSTEM}]},
            {"type":"message","role":"user","content":[{"type":"input_text","text":TASK}]}]
    if repair:
        tool["description"]="Use only the exact synthetic repair instructions from the task."
        if rest:result.extend(repair.replay(rest))
        elif repair.actions:raise ValueError("missing_history")
    elif rest:
        if len(rest)!=2 or rest[0].get("type")!="custom_tool_call" or rest[0].get("name")!="exec" or rest[0].get("namespace")!="functions" or rest[0].get("input")!=NONCE_JS or rest[0].get("status")!="completed":
            raise ValueError("unexpected_replay")
        call_id=rest[0].get("call_id")
        if not call_id or rest[1].get("type")!="custom_tool_call_output" or rest[1].get("call_id")!=call_id:raise ValueError("unpaired_result")
        parts=rest[1].get("output")
        if not (isinstance(parts,list) and len(parts)==2 and all(isinstance(p,dict) and set(p)=={"type","text"} and p["type"]=="input_text" for p in parts)
                and re.fullmatch(r"Script completed\nWall time [0-9]+(?:\.[0-9]+)? seconds\nOutput:\n",parts[0]["text"]) and CANDIDATE.fullmatch(parts[1]["text"])):
            raise ValueError("unexpected_custom_result")
        result.extend([dict(rest[0]),{**rest[1],"output":parts[1]["text"]}])
    return {**body,"tools":[{"type":"namespace","name":"functions","description":"Client-only fixture","tools":[tool]}],"input":result}


class Capture(BaseHTTPRequestHandler):
    def log_message(self,*_):pass
    def do_POST(self):
        try:
            if self.path!="/v1/responses" or self.headers.get("Authorization")!="Bearer "+self.server.key:raise ValueError("not_fixture_client")
            n=int(self.headers.get("Content-Length",0))
            if not 0<n<=1000000:raise ValueError("bad_length")
            body=json.loads(self.rfile.read(n))
            signature,_,rest=fixture_shape(body)
            if rest or self.server.signature:raise ValueError("repeated_capture")
            self.server.signature=signature
        except (KeyError,ValueError,TypeError):self.server.signature=None
        data=b'{"error":{"code":"calibration_only","message":"Offline fixture calibration only."}}'
        self.send_response(400);self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)


def main(exe,live=False,projection=False,lane="A",repair_mode=False):
    started=time.monotonic()
    global SYSTEM,TASK
    repair=None
    if repair_mode:
        if not projection:raise ValueError("repair requires --fixture-projection")
        import parity_repair_fixture as rf
        SYSTEM,TASK=rf.SYSTEM,rf.TASK
    rounds=3 if repair_mode else 2
    if lane not in ("A","B"): raise ValueError("invalid lane")
    if live and not os.environ.get("QT_QPA_PLATFORM"):os.environ["QT_QPA_PLATFORM"]="offscreen"
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    if not live:os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
    app=QApplication([])
    with tempfile.TemporaryDirectory(prefix="dw-lane-",ignore_cleanup_errors=repair_mode,dir=Path(os.environ["LOCALAPPDATA"])/"Temp" if repair_mode else None) as temporary:
        root=Path(temporary);work=root/("边界 样例" if repair_mode else "empty");work.mkdir()
        token=secrets.token_urlsafe(32);env=sandbox_env(root,token)
        if repair_mode:repair=rf.Repair(work,env,"FIXTURE_"+secrets.token_hex(20))
        private=(token,str(root),str(Path.home()),os.getenv("COMPUTERNAME",""))
        state={"mode":"repair" if repair else "nonce","lane":lane,"live":live,"explicit_fixture_projection":projection,"passed":False,"http_requests":0,"authorized_dispatches":0,"published_tools":0,"preflight_passed":False,"blockers":[]}
        if live:
            from windowbridge.workspace import Window,History,request
            from windowbridge.api.workspace_controller import NativeController
            window=Window(History(":memory:"),offline=True)
            window.states[lane]=request(lane)
            sch=window.states[lane]
            if not (window.verified(lane) and window.available(lane) and sch.get("sessionBound") is True and
                    (sch.get("stage")=="idle" or (sch.get("stage") in ("timed_out","cancelled") and sch.get("cancelVersion")==1) or (sch.get("stage")=="answered" and sch.get("seen") is True))):
                state["blockers"]=[lane+"_not_verified_bound_and_idle"];return state
        server,rt=start(0,token,native=True,lanes=(lane,),native_timeout=130,
                        resource_path=str(root/"resources.sqlite"),scheduler_path=str(root/"scheduler.sqlite"),
                        codex_agent=AgentConfig(frozenset({"functions.exec"})))
        signature=None
        cls=server.RequestHandlerClass;reader=cls.read_body;writer=cls.write
        def observed(self,*args,**kwargs):
            b=reader(self,*args,**kwargs)
            if isinstance(b,dict):
                state["http_requests"]+=1
                if state["http_requests"]>rounds: raise Invalid("No extra test round permitted.","fixture_round_limit",409)
                outs=[i for i in b.get("input",[]) if i.get("type")=="custom_tool_call_output"]
                if outs:
                    m=re.findall(r"\bFIXTURE_NONCE_[0-9a-f]{32}\b",wire(outs))
                    if len(m)==1:state["result_digest"]=digest(m[0].encode("ascii"))
                if projection:
                    try:b=project(b,signature,repair)
                    except (TypeError,KeyError,ValueError) as exc:
                        state["blockers"]=[str(exc) if isinstance(exc,ValueError) else "unrecognized_projection"]
                        raise Invalid("Unexpected data in this isolated fixture; not sent.","fixture_preflight_denied",403)
            return b
        def observed_write(self,code,obj):
            if code>=400 and isinstance(obj,dict):
                e=obj.get("error",{});state["http_error"]=[code,e.get("code"),e.get("param")]
            return writer(self,code,obj)
        cls.read_body,cls.write=observed,observed_write
        stop=threading.Event()
        if live:
            from windowbridge.responses_protocol import Invalid
            class Restricted(NativeController):
                def consent(self,call,detail,*,returning=False):
                    if returning:
                        if repair:
                            if not repair.authorize(detail):
                                state["blockers"]=["unexpected_proposal"];return False
                        elif not exact_return(detail) or state["published_tools"]!=0:return False
                        state["published_tools"]+=1
                        return True
                    errors=guard(call,private,repair=repair)
                    state["blockers"]=errors
                    if errors or state["authorized_dispatches"]>=rounds:return False
                    state["preflight_passed"]=True;state["authorized_dispatches"]+=1
                    return call.live()
                def state(self,lane,status):
                    before=set(self.finalizing)
                    try:
                        return super().state(lane,status)
                    except Invalid as exc:
                        state["upstream_rejection"]=[exc.status,exc.code]
                        raise
                    finally:
                        if lane in before and lane not in self.finalizing:
                            owned=self.owned.get(lane)
                            if owned is not None and owned.reply.done():
                                state["http_terminal_status"]=owned.reply.result()[0]
            ctl=window.native_api=Restricted(window,rt,(lane,),True,())
            ctl.pump()
        else:
            rt.verified_generations={lane:"synthetic-preflight"}
        done=threading.Event()
        unclaimed={}
        def drive():
            if live:
                ctl.pump()
                current=window.states.get(lane,{})
                owned=ctl.owned.get(lane)
                lease=owned.native_lease if owned else None
                if lease and (current.get("generation"),current.get("mid"))==(lease.generation,lease.mid):
                    stage=current.get("stage")
                    trace=state.setdefault("lane_stages",[])
                    if not trace or trace[-1]!=stage:trace.append(stage)
                    if stage=="received" and current.get("cancelVersion")==1:
                        now=time.monotonic()
                        if now-unclaimed.setdefault(lease.mid,now)>=75 and not state.get("cancel_requested"):
                            if ctl.cancel_active(lane):
                                state["cancel_requested"]=True
                                state["blockers"]=["notification_not_claimed"]
                    else:
                        unclaimed.pop(lease.mid,None)
                if ctl.is_held(lane) and lane not in window.busy and window.next[lane]<=time.monotonic():
                    window.task(lane,"poll",lambda:request(lane))
                if done.is_set() and lane not in window.busy and not ctl.is_held(lane):app.quit()
            else:
                pair=rt.get_for({lane:"synthetic-preflight"})
                if pair:
                    call,_=pair
                    from windowbridge.children import command
                    call.text=command(call.astra_child,call.native_lease.mid,call.agent_prompt,"",limit=720000)
                    state["extra_client_items"]=[];state["blockers"]=guard(call,private,state["extra_client_items"]);state["preflight_passed"]=not state["blockers"]
                    call.finish(403,{"error":{"code":"local_preflight_only","message":"No live dispatch."}})
                if done.is_set():app.quit()
        timer=QTimer();timer.timeout.connect(drive);timer.start(100)
        inst=root/"fixture-instructions.txt";inst.write_text(SYSTEM,encoding="utf-8")
        cfg=['model_provider="fixture"','model_providers.fixture.name="A synthetic nonce"',
             f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
             'model_providers.fixture.env_key="DW_LOCAL_TEST"','model_providers.fixture.wire_api="responses"',
             'model_providers.fixture.request_max_retries=0','model_providers.fixture.stream_max_retries=0',
             'analytics.enabled=false','feedback.enabled=false','check_for_update_on_startup=false',
             'sandbox_mode="read-only"', 'model_instructions_file='+json.dumps(inst.as_posix())]
        if repair:
            cfg[-2]='sandbox_mode="workspace-write"'
            cfg.extend(['windows.sandbox="elevated"','sandbox_workspace_write.exclude_tmpdir_env_var=true','sandbox_workspace_write.exclude_slash_tmp=true'])
        (root/"codex_home"/"config.toml").write_text("\n".join(cfg)+"\n",encoding="utf-8")
        cmd=[str(exe),"exec","--ephemeral","--skip-git-repo-check","--sandbox","workspace-write" if repair else "read-only","--json","-m","gpt-6.2-astra",TASK]
        if projection:
            capture=ThreadingHTTPServer(("127.0.0.1",0),Capture)
            capture.key=token;capture.signature=None
            calibration=threading.Thread(target=capture.serve_forever,daemon=True);calibration.start()
            cfgfile=root/"codex_home"/"config.toml"
            original=cfgfile.read_text(encoding="utf-8")
            try:
                cfgfile.write_text(original.replace(f"127.0.0.1:{server.server_port}/v1",f"127.0.0.1:{capture.server_port}/v1"),encoding="utf-8")
                subprocess.run(cmd,env=env,cwd=work,stdin=subprocess.DEVNULL,capture_output=True,timeout=35)
            finally:
                cfgfile.write_text(original,encoding="utf-8")
                capture.shutdown();capture.server_close();calibration.join(2)
            signature=capture.signature
            state["locally_calibrated"]=bool(signature)
            if not signature:
                state["blockers"]=["fixture_calibration_failed"];timer.stop();server.shutdown();server.server_close();rt.close();return state
        def cli():
            try:
                cp=subprocess.run(cmd,
                    env=env,cwd=work,stdin=subprocess.DEVNULL,capture_output=True,timeout=rounds*145 if live else 45)
                state["cli_exit"]=cp.returncode
                state["failure_tags"]=[k for k in ("timeout","invalid","denied","rejected","expired","unavailable","cancelled","failed","mismatch","unsupported") if k in (cp.stdout+cp.stderr).decode(errors="replace").lower()]
                for s in cp.stdout.splitlines():
                    if s.startswith(b"{"):
                        r=json.loads(s);t=r.get("item",{}).get("text","")
                        if r.get("type") in ("error","turn.failed"):
                            details=wire(r)
                            for private_value in private:
                                if private_value:
                                    details=details.replace(private_value,"<redacted>")
                            details=re.sub(r"(?i)[a-z]:[\\/][^\\\" ]+","<redacted-path>",details)
                            state.setdefault("client_failures",[]).append(details[:1200])
                        if r.get("type")=="item.completed" and CANDIDATE.fullmatch(t) and digest(t.encode())==state.get("result_digest"):
                            state["final_matches"]=True
                        if repair and r.get("type")=="item.completed" and r["item"].get("type")=="agent_message":
                            state["final_matches"]=all(x in t.replace(" ","") for x in (repair.marker,"0<=n<=8","OK","fixture.pyz"))
                state["passed"]=bool(live and state["cli_exit"]==0 and state.get("final_matches") and state["authorized_dispatches"]==rounds and state["published_tools"]==rounds-1)
            finally:done.set()
        th=threading.Thread(target=cli,daemon=True);th.start()
        QTimer.singleShot(rounds*145000+20000 if live else 50000,app.quit)
        app.exec();timer.stop();server.shutdown();server.server_close();rt.close();th.join(2)
        if repair:
            state["verified"]=repair.verify(state)
            state["passed"]=state["passed"] and state["verified"]
            if state["passed"]:
                folder=Path("dist")/("live-repair-"+state["marker_sha256"][:12])
                folder.mkdir(parents=True,exist_ok=False)
                (folder/"fixture.pyz").write_bytes((work/"fixture.pyz").read_bytes())
                (folder/"measure.diff").write_bytes(subprocess.check_output(["git","diff","--","measure.py"],cwd=work,env=env))
                state["evidence_dir"]=folder.name
        state["elapsed"]=round(time.monotonic()-started,2)
        return state


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--codex",required=True,type=Path);p.add_argument("--mode",choices=("nonce","repair"),required=True)
    m=p.add_mutually_exclusive_group(required=True);m.add_argument("--preflight",action="store_true");m.add_argument("--live-a",action="store_true");m.add_argument("--live-b",action="store_true")
    p.add_argument("--fixture-projection",action="store_true",help="Explicit test-only synthetic context; never enable on normal client traffic")
    a=p.parse_args();r=main(a.codex.resolve(strict=True),a.live_a or a.live_b,a.fixture_projection,"B" if a.live_b else "A",a.mode=="repair");print(json.dumps(r,ensure_ascii=True))
    sys.exit(0 if (r["passed"] if (a.live_a or a.live_b) else r["preflight_passed"]) else 1)
