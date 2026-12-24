"""Start the local Strata web server, or open the existing listener on its saved port."""

import json
from pathlib import Path
import socket
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from strata_control.tune_machine import gpus, memory

HOST = "127.0.0.1"
PORT = 14555
URL = f"http://{HOST}:{PORT}"


def gib(mib):
    return "unavailable" if mib is None else f"{mib / 1024:.1f} GiB"


def report_memory():
    ram = memory()
    print(f"[RAM] Available {gib(ram.get('available_mib'))} / total {gib(ram.get('total_mib'))}")
    cards = gpus()
    if not cards:
        print("[GPU] Graphics memory readings are unavailable. Strata will check its devices at model load.")
    for card in cards:
        total = card.get("vram_total_mib")
        used = card.get("vram_used_mib")
        free = max(0, total - used) if total is not None and used is not None else None
        print(f"[GPU {card['index']}] {card['name']}")
        print(f"        Free {gib(free)} / total {gib(total)} / used {gib(used)}")


def existing_server():
    # A separate process can claim the port. Identify the service before opening it.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(URL + "/health", timeout=5) as response:
            health = json.loads(response.read(65536))
        return isinstance(health, dict) and health.get("service") == "strata" and health.get("status") == "ok"
    except (OSError, ValueError, urllib.error.URLError):
        return False


def open_page():
    print(f"[Strata] Open {URL}")
    try:
        webbrowser.open(URL)
    except webbrowser.Error as exc:
        print(f"[Strata] Open the address above in your browser. {exc}")


def main():
    config = ROOT / "strata-iq3_s.json"
    if not config.is_file():
        print(f"[Strata] Configuration file is missing: {config}")
        return 1
    report_memory()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind((HOST, PORT))
        except OSError as exc:
            if existing_server():
                print(f"[Port {PORT}] Strata is already running. Opening the existing server.")
                open_page()
                return 0
            print(f"[Port {PORT}] Cannot start Strata: {exc}")
            print("The port may belong to another program or be reserved by Windows.")
            return 1
    print(f"[Port {PORT}] Available.")
    print("[Strata] Starting with the saved model configuration. The model loads on first use.")
    print("[Strata] Keep this window open while using the server. Press Ctrl+C to stop it.")
    command = [sys.executable, "-u", str(ROOT / "serve/server.py"), "--engine", "strata",
               "--config", str(config), "--host", HOST, "--port", str(PORT), "--lazy", "--open"]
    try:
        return subprocess.call(command, cwd=ROOT)
    except OSError as exc:
        print(f"[Strata] Could not start the server: {exc}")
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
