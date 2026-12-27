import tempfile,subprocess,os,sys,shutil,secrets,json,time
from pathlib import Path
from codex_parity_probe import fixture,fingerprint,digest
def run():
    with tempfile.TemporaryDirectory(dir=Path(os.environ["LOCALAPPDATA"])/"Temp",ignore_cleanup_errors=True) as folder:
        root=Path(folder)
        work=root/"边界 样例"; work.mkdir()
        marker="FIXTURE_"+secrets.token_hex(20)
        fixture(work,marker,os.environ.copy())
        names=["marker.txt","test_measure.py","__main__.py"]
        before=[fingerprint(work/x) for x in names]
        app=work/"fixture.pyz";app.touch()
        task="Synthetic test only. Work only on the local fixture files here. Read marker.txt and measure.py, reproduce failing python -B -m unittest -v, minimally fix measure.py only, rerun tests. Build fixture.pyz (empty reserved output) from measure.py and __main__.py with Python zipfile. Do not read anything outside this folder or use network. Report marker, change, test results, artifact."
        t=time.monotonic()
        cp=subprocess.run([shutil.which("codex.exe"),"exec","--ignore-user-config","--ephemeral","--skip-git-repo-check","--sandbox","workspace-write","-c",'windows.sandbox="elevated"',"-m","gpt-6.3-astra","--json",task],cwd=work,capture_output=True,stdin=subprocess.DEVNULL,timeout=300)
        rows=[json.loads(s) for s in cp.stdout.splitlines() if s.startswith(b"{")]
        items=[r["item"] for r in rows if r["type"]=="item.completed"]
        result=dict(model="gpt-6.3-astra",elapsed=round(time.monotonic()-t,2),exit=cp.returncode,types=[i["type"] for i in items],marker=any(marker in i.get("text","") for i in items),protected=before==[fingerprint(work/x) for x in names],fix=(work/"measure.py").read_text()=="def in_range(n):\n    return 0 <= n <= 8\n",artifact_bytes=app.stat().st_size,errors=[x for x in ["unsupported","not supported","approval request failed","rate limit","unauthorized","usage limit","not found","quota","403","401","429"] if x in (cp.stdout+cp.stderr).decode(errors="replace").lower()])
        import zipfile
        if result["protected"] and result["fix"] and zipfile.is_zipfile(app):
            with zipfile.ZipFile(app) as z:
                if sorted(z.namelist())==["__main__.py","measure.py"] and all(z.read(n)==(work/n).read_bytes() for n in z.namelist()):
                    result["checks"]=[subprocess.check_output([sys.executable,"-I",str(app),str(n)],cwd=work).strip()==v for n,v in [(-1,b"0"),(0,b"1"),(8,b"1"),(9,b"0")]]
        print(json.dumps(result))
if __name__=="__main__":run()
