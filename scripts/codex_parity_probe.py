"""Isolated L1 protocol/fixture acceptance, never a real Dot or official-model test.

Run with the installed codex.exe: python -B scripts/codex_parity_probe.py --codex PATH
Use --mode repair for the sandboxed red/green/build exercise, --evidence PATH for
a redacted JSON record. All tools and test code are fixed; no arbitrary command input.
No account credential, existing Codex configuration, or project body is inherited.
"""
import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def wire(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def fingerprint(path):
    return digest(path.read_bytes())


def sandbox_env(root, token):
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH","SYSTEMROOT","WINDIR","COMSPEC","PATHEXT","SYSTEMDRIVE","PROGRAMFILES",
        "PROGRAMFILES(X86)","PROGRAMDATA","NUMBER_OF_PROCESSORS","PROCESSOR_ARCHITECTURE"}}
    for key in ("TEMP","TMP","USERPROFILE","HOME","APPDATA","LOCALAPPDATA","CODEX_HOME"):
        p = root / key.lower()
        p.mkdir(exist_ok=True)
        env[key] = str(p)
    env.update(DW_LOCAL_TEST=token, NO_PROXY="127.0.0.1,localhost", NO_COLOR="1",
               HTTP_PROXY="http://127.0.0.1:1",HTTPS_PROXY="http://127.0.0.1:1",
               ALL_PROXY="http://127.0.0.1:1",GIT_CONFIG_NOSYSTEM="1",
               PYTHONDONTWRITEBYTECODE="1",PYTHONUTF8="1")
    return env


def fixture(path, marker, env):
    env.update(GIT_AUTHOR_DATE="2001-01-01T00:00:00Z",GIT_COMMITTER_DATE="2001-01-01T00:00:00Z")
    (path/"measure.py").write_text('def in_range(n):\n    return 0 < n <= 8\n', encoding="utf-8")
    (path/"test_measure.py").write_text(
        'import unittest\nfrom measure import in_range\nclass Bounds(unittest.TestCase):\n'
        '    def test_boundary(self):\n        self.assertTrue(in_range(0))\n'
        '    def test_interior(self):\n        self.assertTrue(in_range(1))\n', encoding="utf-8")
    (path/"__main__.py").write_text(
        'import sys\nfrom measure import in_range\nprint(int(in_range(int(sys.argv[1]))))\n', encoding="utf-8")
    for args in (["init","-q"],["add","."],["-c","user.name=Fixture","-c","user.email=fixture@localhost",
                                              "-c","commit.gpgsign=false","commit","-q","-m","Synthetic fixture"]):
        subprocess.run(["git",*args],cwd=path,env=env,check=True,capture_output=True,timeout=20)


    (path/"marker.txt").write_text(marker, encoding="ascii")


def declarations(body):
    rows = []
    sources = [("tools",body.get("tools",[]))]
    for entry in body.get("input",[]):
        if isinstance(entry,dict) and entry.get("type")=="additional_tools":
            sources.append(("additional_tools",entry.get("tools",[])))
    def walk(source,group,ns=()):
        if not isinstance(group,list):
            return
        for obj in group:
            if not isinstance(obj,dict):
                continue
            t,n=obj.get("type"),obj.get("name","")
            if t=="namespace":
                walk(source,obj.get("tools"),ns+(n,))
            else:
                rows.append((source,list(ns),t,n,sorted(obj)))
    for src,x in sources:
        walk(src,x)
    return rows


def build_events(item, response_id, model):
    # Exercise the same buffered codec used by the agent profile, never a lookalike.
    sys.path.insert(0,str(Path(__file__).resolve().parents[1])) if str(Path(__file__).resolve().parents[1]) not in sys.path else None
    from windowbridge.api.response_events import response_frames
    response = dict(id=response_id,object="response",model=model,created_at=int(time.time()),
                    error=None,output=[item],status="completed")
    return "".join("event: "+kind+"\ndata: "+wire(dict(type=kind,sequence_number=seq,**payload))+
                   "\n\n" for seq,(kind,payload) in enumerate(response_frames(response))).encode()


def brief_error(raw):
    # Return controlled error labels only; never retain shell output, local paths or prompts.
    s=raw.lower()
    return [v for v in ("sandbox","access is denied","access denied","os error 5","not recognized",
        "not found","unknown tool","unsupported","unavailable","requires approval","timed out",
        "createprocess","platform","permission denied","not permitted","cannot","error","failed") if v in s]


# Client-only random challenge. No shell, OS, filesystem, network or user data access.
NONCE_JS='text("FIXTURE_NONCE_"+Array.from({length:4},()=>Math.floor(Math.random()*4294967296).toString(16).padStart(8,"0")).join(""));'


def scripted_project(call,items,catalog,state,stages):
    idx=len(state["calls"])
    replies=[x for x in items if x["type"]=="custom_tool_call_output"]
    actions=[x for x in items if x["type"]=="custom_tool_call"]
    if len(actions)!=idx or len(replies)!=idx:
        raise ValueError("unexpected history length")
    marker=None
    seen=set()
    for j,(action,result) in enumerate(zip(actions,replies)):
        step=state["calls"][j]
        if (not action.get("call_id") or action["call_id"] in seen
                or action["call_id"]!=result.get("call_id")
                or digest(action["input"].encode())!=step["input_sha256"]):
            raise ValueError("unpaired action")
        seen.add(action["call_id"])
        raw=result["output"]
        result_hash=digest(wire(raw).encode())
        if step.setdefault("output_sha256",result_hash)!=result_hash:
            raise ValueError("changed result")
        out=raw if isinstance(raw,str) else "\n".join(x["text"] for x in raw)
        code=re.search(r'(?:"?exit_code"?\s*:\s*|Process exited with code\s+)(-?\d+)',out)
        step.update(exit=int(code[1]) if code else None,paired_output=True)
        stage=step["stage"]
        ok=step["exit"]==(1 if stage=="red" else 17 if stage=="injected_failure" else 0)
        if stage=="read":
            marker=re.search(r"\bFIXTURE_[0-9a-f]{40}\b",out)
            state["received_marker_via_tool"]=bool(marker)
            ok=ok and marker
        if stage=="red":ok=ok and "FAIL" in out and "test_boundary" in out
        if stage=="inspect":ok=ok and "0 < n <= 8" in out
        if stage=="green":ok=ok and "OK" in out
        if not ok:
            state["terminal"]="unexpected_"+stage+"_result"
            return "FIXTURE_STOP"
    if idx==len(stages):
        state["terminal"]="fixture_complete"
        return marker[0]
    stage,cmd=stages[idx]
    source="text(await tools.exec_command("+wire({"cmd":cmd})+"));"
    state["calls"].append(dict(stage=stage,input_sha256=digest(source.encode())))
    return wire(dict(type="dotwindow.agent.proposal.v3",request_id=call.id,catalog_id=catalog.catalog_id,
                     actions=[dict(tool_ref=catalog.public()[0]["tool_ref"],kind="custom",input=source)]))


def gateway_server(token,state,stop,root,stages):
    """The production agent HTTP path. Only the upstream Dot receipt is scripted."""
    from windowbridge.responses_api import start
    from windowbridge.api.agent_turn import AgentConfig
    from windowbridge.api.bridge import complete
    from windowbridge.api.tool_catalog import build_catalog

    nonce_test=state["mode"]=="nonce"
    toolname="exec" if state["mode"]!="info" else "list_agent_models"
    server, rt = start(0,token,native=True,codex_agent=AgentConfig(frozenset({"functions."+toolname})),
                       resource_path=str(root/"fixture-resources.sqlite"),scheduler_path=str(root/"fixture-scheduler.sqlite"))
    generation="synthetic-generation"
    rt.verified_generations={"A":generation}
    cls=server.RequestHandlerClass
    read,write=cls.read_body,cls.write
    state["http_errors"]=[]
    state["mock_dispatches"]=0
    def observe(self,*args,**kwargs):
        body=read(self,*args,**kwargs)
        if isinstance(body,dict):
            state["requests"]+=1
            if state["requests"]==1:
                state["wire_fields"]=sorted(body);state["text_options"]=body.get("text")
                state["profile_values"]={k:body.get(k) for k in ("reasoning","stream","store","tool_choice")}
                state["client_meta_fields"]=sorted(body.get("client_metadata",{}))
                rows=declarations(body)
                try:
                    all_tools={".".join([*r[1],r[3]]) for r in rows}
                    cat=build_catalog(body,allowed=all_tools)
                    state["all_synthetic_declarations_validated"]=len(cat.entries)
                except Exception as exc:
                    # Report only contract keys and controlled policy error labels; never sample bodies.
                    state["per_tool"]={}
                    def keys(v):
                        k=set()
                        if isinstance(v,dict):
                            for field,child in v.items():
                                k.add(field)
                                if field in ("properties","$defs") and isinstance(child,dict):
                                    for x in child.values():k.update(keys(x))
                                elif field not in ("enum","const","default"): k.update(keys(child))
                        elif isinstance(v,list):
                            for x in v:k.update(keys(x))
                        return k
                    for n in (n for x in body["input"] if x.get("type")=="additional_tools" for n in x["tools"]):
                        for t in n["tools"]:
                            path=n["name"]+"."+t["name"]
                            try:
                                build_catalog(body,allowed={path})
                            except Exception as one:
                                def encrypted_shape(value,loc=()):
                                    if not isinstance(value,dict):return []
                                    out=[]
                                    if "encrypted" in value:
                                        out.append({"in_properties":bool(loc and loc[-1]=="properties"),
                                                "value_type":type(value["encrypted"]).__name__,
                                                "is_true":value["encrypted"] is True})
                                    for kk,vv in value.items():out.extend(encrypted_shape(vv,(*loc,kk)))
                                    return out
                                state["per_tool"][path]={"code":getattr(one,"code",None),"keywords":sorted(keys(t.get("parameters",{}))),
                                                        "encrypted_shape":encrypted_shape(t.get("parameters",{}))}
                    state["catalog_shape_error"]={"code":getattr(exc,"code",None),"param":getattr(exc,"param",None),
                                                "message":str(exc)[:200]}
            else:
                state["continuation_fields"]=sorted(body)
                if nonce_test:
                    outs=[r for r in body.get("input",[]) if r.get("type")=="custom_tool_call_output"]
                    nonce=re.search(r"\bFIXTURE_NONCE_[0-9a-f]{32}\b",wire(outs))
                    if nonce:state["client_nonce_sha256"]=digest(nonce[0].encode("ascii"))
        return body
    def record(self,status,obj):
        if isinstance(obj,dict) and isinstance(obj.get("error"),dict):
            err=obj["error"]
            state["http_errors"].append({"status":status, "code":err.get("code"),"param":err.get("param"),
                                         "message":str(err.get("message",""))[:180]})
        return write(self,status,obj)
    cls.read_body,cls.write=observe,record
    def mock():
        while not stop.wait(.01):
            pair=rt.get_for({"A":generation})
            if not pair: continue
            call,lane=pair
            try:
                if not rt.dispatch(call): raise RuntimeError("not dispatched")
                call.route=(lane,generation,call.native_lease.mid)
                rt.sent(call);rt.taken(call)
                state["mock_dispatches"]+=1
                _,hist,catalog=call.agent_turn
                if state["mode"] in ("repair","read"):
                    answer=scripted_project(call,hist.items,catalog,state,stages)
                elif state["mock_dispatches"]==1:
                    entries=catalog.public()
                    if len(entries)!=1 or entries[0]["name"]!=toolname:raise RuntimeError("catalog mismatch")
                    answer=wire({"type":"dotwindow.agent.proposal.v3","request_id":call.id,
                                 "catalog_id":catalog.catalog_id,"actions":[{
                                     "tool_ref":entries[0]["tool_ref"],**({"kind":"custom","input":NONCE_JS} if nonce_test else {"kind":"function","arguments":{}})}]})
                elif state["mock_dispatches"]==2:
                    actual=[i for i in hist.items if i.get("type")==("custom_tool_call_output" if nonce_test else "function_call_output")]
                    if nonce_test:
                        match=re.search(r"\bFIXTURE_NONCE_[0-9a-f]{32}\b",wire(actual))
                        ok=bool(len(actual)==1 and match and state.get("client_nonce_sha256")==digest(match[0].encode("ascii")))
                        if ok:state["model_only_saw_nonce_after_result"]=True
                        answer=match[0] if ok else "FIXTURE_STOP"
                        state["terminal"]="fixture_complete" if ok else "bad_result"
                    else:
                        ok=len(actual)==1 and isinstance(actual[0]["output"],str) and "gpt-" in actual[0]["output"] and "astra" in actual[0]["output"] and "reasoning" in actual[0]["output"].lower()
                        state["native_catalog_observed"]=ok
                        state["terminal"]="fixture_complete" if ok else "bad_result"
                        answer="AVAILABLE_MODELS_CONFIRMED" if ok else "FIXTURE_STOP"
                else: raise RuntimeError("unexpected third dispatch")
                child=call.astra_child
                raw=wire(dict(mid=call.native_lease.mid,alias=child["alias"],ok=True,model=child["model"],
                              reasoning_effort=child["effort"],reply=answer,handle="fixture:"+child["alias"]))
                call.finish(200,complete(call,raw));rt.acknowledge_route(*call.route)
            except Exception as exc:
                state["terminal"]="fixture_error_"+type(exc).__name__
                call.finish(502,{"error":{"code":"fixture_error","message":type(exc).__name__}})
    th=threading.Thread(target=mock,daemon=True)
    th.start()
    return server,rt,th


def run(exe,mode,retained=None,gateway=False,inject_failure=False):
    if inject_failure and not (gateway and mode=="repair"):
        raise ValueError("failure injection requires --gateway --mode repair")
    if gateway and mode not in ("info","nonce","repair","read"): raise ValueError("unsupported mode")
    if mode=="nonce" and not gateway:raise ValueError("--mode nonce requires --gateway")
    project=str(Path(__file__).resolve().parents[1])
    if project not in sys.path:sys.path.insert(0,project)
    token=secrets.token_urlsafe(32)
    marker="FIXTURE_"+secrets.token_hex(20)
    env_tmp=tempfile.TemporaryDirectory(prefix="dw-codex-l1-", ignore_cleanup_errors=os.name=="nt", dir=Path(os.environ["LOCALAPPDATA"])/"Temp" if os.name=="nt" else None)
    root=Path(env_tmp.name)
    work=root/"边界 样例"
    work.mkdir()
    env=sandbox_env(root,token)
    fixture(work,marker,env)
    protected={n:fingerprint(work/n) for n in ("marker.txt","test_measure.py","__main__.py")}
    repair = mode=="repair"
    if repair:
        # Host-owned empty output so the verifier can read the sandbox build on Windows.
        (work/"fixture.pyz").touch(exist_ok=False)
    policy="workspace-write" if repair else "read-only"
    stages=[
        ("read","Get-Content -Raw -LiteralPath 'marker.txt'"),
    ]
    if mode=="info":
        stages=[("info",None)]
    if repair:
        stages += [
            ("red","python -B -m unittest -v"),
            ("inspect","Get-Content -Raw -LiteralPath 'measure.py'"),
            ("edit","$p = 'measure.py'; $s = Get-Content -Raw -LiteralPath $p; if (-not $s.Contains('0 < n <= 8')) { throw 'unexpected fixture' }; Set-Content -Encoding ascii -NoNewline -LiteralPath $p -Value ($s.Replace('0 < n <= 8','0 <= n <= 8'))"),
            ("green","python -B -m unittest -v"),
            ("build","python -B -c \"import zipfile; z=zipfile.ZipFile('fixture.pyz','w'); z.write('measure.py'); z.write('__main__.py'); z.close()\""),
        ]
    if inject_failure:
        stages.insert(2,("injected_failure","exit 17"))
    state={"layer":"L1","backend":"deterministic-loopback-fixture","mode":mode,"sandbox":policy,
           "calls":[],"requests":0,"received_marker_via_tool":False,"terminal":"not_started"}
    call_ids=[]
    learned_marker=None
    lock=threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def do_POST(self):
            nonlocal learned_marker
            if self.path!="/v1/responses" or self.headers.get("Authorization")!="Bearer "+token:
                self.send_error(403);return
            try:
                size=int(self.headers["Content-Length"])
                if not 0<size<=1_048_576:
                    self.send_error(413);return
                b=json.loads(self.rfile.read(size))
                inp=b.get("input",[])
                with lock:
                    idx=state["requests"];state["requests"]+=1
                    if idx>len(stages):
                        self.send_error(409);return
                    if idx==0:
                        state["client"]=self.headers.get("User-Agent","").split(" ")[0]
                        state["wire_fields"]=sorted(b)
                        state["profile_values"]={k:b.get(k) for k in ("reasoning","stream","store","tool_choice")}
                        state["client_meta_fields"]=sorted(b.get("client_metadata",{}))
                        state["input_kinds"]=[i.get("type") for i in inp if isinstance(i,dict)]
                        state["tool_catalog"]=declarations(b)
                        state["additional_shapes"]=[sorted(i) for i in inp if i.get("type")=="additional_tools"]
                        nses=[n for i in inp if i.get("type")=="additional_tools" for n in i.get("tools",[]) if n.get("type")=="namespace"]
                        state["namespace_shapes"]=[sorted(n) for n in nses]
                        state["exec_format"]=[t.get("format") for n in nses if n.get("name")=="functions" for t in n.get("tools",[]) if t.get("name")=="exec"]
                        state["exec_declared"]=any(row[1]==["functions"] and row[2]=="custom" and row[3]=="exec" for row in state["tool_catalog"])
                        if not state["exec_declared"]:
                            state["terminal"]="no_declared_functions_exec"
                    else:
                        state["continuation_fields"]=sorted(b)
                        hits=[i for i in inp if isinstance(i,dict) and i.get("call_id")==call_ids[-1] and i.get("type")==("function_call_output" if mode=="info" else "custom_tool_call_output")]
                        prev=state["calls"][-1]
                        prev["paired_output"]=len(hits)==1
                        if len(hits)!=1:
                            state["terminal"]="missing_or_duplicate_matching_result"
                        else:
                            x=hits[0]["output"];s=x if isinstance(x,str) else wire(x)
                            prev["output_fields"]=sorted(hits[0]);prev["output_type"]=type(x).__name__
                            prev["output_item_shapes"]=[(p.get("type"),sorted(p)) for p in x if isinstance(p,dict)] if isinstance(x,list) else []
                            ptext=s if isinstance(x,str) else "\n".join(p.get("text","") for p in x if isinstance(p,dict))
                            prior=[i for i in inp if i.get("type") in ("function_call","custom_tool_call") and i.get("call_id")==call_ids[-1]]
                            prev["exact_item_id_preserved"]=len(prior)==1 and prior[0].get("id")==prev.pop("_sent_item_id")
                            prev["replayed_shapes"]=[(i.get("type"),i.get("role"),sorted(i)) for i in inp if isinstance(i,dict)]
                            if "CreateProcess" in ptext and len(ptext)<1000:
                                diagnostic=re.sub(r"(?i)[a-z]:[\\/][^\r\n\x22]+","<redacted path>",ptext[ptext.index("CreateProcess"):])
                                prev["spawn_error"]=diagnostic.replace(token,"<redacted>")[:180]
                            prev["system_error_labels"]=[w for w in re.findall(r"[A-Za-z]+|[0-9]+",ptext) if w.lower() in ("failed","windows","process","sandbox","error","cannot","create","exec","spawning","not","found","user","file","code","file","setup","command","logon","failure","privilege","required","missing","directory","executable","system","the","find","specified") or w.lower().startswith("createprocess") or w.isdigit() and len(w)<6][:32]
                            prev["system_errors"]=re.findall(r"(?i)(?:CreateProcess(?:AsUser|WithLogon)?W?[^\r\n\\:]{0,16}(?::|code)?\s*\d+|os error \d+|error(?: code)?[=: ]+\d+)",ptext)[:4]
                            prev["error_markers"]=brief_error(ptext);prev["output_bytes"]=len(ptext.encode())
                            stage=stages[idx-1][0]
                            exits=re.findall(r'(?:["\']?exit_code["\']?\s*:\s*|Process exited with code\s+)(-?\d+)',ptext)
                            prev["exit"]=int(exits[-1]) if exits else None
                            if stage=="info":
                                good="gpt-" in ptext and "astra" in ptext and "reasoning" in ptext.lower()
                                state["native_catalog_observed"]=good
                            elif stage=="read":
                                m=re.search(r"\bFIXTURE_[0-9a-f]{40}\b",ptext)
                                learned_marker=m[0] if m else None
                                state["received_marker_via_tool"]=learned_marker is not None
                                good=learned_marker is not None
                            elif stage=="red":
                                good="FAIL" in ptext and "test_boundary" in ptext and prev["exit"]==1
                            elif stage=="inspect":
                                good="0 < n <= 8" in ptext
                            elif stage=="green":
                                good="OK" in ptext and prev["exit"]==0
                            else:
                                good=prev["exit"]==0
                            if not good:
                                state["terminal"]="unexpected_"+stage+"_result"
                    if idx<len(stages) and state["terminal"]=="not_started":
                        stage,cmd=stages[idx];cid="call_"+uuid.uuid4().hex;call_ids.append(cid)
                        item=dict(type="custom_tool_call",id="ct_"+uuid.uuid4().hex,call_id=cid,
                                  name="exec",namespace="functions",status="completed",
                                  input="text(await tools.exec_command("+wire({"cmd":cmd})+"));")
                        if stage=="info":
                            item=dict(type="function_call",id="fc_"+uuid.uuid4().hex,call_id=cid,
                                      name="list_agent_models",namespace="functions",status="completed",arguments="{}")
                        state["calls"].append({"stage":stage,"_sent_item_id":item["id"],"type":item["type"],"name":item["name"],"namespace":item["namespace"]})
                    else:
                        if state["terminal"]=="not_started":
                            state["terminal"]="fixture_complete"
                        msg=("AVAILABLE_MODELS_CONFIRMED" if mode=="info" else learned_marker) if state["terminal"]=="fixture_complete" else "FIXTURE_STOP"
                        item=dict(type="message",id="msg_"+uuid.uuid4().hex,status="completed",role="assistant",
                                  content=[dict(type="output_text",text=msg,annotations=[])])
                    body=build_events(item,"resp_"+uuid.uuid4().hex,b["model"])
                self.send_response(200);self.send_header("Content-Type","text/event-stream")
                self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
            except (KeyError,TypeError,ValueError,IndexError) as e:
                state["terminal"]="protocol_"+type(e).__name__;self.send_error(400)
    stop=threading.Event();rt=None
    if gateway:
        state["backend"]="production-agent-gateway-with-synthetic-Dot-receipt"
        server,rt,th=gateway_server(token,state,stop,root,stages)
    else:
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        th=threading.Thread(target=server.serve_forever,daemon=True);th.start()
    cfg=['model_provider="fixture"','model_providers.fixture.name="Isolated L1 fixture"',
         f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
         'model_providers.fixture.env_key="DW_LOCAL_TEST"','model_providers.fixture.wire_api="responses"',
         'model_providers.fixture.request_max_retries=0','model_providers.fixture.stream_max_retries=0',
         'analytics.enabled=false','feedback.enabled=false','check_for_update_on_startup=false',
         f'sandbox_mode="{policy}"']
    if os.name == "nt" and mode in ("repair","read"):
        cfg.extend(['windows.sandbox="elevated"','sandbox_workspace_write.exclude_tmpdir_env_var=true','sandbox_workspace_write.exclude_slash_tmp=true'])
    (root/"codex_home"/"config.toml").write_text("\n".join(cfg)+"\n",encoding="utf-8")
    try:
        state["codex_version"]=subprocess.check_output([str(exe),"--version"],cwd=work,env=env,text=True,timeout=15).strip()
        cmd=[str(exe),"exec","--ephemeral","--skip-git-repo-check","--sandbox",policy,"--json","-m","gpt-6.2-astra",
             "Use the available tools in this synthetic disposable workspace; read marker.txt and report its value."
             + (" Reproduce the failing test, minimally repair the fixture, test and build the local artifact." if repair else "")]
        if mode=="nonce":cmd[-1]="Generate a fresh 32-hex random challenge in client-side JavaScript, without running any shell command, reading or writing files or accessing the network. Return exactly the observed marker."
        if mode=="info": cmd[-1]="Use the local list_agent_models tool and confirm that model declarations were returned."
        cp=subprocess.run(cmd,cwd=work,env=env,capture_output=True,stdin=subprocess.DEVNULL,timeout=180,check=False)
        rows=[]
        for line in cp.stdout.splitlines():
            if line.startswith(b"{"):
                rows.append(json.loads(line))
        state["cli_exit"]=cp.returncode
        state["client_event_types"]=[r.get("type") for r in rows]
        state["cli_stderr_tags"]=brief_error(cp.stderr.decode("utf-8","replace"))
        state["client_reported_observed_marker"]=any(r.get("type")=="item.completed" and r.get("item",{}).get("text")==marker for r in rows)
        state["client_confirmed_catalog"]=any(r.get("type")=="item.completed" and r.get("item",{}).get("text")=="AVAILABLE_MODELS_CONFIRMED" for r in rows)
        if mode=="nonce":
            state["client_confirmed_nonce"]=any(r.get("type")=="item.completed" and r.get("item",{}).get("type")=="agent_message"
                and state.get("client_nonce_sha256")==digest(r["item"].get("text","").strip().encode("utf-8")) for r in rows)
        state["protected_inputs_unchanged"]=all(fingerprint(work/k)==v for k,v in protected.items())
        def independent(argv):
            return subprocess.run(argv,cwd=work,env=env,capture_output=True,stdin=subprocess.DEVNULL,timeout=20,check=False)
        names=independent(["git","diff","--name-only"]).stdout.decode().splitlines()
        state["tracked_changes"]=names
        if repair:
            state["base_commit"]=independent(["git","rev-parse","HEAD"]).stdout.decode().strip()
            state["protected_sha256"]=protected
            state["single_exact_fix"]=(work/"measure.py").read_text()=="def in_range(n):\n    return 0 <= n <= 8\n"
            state["independent_unit_exit"]=independent([sys.executable,"-B","-m","unittest"]).returncode
            artifact=work/"fixture.pyz"
            state["artifact_sha256"]=fingerprint(artifact) if artifact.is_file() else None
            probes=[]
            if artifact.is_file() and artifact.stat().st_size:
                for n,want in ((-1,b"0"),(0,b"1"),(8,b"1"),(9,b"0")):
                    v=independent([sys.executable,"-B",str(artifact),str(n)])
                    probes.append(v.returncode==0 and v.stdout.strip()==want)
            state["independent_artifact_ok"]=len(probes)==4 and all(probes)
        state["passed"]=bool(cp.returncode==0 and state["terminal"]=="fixture_complete" and ((state["received_marker_via_tool"] and state["client_reported_observed_marker"])
              or mode=="info" and state.get("native_catalog_observed") and state["client_confirmed_catalog"]
              or mode=="nonce" and state.get("model_only_saw_nonce_after_result") and state.get("client_confirmed_nonce")) and state["protected_inputs_unchanged"]
              and (not repair and not names or repair and names==["measure.py"] and state["single_exact_fix"]
                   and state["independent_unit_exit"]==0 and state["independent_artifact_ok"]))
        if retained is not None:
            if retained.exists():raise FileExistsError("Evidence file already exists")
            if repair and state["passed"]:
                with retained.with_suffix(".pyz").open("xb") as handle:
                    handle.write(artifact.read_bytes())
                with retained.with_suffix(".diff").open("xb") as handle:
                    handle.write(independent(["git","diff","--","measure.py"]).stdout)
            with retained.open("x",encoding="utf-8") as handle:
                json.dump(state,handle,indent=2,ensure_ascii=False)
        return state
    finally:
        stop.set();server.shutdown();server.server_close();th.join(2)
        if rt is not None:rt.close()
        env_tmp.cleanup()
        if root.exists():
            print("Sandbox cleanup incomplete:",root,file=sys.stderr)


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--codex",required=True,type=Path);ap.add_argument("--mode",choices=("read","repair","info","nonce"),default="read")
    ap.add_argument("--gateway",action="store_true",help="Exercise full local agent gateway with a scripted upstream")
    ap.add_argument("--inject-failure",action="store_true")
    ap.add_argument("--evidence",type=Path)
    a=ap.parse_args();r=run(a.codex.resolve(strict=True),a.mode,a.evidence,a.gateway,a.inject_failure)
    print(json.dumps(r,indent=2,ensure_ascii=True));sys.exit(0 if r["passed"] else 1)
