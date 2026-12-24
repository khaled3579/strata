"""Standalone and web runtime for the local portable Nano profile."""
import argparse
import codecs
import ctypes as c
import json
import os
from pathlib import Path
import subprocess
import sys

PORTABLE = Path(__file__).resolve().parents[3] / ".portable"
HOME = PORTABLE / "nano"
MODEL = Path(json.loads((PORTABLE/"state/strata-mistral5-nano.json").read_text(encoding="utf-8-sig"))["model_dir"])
CVEC = MODEL / "mistral5-nano-cvec-uncensored.ncb"
SIZES = [19998636842, 19978548978, 19998712196, 3314684526]
CTX = 8704

def env_for(devices):
    return dict(os.environ, CUDA_DEVICE_ORDER="PCI_BUS_ID", CUDA_VISIBLE_DEVICES=devices)

def weights():
    for i, expected in enumerate(SIZES,1):
        name = MODEL / f"consolidated-{i:05d}-of-00004.safetensors"
        if not name.is_file() or name.stat().st_size != expected:
            raise RuntimeError(f"Incomplete checkpoint: {name}")
    for name in ("params.json","tekken.json","consolidated.safetensors.index.json",CVEC.name):
        if not (MODEL / name).is_file():
            raise RuntimeError("Missing " + name)

def command(home, cfg, stock=False, hot=None, tracing=False):
    args = [home / "strata-nemochonk.exe", "--model", MODEL, "--ctx", CTX,
            "--dense-quant", "q6all", "--stable", "--tp-wy", 1, "--placement","split",
            "--split-fast","--cpu-q8","--cpu-threads",cfg["threads"],"--chunk",256,
            "--stage-min",128,"--stage-batch",4,"--vram-reserve-gb",cfg["reserve"],
            "--tp-mx-q8",0,"--route-packet","--split-early-cpu","--gpus",len(cfg["devices"].split(",")),
            "--mtp",1,"--mtp-depth",cfg.get("depth",3),"--mtp-floor",cfg["floor"]]
    if cfg.get("segments"):
        args += ["--split-segments"]
    if cfg.get("split"):
        args += ["--split", cfg["split"]]
    for key in ("fixed","last","draft"):
        if cfg.get(key) is not None:
            args += [f"--{key}-slots",cfg[key]]
    if tracing:
        args += ["--freeze-cache"]
    else:
        args += ["--expert-profile", hot or home / "hot.txt"]
        if cfg.get("freeze"):
            args += ["--freeze-cache"]
        else:
            args += ["--cache-warm",64,"--cache-budget",cfg["budget"]]
    if not stock:
        args += ["--cvec", CVEC,"--cvec-scale","0.7"]
    return [str(x) for x in args]

class Tokenizer:
    def __init__(self,home):
        self.lib = lib = c.CDLL(str(home / "tekken_bridge.dll"))
        lib.initialize.argtypes = [c.c_char_p]
        lib.encode.argtypes = [c.c_char_p, c.c_int, c.POINTER(c.c_int), c.c_int]
        lib.decode.argtypes = [c.c_int, c.c_void_p, c.c_int]
        if lib.initialize(str(MODEL / "tekken.json").encode()) != 262144:
            raise RuntimeError("Could not initialize Tekken v15")
        self.ids = (c.c_int * CTX)()
        self.buf = c.create_string_buffer(8192)

    def encode(self,text,chat=True):
        if "\0" in text:
            raise ValueError("Invalid text")
        n = self.lib.encode(text.encode("utf-8"),int(chat),self.ids,len(self.ids))
        if n < 0:
            raise ValueError("Input exceeds the context window")
        return self.ids[:n]

    def piece(self,token):
        if not (0 <= token < 262144):
            raise RuntimeError("Invalid token in engine output")
        n = self.lib.decode(token, self.buf,len(self.buf))
        if n < 0:
            raise RuntimeError("Token too long")
        return self.buf.raw[:n]

class Session:
    def __init__(self,home,cfg,args,log=None):
        self.tok = Tokenizer(home)
        self.p = subprocess.Popen(args+["--serve"],stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=log, text=True,encoding="utf-8",errors="replace",
                                  env=env_for(cfg["devices"]),cwd=home,bufsize=1)
        try:
            while True:
                line = self.line()
                if line.startswith("READY "):
                    break
        except BaseException:
            self.close()
            raise

    def line(self):
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError("Strata closed. Check the engine diagnostics and free VRAM.")
        if line.startswith("ERR "):
            raise RuntimeError(line.strip())
        return line.strip()

    def close(self):
        if self.p.poll() is None and not self.p.stdout.closed:
            try:
                self.p.stdin.write("QUIT\n")
                self.p.stdin.flush()
                self.p.wait(timeout=15)
            except (BrokenPipeError, OSError, subprocess.TimeoutExpired):
                if self.p.poll() is None:
                    self.p.terminate()
                    self.p.wait()
        for pipe in (self.p.stdin,self.p.stdout):
            try:
                pipe.close()
            except OSError:
                pass

    def generate(self,ids,count,echo=False):
        if not ids or len(ids) + count + 4 > CTX:
            raise ValueError("Context limit reached. Use /new to clear the conversation.")
        self.p.stdin.write(f"GEN {count} temperature=0 " + ",".join(map(str,ids))+"\n")
        self.p.stdin.flush()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pieces,generated = [],[]
        pp_ms = None
        while True:
            row = self.line().split()
            if not row:
                continue
            if row[0]=="PP":
                pp_ms = float(row[2])
            elif row[0]=="TOK":
                token = int(row[1])
                generated.append(token)
                part = decoder.decode(self.tok.piece(token))
                pieces.append(part)
                if echo:
                    print(part,end="",flush=True)
            elif row[0]=="DONE":
                n,ms = int(row[1]),float(row[2])
                if n != len(generated) or pp_ms is None:
                    raise RuntimeError("Unexpected response length")
                pieces.append(decoder.decode(b"",final=True))
                return generated,"".join(pieces),pp_ms,ms,(n-1)*1000/max(0.01,ms)

def check_free(devices):
    # Never automatically evict another application or a running model.
    output=subprocess.check_output(["nvidia-smi","--query-gpu=memory.free","--format=csv,noheader,nounits"],text=True)
    mem=[int(i.strip()) for i in output.splitlines() if i.strip()]
    if not devices or max(devices)>=len(mem) or min(mem[d] for d in devices)<20480:
        raise RuntimeError(f"Free VRAM {mem} MiB. Unload the other model in Strata, then try again.")

def main():
    a = argparse.ArgumentParser(description="Mistral 5 Nano 95B | Strata | Strata Portable")
    a.add_argument("--stock",action="store_true", help="Disable the optional NCV1 vector")
    a.add_argument("--bench",action="store_true", help="Run the built-in Strata benchmark")
    a.add_argument("--pp",default="512,2048")
    a.add_argument("--tg",type=int,default=128)
    a.add_argument("--repeats",type=int,default=2)
    a.add_argument("--chat", help="Single chat message, then exit")
    a.add_argument("--gen",type=int,default=1024)
    a.add_argument("--check",action="store_true", help="Check files and tokenizer without loading the GPUs")
    opts = a.parse_args()
    if opts.gen < 1 or opts.gen > CTX-16:
        a.error("Choose --gen between 1 and 8688")
    cfg = json.loads((HOME / "preset.json").read_text(encoding="utf-8-sig"))
    weights()
    if not (HOME/"hot.txt").is_file() or not (HOME/"hot.txt").stat().st_size:
        raise RuntimeError("Missing expert profile")
    if opts.check:
        Tokenizer(HOME)
        return subprocess.call([HOME / "strata-nemochonk.exe","--info","--model",MODEL],cwd=HOME)
    check_free([int(i) for i in cfg["devices"].split(",")])
    base = command(HOME,cfg,opts.stock)
    if opts.bench:
        return subprocess.call(base+["--bench","--pp",opts.pp,"--tg",str(opts.tg),"--repeats",str(opts.repeats)],
                               cwd=HOME,env=env_for(cfg["devices"]))
    print("Mistral 5 Nano | Strata | Strata Portable |", "Stock" if opts.stock else "NCV1 0.7",flush=True)
    session = Session(HOME,cfg,base)
    try:
        history = []
        if opts.chat is None:
            print("Ready. /new = clear chat  /exit = quit")
        while True:
            msg = opts.chat if opts.chat is not None else input("\nYou > ")
            if msg.strip() == "/exit":
                break
            if msg.strip() == "/new":
                history.clear()
                if opts.chat is not None:
                    break
                continue
            if not msg.strip():
                if opts.chat is not None:
                    break
                continue
            try:
                ids = (history+[3]+session.tok.encode(msg,False)+[4]) if history else session.tok.encode(msg)
                available = CTX-len(ids)-4
                if available < 1:
                    raise ValueError("Context limit reached. Use /new to clear the conversation.")
                print("\nNano > ",end="",flush=True)
                reply,_,pp,ms,rate = session.generate(ids,min(opts.gen,available),True)
                history = ids + reply + ([] if reply[-1:]==[2] else [2])
                print(f"\n[{len(reply)} tokens | prefill {pp:.0f} ms | decode {rate:.2f} tok/s]")
            except ValueError as e:
                if opts.chat is not None:
                    raise
                print(e)
            if opts.chat is not None:
                break
    finally:
        session.close()
    return 0

if __name__=="__main__":
    try:
        sys.exit(main())
    except (EOFError,KeyboardInterrupt):
        pass
    except (OSError,RuntimeError,ValueError,subprocess.CalledProcessError) as exc:
        print("Mistral Nano:",exc,file=sys.stderr)
        sys.exit(1)
