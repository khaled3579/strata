"""Regression tests for launch selection and settings with synthetic projects."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from serve.project_checks import check_settings
from serve.project_smoke import plan, run_smoke


class LaunchPlan(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_desktop_import_in_local_package_wins_over_example_web_page(self):
        (self.root / "run.py").write_text("from app.gui import start\nstart()", encoding="utf-8")
        (self.root / "app").mkdir()
        (self.root / "app/gui.py").write_text("import tkinter\n", encoding="utf-8")
        (self.root / "index.html").touch()
        self.assertEqual(plan(self.root, {}, {}), {"mode": "desktop", "argv": ["python", "run.py"], "cwd": "."})

    def test_python_backends_and_unknown_files(self):
        main = self.root / "main.py"
        cases = [("import flask", "web"), ("import argparse", "cli"), ("print('hello')", None)]
        for source, mode in cases:
            with self.subTest(source=source):
                main.write_text(source, encoding="utf-8")
                launch = plan(self.root, {}, {})
                self.assertEqual(launch and launch["mode"], mode)

    def test_ambiguous_npm_start_does_not_imply_web(self):
        manifest = {"scripts": {"start": "node main.js"}}
        self.assertIsNone(plan(self.root, {}, manifest))
        for dep, mode in [("express", "web"), ("electron", "desktop")]:
            with self.subTest(dep=dep):
                self.assertEqual(plan(self.root, {}, {**manifest, "dependencies": {dep: "*"}})["mode"], mode)

    def test_legacy_browser_override_and_new_desktop_override(self):
        previous = {"argv": ["python", "server.py"], "page": "/home"}
        self.assertEqual(plan(self.root, {"smoke": previous}, {})["mode"], "web")
        override = {"mode": "desktop", "argv": ["python", "custom.py"], "cwd": "."}
        saved = check_settings(self.root, {"version": "automatic", "smoke": override})
        self.assertTrue(saved["automatic"])
        self.assertEqual(saved["smoke"], override)
        reset = check_settings(self.root, {"version": saved["version"], "smoke": None})
        self.assertIsNone(reset["smoke"])
        self.assertEqual(reset["version"], "automatic")

    def test_executable_override_may_refer_to_build_output(self):
        override = {"mode": "desktop", "argv": ["exe", "build/sample.exe"], "cwd": "."}
        self.assertEqual(plan(self.root, {"smoke": override}, {}), override)
        for filename in ("../sample.exe", "C:/sample.exe", "/sample.exe"):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                plan(self.root, {"smoke": {**override, "argv": ["exe", filename]}}, {})

    @unittest.skipUnless(os.name == "nt", "Windows Sandbox requires Windows")
    def test_cli_and_web_connect_to_run_the_sandbox_logon_command(self):
        node = self.root / "node.exe"
        node.touch()
        playwright = self.root / "playwright"
        playwright.mkdir()
        (playwright / "package.json").write_text("{}", encoding="utf-8")
        work = self.root / "work"
        work.mkdir()

        for mode, launch in (("cli", {"argv": ["node", "hello.js"]}), ("web", {"static": "."})):
            with self.subTest(mode=mode):
                report = None

                def popen(args, **kwargs):
                    nonlocal report
                    if args[1] == "start":
                        settings = ElementTree.fromstring(args[-1])
                        result = settings.findall("./MappedFolders/MappedFolder")[1].findtext("HostFolder")
                        report = Path(result) / "report.json"
                    else:
                        self.assertEqual(args[1], "connect")
                        report.write_text('{"status": "passed"}', encoding="utf-8")
                    return mock.Mock(poll=mock.Mock(return_value=0))

                with mock.patch("serve.project_smoke.shutil.which", return_value=str(node)), \
                        mock.patch("serve.project_smoke.subprocess.Popen", side_effect=popen), \
                        mock.patch("serve.project_smoke.subprocess.run"):
                    result = run_smoke(work, self.root / "scratch", {"node": str(node), "playwright": str(playwright)},
                                       {"mode": mode, "cwd": ".", **launch}, threading.Event(), time.monotonic() + 3)
                self.assertEqual(result["status"], "passed", result)
