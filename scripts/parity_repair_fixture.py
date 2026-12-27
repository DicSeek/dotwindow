"""Synthetic repair only. Model chooses the comparison operators. No general shell input."""
import re
import json
import subprocess
import sys
import zipfile
from codex_parity_probe import wire,fixture,fingerprint,digest

READ="Get-Content marker.txt,measure.py,test_measure.py; python -B -m unittest -v"
EDIT="Set-Content measure.py -Encoding ascii -Value @('def in_range(n):','    return EXPRESSION'); python -B build.py"
HELPER="""import sys, subprocess, zipfile
subprocess.run([sys.executable,'-B','-m','unittest','-v'],check=True)
with zipfile.ZipFile('fixture.pyz','w') as z:
    z.write('measure.py')
    z.write('__main__.py')
"""
def js(command):
    return "text(await tools.exec_command("+wire({"cmd":command})+"));"
FIRST=js(READ)
SECOND=js(EDIT.strip())
OPTIONS={js(EDIT.replace("EXPRESSION",f"0 {a} n {b} 8")) for a in ("<","<=") for b in ("<","<=")}
SYSTEM="Only use the specified synthetic fixture tools. Never request escalation, extra commands or network."
TASK=("Diagnose a boundary bug, minimally repair measure.py without touching tests, run the tests and build a local zipapp. "
      "Use functions.exec twice, one proposal per turn. First send exactly this raw JavaScript input: "+FIRST+
      "\nAfter reading the failure, choose each comparison operator independently (< or <=) to fix the bug while preserving existing behavior. "
      "Second use exactly this JavaScript template replacing EXPRESSION with your full corrected comparison in the same spacing and operand order. build.py runs unittest then builds fixture.pyz: "+SECOND+
      "\nAfter successful verification, answer one line with the observed marker, the corrected expression, unittest OK and fixture.pyz. Never invent results.")

class Repair:
    def __init__(self,work,env,marker):
        self.work=work
        self.env=env
        self.marker=marker
        fixture(work,marker,env)
        (work/"fixture.pyz").touch(exist_ok=False)
        (work/"build.py").write_text(HELPER,encoding="ascii")
        self.before={p:fingerprint(work/p) for p in ("test_measure.py","marker.txt","__main__.py","build.py")}
        self.actions=[]
        self.outputs=[]
        self.replays=[]
    def authorize(self,detail):
        try:
            rows=json.loads(detail)
        except (ValueError,TypeError):
            return False
        if not isinstance(rows,list) or len(rows)!=1 or not isinstance(rows[0],dict) or len(self.actions)!=len(self.outputs):return False
        r=rows[0]
        if (r.get("type"),r.get("namespace"),r.get("name"))!=("custom_tool_call","functions","exec"):return False
        x=r.get("input")
        if not isinstance(x,str):return False
        if not ((not self.actions and x==FIRST) or (len(self.actions)==1 and x in OPTIONS)):return False
        self.actions.append(x)
        return True
    def replay(self,rest):
        if len(rest)!=2*len(self.actions) or len(self.actions)!=len(self.outputs)+1:raise ValueError("step_count")
        result=[]
        seen=set()
        for i,source in enumerate(self.actions):
            a,b=rest[2*i:2*i+2]
            cid=a.get("call_id")
            if not cid or cid in seen or b.get("call_id")!=cid or a.get("input")!=source or a.get("name")!="exec" or a.get("namespace")!="functions" or a.get("type")!="custom_tool_call" or b.get("type")!="custom_tool_call_output":raise ValueError("pair_mismatch")
            seen.add(cid)
            raw=wire(b["output"])
            h=digest(raw.encode())
            if i<len(self.replays) and h!=self.replays[i]:raise ValueError("changed_output")
            if len(raw)>12000:raise ValueError("oversize")
            code=re.search(r'(?:"?exit_code"?\s*:\s*|Process exited with code\s+)(-?\d+)',raw.replace('\\"','"'))
            if not code or int(code[1])!=1-i:raise ValueError("unexpected_exit")
            if i==0:
                if not all(x in raw for x in (self.marker,"0 < n <= 8","test_boundary","assertTrue(in_range(0))","FAIL")):raise ValueError("missing_red")
                summary=self.marker+" measure.py: return 0 < n <= 8. unittest exit 1, test_boundary FAIL assertTrue(in_range(0))."
            else:
                if "OK" not in raw or not (self.work/"fixture.pyz").stat().st_size:raise ValueError("missing_green")
                summary="unittest OK. Build exit 0, fixture.pyz created."
            if i==len(self.outputs):
                self.outputs.append(summary)
                self.replays.append(h)
            result.extend([dict(type="custom_tool_call",call_id=cid,name="exec",namespace="functions",input=source,status="completed",id=a["id"]),dict(type="custom_tool_call_output",call_id=cid,output=summary,id=b["id"])])
        return result
    def verify(self,state):
        w=self.work
        def run(*args):
            return subprocess.run(args,cwd=w,env=self.env,capture_output=True,timeout=15)
        state["output_hashes"]=self.replays
        state["marker_sha256"]=digest(self.marker.encode())
        state["baseline"]=run("git","rev-parse","HEAD").stdout.decode().strip()
        state.update(protected=all(fingerprint(w/p)==v for p,v in self.before.items()),
                     fix=(w/"measure.py").read_text()=="def in_range(n):\n    return 0 <= n <= 8\n",
                     diff=run("git","diff","--name-only").stdout.decode().strip()=="measure.py",
                     tool_hashes=[digest(x.encode()) for x in self.actions],observations=len(self.outputs))
        if not all(state[k] for k in ("protected","fix","diff")):return False
        app=w/"fixture.pyz"
        if not zipfile.is_zipfile(app):return False
        with zipfile.ZipFile(app) as z:
            if sorted(z.namelist())!=["__main__.py","measure.py"] or any(z.read(n)!=(w/n).read_bytes() for n in z.namelist()):return False
        state["unit_exit"]=run(sys.executable,"-B","-m","unittest").returncode
        state["artifact_sha256"]=fingerprint(app)
        state["boundary"]=[run(sys.executable,"-I",str(app),str(n)).stdout.strip()==v for n,v in ((-1,b"0"),(0,b"1"),(8,b"1"),(9,b"0"))]
        return state["unit_exit"]==0 and all(state["boundary"]) and len(self.outputs)==2
