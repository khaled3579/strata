"""Private runtimes for the Windows portable launcher. No model downloads."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / ".portable"
SOURCES = ROOT / "integrations/portable"
NANO = BASE / "nano"
TOOLS = BASE / "tools"
PY = Path(sys.executable)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run(args, **kw):
    return subprocess.run([str(a) for a in args], check=True, stdin=subprocess.DEVNULL, **kw)


def add_path(*dirs):
    existing = [str(p) for p in dirs if p and Path(p).is_dir()]
    os.environ["PATH"] = os.pathsep.join(existing + [os.environ.get("PATH", "")])


def cuda_root():
    hints = [os.environ.get("CUDA_PATH_V12_9"), os.environ.get("CUDA_PATH")]
    if shutil.which("nvcc"):
        hints.append(Path(shutil.which("nvcc")).parent.parent)
    for root in hints:
        if root and (Path(root)/"bin/nvcc.exe").is_file():
            return Path(root)
    return None


def vsdev():
    if shutil.which("cl") and shutil.which("mt"):
        return ""
    base = Path(os.environ.get("ProgramFiles(x86)", ""))
    locate = base/"Microsoft Visual Studio/Installer/vswhere.exe"
    if locate.is_file():
        args = [str(locate), "-latest", "-products", "*", "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath", "-utf8"]
        path = subprocess.check_output(args, encoding="utf8", timeout=20).strip()
        dev = Path(path)/"Common7/Tools/VsDevCmd.bat"
        if path and dev.is_file():
            return str(dev)
    raise RuntimeError("Install Visual Studio C++ Build Tools with Windows SDK to build Nano.")


def nano_libraries(cuda, refresh=False):
    """Keep the matching CUDA redistributables alongside a movable Nano binary."""
    binary = (NANO/"strata-nemochonk.exe").read_bytes().lower()
    needed = set(re.findall(rb"(?:cublas|cudart)64_[0-9]+\.dll",binary))
    for name in sorted(needed):
        if name.startswith(b"cublas"):
            needed.add(name.replace(b"cublas",b"cublasLt"))
    for name in sorted(n.decode("ascii") for n in needed):
        dest=NANO/name
        if dest.exists() and not refresh:
            continue
        dirs=[cuda/"bin",cuda/"bin/x86_64"] if cuda else []
        src=next((p/name for p in dirs if (p/name).is_file()),None)
        if not src:
            raise RuntimeError(f"Nano is missing {name}. Install the matching CUDA Toolkit or use --rebuild-nano.")
        tmp=dest.with_suffix(".dll.tmp")
        shutil.copyfile(src,tmp)
        os.replace(tmp,dest)
    if cuda and (cuda/"EULA.txt").is_file() and not (NANO/"CUDA-EULA.txt").exists():
        shutil.copyfile(cuda/"EULA.txt",NANO/"CUDA-EULA.txt")


def nano_build(archs, offline=False, rebuild=False):
    """A short, clean build path lets CMake and nvcc handle a moved or non-ASCII checkout."""
    if not archs or any(not re.fullmatch(r"[0-9]{2,3}", a) for a in archs):
        raise ValueError("Cannot detect NVIDIA compute capability")
    cuda = cuda_root()
    if cuda:
        add_path(cuda/"bin", cuda/"bin/x86_64")
    src = SOURCES/"nano"
    NANO.mkdir(exist_ok=True, parents=True)
    digest = hashlib.sha256()
    for p in sorted(src.rglob("*")):
        if p.is_file() and p.suffix in {".cpp", ".cu", ".cuh", ".hpp", ".txt", ".cmd", ".manifest"}:
            digest.update(p.read_bytes().replace(b"\r\n",b"\n"))
    marker = NANO/"build.json"
    bins = ["strata-nemochonk.exe", "tekken_bridge.dll"]
    expected = {"archs": sorted(set(archs)), "source": digest.hexdigest()}
    if not rebuild and marker.is_file() and all((NANO/b).is_file() for b in bins):
        # The Windows release includes several GPU architectures in one CUDA binary.
        installed = json.loads(marker.read_text("utf8"))
        if (installed.get("source") == expected["source"]
                and set(archs).issubset(installed.get("archs", []))):
            nano_libraries(cuda)
            return
    if not cuda:
        raise RuntimeError("Install the NVIDIA CUDA Toolkit (including nvcc) and reopen the launcher to build Nano.")
    dev = vsdev()
    if not shutil.which("cmake") or not shutil.which("ninja"):
        if offline:
            raise RuntimeError("CMake or Ninja is missing in offline mode.")
        pip("-r", ROOT/"requirements-build.txt")
    env = dict(os.environ, CUDA_PATH=str(cuda), STRATA_VSDEV=dev,
               STRATA_NANO_ARCH=";".join(expected["archs"]))
    with tempfile.TemporaryDirectory(prefix="strata-nc-") as tmp:
        dest = Path(tmp)
        shutil.copytree(src, dest/"src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        with (NANO/"compile.log").open("wb") as log:
            rc = subprocess.run([os.environ.get("COMSPEC","cmd.exe"),"/d","/c",r"src\compile.cmd"],
                                cwd=dest, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
        if rc:
            raise RuntimeError(f"Nano build failed. See {NANO/'compile.log'}")
        for b in bins+["nc_unit_test.exe"]:
            shutil.copy2(dest/"out"/b, NANO/(b+".tmp"))
            os.replace(NANO/(b+".tmp"), NANO/b)
    nano_libraries(cuda, refresh=True)
    marker.write_text(json.dumps(expected), "utf8")


def pip(*args):
    private = (BASE/"py").resolve()
    if PY.resolve() not in (private/"python.exe",private/"Scripts/python.exe"):
        raise RuntimeError("Run Start-Strata.bat to install dependencies into the portable environment.")
    if PY.parent.resolve()==private:
        args=("--target",private/"Lib/site-packages","--upgrade",*args)
    run([PY, "-I", "-B", "-X", "utf8", "-m", "pip", "--disable-pip-version-check",
         "install", "--only-binary=:all:", "--progress-bar", "off", *args], cwd=ROOT)


def dependencies(offline):
    add_path(PY.parent, BASE/"py/Scripts", BASE/"py/Lib/site-packages/bin")
    required = ROOT/"requirements.txt"
    key = hashlib.sha256(required.read_bytes().replace(b"\r\n",b"\n")+sys.version.encode()).hexdigest()
    stamp = BASE/"py/.requirements"
    present = all(importlib.util.find_spec(k) for k in ("psutil","numpy","jinja2","yaml","regex","PIL","requests","tqdm","pypdf"))
    if not present or not stamp.exists() or stamp.read_text("ascii") != key:
        if offline and not present:
            raise RuntimeError("Python dependencies are missing. Complete the first setup online.")
        if not offline:
            pip("-r", required)
            stamp.write_text(key, "ascii")


def node_runtime(offline):
    home = BASE/"node"
    if (home/"node.exe").exists():
        add_path(home)
    if shutil.which("node"):
        return Path(shutil.which("node"))
    if offline:
        raise RuntimeError("Node.js is missing in offline mode.")
    base = "https://nodejs.org/dist/latest-v24.x/"
    with urllib.request.urlopen(base+"SHASUMS256.txt", timeout=45) as res:
        checks = res.read(2**20).decode("ascii")
    match = re.search(r"^([a-f0-9]{64})\s+(node-v24\.\d+\.\d+-win-x64\.zip)\s*$", checks, re.M)
    if not match:
        raise RuntimeError("No Node.js Windows x64 archive found.")
    digest, filename = match.groups()
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        file = Path(tmp)/filename
        with urllib.request.urlopen(base+filename,timeout=90) as response, file.open("wb") as target:
            shutil.copyfileobj(response,target)
        if hashlib.sha256(file.read_bytes()).hexdigest()!=digest:
            raise ValueError("Node.js archive checksum mismatch")
        with zipfile.ZipFile(file) as z:
            z.extractall(tmp)
        (Path(tmp)/file.stem).rename(home)
    add_path(home)
    return home/"node.exe"


def project_tools(offline):
    node = node_runtime(offline)
    modules = TOOLS/"node_modules"
    script = modules/"@modelcontextprotocol/server-filesystem/dist/index.js"
    browser = modules/"playwright-core"
    if not script.exists() or not (browser/"package.json").is_file():
        if offline:
            raise RuntimeError("The project tools must be installed once before using offline mode.")
        npm = node.parent/"node_modules/npm/bin/npm-cli.js"
        if not npm.is_file():
            raise RuntimeError("The selected Node.js distribution lacks npm.")
        TOOLS.mkdir(exist_ok=True)
        run([node, npm, "install", "--no-fund", "--no-audit", "--ignore-scripts",
             "@modelcontextprotocol/server-filesystem@2.2.0","playwright-core@1.65.0"], cwd=TOOLS)
    empty = TOOLS/"empty"
    empty.mkdir(exist_ok=True)
    check = {"browser_smoke":True, "node":str(node), "playwright":str(browser), "scratch":str(TOOLS),
             "python_packages":str(BASE/"py/Lib/site-packages")}
    if shutil.which("cmake"):
        check["cmake"]=shutil.which("cmake")
    if (TOOLS/"checks-toolchain").is_dir():
        check["native"]=str(TOOLS/"checks-toolchain")
    return {"mcp_servers":{"project_files":{"project_picker":True, "command":str(node),
            "args":[str(script),str(empty)], "cwd":str(empty), "project_checks":check}},
            "mcp":{"max_rounds":64, "max_continuations":3, "compact_history":True}}


def engine(offline):
    """Use a prepared engine inside this copy, or the repository's signed engine feed."""
    for folder in [BASE/"engine", ROOT/"engine"]:
        if (folder/"strata.exe").is_file():
            return folder
    if offline:
        raise RuntimeError("Place a compatible Strata engine under .portable/engine or run setup online.")
    return install_engine(BASE)


def install_engine(base):
    # Stage and verify the package only. The global updater also activates a
    # component and may look for a user model to probe, neither wanted here.
    from strata_control import signing, updater
    from strata_cli.update_cmd import default_feed
    store = base/"engine-feed"
    store.mkdir(parents=True, exist_ok=True)
    dest = base/"engine"
    if dest.exists():
        raise RuntimeError(f"Incomplete engine installation at {dest}. Inspect it before retrying.")
    try:
        ctx = updater.Context(components=store, source=default_feed(), trusted=signing.load_trusted_keys(),
                              hardware=updater.detect_hardware(), state_base=store)
        state = updater.State(store)
        feed = updater.open_feed(ctx, state)
        _, pkg = updater._choose_engine(feed, ctx, state)
        if not pkg or pkg.backend != "cuda":
            raise RuntimeError("No compatible signed CUDA engine for this device and driver.")
        print("Downloading the signed Strata engine",pkg.label, flush=True)
        archive = updater._download(ctx,"engine",pkg.url,pkg.size,pkg.sha256,pkg.label,feed)
        _, component = updater.stage_engine(ctx,feed,pkg,archive)
    except updater.UpdateError as exc:
        raise RuntimeError(f"Could not prepare the signed Strata engine: {exc}") from exc
    if not (component.root/"strata.exe").is_file():
        raise RuntimeError("No Windows Strata engine for this device.")
    component.root.rename(dest)
    archive.unlink(missing_ok=True)
    return dest


def cuda_libs(folder,offline):
    site=BASE/"py/Lib/site-packages/nvidia"
    meta=folder/"BUILD.json"
    major=str(json.loads(meta.read_text("utf-8-sig")).get("cuda","13")).split(".")[0] if meta.is_file() else "13"
    if major not in ("12","13"):
        raise RuntimeError("This portable profile requires a CUDA 12 or 13 engine.")
    def paths():
        return [d for d in [folder,site/"cu13/bin/x86_64",site/"cuda_runtime/bin",site/"cublas/bin"] if d.exists()]
    def ready():
        return all(any(p.is_file() for d in paths() for p in d.glob(key)) for key in
                   ("cudart64_"+major+"*.dll","cublas64_"+major+".dll","cublasLt64_"+major+".dll"))
    if not offline and not ready():
        if major=="13":
            pip("nvidia-cuda-runtime==13.0.96", *([] if (folder/"cublas64_13.dll").exists()
                                                   else ["nvidia-cublas==13.0.2.14"]))
        else:
            pip("nvidia-cublas-cu12==12.9.1.4","nvidia-cuda-runtime-cu12==12.9.79")
    if not ready():
        raise RuntimeError(f"Missing CUDA {major} runtime libraries. Run setup online first.")
    return [str(p) for p in paths()]
