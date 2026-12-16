"""Cross-platform tests for Tailscale Funnel, zsh shell, macOS & Linux Computer Use."""

from __future__ import annotations

import json
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from anywhere.cli import parse_config
from anywhere.config import Config
from anywhere.tools import desktop
from anywhere.tools.desktop import DesktopController
from anywhere.tools.shell import detect_available_shells, resolve_default_shell, resolve_shell_invocation
from anywhere.tunnel import TunnelError, _find_binary, _start_tailscale

# Minimal valid PNG bytes helper used for mocked capture tests.


def _make_png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x00\x00\x00" * width) for _ in range(height))
    idat = zlib.compress(raw)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class TestCrossPlatformTailscaleZshAndDesktop(unittest.TestCase):
    def test_find_binary_macos_app_and_homebrew_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_bin = Path(td) / "Tailscale"
            app_bin.write_text("", encoding="utf-8")
            with mock.patch("anywhere.tunnel.shutil.which", return_value=None), mock.patch(
                "anywhere.tunnel.os.name", "posix"
            ), mock.patch("anywhere.tunnel.sys.platform", "darwin"):
                found = _find_binary(
                    "tailscale",
                    (),
                    macos_candidates=("/nonexistent/tailscale", str(app_bin)),
                    posix_candidates=("/usr/bin/tailscale",),
                )
            self.assertEqual(found, str(app_bin))

    def test_config_and_cli_auto_funnel_defaults_and_opt_out(self) -> None:
        cfg_default = Config.from_env({})
        self.assertTrue(cfg_default.auto_funnel)

        cfg_env_false = Config.from_env({"ANYWHERE_AUTO_FUNNEL": "0"})
        self.assertFalse(cfg_env_false.auto_funnel)

        with tempfile.TemporaryDirectory() as td:
            _, parsed_default = parse_config([td, "--tunnel", "tailscale"])
            self.assertTrue(parsed_default.auto_funnel)

            _, parsed_no = parse_config([td, "--tunnel", "tailscale", "--no-auto-funnel"])
            self.assertFalse(parsed_no.auto_funnel)

    def test_tailscale_backend_not_running_raises(self) -> None:
        fake_status = json.dumps({"BackendState": "NeedsLogin", "Self": {"DNSName": ""}})
        proc_ok = subprocess.CompletedProcess(args=["tailscale", "status", "--json"], returncode=0, stdout=fake_status, stderr="")
        with mock.patch("anywhere.tunnel._find_binary", return_value="/usr/bin/tailscale"), mock.patch(
            "anywhere.tunnel.subprocess.run", return_value=proc_ok
        ):
            with self.assertRaises(TunnelError) as ctx:
                _start_tailscale(8787)
        self.assertIn("NeedsLogin", str(ctx.exception))
        self.assertIn("tailscale up", str(ctx.exception))

    def test_tailscale_operator_permission_denied_suggests_operator_fix(self) -> None:
        fake_status = json.dumps({"BackendState": "Running", "Self": {"DNSName": "vm.tail123.ts.net."}})
        status_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_status, stderr="")
        funnel_denied = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="Access denied: serve config denied; requires root",
        )
        with mock.patch("anywhere.tunnel._find_binary", return_value="/usr/bin/tailscale"), mock.patch(
            "anywhere.tunnel.subprocess.run", side_effect=[status_ok, funnel_denied]
        ):
            with self.assertRaises(TunnelError) as ctx:
                _start_tailscale(8787, auto_funnel=True)
        self.assertIn("sudo tailscale set --operator=$USER", str(ctx.exception))

    def test_tailscale_funnel_not_enabled_url_from_exit_and_timeout(self) -> None:
        fake_status = json.dumps({"BackendState": "Running", "Self": {"DNSName": "vm.tail123.ts.net."}})
        status_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_status, stderr="")
        auth_url = "https://login.tailscale.com/f/funnel?node=n123"
        funnel_err = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr=f"Funnel is not enabled. Visit {auth_url}",
        )
        with mock.patch("anywhere.tunnel._find_binary", return_value="/usr/bin/tailscale"), mock.patch(
            "anywhere.tunnel.subprocess.run", side_effect=[status_ok, funnel_err]
        ):
            with self.assertRaises(TunnelError) as ctx1:
                _start_tailscale(8787, auto_funnel=True)
        self.assertIn(auth_url, str(ctx1.exception))

        timeout_exc = subprocess.TimeoutExpired(
            cmd=["tailscale", "funnel"],
            timeout=15,
            output=b"",
            stderr=f"To enable Funnel, visit: {auth_url}\n".encode("utf-8"),
        )
        with mock.patch("anywhere.tunnel._find_binary", return_value="/usr/bin/tailscale"), mock.patch(
            "anywhere.tunnel.subprocess.run", side_effect=[status_ok, timeout_exc]
        ):
            with self.assertRaises(TunnelError) as ctx2:
                _start_tailscale(8787, auto_funnel=True)
        self.assertIn(auth_url, str(ctx2.exception))

    def test_tailscale_retries_without_yes_flag_and_verifies_health(self) -> None:
        fake_status = json.dumps({"BackendState": "Running", "Self": {"DNSName": "vm.tail123.ts.net."}})
        status_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_status, stderr="")
        unknown_yes = subprocess.CompletedProcess(
            args=[],
            returncode=2,
            stdout="",
            stderr="flag provided but not defined: -yes",
        )
        funnel_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return [status_ok, unknown_yes, funnel_ok][len(calls) - 1]

        with mock.patch("anywhere.tunnel._find_binary", return_value="/usr/bin/tailscale"), mock.patch(
            "anywhere.tunnel.subprocess.run", side_effect=fake_run
        ), mock.patch("anywhere.tunnel._probe_tunnel_health", return_value=True):
            handle = _start_tailscale(8787, auto_funnel=True)

        self.assertEqual(handle.issuer, "https://vm.tail123.ts.net")
        self.assertEqual(handle.mcp_url, "https://vm.tail123.ts.net/mcp")
        self.assertIn("verified reachable", handle.note)
        self.assertIn("--yes", calls[1])
        self.assertNotIn("--yes", calls[2])

    def test_zsh_shell_detection_and_invocation(self) -> None:
        cfg = Config.from_env({"ANYWHERE_SHELL": "zsh"})
        self.assertEqual(cfg.shell, "zsh")

        def fake_which(name: str):
            return {"zsh": "/bin/zsh", "bash": "/bin/bash", "sh": "/bin/sh"}.get(name)

        with mock.patch("anywhere.tools.shell.os.name", "posix"), mock.patch(
            "anywhere.tools.shell.sys.platform", "darwin"
        ), mock.patch("anywhere.tools.shell.shutil.which", side_effect=fake_which):
            shells_mac = detect_available_shells()
            self.assertEqual(shells_mac[0], "zsh")
            self.assertEqual(resolve_default_shell("auto"), "zsh")

        with mock.patch("anywhere.tools.shell.os.name", "posix"), mock.patch(
            "anywhere.tools.shell.sys.platform", "linux"
        ), mock.patch("anywhere.tools.shell.shutil.which", side_effect=fake_which):
            shells_linux = detect_available_shells()
            self.assertEqual(shells_linux[:2], ["bash", "zsh"])
            self.assertEqual(resolve_default_shell("auto"), "bash")
            used, popen_args, kwargs = resolve_shell_invocation("zsh", "echo hi", cwd_path=Path("/tmp"), background=False)
            self.assertEqual(used, "zsh")
            self.assertEqual(popen_args, ["/bin/zsh", "-c", "echo hi"])
            self.assertFalse(kwargs["shell"])

    def test_macos_desktop_retina_scaling_and_argv_type_text(self) -> None:
        ctrl = DesktopController()
        retina_png = _make_png(2880, 1800)

        def fake_screencapture(cmd, **kwargs):
            out_path = Path(cmd[-1])
            out_path.write_bytes(retina_png)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        with mock.patch("anywhere.tools.desktop.os.name", "posix"), mock.patch(
            "anywhere.tools.desktop.sys.platform", "darwin"
        ), mock.patch("anywhere.tools.desktop.shutil.which", return_value="/usr/sbin/screencapture"), mock.patch(
            "anywhere.tools.desktop.subprocess.run", side_effect=fake_screencapture
        ), mock.patch("anywhere.tools.desktop._macos_screen_size", return_value=(1440, 900)):
            cap = ctrl.screen_capture()

        self.assertIn("image: 2880x1800", cap["text"])
        self.assertIn("screen: 1440x900", cap["text"])
        # Retina 2x image coordinate (1440, 900) maps to logical screen center (720, 450).
        self.assertEqual(cap["transform"].map_point(1440, 900, "image"), (720, 450))

        # type_text passes untrusted text as argv (never embedded directly into AppleScript code).
        with mock.patch("anywhere.tools.desktop.os.name", "posix"), mock.patch(
            "anywhere.tools.desktop.sys.platform", "darwin"
        ), mock.patch("anywhere.tools.desktop._run_osascript", return_value="") as mock_osa:
            res = ctrl.desktop_action(action="type_text", text='hello "world" $(whoami)')
        self.assertIn("Typed 23 character(s)", res["text"])
        mock_osa.assert_called_once()
        script_arg, argv_arg = mock_osa.call_args.args
        self.assertIn("item 1 of argv", script_arg)
        self.assertEqual(argv_arg, ['hello "world" $(whoami)'])

        # list_windows parses osascript rows cleanly.
        with mock.patch("anywhere.tools.desktop.os.name", "posix"), mock.patch(
            "anywhere.tools.desktop.sys.platform", "darwin"
        ), mock.patch(
            "anywhere.tools.desktop._run_osascript",
            return_value="Terminal - bash\t100\t80\t900\t600\ttrue\n",
        ):
            win_res = ctrl.list_windows()
        self.assertEqual(len(win_res["windows"]), 1)
        self.assertTrue(win_res["windows"][0]["active"])
        self.assertEqual(win_res["windows"][0]["title"], "Terminal - bash")

    def test_linux_wayland_capture_fallback_and_xdotool_guidance(self) -> None:
        wayland_png = _make_png(1920, 1080)

        def fake_which(name: str):
            return "/usr/bin/spectacle" if name == "spectacle" else None

        def fake_run(cmd, **kwargs):
            out_path = Path(cmd[-1])
            out_path.write_bytes(wayland_png)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        with mock.patch.dict("os.environ", {"WAYLAND_DISPLAY": "wayland-0"}, clear=True), mock.patch(
            "anywhere.tools.desktop.os.name", "posix"
        ), mock.patch("anywhere.tools.desktop.sys.platform", "linux"), mock.patch(
            "anywhere.tools.desktop.shutil.which", side_effect=fake_which
        ), mock.patch("anywhere.tools.desktop.subprocess.run", side_effect=fake_run):
            png_bytes, transform = desktop._linux_capture_png()
        self.assertEqual(png_bytes, wayland_png)
        self.assertEqual((transform.img_width, transform.img_height), (1920, 1080))

        # Pure Wayland without DISPLAY raises actionable X11/Xvfb guidance on input actions.
        with mock.patch.dict("os.environ", {"WAYLAND_DISPLAY": "wayland-0"}, clear=True), mock.patch(
            "anywhere.tools.desktop.shutil.which", return_value=None
        ):
            with self.assertRaises(RuntimeError) as ctx:
                desktop._linux_perform_action(
                    action="click",
                    sx=10,
                    sy=10,
                    to_sx=None,
                    to_sy=None,
                    button="left",
                    text=None,
                    keys=None,
                    delta=0,
                )
        self.assertIn("Wayland", str(ctx.exception))
        self.assertIn("Xvfb", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
