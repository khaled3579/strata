"""Read-back verification for project file saves."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from serve.project_changes import ChangeHistory


class SaveVerification(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.file = self.root / "sample.txt"
        self.record = ChangeHistory().begin(self.root)

    def run_tool(self, tool, action, args=None, message="Saved", ok=True):
        def call():
            action()
            return {"ok": ok, "text": message, "chars": len(message), "truncated": False}

        return self.record.run(tool, {"path": self.file.name, **(args or {})}, call)[0]

    def test_verifies_content_on_disk_even_above_undo_capture_limit(self):
        text = "مرحبا\r\n"
        with patch("serve.project_changes.MAX_FILE", 4):
            result = self.run_tool("write_file", lambda: self.file.write_bytes(text.encode()), {"content": text})
        self.assertTrue(result["ok"])
        self.assertIn("Contents verified on disk: sample.txt", result["text"])

    def test_missing_file_and_wrong_content_are_errors(self):
        missing = self.run_tool("write_file", lambda: None, {"content": "expected"})
        self.assertFalse(missing["ok"])
        self.assertIn("destination file was not found", missing["text"])
        wrong = self.run_tool("write_file", lambda: self.file.write_bytes(b"actual"), {"content": "expected"})
        self.assertFalse(wrong["ok"])
        self.assertIn("do not match", wrong["text"])
        self.assertEqual(wrong["chars"], len(wrong["text"]))

    def test_unchanged_correct_write_and_append_are_valid(self):
        self.file.write_bytes(b"hello")
        self.assertTrue(self.run_tool("write_file", lambda: None, {"content": "hello"})["ok"])
        self.assertTrue(self.run_tool("append_file", lambda: self.file.write_bytes(b"hello!"),
                                      {"content": "!"})["ok"])
        self.assertFalse(self.run_tool("append_file", lambda: self.file.write_bytes(b"wrong?"),
                                       {"content": "?"})["ok"])

    def test_failed_tool_and_edit_preview_keep_their_results(self):
        error = self.run_tool("write_file", lambda: None, message="error: denied", ok=False)
        self.assertEqual(error["text"], "error: denied")
        preview = self.run_tool("edit_file", lambda: None, {"dryRun": True}, message="Preview")
        self.assertEqual(preview["text"], "Preview")

    def test_edit_report_must_change_the_existing_file(self):
        self.file.write_bytes(b"before")
        result = self.run_tool("edit_file", lambda: None, message="@@ -1 +1 @@\n-before\n+after")
        self.assertFalse(result["ok"])
        self.assertIn("file contents did not change", result["text"])

    def test_copy_destination_matches_source(self):
        source = self.root / "source.txt"
        source.write_bytes(b"source")
        args = {"source": source.name, "destination": self.file.name}
        self.assertFalse(self.run_tool("copy_file", lambda: self.file.write_bytes(b"wrong"), args)["ok"])
        self.assertTrue(self.run_tool("copy_file", lambda: self.file.write_bytes(b"source"), args)["ok"])
