"""Exercise the same-origin model handoff and its project token."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from serve import server
from serve.project_folder import ProjectFolders
from serve.web_models import Catalog


class Engine:
    def __init__(self, model, loaded=False, fail=False):
        self.id = model
        self.running = loaded
        self.unloaded = not loaded
        self.fail = fail
        self.max_context = 4096

    def alive(self):
        return self.running

    def restart(self):
        if self.fail:
            raise RuntimeError("failed to load fixture")
        self.running, self.unloaded = True, False

    def unload(self):
        self.running, self.unloaded = False, True

    close = unload


def service(model, config, *, loaded=False, fail=False):
    engine = Engine(model, loaded, fail)
    result = server.Service(
        engine, server.ByteTokenizer(), server.ChatTemplate(server.ROOT / "serve/chat_template.jinja"),
        model_name=model, sampling_defaults={"temperature": 0.4 if model == "beta" else 0.2},
    )
    result.config_path = str(config)
    result.engine_ready_s = server.ENGINE_READY_S
    result.start_telemetry = mock.Mock()
    return result


class SameOriginSwitch(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        root = Path(fixture.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        (self.project / "hello.txt").write_text("fixture", encoding="utf-8")
        alpha = root / "alpha.json"
        beta = root / "beta.json"
        for config in (alpha, beta):
            config.write_text(json.dumps({"model_name": config.stem}), encoding="utf-8")
        catalog = root / "models.json"
        catalog.write_text(json.dumps([{"config": config.name} for config in (alpha, beta)]), encoding="utf-8")
        self.session = service("alpha", alpha, loaded=True)
        hub = SimpleNamespace(servers={"project_files": SimpleNamespace(cfg={})})
        self.folders = self.session.project_folders = ProjectFolders(hub)
        picker = SimpleNamespace(stdout=json.dumps(str(self.project)).encode())
        with mock.patch("serve.project_folder.subprocess.run", return_value=picker), \
                mock.patch("serve.project_folder.subprocess.CREATE_NO_WINDOW", 0, create=True):
            self.token = self.folders.pick()["token"]
        self.fail = False
        self.prepared = []
        def prepare(config, offline):
            self.prepared.append(config)
            return service(config.stem, config, fail=self.fail)
        self.session.web_models = Catalog(catalog, prepare)
        listener = server.serve(self.session, port=0)
        self.addCleanup(listener.server_close)
        self.addCleanup(listener.shutdown)
        self.base = f"http://127.0.0.1:{listener.server_address[1]}"

    def request(self, path, payload=None, origin=None):
        headers = {}
        if payload is not None:
            headers = {"Content-Type": "application/json", "Origin": origin or self.base}
        request = Request(self.base + path, json.dumps(payload).encode() if payload is not None else None,
                          headers=headers)
        try:
            return json.loads(urlopen(request, timeout=5).read())
        except HTTPError as exc:
            return exc.code

    def test_switch_preserves_project_token_and_updates_model_on_the_same_listener(self):
        self.assertEqual(self.request("/web-models"), {"current": "alpha", "models": ["alpha", "beta"]})
        self.assertEqual(self.request("/web-models/switch", {"model": "beta"}, "https://elsewhere.invalid"), 403)
        self.assertEqual(self.request("/project/entries", {"token": self.token, "parts": []})["entries"][0]["name"], "hello.txt")
        self.assertEqual(self.request("/web-models/switch", {"model": "beta"}), {"current": "beta"})
        self.assertIs(self.session.project_folders, self.folders)
        self.assertEqual(self.request("/project/entries", {"token": self.token, "parts": []})["entries"][0]["name"], "hello.txt")
        self.assertEqual(self.request("/health")["model"], "beta")
        self.assertEqual(self.session.sampling_defaults, {"temperature": 0.4})
        self.assertTrue(self.session.config_path.endswith("beta.json"))
        self.assertEqual(self.request("/web-models/switch", {"model": "alpha"}), {"current": "alpha"})
        self.assertEqual([p.name for p in self.prepared], ["beta.json", "alpha.json"])

    def test_busy_and_failed_switch_leave_the_original_model_available(self):
        self.assertTrue(self.session.reserve_inference())
        try:
            self.assertEqual(self.request("/web-models/switch", {"model": "beta"}), 409)
        finally:
            self.session.release_inference()
        self.assertEqual(self.prepared, [])
        self.fail = True
        self.assertEqual(self.request("/web-models/switch", {"model": "beta"}), 502)
        health = self.request("/health")
        self.assertEqual(health["model"], "alpha")
        self.assertTrue(health["loaded"])
        self.assertFalse(self.session.draining)

