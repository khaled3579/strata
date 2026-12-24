"""Start a movable Windows Strata session without touching another installation."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/"tools")]
import portable_setup as setup

BASE, SRC = setup.BASE, setup.SOURCES
STATE = BASE/"state"
SETTINGS = BASE/"settings.json"
CATALOG = STATE/"web-models.local.json"
NANO = "strata-mistral5-nano.json"
PROFILES = ("strata-iq3_s.json","strata-datkurai-coder-uncen-iq1_m.json","strata-orca-iq3_xxs.json",NANO)
HOST = "127.0.0.1"
HERE = Path(__file__).resolve()
LOG = STATE/"server.log"


def read(file):
    return json.loads(Path(file).read_text("utf-8-sig"))


def save(file, obj):
    file.parent.mkdir(parents=True, exist_ok=True)
    if file.exists() and read(file)==obj:
        return
    with tempfile.NamedTemporaryFile(dir=file.parent,mode="w",encoding="utf8",delete=False) as h:
        json.dump(obj,h,ensure_ascii=False,indent=2)
        h.write("\n")
    os.replace(h.name,file)


def stored(path):
    path=path.resolve()
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)


def choose():
    # FolderBrowserDialog does not require tkinter on minimal Python distributions.
    command = r"""
Add-Type -AssemblyName System.Windows.Forms
$p=New-Object System.Windows.Forms.FolderBrowserDialog
$p.Description='Strata Portable - Choose models or Strata-data'
$p.ShowNewFolderButton=$false
if ($p.ShowDialog() -eq 'OK') {[Console]::OutputEncoding=[Text.Encoding]::UTF8; [Console]::Write($p.SelectedPath)}
$p.Dispose()
"""
    result=subprocess.check_output(["powershell.exe","-NoProfile","-STA","-Command",command],
                                   encoding="utf-8-sig").strip()
    if not result:
        raise ValueError("No model folder selected. Nothing was changed.")
    return Path(result)


def model_root(opts,cfg):
    if opts.models:
        root=opts.models
    elif opts.choose:
        root=choose()
    else:
        candidates=([ROOT/cfg["models"]] if cfg.get("models") else [])+[ROOT/"models",ROOT/"Strata-data/models"]
        root=next((p for p in candidates if p.is_dir()),None)
        if root is None:
            if opts.check or opts.no_browser or opts.opencode:
                raise ValueError("Pass --models PATH or select a folder with Start-Strata.bat --choose.")
            root=choose()
    root=root.resolve(strict=True)
    if (root/"models").is_dir() and not (root/"params.json").exists():
        root=root/"models"
    if not root.is_dir() or root==Path(root.anchor):
        raise ValueError("Select a specific local model folder.")
    return root


def hardware():
    from serve.model_options import machine
    hw=machine()
    try:
        raw=subprocess.check_output(["nvidia-smi","--query-gpu=index,compute_cap,name",
                "--format=csv,noheader,nounits"],timeout=7,encoding="utf8",errors="replace",
                creationflags=setup.NO_WINDOW)
        for line in raw.splitlines():
            idx,cap,name=map(str.strip,line.split(",",2))
            for card in hw["cards"]:
                if card["index"]==int(idx):
                    card.update(name=name,arch=cap.replace(".",""))
    except (OSError,ValueError,subprocess.SubprocessError):
        pass
    return hw


def select_cards(hw,requested=None):
    cards={card["index"]:card for card in hw["cards"]}
    if not cards:
        raise ValueError("No NVIDIA device detected. Install the NVIDIA driver or use the standard Strata setup for other backends.")
    if requested:
        if not re.fullmatch(r"\d+(,\d+)?",requested):
            raise ValueError("Use --gpus 0 or --gpus 0,1.")
        ids=list(map(int,requested.split(",")))
        if len(set(ids))!=len(ids) or any(i not in cards for i in ids):
            raise ValueError("Selected GPU IDs are not available.")
        return [cards[i] for i in ids]
    ranked=sorted(cards.values(),key=lambda c:(-c["total"],c["index"]))
    if len(ranked)>1 and ranked[1]["total"] >= max(8192,ranked[0]["total"]*.7):
        return sorted(ranked[:2],key=lambda c:(c["total"],c["index"]))
    return ranked[:1]


def expand(value,paths):
    if isinstance(value,dict):
        return {k:expand(v,paths) for k,v in value.items()}
    if isinstance(value,list):
        return [expand(v,paths) for v in value]
    if isinstance(value,str) and value.startswith("@"):
        key,_,tail=value[1:].partition("/")
        return str(paths[key]/tail)
    return value


def find_file(folder,filename):
    for p in (folder/filename,folder.parent/filename):
        if p.is_file():
            return p
    return None


def discover(root):
    """Read filenames only. A downloaded model cannot supply a run config, launcher or plugin."""
    from serve.model_options import flag
    found={}
    for filename in PROFILES:
        cfg=read(SRC/"profiles"/filename)
        if filename==NANO:
            name=cfg["model_name"]
            folder=next((p for p in [root/name,root] if (p/"consolidated-00001-of-00004.safetensors").is_file()),None)
            if folder is None:
                matches=list(root.glob("*/consolidated-00001-of-00004.safetensors"))
                folder=next((p.parent for p in matches if (p.parent/"mistral5-nano-cvec-uncensored.ncb").exists()),None)
            if folder is not None:
                found[filename]=(cfg,folder)
        else:
            native=Path(flag(cfg["args"],"--native"))
            options=[root/native.parent.name/native.name, root/native.name]
            match=next((p for p in options if p.is_file()),None)
            if not match:
                match=next(root.glob("*/"+native.name),None)
            if match is not None:
                found[filename]=(cfg,match)
    return found


def setting_digest(cfg):
    return hashlib.sha256(json.dumps({k:v for k,v in cfg.items() if k!="_portable"},
                                    sort_keys=True).encode()).hexdigest()


def retain(cfg,name,ids,limit=262144):
    """Preserve UI changes across moves. Rebuild all paths from trusted templates."""
    from serve import model_options as mo
    p=STATE/name
    meta={"gpu":ids,"defaults":setting_digest(cfg)}
    if p.is_file():
        previous=read(p)
        old=previous.get("_portable",{})
        if (old.get("gpu")==ids and old.get("defaults")!=setting_digest(previous)
                and previous.get("model_name")==cfg["model_name"]):
            try:
                if name==NANO:
                    from serve import nano_web
                    cfg=nano_web.configured(cfg,nano_web.read_nano(previous))
                else:
                    v=mo.read_options(previous)
                    mtp=mo.flag(cfg["args"],"--mtp") is not None
                    if not mtp: v["spec"]=0
                    if "vision" not in cfg: v["vision"]=False
                    mo.checked(v,dict(options=mo.read_options(cfg),limit=limit,vision="vision" in cfg,mtp=mtp))
                    cfg=mo.configure(cfg,v)
            except (KeyError,ValueError,TypeError) as exc:
                print("Using hardware defaults for",name,exc)
    cfg["_portable"]=meta
    return cfg


def nano_profile(cfg,folder,cards,opts):
    from serve import nano_web
    ids=[c["index"] for c in cards]
    if any(c["total"]<22528 for c in cards):
        raise ValueError("Nano needs at least 22 GiB total on each selected GPU.")
    for i,size in enumerate((19998636842,19978548978,19998712196,3314684526),1):
        p=folder/f"consolidated-{i:05d}-of-00004.safetensors"
        if not p.is_file() or p.stat().st_size!=size:
            raise ValueError(f"Missing or incomplete Nano shard {p.name}")
    for key in ("params.json","tekken.json","consolidated.safetensors.index.json","mistral5-nano-cvec-uncensored.ncb"):
        if not (folder/key).is_file() or not (folder/key).stat().st_size:
            raise ValueError(f"Missing Nano input {key}")
    setup.nano_build([c.get("arch","") for c in cards],opts.offline,opts.rebuild_nano)
    preset=read(SRC/"nano/preset.json")
    preset["devices"]=','.join(map(str,ids))
    cfg.update(gpu=ids, model_dir=str(folder))
    if len(cards)==1:
        preset.pop("draft",None)
        preset.update(floor=.65,segments=False)
        cfg["nano_options"].update(context=8704,confidence=.65,draft=0)
        cfg["web_max_tokens"]=4096
    save(setup.NANO/"preset.json",preset)
    hot=setup.NANO/"hot.txt"
    if not hot.exists() or hot.read_bytes()!=(SRC/"nano/hot.txt").read_bytes():
        shutil.copyfile(SRC/"nano/hot.txt",hot)
    cfg=retain(cfg,NANO,ids)
    nano_web.read_nano(cfg)
    return cfg


def gguf_profile(name,raw,native,root,paths,cards,engine,libs,opts):
    from serve import model_options as mo
    cfg=expand(raw,paths)
    args=cfg["args"]
    ids=[c["index"] for c in cards]
    stamps=mo.Profiles.stamps(native,root)
    limit,ple,_,_=mo.inspect_parts(stamps)
    args[args.index("--native")+1]=str(native)
    args[args.index("--ple-gguf")+1]=ple
    profile=Path(mo.flag(args,"--expert-profile"))
    if not profile.exists():
        profile=find_file(native.parent,profile.name) or ROOT/"data/expert-profile-coder.bin"
        args[args.index("--expert-profile")+1]=str(profile)
    pack=Path(mo.flag(args,"--pack"))
    if not mo.complete(pack):
        # New packs always go in this copy, never into an external model directory.
        pack=BASE/"packs"/pack.name
        pack.parent.mkdir(exist_ok=True)
        args[args.index("--pack")+1]=str(pack)
        cfg["args"]=args
        if not mo.complete(pack):
            if opts.check:
                raise ValueError("Missing local pack. Run once without --check to prepare it.")
            print("Preparing a private pack for",cfg["model_name"])
            mo.install_pack({"prepare":True,"discovered":True,"size":sum(s[1] for s in stamps)/2**30},cfg)
    mtp=Path(mo.flag(args,"--mtp"))
    if not all((mtp/k).is_file() for k in ("dense.bin","dense.txt","experts.bin","draft_vocab.bin")):
        mo.put(args,"--mtp",None)
        mo.put(args,"--spec",0)
        cfg.update(mtp=False,drafting="off")
    if "vision" in cfg:
        vis=cfg["vision"]
        projector=find_file(root,Path(vis["mmproj"]).name)
        if projector and (engine/"strata-vision.exe").is_file():
            vis.update(exe=str(engine/"strata-vision.exe"),mmproj=str(projector),model=str(native))
        else:
            cfg.pop("vision")
            args.remove("--vision")
            print("Image reader/projector absent for",cfg["model_name"])
    cfg.update(exe=str(engine/"strata.exe"),tokenizer=str(pack/"tokenizer"),cwd=str(ROOT),
               lib_dirs=libs,portable_models=str(root),gpu=ids,gpu_order="as_given",
               gpu_roles={str(i):("main" if i==ids[-1] else "helper") for i in ids})
    if len(ids)>1:
        cfg["layer_split"]="auto"
    if name==PROFILES[0]:cfg["gpus_asked"]=True
    if len(ids)==1 or min(c["total"] for c in cards)<22000:
        mo.put(args,"--max-context",min(32768,limit))
        mo.put(args,"--kv-resident",None)
        mo.put(args,"--prefill",512)
        mo.put(args,"--ple-io","direct")
    elif int(mo.flag(args,"--max-context"))>limit:
        mo.put(args,"--max-context",limit)
    cfg.update(log=str(STATE/(Path(name).stem+".log")),web_model_catalog=str(CATALOG),host=HOST,port=opts.port)
    return retain(cfg,name,ids,limit)


def prepare(opts,settings,root):
    hw=hardware()
    cards=select_cards(hw,opts.gpus)
    print(f"RAM {hw['ram']} GiB, available {hw['available']} GiB")
    for c in cards:
        print("GPU",c["index"],c.get("name","NVIDIA"),c["total"],"MiB, free",c["free"],"MiB")
    found=discover(root)
    if not found:
        raise ValueError(f"No matching Strata profiles found under {root}. See integrations/portable/README.md.")
    catalog=[]
    engine=None
    reasons=[]
    for name,(cfg,path) in found.items():
        try:
            if name==NANO:
                result=nano_profile(cfg,path,cards,opts)
            else:
                if not engine:
                    engine=setup.engine(opts.offline)
                    libs=setup.cuda_libs(engine,opts.offline)
                paths={"root":ROOT,"models":root,"packs":root.parent/"packs","mtp":root.parent/"mtp"}
                result=gguf_profile(name,cfg,path,root,paths,cards,engine,libs,opts)
            save(STATE/name,result)
            catalog.append({"config":name,"offline":True})
            print(len(catalog),result["model_name"])
        except (ValueError,OSError,KeyError,RuntimeError,subprocess.SubprocessError) as exc:
            reasons.append(f"{name}: {exc}")
            print("Unavailable:",reasons[-1])
    if not catalog:
        raise RuntimeError("None of the matching profiles could be prepared.")
    try:
        project=setup.project_tools(opts.offline)
    except (RuntimeError,ValueError,OSError,subprocess.SubprocessError) as exc:
        print("Project tooling is unavailable:",exc)
        reasons.append(f"Project tools: {exc}")
        project={}
    save(STATE/"project.json",project)
    save(CATALOG,catalog)
    settings.update(models=stored(root),port=opts.port,hardware=hw,gpus=opts.gpus,unavailable=reasons)
    save(SETTINGS,settings)
    write_opencode(settings)
    return catalog


def write_opencode(settings):
    models={}
    for row in read(CATALOG):
        cfg=read(STATE/row["config"])
        args=cfg.get("args",[])
        ctx=int(cfg["nano_options"]["context"] if "nano_options" in cfg else args[args.index("--max-context")+1])
        vision=bool(cfg.get("vision") and "--vision" in args)
        models[cfg["model_name"]]={"name":cfg["model_name"]+" · Portable","tool_call":True,
                "attachment":vision,"reasoning":True,"interleaved":{"field":"reasoning_content"},
                "modalities":{"input":["text","image"] if vision else ["text"],"output":["text"]},
                "limit":{"context":ctx,"output":min(8192,ctx//2)},
                "cost":{"input":0,"output":0}}
    plugin=(SRC/"opencode/strata-models.mjs").as_uri()
    provider={"name":"Strata Portable","npm":"@ai-sdk/openai-compatible",
              "options":{"baseURL":f"http://{HOST}:{settings['port']}/v1","apiKey":"strata-local",
                         "timeout":3600000,"headerTimeout":1800000},"models":models}
    save(BASE/"opencode.json",{"plugin":[plugin],"provider":{"strata-portable":provider}})


def service():
    from serve import server,nano_web
    first=STATE/read(CATALOG)[0]["config"]
    svc=(nano_web.prepare_nano(server) if first.name==NANO else server.prepare_web_model(first,False))
    svc.web_models=nano_web.NanoCatalog(CATALOG,server.prepare_web_model,server)
    svc.portable_id=read(SETTINGS)["id"]
    hub=server.hub_from_config(read(STATE/"project.json"))
    if hub:
        svc.mcp=hub
        svc.project_folders=server.ProjectFolders.from_hub(hub)
        if hub.settings["image_results"]:
            hub.media_dir=STATE/"images.tool-media"
        hub.start()
    return svc


def serve():
    from serve import server
    cfg=read(SETTINGS)
    setup.add_path(Path(sys.executable).parent,BASE/"node")
    cuda=setup.cuda_root()
    if cuda:
        setup.add_path(cuda/"bin",cuda/"bin/x86_64")
    svc=service()
    httpd=server.serve(svc,host=HOST,port=cfg["port"])
    svc.start_idle_unload()
    svc.start_vision_idle()
    print("Portable ready",httpd.server_address,flush=True)
    stop=STATE/("stop-"+cfg["id"])
    try:
        while True:
            while not stop.exists():
                time.sleep(.3)
            with svc.status_lock:
                if svc.admission_reserved or svc.status.get("busy") or svc.status.get("queued"):
                    stop.unlink(missing_ok=True)
                    print("Stop refused during an active request.",flush=True)
                    continue
                svc.draining=True
                break
    except KeyboardInterrupt:
        pass
    httpd.shutdown()
    httpd.server_close()
    if svc.mcp:
        svc.mcp.close()
    from serve.web_models import close_model
    close_model(svc.engine,svc.vision)
    stop.unlink(missing_ok=True)


def request(port,path,data=None,timeout=6):
    conn=http.client.HTTPConnection(HOST,port,timeout=timeout)
    url=f"http://{HOST}:{port}"
    try:
        conn.request("GET" if data is None else "POST",path,None if data is None else json.dumps(data),
                     {"Content-Type":"application/json","Origin":url})
        res=conn.getresponse()
        body=res.read(4*1024*1024)
        if res.status!=200:
            raise RuntimeError(f"Strata HTTP {res.status}: {body[:300].decode('utf-8','replace')}")
        return json.loads(body)
    finally:
        conn.close()


def is_ours(port,identity):
    try:
        h=request(port,"/health",timeout=2)
        return h.get("service")=="strata" and h.get("portable_id")==identity
    except (OSError,ValueError,http.client.HTTPException,RuntimeError):
        return False


def free_port(preferred,explicit=False):
    for port in range(preferred,min(preferred+(1 if explicit else 100),65536)):
        if not 1024<=port<=65535:
            raise ValueError("Choose a port between 1024 and 65535.")
        with socket.socket() as s:
            if hasattr(socket,"SO_EXCLUSIVEADDRUSE"):
                s.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            try:
                s.bind((HOST,port))
                return port
            except OSError:
                continue
    raise RuntimeError("No free local port. The other service has been left alone.")


def boot(port,identity):
    (STATE/("stop-"+identity)).unlink(missing_ok=True)
    with LOG.open("ab") as log:
        child=subprocess.Popen([sys.executable,"-I","-B","-X","utf8","-u",str(HERE),"--serve-internal"],
                    stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,cwd=ROOT,
                    creationflags=setup.NO_WINDOW | getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0))
    deadline=time.monotonic()+125
    while child.poll() is None and time.monotonic()<deadline:
        if is_ours(port,identity):
            return
        time.sleep(.4)
    raise RuntimeError(f"Portable server did not become ready. See {LOG}")


def load_model(opts,identity):
    port=opts.port
    if not is_ours(port,identity):
        raise RuntimeError("The portable listener changed.")
    models=request(port,"/web-models")
    target=opts.model
    if target.isdigit():
        index=int(target)-1
        if not 0<=index<len(models["models"]):
            raise ValueError("Select a number in the available list.")
        target=models["models"][index]
    if target not in models["models"]:
        raise ValueError("Requested model unavailable.")
    if target!=models["current"]:
        request(port,"/web-models/switch",{"model":target},1200)
    elif not request(port,"/health")["loaded"]:
        request(port,"/v1/load",{"model":target},1200)
    print("Loaded",target)


def launch(opts):
    settings=read(SETTINGS) if SETTINGS.exists() else {}
    # A copy or a move gets a distinct listener identity, including copies that share settings.
    ident=hashlib.sha256((str(ROOT)+settings.setdefault("salt",secrets.token_hex(16))).encode()).hexdigest()[:24]
    settings["id"]=ident
    old=settings.get("port",14565)
    active=SETTINGS.exists() and is_ours(old,ident)
    if opts.stop:
        if not active:
            print("This portable copy is not running.")
            return
        status=request(old,"/status")
        if status.get("busy") or status.get("queued") or request(old,"/v1/status")["activity"]["in_flight"]:
            raise RuntimeError("This copy is busy. Nothing stopped.")
        stop=STATE/("stop-"+ident)
        stop.touch()
        for _ in range(100):
            time.sleep(.2)
            if not stop.exists() and not is_ours(old,ident):
                print("Stopped the portable copy.")
                return
            if not stop.exists():
                break
        raise RuntimeError("Stop was not confirmed.")
    if active and (opts.choose or opts.models or opts.gpus or opts.rebuild_nano or opts.port
                   or opts.nano_console or opts.benchmark or opts.check):
        raise RuntimeError("Stop this copy with --stop before changing its hardware or paths.")
    if active:
        opts.port=old
        write_opencode(settings)
        print("Reusing this portable server.")
    else:
        if opts.existing:
            raise RuntimeError("No portable server is running.")
        opts.port=free_port(opts.port or old,opts.port is not None)
        if opts.gpus=="auto":
            opts.gpus=None
        elif not opts.gpus and settings.get("gpus"):
            try:
                select_cards(hardware(),settings["gpus"])
                opts.gpus=settings["gpus"]
            except ValueError:
                pass
        root=model_root(opts,settings)
        print("Models:",root)
        catalog=prepare(opts,settings,root)
        if opts.check:
            from serve import nano_web,server
            models=nano_web.NanoCatalog(CATALOG,server.prepare_web_model,server)
            rows=models.profiles.records()
            for name,(path,offline) in models.entries().items():
                row=rows[name][0]
                if not row["available"]:
                    raise ValueError(row.get("reason",name))
                svc=models.prepare(path,offline)
                assert svc.model==name and not svc.loaded()
                if path.name==NANO:
                    result=subprocess.run([setup.NANO/"strata-nemochonk.exe","--info",
                                           "--model",nano_web.runtime().MODEL],
                                          cwd=setup.NANO,stdout=subprocess.DEVNULL,timeout=90)
                    if result.returncode:
                        raise RuntimeError(f"Nano engine check failed ({result.returncode}). "
                                           "Check CUDA and Visual C++ runtime libraries.")
                print("Validated:",name,"context",svc.reported_ctx(),"images",svc.vision is not None)
                if svc.vision:
                    svc.vision.shutdown()
            if settings["unavailable"]:
                raise RuntimeError("Some components could not be prepared. Review the messages above.")
            print("Validation complete. No inference engine was loaded.")
            return
        if opts.nano_console or opts.benchmark:
            if not any(row["config"]==NANO for row in catalog):
                raise ValueError("Nano is not installed.")
            from serve import nano_web
            v=nano_web.read_nano(read(STATE/NANO))
            issues=nano_web.nano_fit(hardware(),False,v)["issues"]
            if issues:
                raise RuntimeError(" ".join(issues))
            if opts.benchmark:
                cmd=nano_web.nano_command(v)[:-1]+["--bench","--pp","512,2048","--tg","128","--repeats","2"]
                env=nano_web.runtime().env_for(nano_web.preset()["devices"])
                return subprocess.call(cmd,cwd=setup.NANO,env=env)
            run=[sys.executable,"-I","-B","-X","utf8",str(SRC/"nano/run_nano.py")]
            return subprocess.call(run)
        boot(opts.port,ident)
    if opts.model:
        load_model(opts,ident)
    url=f"http://{HOST}:{opts.port}/"
    print("Strata Portable",url)
    if opts.opencode:
        return "opencode"
    if not opts.no_browser and not opts.check:
        os.startfile(url)


def main():
    ap=argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    ap.add_argument("--models",type=Path,help="Local models folder or Strata-data directory")
    ap.add_argument("--choose",action="store_true",help="Open the Windows folder picker")
    ap.add_argument("--model",help="Load this model by name or list number")
    ap.add_argument("--port",type=int)
    ap.add_argument("--gpus",help="One or two nvidia-smi indices, or auto to reset")
    ap.add_argument("--offline",action="store_true",help="Use already provisioned components")
    ap.add_argument("--no-browser",action="store_true")
    ap.add_argument("--rebuild-nano",action="store_true")
    ap.add_argument("--serve-internal",action="store_true",help=argparse.SUPPRESS)
    ap.add_argument("--existing",action="store_true",help=argparse.SUPPRESS)
    mode=ap.add_mutually_exclusive_group()
    for k in ("check","stop","opencode","nano-console","benchmark"):
        mode.add_argument("--"+k,action="store_true")
    opts=ap.parse_args()
    if opts.model and (opts.check or opts.stop or opts.benchmark or opts.nano_console):
        ap.error("--model requires a web or OpenCode launch")
    if opts.serve_internal:
        return serve()
    BASE.mkdir(exist_ok=True)
    STATE.mkdir(exist_ok=True)
    from strata_control.runtime import _lock_file,_unlock_file
    with (BASE/"launcher.lock").open("a+b") as lock:
        if not _lock_file(lock.fileno(),exclusive=True):
            raise RuntimeError("Another portable setup or launch is already running.")
        try:
            if not opts.stop:
                setup.dependencies(opts.offline)
            result=launch(opts)
        finally:
            _unlock_file(lock.fileno())
    if result=="opencode":
        exe=shutil.which("opencode")
        if not exe:
            raise RuntimeError("Install the OpenCode CLI and put it on PATH first.")
        env=dict(os.environ,OPENCODE_CONFIG=str(BASE/"opencode.json"))
        return subprocess.call([exe],env=env)
    return result


if __name__=="__main__":
    try:
        sys.exit(main())
    except (RuntimeError,ValueError,KeyError,OSError,subprocess.SubprocessError,http.client.HTTPException) as exc:
        print("Strata Portable:",exc,file=sys.stderr)
        sys.exit(1)
