"""Local Qwen load profiles. The browser never supplies filesystem paths or command lines."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from functools import lru_cache

from serve import runconfig
from strata_control import user_args
from tools.gguf_reader import GGUFFile

ROOT = Path(__file__).resolve().parents[1]
GIB = 1024 ** 3
PART = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$", re.I)
FIELDS = {
    "context": (2048, 262144), "resident": (0, 262144), "spec": (0, 8),
    "reserve": (700, 8192), "ram": (6, 48), "workers": (0, min(64, os.cpu_count() or 1)),
    "prompt_cache": (0, 12), "conversation": (0, 8192), "top_k": (1, 64),
    "budget": (0, 262144), "max": (0, 262144), "seed": (0, 2147483647),
    "penalty_last_n": (0, 32768), "temperature": (0., 1.5), "top_p": (0.01, 1.),
    "min_p": (0., 1.), "presence_penalty": (0., 2.), "frequency_penalty": (0., 2.),
    "repetition_penalty": (0.1, 2.), "confidence": (0., 1.), "pcie": (-1., 1.),
    "adapt_every": (0, 256), "adapt_swaps": (0, 512), "adapt_decay": (0., 1.),
}
ENUMS = {"kv": ("int8", "fp16", "k8v4", "q4_0"), "ple": ("direct", "mmap", "ram"),
         "prefill": ("auto", "256", "512", "1024", "2048", "4096", "8192"),
         "thinking": ("none", "low", "medium", "high"), "split": ("auto", *map(str,range(12,37)))}
SAMPLING = {"temperature": 1., "top_k": 20, "top_p": .95, "min_p": 0.,
            "presence_penalty": 0., "frequency_penalty": 0., "repetition_penalty": 1.,
            "penalty_last_n": 256, "seed": 0}
ARGS = {
    "context": ("--max-context", 32768), "resident": ("--kv-resident", 0),
    "kv": ("--kv", "int8"), "ple": ("--ple-io", "direct"), "prefill": ("--prefill", "auto"),
    "reserve": ("--vram-reserve-mib", 1024), "ram": ("--ram-keep-gib", 6),
    "spec": ("--spec", 0), "confidence": ("--spec-min-p", .5), "pcie": ("--pcie-frac", -1.),
    "workers": ("--pool-workers", 0), "prompt_cache": ("--prompt-cache", 6),
    "conversation": ("--conversation-cache-mib", 512),
    "adapt_every": ("--adapt-every", 4), "adapt_swaps": ("--adapt-swaps", 96),
    "adapt_decay": ("--adapt-decay", .7),
}


def flag(args, name, fallback=None):
    return args[args.index(name)+1] if name in args[:-1] else fallback


def put(args, name, value):
    while name in args:
        i = args.index(name)
        del args[i:i+2]
    if value is not None:
        args.extend([name, str(value)])


def read_options(cfg):
    args = user_args.merge(cfg["args"], cfg.get("user_args"))
    v = {key: type(default)(flag(args, name, default)) for key, (name, default) in ARGS.items()}
    sampling = cfg.get("sampling", {})
    v.update({k: sampling.get(k, d) for k, d in SAMPLING.items()})
    v.update(split=str(cfg.get("layer_split") or "auto"), thinking=cfg.get("reasoning_effort") or "high", budget=cfg.get("reasoning_budget_tokens") or 0,
             max=cfg.get("web_max_tokens", 0), vision="--vision" in args and bool(cfg.get("vision")))
    if cfg.get("mtp") is False:
        v["spec"] = 0
    return v


def checked(raw, row):
    if not isinstance(raw, dict) or set(raw) != set(row["options"]):
        raise ValueError("Invalid or missing settings. Refresh the model list.")
    for key, (lo, hi) in FIELDS.items():
        x = raw.get(key)
        if (type(x) not in (float, int) or not lo <= x <= hi or
                (type(lo) is int and type(x) is not int)):
            raise ValueError(f"قيمة {key} خارج النطاق المسموح من {lo} إلى {hi}.")
    for key, allowed in ENUMS.items():
        if raw.get(key) not in allowed:
            raise ValueError(f"Unsupported value for {key}.")
    if type(raw["vision"]) is not bool or raw["vision"] and not row["vision"]:
        raise ValueError("No compatible vision projector is installed.")
    if raw["spec"] == 1:
        raise ValueError("اختر 0 لإطفاء MTP أو من 2 إلى 8 لتشغيله.")
    if not raw["prompt_cache"] and raw["conversation"]:
        raise ValueError("اجعل ذاكرة المحادثات صفرًا عند إيقاف Prompt cache.")
    if raw["spec"] and not row["mtp"]:
        raise ValueError("This model has no installed MTP weights.")
    if raw["pcie"] < 0 and raw["pcie"] != -1:
        raise ValueError("PCIe fraction must be -1 or 0 to 1.")
    c, resident = raw["context"], raw["resident"]
    if c > row["limit"]:
        raise ValueError(f"Native context limit: {row['limit']:,} tokens.")
    if resident and not 20480 <= resident <= c:
        raise ValueError("Resident KV must be zero or between 20,480 and the context length.")
    if raw["max"] >= c or raw["budget"] >= (raw["max"] or c):
        raise ValueError("Keep the answer shorter than context and the thinking budget below the answer limit.")
    if c > 65536 and not resident:
        raise ValueError("For a long context, choose streamed KV with 32,768 resident tokens.")
    return raw


def configure(base, v):
    cfg = copy.deepcopy(base)
    args = cfg["args"]
    if cfg.get("user_args"):
        managed = {name for name, _ in ARGS.values()} | {"--vision"}
        cfg["user_args"] = user_args.flat([g for g in user_args.groups(cfg["user_args"])
                                            if user_args.flag_of(g) not in managed])
    for key, (name, _) in ARGS.items():
        value = v[key]
        if (key == "pcie" and value == -1) or (key in ("resident", "workers") and not value):
            value = None
        put(args, name, value)
    args[:] = [a for a in args if a != "--vision"]
    if v["vision"]:
        args.append("--vision")
    elif "vision" in cfg:
        cfg["web_vision"] = cfg.pop("vision")
    if v["vision"] and "web_vision" in cfg:
        cfg["vision"] = cfg.pop("web_vision")
    cfg["mtp"] = bool(v["spec"])
    cfg["drafting"] = "mtp" if v["spec"] else "off"
    if not cfg.get("portable_models") or len(cfg["gpu"]) > 1:
        cfg["layer_split"] = v["split"]
    cfg["fit_max_tokens"] = True
    cfg["reasoning_effort"] = v["thinking"]
    cfg["reasoning_budget_tokens"] = v["budget"]
    cfg["web_max_tokens"] = v["max"]
    cfg["sampling"] = {**cfg.get("sampling", {}), **{key:v[key] for key in SAMPLING}}
    for alias in ("repeat_penalty", "repeat_last_n"):
        cfg["sampling"].pop(alias, None)
    if not v["seed"]:
        cfg["sampling"].pop("seed", None)
    return cfg


def shards(p):
    match = PART.match(p.name)
    if not match:
        return [p]
    base, first, count = match.groups()
    if int(first) != 1 or not 1 <= int(count) <= 128:
        raise ValueError("Missing first shard or invalid shard count.")
    return [p.with_name(f"{base}-{i:05d}-of-{count}.gguf") for i in range(1, int(count)+1)]


class Header(GGUFFile):
    """Bound memory while inspecting untrusted metadata. Never map weight data."""
    def _read(self, fh, n):
        if self._pos+n > 64*1024**2:
            raise ValueError("Metadata too large.")
        return super()._read(fh, n)

    def _count(self, fh, count, min_bytes, what):
        if count > 600000 or (what == "dimensions" and count > 8):
            raise ValueError("Excessive GGUF dimensions.")
        return super()._count(fh, count, min_bytes, what)


@lru_cache(maxsize=64)
def inspect_parts(stamps):
    first = None
    ple = None
    ple_bytes = 0
    for i, (path, size, _) in enumerate(stamps):
        g = Header(path)
        m = g.metadata
        if int(m.get("split.count", len(stamps))) != len(stamps) or int(m.get("split.no", i)) != i:
            raise ValueError("Inconsistent shard numbering.")
        if not g.tensors:
            raise ValueError("Missing GGUF tensors.")
        for t in g.tensors:
            n = t.expected_bytes()
            if (not n or n <= 0 or not all(0 < d <= 2**32 for d in t.shape)
                    or g.data_start + t.offset + n > size):
                raise ValueError("Incomplete or unsupported GGUF tensor data.")
            if t.name == "per_layer_token_embd.weight":
                ple = str(path)
                ple_bytes = n
        if i == 0:
            first = m
    arch = first.get("general.architecture")
    if arch != "qwen4exp" or first.get("qwen4exp.block_count") != 48 or first.get("qwen4exp.embedding_length") != 2560:
        raise ValueError("This local Strata profile requires a Qwen Flash Next GGUF.")
    if not ple:
        raise ValueError("Missing PLE tensor.")
    limit = int(first.get("qwen4exp.context_length", 0))
    if limit < 2048:
        raise ValueError("Cannot determine native context.")
    return min(262144, limit), ple, int(first.get("qwen4exp.expert_count", 0)), ple_bytes/GIB


def machine():
    import psutil
    mem = psutil.virtual_memory()
    cards = []
    try:
        data = subprocess.check_output(["nvidia-smi", "--query-gpu=index,memory.total,memory.free",
                                        "--format=csv,noheader,nounits"], text=True, timeout=6,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for line in data.strip().splitlines():
            i, total, free = map(int, line.split(","))
            cards.append(dict(index=i, total=total, free=free))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    commit = None
    if os.name == "nt":
        import ctypes as c
        class Memory(c.Structure):
            _fields_ = [("length", c.c_ulong), ("percent", c.c_ulong)] + [
                (key, c.c_ulonglong) for key in ("phys","avail","limit","commit_free","vm","free_vm","ext")]
        status = Memory()
        status.length = c.sizeof(status)
        if c.windll.kernel32.GlobalMemoryStatusEx(c.byref(status)):
            commit = round(status.commit_free/GIB, 2)
    return dict(ram=round(mem.total/GIB, 2), available=round(mem.available/GIB, 2),
                commit=commit, cards=cards, workers=FIELDS["workers"][1])


def check_fit(row, v, hw, replacing=False):
    """Conservative admission estimates. Re-read physical free memory after unloading."""
    factors = {"int8": 13728, "k8v4": 10608, "q4_0": 7488, "fp16": 26624}
    kv = factors[v["kv"]]*v["context"]/GIB
    resident = factors[v["kv"]]*(v["resident"] or v["context"])/GIB
    prefill = 4096 if v["prefill"] == "auto" else int(v["prefill"])
    # Direct PLE reads only keep a small row cache, not the whole embedding table.
    weights = row["size"]
    if v["ple"] == "direct":
        weights -= max(0, row["ple_gib"]-1)
    host = (weights + (kv if v["resident"] else 0) + v["ram"] +
            v["conversation"]/1024 + prefill/4096 + (1.6 if v["spec"] else 0) + 1)
    # The engine sizes its elastic expert caches from remaining GPU memory.
    # Include asymmetric layer splits in the per-device admission estimate.
    heavy = 24 if v["split"] == "auto" else max(int(v["split"]), 48-int(v["split"]))
    if len(row["gpu"]) == 1:
        heavy = 48
    card = 6.5*heavy/24 + resident + v["reserve"]/1024 + prefill/2048 + v["spec"]*.25 + (1.5 if v["vision"] else 0)
    issues = []
    if hw["ram"] < host or (not replacing and hw["available"] < host):
        issues.append(f"Estimated RAM needed including reserve: {host:.1f} GiB. Free memory or reduce settings.")
    if not replacing and hw["commit"] is not None and hw["commit"] < host+24:
        issues.append("Insufficient Windows commit headroom.")
    targets = [c for c in hw["cards"] if c["index"] in row["gpu"]]
    if len(targets) != len(row["gpu"]) or not targets:
        issues.append("Unable to verify the configured NVIDIA GPUs.")
    elif any((c["total"] if replacing else c["free"]) < card*1024 for c in targets):
        issues.append(f"Allow at least {card:.1f} GiB free on each configured GPU.")
    if hw["available"] < 2:
        issues.append("Windows has less than 2 GiB free. Free RAM first.")
    return dict(host=round(host, 1), card=round(card, 1), kv=round(kv, 2),
                after_unload=replacing, issues=issues)


def suggest(row, hw, replacing):
    v = dict(row["options"])
    v.update(split="auto", kv="int8", prefill="512", ram=8, reserve=1024, spec=4 if row["mtp"] else 0,
             confidence=.5, conversation=256, prompt_cache=2, ple="direct", workers=0, pcie=-1.)
    for ctx in (row["limit"], 131072, 65536, 32768, 16384, 8192, 4096, 2048):
        if ctx > row["limit"]:
            continue
        v.update(context=ctx, resident=32768 if ctx >= 65536 else 0)
        v["max"] = min(v["max"], ctx//2)
        v["budget"] = min(v["budget"], (v["max"] or ctx)//2)
        if not check_fit(row, v, hw, replacing)["issues"]:
            if not replacing:
                in_ram = dict(v, ple="ram")
                if not check_fit(row, in_ram, hw)["issues"]:
                    v = in_ram
            break
    return v


def roots(cfg):
    native = Path(flag(cfg["args"], "--native", ""))
    if cfg.get("portable_models"):
        root = Path(cfg["portable_models"]).resolve()
        return root if native.resolve().is_relative_to(root) else None
    return next((p.resolve() for p in native.parents if p.name.lower() == "models"), None)


def regular(path, root):
    return path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root)


def complete(pack):
    return all((pack/k).is_file() and (pack/k).stat().st_size for k in
               ("dense.bin", "index.txt", "native_experts.txt", "tokenizer/vocab.json",
                "tokenizer/merges.txt", "tokenizer/token_type.json", "tokenizer/tokenizer.json"))


def template_config(template, native, ple, model, pack, state):
    # Inherit only the installed runtime and device settings, never a config
    # shipped beside a download, a custom executable, MCP hook or shell text.
    cfg = {k:copy.deepcopy(template[k]) for k in ("exe","cwd","lib_dirs","portable_models","gpu","gpu_order","gpu_roles",
           "layer_split","gpus_asked") if k in template}
    profile = flag(template["args"], "--expert-profile")
    args = ["--pack", str(pack), "--native", str(native), "--ple-gguf", ple,
            "--expert-cache","auto","--prefill","512","--spec","0","--max-context","32768",
            "--kv","int8","--vram-reserve-mib","1024","--ram-keep-gib","8"]
    if profile and Path(profile).is_file():
        args.extend(["--expert-profile",profile])
    mtp = flag(template["args"], "--mtp")
    if mtp:
        args.extend(["--mtp",mtp])
    cfg.update(args=args, model_name=model, tokenizer=str(pack/"tokenizer"), host="127.0.0.1",
               log=str(state/(model+".log")), mtp=False, env={"STRATA_HC_Q8":"0","STRATA_SM86_PERF":"0"})
    return cfg


def fingerprint(stamps, cfg):
    return hashlib.sha256((repr(stamps)+json.dumps(cfg,sort_keys=True)).encode()).hexdigest()[:20]


class Profiles:
    def __init__(self, catalog):
        self.catalog = catalog
        self.state = catalog.path.parent
        self.scan_lock = threading.Lock()

    def records(self):
        with self.scan_lock:
            return self._scan()

    def _scan(self):
        result = {}
        known = {}
        folders = set()
        bases = {}
        for alias, (path, offline) in self.catalog.entries().items():
            cfg = runconfig.load(path)
            root = roots(cfg) if "args" in cfg else None
            if root is None:
                continue
            folders.add(root)
            p = Path(flag(cfg["args"], "--native")).absolute()
            known[p] = (alias,path,offline,cfg)
            if regular(p,root):
                try:
                    stamps = self.stamps(p,root)
                    expert_count = inspect_parts(stamps)[2]
                    bases.setdefault(expert_count,cfg)
                except (ValueError, OSError, TypeError, OverflowError, IndexError):
                    pass
        for root in sorted(folders):
            items = {p for p in known if p.is_relative_to(root)}
            for folder, dirs, files in os.walk(root,followlinks=False):
                here = Path(folder)
                dirs[:] = [x for x in dirs if not x.startswith(".") and
                           not (here/x).is_symlink() and (here/x).resolve().is_relative_to(root)]
                for name in files:
                    p = here/name
                    if name.startswith(".") or name.lower().startswith(("mmproj","mtp-")):
                        continue
                    if p.suffix.lower() not in (".gguf",".basalt",".safetensors",".onnx",".ggml",".pt",".pth"):
                        continue
                    m = PART.match(name)
                    if m:
                        p = p.with_name(f"{m[1]}-00001-of-{m[3]}.gguf")
                    items.add(p)
            for p in sorted(items,key=lambda p:(p not in known,str(p).lower())):
                digest = hashlib.sha256(str(p).encode()).hexdigest()[:10]
                alias = known[p][0] if p in known else (
                    (re.sub(r"[^a-z0-9_-]+","-",p.stem.lower()).strip("-") or "model")[:54]+"-"+digest)
                row = {"name":alias,"filename":str(p.relative_to(root)),"available":False,
                       "discovered":p not in known}
                result[alias] = (row,None,None,True)
                try:
                    if p.suffix.lower() != ".gguf":
                        raise ValueError("Basalt format · use Basalt" if p.suffix.lower()==".basalt"
                                         else "Unsupported model format")
                    stamps = self.stamps(p,root)
                    limit, ple, experts, row["ple_gib"] = inspect_parts(stamps)
                    if p in known:
                        _,path,offline,cfg = known[p]
                        pack = Path(flag(cfg["args"],"--pack"))
                        if not complete(pack):
                            raise ValueError("Installed pack or tokenizer is incomplete.")
                    else:
                        if experts not in bases:
                            raise ValueError("No compatible expert profile found.")
                        path = self.state/("profile-"+digest+".json")
                        offline = True
                        pack = self.state/("pack-"+fingerprint(stamps,{}))
                        cfg = template_config(bases[experts],p,ple,alias,pack,self.state)
                        if path.is_file():
                            saved = runconfig.load(path)
                            if (saved.get("model_name")==alias and flag(saved["args"],"--pack")==str(pack)
                                    and flag(saved["args"],"--native")==str(p)):
                                cfg = saved
                    mtp = flag(cfg["args"],"--mtp")
                    vcfg = cfg.get("vision") or cfg.get("web_vision") or {}
                    row.update(limit=limit, size=round(sum(t[1] for t in stamps)/GIB,3), parts=len(stamps),
                               gpu=cfg.get("gpu") or [0], prepare=not complete(pack),
                               mtp=bool(mtp and all((Path(mtp)/k).is_file() for k in
                                     ("dense.bin","dense.txt","experts.bin","draft_vocab.bin"))),
                               vision=bool(vcfg and all(Path(vcfg.get(k,"")).is_file() for k in ("exe","model","mmproj"))),
                               options=read_options(cfg), revision=fingerprint(stamps,cfg), available=True)
                    result[alias] = (row,path,cfg,offline)
                except (ValueError, OSError, TypeError, KeyError, IndexError, OverflowError) as exc:
                    row["reason"] = str(exc)[:180]
        return result

    @staticmethod
    def stamps(p,root):
        parts = shards(p)
        if not all(regular(k,root) for k in parts):
            raise ValueError("Missing model or shard.")
        stamps = tuple((k,k.stat().st_size,k.stat().st_mtime_ns) for k in parts)
        if any(t[1]<64 or t[2] > time.time_ns()-4_000_000_000 for t in stamps):
            raise ValueError("File still changing. Retry after download.")
        return stamps

    def listing(self,svc):
        return {"current":svc.model, "loaded":svc.loaded(),
                "rows":[record[0] for record in self.records().values()]}

    def guard(self, model):
        record = self.records().get(model)
        if not record:
            return
        row = record[0]
        if not row["available"]:
            raise ValueError(row["reason"])
        v = checked(row["options"], row)
        for retry in range(3):
            issues = check_fit(row, v, machine())["issues"]
            if not issues:
                return
            if retry < 2:
                time.sleep(1)
        raise ValueError(" ".join(issues))

    def resolve(self, request):
        name = request.get("model")
        record = self.records().get(name)
        if not record or not record[0].get("available"):
            raise ValueError("This model is not available.")
        if request.get("revision") != record[0]["revision"]:
            raise ValueError("The model or its settings changed. Refresh and try again.")
        return record

    def plan(self, svc, request):
        row = self.resolve(request)[0]
        hw = machine()
        replacing = bool(svc.loaded())
        v = suggest(row, hw, replacing) if request.get("auto") is True else request.get("options")
        checked(v,row)
        return dict(options=v, hardware=hw, fit=check_fit(row, v, hw, replacing))


def install_pack(row, cfg):
    """Explicit load only. Pack locally in a new directory and publish on success."""
    if not row["prepare"]:
        return
    pack = Path(flag(cfg["args"],"--pack"))
    if machine()["available"] < 8:
        raise ValueError("Free at least 8 GiB RAM before creating a new pack.")
    if pack.exists() or not row["discovered"]:
        raise ValueError("Pack is incomplete. Select a fresh local model.")
    if shutil.disk_usage(pack.parent).free/GIB < row["size"]+5:
        raise ValueError("Insufficient free disk space to prepare this model.")
    import tempfile
    with tempfile.TemporaryDirectory(dir=pack.parent,prefix=".prepare-") as folder:
        staged = Path(folder)/"pack"
        command = [sys.executable, "-B", "-X", "utf8", str(ROOT/"tools"/"iq_pack.py"),
                   "--gguf", flag(cfg["args"],"--native"), "--out", str(staged), "--compat-bf16"]
        with pack.with_suffix(".log").open("ab") as stream:
            proc = subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT,
                                  timeout=1800, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode or not complete(staged):
            raise ValueError("Strata could not prepare this GGUF. Check the local pack log.")
        staged.rename(pack)
