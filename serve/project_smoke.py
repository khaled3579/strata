"""Detect a project's launch method and verify it in offline Windows Sandbox."""

import ast
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile
from urllib.parse import urlsplit

from serve.mcp import McpCancelled
from serve.project_verification import missing_dependency


GUEST = r"C:\StrataSmoke"
PORT = 4173
AGENT = Path(__file__).with_name("project_smoke_guest.cjs")
WINDOW_PROBE = Path(__file__).with_name("project_smoke_window.ps1")
LABELS = {"web": "Browser smoke test", "desktop": "Desktop startup test", "cli": "Command-line smoke test"}
PYTHON_GUI = {"tkinter", "customtkinter", "PySide2", "PySide6", "PyQt5", "PyQt6", "wx", "kivy", "dearpygui", "pygame"}
PYTHON_CLI = {"argparse", "click", "typer"}


def python_imports(root, entry):
    """Inspect an entry script and its local imports without executing project code."""
    pending, seen, imported = [entry], set(), set()
    while pending and len(seen) < 64:
        file = pending.pop()
        if file in seen or not file.is_file() or file.resolve() != file:
            continue
        seen.add(file)
        try:
            with file.open(encoding="utf-8-sig") as stream:
                tree = ast.parse(stream.read(256 * 1024))
        except (OSError, ValueError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names, base = [alias.name for alias in node.names], root
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                names = [module] + [f"{module}.{alias.name}".strip(".") for alias in node.names]
                base = file.parent
                if not node.level:
                    base = root
                for _ in range(node.level - 1):
                    base = base.parent
            else:
                continue
            if not base.is_relative_to(root):
                continue
            for name in filter(None, names):
                target = base.joinpath(*name.split("."))
                local = [target.with_suffix(".py"), target / "__init__.py"]
                files = [candidate for candidate in local if candidate.is_file()]
                pending.extend(files)
                if not files and base == root and not (isinstance(node, ast.ImportFrom) and node.level):
                    imported.add(name.split(".")[0])
    return imported


def plan(root, settings, manifest):
    override = settings.get("smoke")
    if override is False:
        return None
    if override is not None:
        if not isinstance(override, dict):
            raise ValueError("smoke must be an object with mode and argv, or false.")
        from serve.project_checks import command_rows
        _, cwd, argv = command_rows(root, [override])[0]
        mode = override.get("mode", "web")
        if not isinstance(mode, str) or mode not in LABELS:
            raise ValueError("The smoke test mode must be web, desktop, or cli.")
        if argv[0] == "exe":
            executable = argv[1] if len(argv) > 1 else ""
            relative = Path(executable)
            if (relative.suffix.lower() != ".exe" or relative.anchor or ".." in relative.parts
                    or any(c in executable for c in ":\\")):
                raise ValueError("Use exe followed by a project-relative .exe path with forward slashes.")
        elif argv[0] not in ("node", "npm", "python"):
            raise ValueError("The smoke test supports node, npm, python, and project-relative Windows executables via exe.")
        if mode != "web":
            if "page" in override:
                raise ValueError("The smoke test page is only used in web mode.")
            return {"mode": mode, "argv": argv, "cwd": cwd}
        page = override.get("page", "/")
        if not isinstance(page, str) or not page.startswith("/") or len(page) > 512 or "\\" in page:
            raise ValueError("The smoke test page must be a relative URL beginning with /.")
        url = urlsplit(page)
        if url.netloc or url.scheme or page.startswith("//") or any(ord(c) < 32 for c in page):
            raise ValueError("The smoke test page must belong to the local application.")
        return {"mode": mode, "argv": argv, "cwd": cwd, "page": page}
    manifest = manifest if isinstance(manifest, dict) else {}
    scripts = manifest.get("scripts", {})
    if not isinstance(scripts, dict):
        scripts = {}
    dependencies = set().union(*(manifest[key] for key in ("dependencies", "devDependencies")
                                 if isinstance(manifest.get(key), dict)))
    if "electron" in dependencies:
        return {"mode": "desktop", "argv": ["npm", "start"], "cwd": "."} if "start" in scripts else None
    if (root / "src-tauri/tauri.conf.json").is_file() or (root / "src-tauri/tauri.conf.json5").is_file():
        return None
    entries = [(entry, python_imports(root, root / entry))
               for entry in ("run.py", "main.py", "app.py", "__main__.py", "run.pyw", "main.pyw", "app.pyw")
               if (root / entry).is_file()]
    for entry, imports in entries:
        if imports & PYTHON_GUI:
            return {"mode": "desktop", "argv": ["python", entry], "cwd": "."}
    # Prefer a built static site so the checked page actually uses the build.
    for directory in ("dist", "build", "out"):
        if (root / directory / "index.html").is_file():
            return {"mode": "web", "static": directory, "page": "/"}
    web_frameworks = {"next", "vite", "astro", "nuxt", "express", "fastify", "@sveltejs/kit", "@angular/core", "react-scripts"}
    if "start" in scripts and dependencies & web_frameworks:
        return {"mode": "web", "argv": ["npm", "start"], "cwd": ".", "page": "/"}
    if "django" in python_imports(root, root / "manage.py"):
        return {"mode": "web", "argv": ["python", "manage.py", "runserver", "127.0.0.1:{port}", "--noreload"],
                "cwd": ".", "page": "/"}
    for entry, imports in entries:
        if "flask" in imports and entry in ("run.py", "main.py", "app.py"):
            return {"mode": "web", "argv": ["python", "-m", "flask", "--app", entry, "run", "--port", "{port}"],
                    "cwd": ".", "page": "/"}
        if imports & PYTHON_CLI and not imports & {"fastapi", "uvicorn", "django"}:
            return {"mode": "cli", "argv": ["python", entry, "--help"], "cwd": "."}
    if (root / "index.html").is_file() and "build" not in scripts:
        return {"mode": "web", "static": ".", "page": "/"}
    binary = manifest.get("bin")
    if isinstance(binary, dict) and len(binary) == 1:
        binary = next(iter(binary.values()))
    if isinstance(binary, str):
        target = root / binary
        if (target.is_relative_to(root) and target.suffix in (".js", ".mjs", ".cjs")
                and target.is_file() and target.resolve() == target):
            return {"mode": "cli", "argv": ["node", "./" + target.relative_to(root).as_posix(), "--help"], "cwd": "."}
    return None


def configuration(inputs, result):
    root = ET.Element("Configuration")
    for name in ("Networking", "ClipboardRedirection", "PrinterRedirection", "AudioInput", "VideoInput", "VGpu"):
        ET.SubElement(root, name).text = "Disable"
    ET.SubElement(root, "ProtectedClient").text = "Enable"
    mappings = ET.SubElement(root, "MappedFolders")
    for source, target, readonly in ((inputs, "Input", "true"), (result, "Result", "false")):
        folder = ET.SubElement(mappings, "MappedFolder")
        for key, value in (("HostFolder", str(source)), ("SandboxFolder", GUEST + "\\" + target), ("ReadOnly", readonly)):
            ET.SubElement(folder, key).text = value
    command = ET.SubElement(ET.SubElement(root, "LogonCommand"), "Command")
    command.text = GUEST + r"\Input\Node\node.exe " + GUEST + r"\Input\smoke.cjs"
    return ET.tostring(root, encoding="unicode")


def run_smoke(work, scratch, config, launch, cancel, deadline):
    from serve.project_checks import snapshot

    row = {"check": "Startup smoke test", "kind": "smoke", "mode": "unknown", "status": "unavailable"}
    if launch is None:
        return {**row, "output": "No supported launch command detected. Set smoke.mode and smoke.argv in .strata-checks.json."}
    mode = launch["mode"]
    row.update(check=LABELS[mode], mode=mode)
    row["command"] = subprocess.list2cmdline(launch["argv"]) if "argv" in launch else "Serve " + launch["static"]
    argv = launch.get("argv", [])
    if argv and argv[0] == "exe" and not (work / launch["cwd"] / argv[1]).is_file():
        return {**row, "output": f"The executable was not found in the built project: {argv[1]}."}
    windows = Path(os.environ["SystemRoot"])
    cli = shutil.which("wsb.exe") or str(windows / "System32/wsb.exe")
    if not Path(cli).is_file():
        return {**row, "missing_dependency": "Windows Sandbox (wsb.exe)",
                "output": "Windows Sandbox CLI is unavailable. Startup checks require offline Windows Sandbox."}
    node = Path(config.get("node") or "missing")
    playwright = Path(config.get("playwright") or "missing")
    if not node.is_file() or (mode == "web" and not (playwright / "package.json").is_file()):
        return {**row, "missing_dependency": "Node.js" if not node.is_file() else "playwright-core",
                "output": "Configure node and playwright in the Strata project check toolchain."}

    with tempfile.TemporaryDirectory(prefix="strata-smoke-", dir=scratch.parent, ignore_cleanup_errors=True) as directory:
        staging = Path(directory).resolve()
        inputs, result = staging / "inputs", staging / "result"
        inputs.mkdir()
        result.mkdir()
        (inputs / "Node").mkdir()
        shutil.copyfile(node, inputs / "Node/node.exe")
        snapshot(work, inputs / "Project", cancel)
        shutil.copyfile(AGENT, inputs / "smoke.cjs")
        if mode == "desktop":
            shutil.copyfile(WINDOW_PROBE, inputs / "window.ps1")
        if mode == "web":
            shutil.copytree(playwright, inputs / "Playwright")
        browser = config.get("smoke_browser") if mode == "web" else None
        if browser:
            executable = Path(browser).resolve(strict=True)
            snapshot(executable.parent, inputs / "Browser", cancel)
            launch = {**launch, "browser": executable.name}
        if launch.get("argv", [None])[0] == "npm":
            npm = node.parent / "node_modules/npm"
            if not (npm / "bin/npm-cli.js").is_file():
                return {**row, "missing_dependency": "npm"}
            shutil.copytree(npm, inputs / "npm")
        if launch.get("argv", [None])[0] == "python":
            from serve.project_checks import stage_python
            runtime = staging / "Python"
            stage_python(runtime)
            if not (runtime / "python.exe").is_file():
                return {**row, "missing_dependency": "Python", "output": "Python could not be staged for Windows Sandbox."}
            packages = config.get("smoke_python_packages") or config.get("python_packages")
            if packages:
                snapshot(Path(packages).resolve(strict=True), runtime / "Lib/site-packages", cancel)
            # Transfer one archive across the Sandbox share instead of thousands of runtime files.
            with ZipFile(inputs / "Python.zip", "w", compression=ZIP_DEFLATED, compresslevel=1) as archive:
                for file in runtime.rglob("*"):
                    if cancel.is_set():
                        raise McpCancelled("Project checks stopped.")
                    if file.is_file():
                        archive.write(file, file.relative_to(runtime))
        (inputs / "launch.json").write_text(json.dumps(launch), encoding="utf-8")
        if cancel.is_set():
            raise McpCancelled("Project checks stopped.")
        timeout = min(100, deadline - time.monotonic())
        if timeout <= 0:
            return {**row, "status": "timed_out"}
        identity = str(uuid.uuid4())
        started = time.monotonic()
        options = {"creationflags": subprocess.CREATE_NO_WINDOW, "stdin": subprocess.DEVNULL,
                   "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        connection = None
        with (result / "report.json").open("x+b", buffering=0) as report, tempfile.TemporaryFile(dir=staging) as startup_log:
            try:
                child = subprocess.Popen(
                    [cli, "start", "--id", identity, "--config", configuration(inputs, result)],
                    **{**options, "stderr": startup_log},
                )
            except OSError as exc:
                return {**row, "status": "setup_failed", "output": str(exc)[:800]}
            try:
                while time.monotonic() - started < timeout:
                    if cancel.wait(.25):
                        raise McpCancelled("Project checks stopped.")
                    report.seek(0)
                    try:
                        data = json.loads(report.read(16384))
                    except (UnicodeError, ValueError):
                        data = None
                    if isinstance(data, dict) and data.get("status") in ("passed", "failed", "setup_failed"):
                        row["status"] = data["status"]
                        for key, limit in (("page", 512), ("title", 260), ("output", 2000)):
                            if isinstance(data.get(key), str):
                                row[key] = data[key][:limit]
                        if type(data.get("http")) is int:
                            row["http"] = data["http"]
                        if type(data.get("exit_code")) is int:
                            row["exit_code"] = data["exit_code"]
                        if isinstance(data.get("browser_errors"), list):
                            row["browser_errors"] = [s[:600] for s in data["browser_errors"][:5] if isinstance(s, str)]
                        if row["status"] in ("failed", "setup_failed"):
                            if dependency := missing_dependency(row.get("output", "")):
                                row["missing_dependency"] = dependency
                            row["first_error"] = {"message": next(iter(row.get("browser_errors", [])),
                                                                   row.get("output") or f"{LABELS[mode]} failed.")}
                        return {**row, "seconds": round(time.monotonic() - started, 1)}
                    exit_code = child.poll()
                    if exit_code == 0 and connection is None:
                        # Every smoke mode runs via LogonCommand, which needs a sandbox login.
                        try:
                            connection = subprocess.Popen([cli, "connect", "--id", identity], **options)
                        except OSError as exc:
                            return {**row, "status": "setup_failed", "output": str(exc)[:800]}
                    if connection is not None and connection.poll() not in (None, 0):
                        return {**row, "status": "setup_failed", "output": "Windows Sandbox desktop could not connect."}
                    if exit_code not in (None, 0):
                        startup_log.seek(0)
                        detail = startup_log.read(2048).decode("utf-8", errors="replace").strip()
                        if exit_code & 0xFFFFFFFF == 0x800401F6 or "CO_E_APPSINGLEUSE" in detail:
                            output = ("A Windows Sandbox session is already running. Save any work there, "
                                      "close that session, then run the startup check again.")
                        else:
                            output = f"Windows Sandbox could not start (exit code {exit_code})."
                            if detail:
                                output += " " + detail[:800]
                        return {**row, "status": "setup_failed", "output": output}
                return {**row, "status": "timed_out", "output": "Windows Sandbox did not return a startup result in time."}
            finally:
                if connection is not None and connection.poll() is None:
                    connection.kill()
                    connection.wait()
                if child.poll() is None:
                    child.kill()
                    child.wait()
                try:
                    subprocess.run([cli, "stop", "--id", identity], timeout=15, **options)
                except (OSError, subprocess.TimeoutExpired):
                    pass
