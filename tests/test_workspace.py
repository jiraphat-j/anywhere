"""Tests for canonical workspace confinement and path security."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from anywhere.workspace import Workspace, WorkspaceSecurityError


class TestWorkspaceConfinement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root1 = self.base / "repo1"
        self.root2 = self.base / "repo2"
        self.outside = self.base / "secret_outside"
        self.root1.mkdir()
        self.root2.mkdir()
        self.outside.mkdir()
        (self.root1 / "app.py").write_text("print('hi')\n", encoding="utf-8")
        (self.root2 / "lib.py").write_text("x = 1\n", encoding="utf-8")
        (self.outside / "secret.txt").write_text("top-secret\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_relative_and_multi_root_resolution(self) -> None:
        ws = Workspace([self.root1, self.root2])
        self.assertEqual(ws.resolve("app.py", must_exist=True), (self.root1 / "app.py").resolve())
        self.assertEqual(ws.resolve("repo2/lib.py", must_exist=True), (self.root2 / "lib.py").resolve())
        self.assertEqual(ws.rel_path(self.root1 / "app.py"), "app.py")
        self.assertEqual(ws.rel_path(self.root2 / "lib.py"), "repo2/lib.py")

    def test_traversal_and_outside_paths_rejected(self) -> None:
        ws = Workspace([self.root1])
        with self.assertRaises(WorkspaceSecurityError):
            ws.resolve("../secret_outside/secret.txt")
        with self.assertRaises(WorkspaceSecurityError):
            ws.resolve(str(self.outside / "secret.txt"))
        with self.assertRaises(WorkspaceSecurityError):
            ws.resolve("foo\x00bar")

    def test_symlink_escape_rejected(self) -> None:
        ws = Workspace([self.root1])
        link_path = self.root1 / "escape_link"
        try:
            os.symlink(self.outside, link_path, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation requires elevated privileges on this host")
        with self.assertRaises(WorkspaceSecurityError):
            ws.resolve("escape_link/secret.txt")


if __name__ == "__main__":
    unittest.main()
