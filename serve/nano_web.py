"""Strata Portable adapter for the installed Nano safetensors checkpoint."""
from __future__ import annotations
import functools
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time

from serve import model_options as options, runconfig
import secrets
from serve.frontend import OutputParser, Event, ToolCall
from serve.web_models import Catalog, SwitchError

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".portable/state"
HOME = ROOT / ".portable/nano"
LAUNCHER = ROOT / "integrations/portable/nano/run_nano.py"
CONFIG = STATE / "strata-mistral5-nano.json"
NAME = "Mistral-5-Nano-95B-A7B-Uncensored-Strata"

PROFILE = HOME / "preset.json"

# Import only the installed launcher's code. No code is loaded from the model
# directory, nor from an executable or module path supplied by a web request.
@functools.lru_cache(maxsize=1)
def runtime():
    spec = importlib.util.spec_from_file_location("strata_g_run_nano", LAUNCHER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def preset():
    cfg = json.loads(PROFILE.read_text(encoding="utf-8-sig"))
    if not re.fullmatch(r"\d+(,\d+)?", cfg["devices"]):
        raise ValueError("Invalid GPU selection.")
    return cfg

def devices():
    return [int(i) for i in preset()["devices"].split(",")]

def files():
    n = runtime()
    n.weights()
    paths = [CONFIG, PROFILE, LAUNCHER, HOME/"hot.txt", HOME/"strata-nemochonk.exe",
             HOME/"tekken_bridge.dll", n.CVEC, n.MODEL/"params.json", n.MODEL/"tekken.json",
             n.MODEL/"consolidated.safetensors.index.json"]
    paths.extend(n.MODEL / f"consolidated-{i:05d}-of-00004.safetensors" for i in range(1,5))
    stamps = []
    for path in paths:
        stat = path.stat()
        if not stat.st_size or not path.is_file():
            raise ValueError(f"Missing file: {path.name}")
        stamps.append((path.name,stat.st_size,stat.st_mtime_ns))
    return hashlib.sha256(repr(stamps).encode()).hexdigest()[:20]

def fit(hw, replacing):
    issues = []
    cards = {g["index"]: g for g in hw["cards"]}
    if any(i not in cards or cards[i]["total"] < 22528 for i in devices()):
        issues.append("تحتاج كل بطاقة محددة لإعداد Nano إلى 22 GiB على الأقل.")
    elif not replacing and any(cards[i]["free"] < 20480 for i in devices()):
        issues.append("حرّر ذاكرة البطاقات المحددة أولًا. إذا كان مشغّل Mistral المستقل مفتوحًا، أغلقه بأمر /exit.")
    if not replacing and (hw["available"] < 48 or (hw["commit"] is not None and hw["commit"] < 48)):
        issues.append("يتطلب هذا الإعداد توفر نحو 48 GiB من ذاكرة النظام.")
    return dict(host=48,card=20,after_unload=replacing,issues=issues)

def tune_cpu(pid):
    """Choose one thread per performance core for this engine only on hybrid CPUs."""
    if os.name != "nt":
        return []
    try:
        import ctypes as c
        import psutil
        query=c.windll.kernel32.GetSystemCpuSetInformation
        size=c.c_ulong()
        query(None,0,c.byref(size),None,0)
        if not 0 < size.value < 2**20:
            return []
        data=c.create_string_buffer(size.value)
        if not query(data,len(data),c.byref(size),None,0):
            return []
        proc=psutil.Process(pid)
        if Path(proc.exe()).resolve()!=(HOME/"strata-nemochonk.exe").resolve() or "--serve" not in proc.cmdline():
            return []
        allowed=set(proc.cpu_affinity())
        entries=[]
        offset=0
        while offset+20<=size.value:
            length=c.c_uint.from_buffer(data,offset).value
            if length<20 or offset+length>size.value:
                return []
            if c.c_uint.from_buffer(data,offset+4).value==0:
                info=data.raw[offset:offset+length]
                if int.from_bytes(info[12:14],"little")!=0:
                    return []
                entries.append((info[14],info[15],info[18]))
            offset+=length
        levels={eff for _,_,eff in entries}
        if len(levels)<2:
            return []
        physical={}
        for logical,core,eff in entries:
            if eff==max(levels) and logical in allowed:
                physical.setdefault(core,logical)
        chosen=sorted(physical.values())
        if len(chosen)>=8:
            proc.cpu_affinity(chosen)
            print("[nano] CPU performance cores",chosen,flush=True)
            return chosen
    except Exception as exc:
        print("[nano] CPU scheduling unchanged:",type(exc).__name__,flush=True)
    return []

# Values which affect GPU allocations or the engine command require a reload.
# Sampling changes on the current model are safe to apply between requests.
NANO_LIMIT = 262144
BOUNDS = {
    "context": (2048, NANO_LIMIT), "workers": (1, 8), "spec": (0, 3),
    "confidence": (0., 1.), "reserve_gib": (0.5, 4.), "cache": (0, 28),
    "draft": (0, 512), "warm": (0, 512),
    "temperature": (0., 1.5), "top_k": (1, 64), "top_p": (0.01, 1.),
    "min_p": (0., 1.), "seed": (0, 2147483647), "max": (0, NANO_LIMIT-1),
}
CHOICES = {"thinking": ("none","low","medium","high"), "prefill": ("256","512","1024")}
LOAD_KEYS = ("context","prefill","workers","spec","confidence","reserve_gib","cache","warm","draft")
SAMPLE_KEYS = ("temperature","top_k","top_p","min_p","seed")

def defaults():
    cfg=preset()
    return dict(context=8704, thinking="low", temperature=0, top_p=1, top_k=1,
                min_p=0.005, seed=42, max=1024, workers=cfg["threads"], spec=cfg["depth"],
                confidence=cfg["floor"], cache=cfg["budget"], prefill="256",
                reserve_gib=cfg["reserve"], draft=cfg.get("draft",0), warm=64)

def checked_nano(v):
    if not isinstance(v,dict) or set(v)!=BOUNDS.keys() | CHOICES.keys():
        raise ValueError("حدّث الصفحة للحصول على إعدادات النموذج الحالية.")
    for key,(lo,hi) in BOUNDS.items():
        x=v[key]
        if (type(x) not in (float,int) or not lo<=x<=hi or
                (type(lo) is int and type(x) is not int)):
            raise ValueError(f"قيمة {key} يجب أن تكون بين {lo} و{hi}.")
    for key,values in CHOICES.items():
        if v[key] not in values:
            raise ValueError(f"قيمة {key} غير مدعومة.")
    if v["max"] > v["context"]-16:
        raise ValueError("اختر حدًا للرد أصغر من طول السياق مع ترك مساحة للسؤال، أو 0 للحد التلقائي.")
    return v

def read_nano(cfg):
    if cfg.get("model_name")!=NAME or cfg.get("runtime")!="strata-nemochonk" or cfg.get("gpu")!=devices():
        raise ValueError("إعداد مشغّل Mistral المحلي غير صالح.")
    v=defaults()
    v.update({k:cfg["sampling"][k] for k in SAMPLE_KEYS if k in cfg.get("sampling",{})})
    v.update(thinking=cfg.get("reasoning_effort",v["thinking"]),max=cfg.get("web_max_tokens",v["max"]))
    v.update({k:cfg["nano_options"][k] for k in LOAD_KEYS if k in cfg.get("nano_options",{})})
    return checked_nano(v)

def sampling(v):
    return {key:v[key] for key in SAMPLE_KEYS}

def configured(cfg,v):
    return dict(cfg, sampling=sampling(v), reasoning_effort=v["thinking"], web_max_tokens=v["max"],
                mtp=bool(v["spec"]), nano_options={k:v[k] for k in LOAD_KEYS})

def nano_command(v):
    checked_nano(v)
    cfg=dict(preset(),threads=v["workers"], floor=v["confidence"] if v["spec"] else 0,
             depth=v["spec"] or 1, reserve=v["reserve_gib"],budget=v["cache"],
             draft=v["draft"] if v["spec"] else None)
    if len(devices())==1:
        cfg.pop("draft",None)
    args=runtime().command(HOME,cfg)
    for flag,x in [("--ctx",v["context"]),("--chunk",v["prefill"]),
                   ("--mtp",int(bool(v["spec"]))),("--cache-warm",v["warm"])]:
        args[args.index(flag)+1]=str(x)
    return args+["--serve"]

def nano_fit(hw,replacing,v):
    result=fit(hw,replacing)
    # Sparse attention K/V and index keys: 8 DSA layers and one optional draft.
    result["kv"]=round(v["context"]*(8+int(bool(v["spec"])))*2*(2*256+128)/2**30,3)
    return result

class NanoProfiles(options.Profiles):
    def _scan(self):
        records = super()._scan()
        # This checkpoint has a single identity, not four unsupported models.
        for key,(r,*_) in list(records.items()):
            rel = Path(r["filename"])
            if rel.parent.name == NAME and re.fullmatch(r"consolidated-0000[1-4]-of-00004\.safetensors",rel.name):
                del records[key]
        if NAME not in self.catalog.entries():
            return records
        row = dict(name=NAME, filename=NAME, available=False, discovered=False, nano=True,
                   gpu=devices(), mtp=True, prepare=False, vision=False, parts=4)
        try:
            n = runtime()
            saved = runconfig.load(CONFIG)
            row.update(revision=files(),limit=NANO_LIMIT,size=round(sum(n.SIZES)/2**30,3),
                       available=True,options=read_nano(saved),bounds=BOUNDS,choices=CHOICES,
                       presets=[4096,n.CTX,16384,32768,65536,131072,NANO_LIMIT],
                       format="Safetensors", steps={"min_p":0.001}, greedy_mtp=True,
                       captions={"thinking":{"none":"Default · دون توجيه","low":"Low","medium":"High","high":"Max"}},
                       auto_note="يمكن تعديل إعدادات السرعة حسب الجهاز.",
                       notes=["طول السياق يشمل السؤال وسجل الأدوات والرد. السياق الأطول يستهلك ذاكرة أكبر وقد يقلل السرعة.",
                              "الصفر في حد الرد يستخدم المساحة المتبقية. عند رفع الحرارة يتوقف تسريع MTP. ارفع Top K فوق 1 لتنويع الإجابات.",
                              "عمق MTP من 1 إلى 3. القيمة 0 توقفه. إعداد السرعة هو 3 مع عتبة 0.5 وأربعة خيوط.",
                              "تحدّد هذه القيم عدد الخبراء الذين يدخلون الذاكرة المؤقتة أثناء قراءة السؤال وتوليد الرد."],
                       load_keys=list(LOAD_KEYS))
            records[NAME]=(row,CONFIG,saved,True)
        except (OSError,RuntimeError,ValueError,KeyError,TypeError) as exc:
            row.update(available=False,reason=str(exc)[:180])
            records[NAME]=(row,None,None,True)
        return records

    def guard(self,model):
        if model!=NAME:
            return super().guard(model)
        files()
        for attempt in range(4):
            issues=nano_fit(options.machine(),False,read_nano(runconfig.load(CONFIG)))["issues"]
            if not issues:
                return
            if attempt<3:
                time.sleep(1)
        raise ValueError(" ".join(issues))

    def plan(self,svc,request):
        if request.get("model")!=NAME:
            return super().plan(svc,request)
        row=self.resolve(request)[0]
        hw=options.machine()
        v=defaults() if request.get("auto") is True else request.get("options",row["options"])
        checked_nano(v)
        return dict(options=v,hardware=hw,fit=nano_fit(hw,svc.loaded(),v))

# The bridge uses a process-wide tokenizer and two reusable buffers.
# Token counts, detokenization and generation may be requested concurrently.
_native_lock = threading.RLock()
@functools.lru_cache(maxsize=1)
def bridge():
    import ctypes
    tok=runtime().Tokenizer(HOME)
    tok.ids=(ctypes.c_int*NANO_LIMIT)()
    return tok

class Tekken:
    markers={"<s>":1,"</s>":2,"[INST]":3,"[/INST]":4,"[SYSTEM_PROMPT]":17,
             "[AVAILABLE_TOOLS]":5,"[/AVAILABLE_TOOLS]":6,"[TOOL_RESULTS]":7,
             "[/TOOL_RESULTS]":8,"[TOOL_CALLS]":9,"[ARGS]":32,
             "[/SYSTEM_PROMPT]":18,"[THINK]":34,"[/THINK]":35,
             "[MODEL_SETTINGS]":36,"[/MODEL_SETTINGS]":37,"<think>":34,"</think>":35}
    special_ids={"eos":2,"bos":1}
    control_tokens=tuple(markers)
    pattern=re.compile("|".join(map(re.escape,markers)))
    vocab_size=262144

    def encode(self,text,parse_special=False,plain=()):
        ids=[]
        with _native_lock:
            b=bridge()
            pos=0
            if parse_special:
                for m in self.pattern.finditer(text):
                    if any(a<=m.start()<z for a,z in plain):
                        continue
                    if pos<m.start():
                        ids.extend(self._plain(b,text[pos:m.start()]))
                    ids.append(self.markers[m.group()])
                    pos=m.end()
            if pos<len(text):
                ids.extend(self._plain(b,text[pos:]))
        return ids

    @staticmethod
    def _plain(b,text):
        # The CLI bridge has one context-sized output buffer. Count oversize
        # tool results too, so Strata can compact them before generation.
        try:
            return b.encode(text,False)
        except ValueError:
            if "\0" in text or len(text)<2:
                raise
            middle=len(text)//2
            return Tekken._plain(b,text[:middle])+Tekken._plain(b,text[middle:])

    def token_bytes(self,i):
        with _native_lock:
            return bridge().piece(i)

    def decode(self,ids,errors="replace"):
        return b"".join(self.token_bytes(t) for t in ids).decode("utf-8",errors=errors)

class Template:
    def render(self,messages,tools=None,reasoning_effort=None,enable_thinking=True,**kwargs):
        system,body=[],[]
        for msg in messages:
            role=msg.get("role")
            text=msg.get("content") or ""
            if isinstance(text,list):
                text="\n".join(p.get("text","") for p in text if isinstance(p,dict))
            if not isinstance(text,str):
                raise ValueError("Expected text content for Nano.")
            if role in ("system","developer"):
                system.append(text)
            elif role=="user":
                body.extend(["[INST]",text,"[/INST]"])
            elif role=="assistant":
                reasoning=msg.get("reasoning_content") or msg.get("reasoning")
                if isinstance(reasoning,str) and reasoning:
                    body.extend(["[THINK]",reasoning,"[/THINK]"])
                body.append(text)
                for call in msg.get("tool_calls") or []:
                    f=call.get("function",call)
                    args=f.get("arguments",{})
                    if isinstance(args,str):
                        args=json.loads(args or "{}")
                    body.extend(["[TOOL_CALLS]",f["name"],"[ARGS]",json.dumps(args,ensure_ascii=False)])
                body.append("</s>")
            elif role=="tool":
                body.extend(["[TOOL_RESULTS]",text.replace("\0","\ufffd"),"[/TOOL_RESULTS]"])
            else:
                raise ValueError("Unsupported role in Nano chat.")
        parts=["<s>"]
        if system:
            parts.extend(["[SYSTEM_PROMPT]","\n\n".join(system),"[/SYSTEM_PROMPT]"])
        if tools:
            # Tekken v15 uses wrapped functions before settings on the first turn.
            # Keep the parameter schemas intact and shorten verbose filesystem help.
            available=[]
            for t in tools:
                f=t.get("function",t)
                if f.get("name","").startswith("project_files__"):
                    schema={k:v for k,v in f.get("parameters",{}).items() if k!="$schema"}
                    description=(f.get("description") or "").split(". ")[0]
                    f=dict(f,parameters=schema,description=description)
                available.append({"type":"function","function":f})
            parts.extend(["[AVAILABLE_TOOLS]",json.dumps(available,ensure_ascii=False,separators=(",",":")),"[/AVAILABLE_TOOLS]"])
        if enable_thinking is not False and reasoning_effort!="none":
            effort={"medium":"high","high":"high","max":"max","xhigh":"max"}.get(reasoning_effort,"low")
            parts.extend(["[MODEL_SETTINGS]",json.dumps({"reasoning_effort":effort}),"[/MODEL_SETTINGS]"])
        return "".join(parts+body)

class NanoParser(OutputParser):
    """Dispatch only complete, explicitly generated Tekken v15 tool frames."""
    def __init__(self,**kwargs):
        super().__init__(**kwargs)
        self.state="content"
        self.frames=[]
        self.invalid=False

    def feed_token(self,token,delta):
        # The native decoder strips control tokens. Inspect their actual IDs:
        # printing an example in plain text must never perform an action.
        if token==9 and self.schemas and self.state!="reasoning":
            self.frames.append([[],None])
            self.state="call"
            return []
        if self.frames:
            frame=self.frames[-1]
            if token==32 and frame[1] is None:
                frame[1]=[]
            elif token<1000:
                self.invalid=True
            else:
                frame[0 if frame[1] is None else 1].append(delta)
            return []
        if token in (34,35):
            self.state="reasoning" if token==34 else "content"
            return []
        return self.feed(delta)

    def feed(self,delta):
        return [Event(self.state,delta)] if delta else []

    def finish(self,reason=None):
        if not self.frames or reason not in (None,"stop"):
            return []
        events=[]
        try:
            for head,body in self.frames:
                name="".join(head).strip()
                if self.invalid or name not in self.schemas or body is None:
                    raise ValueError("undeclared or incomplete tool call")
                args=json.loads("".join(body))
                if not isinstance(args,dict):
                    raise ValueError("invalid arguments")
                events.append(Event("tool_call",call=ToolCall(name,args)))
        except (ValueError,RecursionError):
            self.unread+=1
            return [Event("content","تعذّر تنفيذ طلب الأداة لأن صيغته غير مكتملة أو غير صالحة.")]
        return events

class NanoEngine:
    batch=0
    native_thinking_limit=True
    def __init__(self,server,v):
        self.server=server
        self.options=dict(v)
        self.max_context=v["context"]
        self.proc=None
        self.last=None
        self.unloaded=True
        self.info=dict(version="strata-nemochonk-sm86",arch="nemochonk",mtp=bool(v["spec"]),gpus=len(devices()))
        self.silence_s=server.engine_silence_s(runconfig.load(CONFIG))
        self.reused=0
        self.progress_ms=0
        self.prefill_tok_s_mean=None
        self.log=str(HOME/"web-engine.log")
        self.progress=None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None and not self.unloaded

    @staticmethod
    def _pump(stream,out):
        try:
            for line in stream:
                out.put(line.rstrip())
        except (OSError,ValueError):
            pass
        finally:
            out.put(None)

    def _read(self,timeout):
        try:
            line=self.out.get(timeout=timeout)
        except queue.Empty:
            raise self.server.EngineDied("Nano stopped responding. See "+self.log) from None
        if line is None:
            raise self.server.EngineDied("Nano exited. See "+self.log)
        return line

    def restart(self):
        if self.alive():
            return
        self.unload()
        files()
        n=runtime()
        cfg=preset()
        args=nano_command(self.options)
        env=n.env_for(cfg["devices"])
        self.out=queue.Queue()
        self.last=None
        with open(self.log,"a",encoding="utf-8") as log:
            print(time.strftime("%Y-%m-%d %H:%M:%S")," ".join(args),file=log,flush=True)
            self.proc=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                stderr=log,cwd=HOME,env=env,text=True,encoding="utf-8",bufsize=1,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        tune_cpu(self.proc.pid)
        self.reader=threading.Thread(target=self._pump,args=(self.proc.stdout,self.out),daemon=True)
        self.reader.start()
        try:
            info=self._read(600)
            ready=self._read(30)
            if "longctx=1" not in info.split():
                raise RuntimeError("Nano web runtime is missing the long context protocol")
            if not info.startswith("INFO ") or f"gpus={len(devices())}" not in info.split() or f"mtp={int(self.info['mtp'])}" not in info.split() or f"chunk={self.options['prefill']}" not in info.split() or ready!=f"READY {self.max_context} 2":
                raise RuntimeError("Unexpected Nano engine configuration")
            self.unloaded=False
            print("[nano] ready on CUDA",cfg["devices"],"| MTP", self.options["spec"], "| context",self.max_context,flush=True)
        except BaseException:
            self.unload()
            raise

    def unload(self):
        p=self.proc
        self.unloaded=True
        if p is None:
            return
        if p.poll() is None:
            try:
                p.stdin.write("QUIT\n")
                p.stdin.flush()
                p.wait(timeout=20)
            except (OSError,subprocess.TimeoutExpired):
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=20)
        for stream in (p.stdin,p.stdout):
            try:
                stream.close()
            except OSError:
                pass
        self.proc=None
        self.progress=None

    close=unload

    def generate(self,ids,max_new,sampling,cancel,embeddings=None):
        if not self.alive():
            raise self.server.EngineDied("Nano is not running")
        if embeddings or not ids or len(ids)+max_new+4>self.max_context:
            raise ValueError(f"Nano requires a text prompt within its {self.max_context}-token window.")
        if cancel.is_set():
            return
        temp=float(sampling.get("temperature") or 0)
        if not math.isfinite(temp) or temp<0:
            raise ValueError("Invalid temperature")
        fields=f"temperature={temp}"
        if temp>0:
            top_k=max(0,min(262144,int(sampling.get("top_k") or 0)))
            top_p=float(sampling.get("top_p",1))
            min_p=float(sampling.get("min_p",0.005))
            seed=int(sampling.get("seed") or secrets.randbits(63)) % (1<<64)
            fields+=f" top_k={top_k} top_p={top_p} min_p={min_p} seed={seed}"
        self.progress=(0,len(ids))
        self.progress_ms=self.reused=0
        self.prefill_tok_s_mean=None
        silence=self.silence_s
        pp_ms=None
        produced=0
        done=False
        def finish(line):
            nonlocal done
            _,num,ms=line.split()
            self.last={"prompt_read":len(ids)-self.reused,"reused":self.reused,"prompt_ms":pp_ms,
                       "decode_ms":float(ms),"generated":max(0,int(num)-1),"chunk":int(self.options["prefill"])}
            done=True
        try:
            self.proc.stdin.write(f"GEN {max_new} {fields} progress=1 prefix=1 think_limit={int(sampling.get('_native_thinking_limit',0))} "+",".join(map(str,ids))+"\n")
            self.proc.stdin.flush()
            started=heard=time.monotonic()
            allow=self.server.prefill_allowance(silence,len(ids))
            while not cancel.is_set():
                try:
                    row=self.out.get(timeout=1)
                except queue.Empty:
                    if allow and time.monotonic()-heard>=allow:
                        phase="generation" if pp_ms is not None else f"prompt reading ({self.progress[0]}/{len(ids)} tokens)"
                        raise self.server.EngineDied(f"Nano silent for {allow:.0f}s during {phase}")
                    yield None
                    continue
                if row is None:
                    raise self.server.EngineDied("Nano exited during generation")
                now=time.monotonic()
                if row.startswith("RESUME "):
                    _,num=row.split()
                    cached=int(num)
                    if not 0 < cached < len(ids) or self.progress[0] or pp_ms is not None:
                        raise self.server.EngineDied("Invalid Nano prefix length")
                    self.reused=cached
                    self.progress=(cached,len(ids))
                    allow=self.server.prefill_allowance(silence,len(ids)-cached)
                    yield None
                elif row.startswith("PROGRESS "):
                    _,num,total=row.split()
                    pos=int(num)
                    if int(total)!=len(ids) or not self.progress[0]<pos<len(ids) or pp_ms is not None:
                        raise self.server.EngineDied("Invalid Nano progress report")
                    chunk=pos-self.progress[0]
                    self.progress=(pos,len(ids))
                    self.progress_ms=(now-started)*1000
                    self.prefill_tok_s_mean=(pos-self.reused)/max(now-started,0.001)
                    allow=self.server.prefill_allowance(silence,len(ids)-pos,chunk,chunk/max(now-heard,0.001))
                    yield None
                elif row.startswith("PP "):
                    _,num,ms=row.split()
                    pp_ms=float(ms)
                    self.progress_ms=pp_ms
                    self.progress=(int(num),len(ids))
                    self.prefill_tok_s_mean=(len(ids)-self.reused)*1000/max(0.001,pp_ms)
                    allow=silence
                elif row.startswith("TOK "):
                    produced+=1
                    yield int(row.split()[1])
                elif row.startswith("DONE "):
                    finish(row)
                    break
                elif row.startswith("ERR "):
                    raise self.server.EngineDied(row)
                else:
                    raise self.server.EngineDied("Invalid Nano response")
                heard=now
        except OSError as exc:
            raise self.server.EngineDied(str(exc)) from exc
        finally:
            self.progress=None
            # The service closes the generator on EOS. Read this turn's DONE
            # before releasing the FIFO. The upstream CLI has no STOP message.
            if not done and self.alive():
                until=time.monotonic()+1.5
                try:
                    while time.monotonic()<until:
                        row=self._read(max(0.01,until-time.monotonic()))
                        if row.startswith("DONE "):
                            finish(row)
                            break
                except self.server.EngineDied:
                    pass
                if not done:
                    self.proc.terminate()
                    self.unload()

def prepare_nano(server):
    files()
    v=read_nano(runconfig.load(CONFIG))
    svc=server.Service(NanoEngine(server,v),Tekken(),Template(),model_name=NAME,
                       sampling_defaults=sampling(v))
    svc.config_path=str(CONFIG)
    svc.config_effort=v["thinking"]
    svc.engine_ready_s=server.ENGINE_READY_S
    svc.parser_cls=NanoParser
    svc.stop_ids={2}
    svc.gpu_indices=devices()
    svc.gpu_index=devices()[0]
    svc.terminal_visibility_order=devices()
    svc.terminal_topology_mode="layer split (configured)" if len(devices())>1 else "single GPU"
    svc.requested_slots=1
    svc.answer_room=runconfig.load(CONFIG).get("answer_room",True) is not False
    svc.tool_call_recovery=False
    svc.shared_path=str(CONFIG.with_suffix(".shared-settings.json"))
    try:
        svc.shared=server.clean_shared_defaults(json.loads(Path(svc.shared_path).read_text(encoding="utf-8")))
    except (OSError,ValueError):
        pass
    return svc

class NanoCatalog(Catalog):
    def __init__(self,path,prepare,server):
        def prepare_entry(config,offline):
            return prepare_nano(server) if config==CONFIG else prepare(config,offline)
        super().__init__(path,prepare_entry)
        self.profiles=NanoProfiles(self)

    def configured_profile(self,svc,request):
        if request.get("model")!=NAME:
            return super().configured_profile(svc,request)
        row,config,base,offline=self.profiles.resolve(request)
        v=checked_nano(request.get("options"))
        issues=nano_fit(options.machine(),svc.loaded(),v)["issues"]
        if issues:
            raise SwitchError(" ".join(issues),409)
        return row,config,configured(base,v),offline

    def switch(self,svc,model,request=None):
        if model==NAME and svc.model==NAME:
            with self.lease(),svc.config_lock:
                if svc.model==NAME:
                    if request is None:
                        if not svc.loaded():
                            svc.load()
                        return
                    row,config,base,_=self.profiles.resolve(request)
                    v=checked_nano(request.get("options"))
                    if svc.loaded() and all(svc.engine.options[k]==v[k] for k in LOAD_KEYS):
                        # Generation settings require no GPU reallocation. Block
                        # admission exactly as for a full catalog switch.
                        with svc.status_lock:
                            if svc.draining or svc.admission_reserved or svc.status.get("busy") or svc.status.get("queued"):
                                raise SwitchError("انتظر اكتمال الطلب الحالي قبل حفظ الإعدادات.",409)
                            svc.draining=True
                        try:
                            if row["options"]!=v:
                                runconfig.save(config,configured(base,v))
                            svc.sampling_defaults=sampling(v)
                            svc.config_effort=v["thinking"]
                            svc.engine.options=dict(v)
                        finally:
                            with svc.admission_changed:
                                svc.draining=False
                                svc.admission_changed.notify_all()
                        return
        # Recheck the revision inside the standard switch lock. It owns
        # preparation, unloading, saving and rollback for every runtime.
        return super().switch(svc,model,request)
