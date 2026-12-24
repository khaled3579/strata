@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "STRATA_G_LAUNCHER=%~f0"
set "STRATA_G_PY=G:\strata\Strata-0.2.13\.venv\Scripts\python.exe"
if not exist "%STRATA_G_PY%" (
  echo Cannot find the Strata Python environment on G:
  echo %STRATA_G_PY%
  pause
  exit /b 1
)
"%STRATA_G_PY%" -I -B -X utf8 -u -c "import os,pathlib; p=pathlib.Path(os.environ['STRATA_G_LAUNCHER']); src=p.read_text(encoding='utf-8-sig').split('\n# STRATA PYTHON\n',1)[1]; exec(compile(src,str(p),'exec'))" %*
set "RESULT=%errorlevel%"
if not "%RESULT%"=="0" if "%~1"=="" pause
exit /b %RESULT%

# STRATA PYTHON
"""Use the installed Strata server and the relocated model catalog on G:."""
import argparse
import http.client
import json
import msvcrt
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import psutil

ROOT = Path(r"G:\strata\Strata-0.2.13")
DATA = Path(r"G:\strata02\strata\Strata-data")
STATE = Path(r"G:\strata02\Strata-G")
CATALOG = STATE / "web-models.local.json"
SERVER = ROOT / "serve/server.py"
ENGINE = ROOT / "engine/strata.exe"
LOG = STATE / "server.log"
HOST, PORT = "127.0.0.1", 14555
URL = f"http://{HOST}:{PORT}"
OLD = "f:/strata/strata-data/"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def relocate(item):
    if isinstance(item, dict):
        return {k: relocate(v) for k, v in item.items()}
    if isinstance(item, list):
        return [relocate(v) for v in item]
    if isinstance(item, str):
        s = item.replace("\\", "/")
        if s.lower().startswith(OLD):
            return str(DATA / s[len(OLD):])
        if s.lower().startswith("f:/"):
            raise ValueError(f"Unmapped path in the run config: {item}")
    return item


def save(path, value):
    if path.is_file() and read(path) == value:
        return
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def require(path, base=None):
    path = Path(path).resolve(strict=True)
    if base is not None and not path.is_relative_to(base.resolve()):
        raise ValueError(f"Unexpected data location: {path}")
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Missing or empty file: {path}")
    return path


def validate(cfg):
    require(cfg["exe"], ROOT)
    flags = cfg["args"]
    def value(name):
        return Path(flags[flags.index(name) + 1])
    pack, mtp = value("--pack"), value("--mtp")
    for file in ("dense.bin", "index.txt", "native_experts.txt"):
        require(pack / file, DATA)
    for file in ("vocab.json", "merges.txt", "token_type.json", "tokenizer.json"):
        require(Path(cfg["tokenizer"]) / file, DATA)
    for file in ("dense.bin", "dense.txt", "experts.bin", "draft_vocab.bin"):
        require(mtp / file, DATA)
    require(value("--expert-profile"))
    first = value("--native")
    second = first.with_name(first.name.replace("-00001-of-00002.", "-00002-of-00002."))
    if first == second or value("--ple-gguf") not in (first, second):
        raise ValueError(f"Unexpected GGUF shards for {cfg['model_name']}")
    files = {first, second}
    if cfg.get("vision"):
        vision = cfg["vision"]
        require(vision["exe"], ROOT)
        files.update((Path(vision["mmproj"]), Path(vision["model"])))
    for file in files:
        with require(file, DATA).open("rb") as f:
            if f.read(4) != b"GGUF":
                raise ValueError(f"Invalid GGUF header: {file}")
    return (first.stat().st_size + second.stat().st_size) / 2**30


def profiles(write=False):
    require(SERVER, ROOT)
    for module in ("serve/web_models.py", "serve/web/project-explorer.js",
                   "serve/project_checks.py", "serve/web/project-check-settings.js"):
        require(ROOT / module, ROOT)
    rows = read(DATA / "web-models.local.json")
    if not isinstance(rows, list) or not rows:
        raise ValueError("No models in the Strata catalog")
    names, catalog, configs = [], [], []
    for i, row in enumerate(rows, 1):
        source = (DATA / row["config"]).resolve()
        if not (source.is_relative_to(ROOT) or source.is_relative_to(DATA)):
            raise ValueError(f"Unknown Strata profile: {source}")
        dest = STATE / source.name
        # Keep changes saved through Strata's Settings page across restarts.
        cfg = relocate(read(dest if dest.is_file() else source))
        cfg.update(web_model_catalog=str(CATALOG), host=HOST, port=PORT,
                   log=str(STATE / (source.stem + ".log")))
        name = cfg["model_name"]
        # Use the customized installation's engine for all three models.
        cfg["exe"] = str(ENGINE)
        # The default Ampere/Q8 path failed on Orca's first verification window.
        if name == "orcarouter-qwen3.8-flash-next-uncensored-iq3_xxs":
            cfg.setdefault("env", {}).update(STRATA_HC_Q8="0", STRATA_SM86_PERF="0")
        size = validate(cfg)
        if name in names or any(dest == p for p, _ in configs):
            raise ValueError("Duplicate Strata profile")
        print(f"  {i}. {name}  ({size:.1f} GiB)")
        names.append(name)
        configs.append((dest, cfg))
        catalog.append({**row, "config": dest.name})
    # Strata Nano uses its own safetensors runtime. The original GGUF
    # validation and the first three model numbers stay unchanged.
    nano = STATE / "strata-mistral5-nano.json"
    if nano.is_file():
        saved = read(nano)
        name = saved["model_name"]
        if name in names or name != "Mistral-5-Nano-95B-A7B-Uncensored-Strata":
            raise ValueError("Invalid or duplicate Nano profile")
        folder = DATA / "models" / name
        runtime = STATE / "Mistral5-Nano-sm86"
        for file in ("strata-nemochonk.exe", "run_nano.py", "tekken_bridge.dll", "hot.txt", "preset.json"):
            require(runtime / file, STATE)
        for file in ("params.json", "tekken.json", "consolidated.safetensors.index.json", "mistral5-nano-cvec-uncensored.ncb"):
            require(folder / file, DATA)
        sizes = [19998636842,19978548978,19998712196,3314684526]
        for i, expected in enumerate(sizes, 1):
            part = require(folder / f"consolidated-{i:05d}-of-00004.safetensors", DATA)
            if part.stat().st_size != expected:
                raise ValueError(f"Incomplete Nano file: {part}")
        names.append(name)
        catalog.append({"config":nano.name, "offline":True})
        print(f"  {len(names)}. {name}  ({sum(sizes)/2**30:.1f} GiB, 2 GPUs)")
    if write:
        for path, cfg in configs:
            save(path, cfg)
        save(CATALOG, catalog)
    return names, configs[0][0]


def owner(config):
    for c in psutil.net_connections("tcp4"):
        if (c.status != psutil.CONN_LISTEN or c.laddr.port != PORT or
                c.laddr.ip not in (HOST, "0.0.0.0")):
            continue
        p = psutil.Process(c.pid)
        args = p.cmdline()
        if (c.laddr.ip == HOST and str(SERVER) in args and "--config" in args
                and args[args.index("--config") + 1] == str(config)):
            return p
        raise RuntimeError(f"Port {PORT} belongs to another server (PID {c.pid}). It was left running.")
    return None


def request(path, body=None):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=1200 if body is not None else 8)
    done = threading.Event()
    def progress():
        started = time.monotonic()
        while not done.wait(15):
            seconds = round(time.monotonic() - started)
            print(f"  Loading from G: {seconds//60:02d}:{seconds%60:02d} elapsed. Please wait ...")
    try:
        if body is not None:
            threading.Thread(target=progress, daemon=True).start()
        data = None if body is None else json.dumps(body).encode("utf-8")
        conn.request("POST" if data else "GET", path, data, {"Content-Type":"application/json", "Origin":URL})
        response = conn.getresponse()
        raw = response.read(2**20)
        if response.status == 409:
            raise RuntimeError("Strata is busy. Let the current request finish and try again.")
        if response.status != 200:
            raise RuntimeError(f"Strata HTTP {response.status} for {path}: {raw[:320].decode('utf8','replace')}")
        return json.loads(raw)
    finally:
        done.set()
        conn.close()


def start(config):
    proc = owner(config)
    if proc:
        print(f"Reusing Strata on G: (PID {proc.pid}).")
        return proc
    print(f"Starting local Strata at {URL} ...")
    args = [sys.executable, "-B", "-X", "utf8", "-u", str(SERVER), "--engine", "strata",
            "--config", str(config), "--host", HOST, "--port", str(PORT), "--lazy"]
    with LOG.open("ab") as log:
        child = subprocess.Popen(args, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT,
                                 creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError(f"Strata exited during startup (code {child.returncode})")
        proc = owner(config)
        if proc is not None:
            return proc
        time.sleep(0.5)
    raise RuntimeError("Strata did not start within two minutes.")


def launch(choice):
    names, config = profiles(write=True)
    if choice is not None and not 1 <= choice <= len(names):
        raise ValueError(f"Choose a model from 1 to {len(names)}")
    proc = start(config)
    health = request("/health")
    models = request("/web-models")
    if health.get("service") != "strata" or not set(names).issubset(models["models"]):
        raise RuntimeError("The running server has a different model catalog.")
    if choice is None:
        print(f"Open {URL}/ and choose a model. Review settings before loading.")
        return
    target = names[choice - 1]
    if not proc.is_running() or owner(config) != proc:
        raise RuntimeError("The Strata server changed. Please try again.")
    if target != health["model"]:
        print(f"Switching to {target} ...")
        request("/web-models/switch", {"model":target})
    elif not health["loaded"]:
        print(f"Loading {target} from G: ... This can take a few minutes.")
        request("/v1/load", {"model":target})
    health = request("/health")
    if not health.get("loaded") or health.get("model") != target:
        raise RuntimeError(f"Could not verify that {target} is loaded.")
    print(f"\nReady: {target}\nChat: {URL}/\nAPI:  {URL}/v1")
    print("Use the model selector in Strata to switch models. Only one is loaded at a time.")


def main():
    parser = argparse.ArgumentParser(prog="Start-Strata-G.bat", allow_abbrev=False)
    parser.add_argument("--check", action="store_true", help="validate files without starting the server")
    parser.add_argument("--model", type=int, help="choose model number 1 to 4")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    options = parser.parse_args()
    print(f"Strata | {DATA}")
    if options.check:
        profiles()
        print("Checked model paths, GGUF headers and Nano shard sizes. No server changes.")
        return
    STATE.mkdir(exist_ok=True)
    with (STATE / "launcher.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("Another launch is in progress. Please wait.") from None
        launch(options.model)
    if not options.no_browser:
        os.startfile(URL + "/")


try:
    main()
except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, psutil.Error, http.client.HTTPException) as exc:
    print(f"\nStrata G: {exc}\nLog: {LOG}")
    sys.exit(1)
