# Anywhere

Zero-dependency Python MCP + Gemini App OAuth bridge for running AI coding agents on any VM or container, with real-time multi-AI file awareness and Markdown collaboration.

## Why Anywhere?

- **Runs immediately from source:** Pure Python 3.10+ standard library only — no Node/Electron, no C++ native addons, no build step, works natively on **Linux, macOS, and Windows**.
- **Full OpenCode-style AI-Agent capabilities (`full` mode by default):**
  - Explore & read (multimodal): `read_file` (text, PNG/JPG/WebP/GIF/BMP images, WAV/MP3/OGG audio, PDFs, `.docx`/`.xlsx`/`.pptx`, `.zip`/`.tar.*`), `list_dir`, `glob_files` (newest-first globbing), `search_files` (`ripgrep` with Python fallback), and `web_fetch` (SSRF-hardened doc fetcher).
  - Edit & plan: `write_file`, `edit_file`, `apply_patch` (multi-file OpenCode/Codex `*** Begin Patch` patches), `manage_file` (move/delete), and `todo_list` (persistent checklist).
  - Execute across shells: `exec_command` + `process_io` with foreground/background sessions and selectable `shell` (`pwsh`, `powershell`, `bash` via Git Bash/Linux, `wsl`, `cmd`, `sh`).
  - **Opt-in Computer Use (`--computer-use`):** `screen_capture`, `list_windows`, and `desktop_action` (native Win32 `ctypes` on Windows; `scrot`/`grim` + `xdotool`/`wmctrl` on Linux/Kali). Toggle live with `/desktop on|off`.
- **Real-time multi-AI awareness:**
  - Every `read_file` and `list_dir` response includes live file timestamps (`modified` ISO UTC + relative age like `3s ago`), `sha256`, `last_actor`, and workspace `rev`.
  - Background watcher captures both tool edits and external/script edits automatically.
  - Shared Markdown board (`.anywhere-board.md`) lets multiple AIs post notes, bug findings, and handoffs via `agent_board` (and read them as normal `.md` files).
  - Live updates from other AIs are automatically appended to tool responses so normal Gemini chats stay in sync.
- **Gemini App OAuth 2.0 ready:** Built-in RFC 9728 + RFC 8414 + Dynamic Client Registration + PKCE (`S256`) + Google redirect allowlist + human pairing code (`XXXX-XXXX-XXXX`), supporting **multiple paired clients at once**.

---

## Screenshots

### Windows PowerShell (Multi-Shell, Multimodal & Live `/steer`)
![Anywhere on Windows PowerShell](docs/images/windows-powershell.jpg)

### Gemini Custom App & OAuth 2.0 Pairing
![Gemini App OAuth Setup and Approval](docs/images/gemini-oauth-setup.jpg)

### Kali Linux VM (Option C `systemd` + `anywhere ctl`)
![Anywhere on Kali Linux VM](docs/images/kali-linux-vm.jpg)

### Docker on VM (`docker compose` + `docker exec`)
![Anywhere in Docker Compose](docs/images/docker-vm.jpg)

---

## Quick Start (Any VM or Local Machine)

Run directly from source in any folder (no `pip install` needed):

```sh
# 1. Start in your project directory with an instant Cloudflare HTTPS tunnel
python3 -m anywhere --tunnel cloudflared

# 2. Or use your own HTTPS ingress (Caddy, Nginx, Tailscale Funnel, Cloud Run)
python3 -m anywhere --url https://your-vm.example.com
```

Or install into your Python environment to get the `anywhere` command:

```sh
pip install -e .
anywhere --tunnel cloudflared
```

### Permission Modes

- `full` *(default)*: read + search + write/edit/delete + `exec_command` & `process_io`
- `edit`: read + search + write/edit/delete (no shell commands)
- `ro`: read + search + `workspace_changes` + `agent_board` only

Switch at startup (`--mode ro|edit|full`) or live in the CLI (`/mode ro|edit|full`).

---

## Docker / Container Quick Start

Mount any host workspace folder (e.g. `./work` containing `.py` and `.txt` files) and start immediately:

```sh
docker compose up --build
```

Check `docker logs anywhere` to see your HTTPS MCP URL (`https://<id>.trycloudflare.com/mcp`) and one-time pairing code (`XXXX-XXXX-XXXX`).

Or run directly with `docker run`:

```sh
docker build -t anywhere .
docker run --rm -it -p 127.0.0.1:8787:8787 -v "$(pwd)/work:/workspace" anywhere --tunnel cloudflared
```

---

## VM Deployment (Option C: Folder on VM + Caddy / Nginx)

For persistent VM usage with a real domain and workspace folder (e.g. `/srv/workspace`), Anywhere binds to `127.0.0.1:8787` by default so Caddy or Nginx terminates HTTPS:

- See [deploy/VM_SETUP.md](deploy/VM_SETUP.md) for the full `systemd`, Caddy/Nginx, and Docker-on-VM setup guide.
- Ready-to-use templates live in `deploy/` (`anywhere.service`, `anywhere.env.example`, `Caddyfile`, `nginx.conf`).
- Manage a running `--headless`, `systemd`, or Docker instance from the VM shell using `anywhere ctl`:

```sh
anywhere ctl status
anywhere ctl pair gemini-2
anywhere ctl mode ro|edit|full
anywhere ctl desktop [on|off]
anywhere ctl clients
anywhere ctl revoke <id|label|all>
anywhere ctl changes [n]
anywhere ctl board [n]
anywhere ctl steer [--to agent] <message>
anywhere ctl queue [--to agent] <task>
anywhere ctl queue [--list|--cancel <id>|--clear]
anywhere ctl say <message>
```

---

## Windows Support (PowerShell, Linux Bash/WSL, & Windows VM)

Anywhere runs natively on Windows 10/11 and Windows Server VMs:

- **Multi-shell `exec_command`:** Uses `pwsh` / `powershell` by default on Windows and lets AI agents pass `shell: "bash"` (Git Bash/MSYS2) or `shell: "wsl"` to run Linux commands, or `shell: "cmd"` on the same workspace. Override the default with `--shell powershell|pwsh|bash|wsl|cmd`.
- **Windows VM (Option C + Task Scheduler):** See [deploy/windows/WINDOWS_SETUP.md](deploy/windows/WINDOWS_SETUP.md) for `install-task.ps1`, `start-anywhere.ps1`, Caddy for Windows, and Docker Desktop PowerShell commands.

---

## Kali Linux VM Support

Prefer **Kali Linux** for Linux VMs? See [deploy/kali/KALI_SETUP.md](deploy/kali/KALI_SETUP.md) for:
- Running from source without PEP 668 conflicts, plus Option C (`systemd` + Caddy/Nginx)
- Computer Use (`--computer-use`) on Kali XFCE (`xdotool`, `wmctrl`, `scrot`) or headless `Xvfb` + `openbox`

---

## Connecting Gemini App (Custom App)

1. Start `anywhere` with `--tunnel cloudflared` (or `--url https://...` / `--tunnel tailscale`).
2. Copy the printed **MCP URL** (e.g. `https://....trycloudflare.com/mcp`) and **Pairing code** (`XXXX-XXXX-XXXX`).
3. In Gemini App, create a Custom App pointing to that MCP URL and complete OAuth approval by entering the Pairing code.
4. To connect a **second AI / chat**, run `/pair gemini-2` in the `anywhere` CLI (or pass distinct `agent: "gemini-1"` / `agent: "gemini-2"` arguments on tool calls).

### How Two AIs Collaborate on One Folder

1. **AI-1** fixes a bug in `app.py`, runs tests with `exec_command`, writes findings to `notes.txt`, and posts to `agent_board`.
2. **AI-2** runs its next tool call and immediately receives a `[Live updates]` footer listing `app.py`, `notes.txt`, and AI-1's message.
3. When **AI-2** reads `notes.txt` with `read_file`, the header shows the exact latest modified time, age, author, and `sha256`:
   ```text
   [file: notes.txt | modified: 2026-12-11T15:40:12Z (3s ago) | by: gemini-1 | size: 412B | lines: 1-14/14 | sha256: a1b2c3d4e5f6 | rev: 4]
   ```
4. Both humans and AIs can inspect `.anywhere-board.md` directly at any time.

---

## CLI Commands (Interactive Mode)

- `/steer [@agent] <message>` — Inject an urgent live steering instruction into the AI's very next tool response
- `/queue [@agent] <task>` — Queue an ordered follow-up task for the AI to pull via `operator_queue(action="next")`
- `/queue [list|all|cancel <id>|clear]` — View, cancel, or clear queued tasks and steers
- `/pair [label]` — Open a 5-minute pairing window for another Gemini client
- `/pair manual [label]` — Print manual Client ID, Client Secret, and Pairing code
- `/mode ro|edit|full` — Switch permission mode live without restarting
- `/desktop [on|off]` — Enable or disable opt-in computer use (`screen_capture`, `list_windows`, `desktop_action`) live
- `/clients` — List paired OAuth clients and active agents
- `/revoke <id|all>` — Revoke one or all paired clients
- `/changes [n]` — Show recent file changes across the workspace
- `/board [n]` — Show recent Markdown board messages
- `/say [@agent] <message>` — Post a message from you (`human`) onto `.anywhere-board.md`
- `/status` — Show mode, current workspace `rev`, and client count
- `/quit` — Clean shutdown (stops watcher, tunnel, and child processes)
