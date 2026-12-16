"""Tests for multimodal `read_file` and opt-in computer use (`--computer-use`)."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from anywhere.board import MarkdownBoard
from anywhere.cli import _handle_slash_command, main, parse_config
from anywhere.config import Config
from anywhere.control import remove_runtime_info, write_runtime_info
from anywhere.mcp import McpRuntime
from anywhere.server import AnywhereServer
from anywhere.tools.desktop import CaptureTransform, DesktopController, encode_rgb_png
from anywhere.tools.files import read_file as tool_read_file
from anywhere.tools.media import inspect_non_text_file, sniff_image_dimensions
from anywhere.tools.shell import ProcessManager
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


def _make_docx(path: Path, paragraphs: list[str]) -> None:
    body = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)


def _make_xlsx(path: Path, sheet_name: str, rows: list[list[str]]) -> None:
    strings: list[str] = []
    str_idx: dict[str, int] = {}
    for row in rows:
        for val in row:
            if val not in str_idx:
                str_idx[val] = len(strings)
                strings.append(val)

    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + "".join(f"<si><t>{s}</t></si>" for s in strings)
        + "</sst>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets>'
        "</workbook>"
    )
    row_xml_parts = []
    for r_i, row in enumerate(rows, start=1):
        cells = "".join(f'<c t="s"><v>{str_idx[v]}</v></c>' for v in row)
        row_xml_parts.append(f'<row r="{r_i}">{cells}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(row_xml_parts)}</sheetData></worksheet>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def _make_pptx(path: Path, slides: list[list[str]]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for idx, lines in enumerate(slides, start=1):
            paras = "".join(f"<a:p><a:r><a:t>{ln}</a:t></a:r></a:p>" for ln in lines)
            slide_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f"<p:cSld><p:spTree><p:sp><p:txBody>{paras}</p:txBody></p:sp></p:spTree></p:cSld>"
                "</p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{idx}.xml", slide_xml)


class TestMultimodalAndComputerUse(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "work"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.state.mkdir()

        self.cfg = Config(
            roots=[self.root],
            mode="full",
            host="127.0.0.1",
            port=0,
            state_dir=self.state,
            headless=True,
            computer_use=False,
        )
        self.ws = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.ws, poll_interval=5.0)
        self.board = MarkdownBoard(self.root / self.cfg.board_file, watcher=self.watcher)
        self.processes = ProcessManager(self.ws, self.watcher, default_shell=self.cfg.shell, headless=True)
        self.desktop = DesktopController()
        self.runtime = McpRuntime(
            config=self.cfg,
            workspace=self.ws,
            watcher=self.watcher,
            board=self.board,
            processes=self.processes,
            desktop=self.desktop,
        )

    def tearDown(self) -> None:
        self.watcher.stop()
        self.processes.kill_all()
        self.tmp.cleanup()

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        _, resp = self.runtime.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            auth_actor="gemini-mm",
        )
        assert resp is not None
        return resp

    def test_multimodal_read_file_image_audio_pdf_office_and_zip(self) -> None:
        # 1. PNG image (4x3 solid BGR buffer -> PNG)
        bgr = b"\x10\x20\x30" * (4 * 3)
        png_bytes = encode_rgb_png(4, 3, bgr, 4 * 3)
        self.assertEqual(sniff_image_dimensions(png_bytes, "image/png"), (4, 3))
        (self.root / "shot.png").write_bytes(png_bytes)

        resp = self._rpc("tools/call", {"name": "read_file", "arguments": {"path": "shot.png"}})
        content = resp["result"]["content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("image/png, 4x3", content[0]["text"])
        self.assertEqual(content[1]["type"], "image")
        self.assertEqual(content[1]["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(content[1]["data"]), png_bytes)

        # 2. WAV audio
        wav_bytes = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x80>\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
        (self.root / "beep.wav").write_bytes(wav_bytes)
        resp_wav = self._rpc("tools/call", {"name": "read_file", "arguments": {"path": "beep.wav"}})
        wav_content = resp_wav["result"]["content"]
        self.assertEqual(wav_content[1]["type"], "audio")
        self.assertEqual(wav_content[1]["mimeType"], "audio/wav")

        # 3. PDF
        pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
        (self.root / "report.pdf").write_bytes(pdf_bytes)
        resp_pdf = self._rpc("tools/call", {"name": "read_file", "arguments": {"path": "report.pdf"}})
        pdf_content = resp_pdf["result"]["content"]
        self.assertEqual(pdf_content[1]["type"], "resource")
        self.assertEqual(pdf_content[1]["resource"]["mimeType"], "application/pdf")
        self.assertEqual(base64.b64decode(pdf_content[1]["resource"]["blob"]), pdf_bytes)

        # 4. Office (.docx, .xlsx, .pptx)
        _make_docx(self.root / "spec.docx", ["Alpha paragraph", "Beta findings"])
        _make_xlsx(self.root / "metrics.xlsx", "Summary", [["Metric", "Value"], ["Latency", "12ms"]])
        _make_pptx(self.root / "deck.pptx", [["Slide One Title", "Bullet A"], ["Second Slide"]])

        docx_out = self._rpc("tools/call", {"name": "read_file", "arguments": {"path": "spec.docx"}})
        self.assertIn("Alpha paragraph", docx_out["result"]["content"][0]["text"])
        self.assertIn("Beta findings", docx_out["result"]["content"][0]["text"])

        xlsx_out = self._rpc("tools/call", {"name": "read_file", "arguments": {"path": "metrics.xlsx"}})
        self.assertIn("--- Sheet: Summary ---", xlsx_out["result"]["content"][0]["text"])
        self.assertIn("Latency\t12ms", xlsx_out["result"]["content"][0]["text"])

        pptx_out = self._rpc("tools/call", {"name": "read_file", "arguments": {"path": "deck.pptx"}})
        self.assertIn("--- Slide 1 ---", pptx_out["result"]["content"][0]["text"])
        self.assertIn("Slide One Title", pptx_out["result"]["content"][0]["text"])

        # 5. Zip archive
        with zipfile.ZipFile(self.root / "bundle.zip", "w") as zf:
            zf.writestr("inner/hello.txt", "hello world")
        zip_out = self._rpc("tools/call", {"name": "read_file", "arguments": {"path": "bundle.zip"}})
        self.assertIn("inner/hello.txt", zip_out["result"]["content"][0]["text"])

        # 6. Oversized image falls back cleanly without inline attachment
        meta = self.watcher.file_metadata(self.root / "shot.png")
        over = inspect_non_text_file(
            self.root / "shot.png",
            png_bytes,
            meta,
            lambda m, s, e, t: "[hdr]",
            max_inline_bytes=10,
        )
        assert over is not None
        self.assertEqual(over["extra_content"], [])
        self.assertIn("exceeds inline limit", over["text"])

        # Direct tool_read_file sanity check for non-ASCII UTF-8 text still works
        (self.root / "plain.txt").write_text("hello\n", encoding="utf-8")
        plain = tool_read_file(self.ws, self.watcher, path="plain.txt")
        self.assertIn("1: hello", plain["text"])

    def test_computer_use_opt_in_gating_and_live_toggles(self) -> None:
        # Off by default
        list_off = self._rpc("tools/list")
        names_off = {t["name"] for t in list_off["result"]["tools"]}
        self.assertNotIn("screen_capture", names_off)
        self.assertNotIn("list_windows", names_off)
        self.assertNotIn("desktop_action", names_off)

        err_off = self._rpc("tools/call", {"name": "screen_capture", "arguments": {}})
        self.assertIn("error", err_off)
        self.assertIn("--computer-use", err_off["error"]["message"])

        # Config parsing flags
        env_cfg = Config.from_env({"ANYWHERE_COMPUTER_USE": "true"})
        self.assertTrue(env_cfg.computer_use)
        _, cli_cfg = parse_config([str(self.root), "--computer-use"])
        self.assertTrue(cli_cfg.computer_use)

        # Enabled + ro mode -> screen_capture & list_windows only
        self.cfg.computer_use = True
        self.cfg.mode = "ro"
        names_ro = {t["name"] for t in self._rpc("tools/list")["result"]["tools"]}
        self.assertIn("screen_capture", names_ro)
        self.assertIn("list_windows", names_ro)
        self.assertNotIn("desktop_action", names_ro)

        # Enabled + full mode -> all 3 desktop tools
        self.cfg.mode = "full"
        names_full = {t["name"] for t in self._rpc("tools/list")["result"]["tools"]}
        self.assertIn("desktop_action", names_full)

        # Interactive slash command /desktop off & on
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _handle_slash_command(
                "/desktop off",
                cfg=self.cfg,
                oauth=None,
                watcher=self.watcher,
                board=self.board,
                queue=self.runtime._queue,
            )
            self.assertFalse(self.cfg.computer_use)
            _handle_slash_command(
                "/desktop on",
                cfg=self.cfg,
                oauth=None,
                watcher=self.watcher,
                board=self.board,
                queue=self.runtime._queue,
            )
            self.assertTrue(self.cfg.computer_use)

        # Headless ctl desktop on/off via AnywhereServer
        server = AnywhereServer(config=self.cfg, runtime=self.runtime, oauth=None)
        port = server.start()
        write_runtime_info(
            self.state,
            host=self.cfg.host,
            port=port,
            admin_token=server.admin_token,
            issuer=None,
            workspace=self.root,
        )
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main(["ctl", "--state-dir", str(self.state), "desktop", "off"])
            self.assertEqual(rc, 0)
            self.assertFalse(self.cfg.computer_use)

            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc2 = main(["ctl", "--state-dir", str(self.state), "desktop", "on"])
            self.assertEqual(rc2, 0)
            self.assertTrue(self.cfg.computer_use)
        finally:
            remove_runtime_info(self.state, expected_pid=os.getpid())
            server.stop()

    def test_capture_transform_and_mocked_desktop_action(self) -> None:
        t = CaptureTransform(
            origin_x=100,
            origin_y=50,
            src_width=1920,
            src_height=1080,
            img_width=960,
            img_height=540,
            screen_width=1920,
            screen_height=1080,
        )
        self.assertEqual(t.map_point(480, 270, "image"), (1060, 590))
        self.assertEqual(t.map_point(123, 456, "screen"), (123, 456))

        self.cfg.computer_use = True
        self.cfg.mode = "full"
        fake_png = encode_rgb_png(8, 6, b"\x00\xff\x00" * (8 * 6), 8 * 3)
        fake_transform = CaptureTransform(0, 0, 1600, 1200, 800, 600, 1600, 1200)

        with self.desktop._lock:
            self.desktop._last_transform = fake_transform

        target_fn = (
            "anywhere.tools.desktop._win_perform_action"
            if os.name == "nt"
            else "anywhere.tools.desktop._linux_perform_action"
        )
        with mock.patch(target_fn, return_value="click (left) at (200, 400)") as m_act, mock.patch.object(
            self.desktop,
            "_capture_raw",
            return_value=(fake_png, fake_transform),
        ):
            resp = self._rpc(
                "tools/call",
                {
                    "name": "desktop_action",
                    "arguments": {
                        "action": "click",
                        "x": 100,
                        "y": 200,
                        "screenshot_after": True,
                    },
                },
            )
            self.assertFalse(resp["result"]["isError"])
            m_act.assert_called_once()
            _, kwargs = m_act.call_args
            self.assertEqual((kwargs["sx"], kwargs["sy"]), (200, 400))
            content = resp["result"]["content"]
            self.assertEqual(content[1]["type"], "image")
            self.assertEqual(content[1]["mimeType"], "image/png")

    def test_windows_read_only_capture_and_windows_smoke(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows-specific read-only desktop smoke test")
        try:
            cap = self.desktop.screen_capture(max_width=640)
            wins = self.desktop.list_windows(limit=5)
        except RuntimeError as exc:
            self.skipTest(f"Desktop session unavailable in this environment: {exc}")
        self.assertTrue(cap["extra_content"])
        self.assertEqual(cap["extra_content"][0]["mimeType"], "image/png")
        self.assertIn("visible window", wins["text"])


if __name__ == "__main__":
    unittest.main()
