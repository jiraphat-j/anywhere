# Anywhere

Zero-dependency Python MCP + multi-provider OAuth bridge (ChatGPT, Gemini, Claude, and any OpenAI-compatible or CLI agent) for running AI coding agents on any VM or container, with a **model-agnostic Planner/Worker Orchestrator**, real-time multi-AI file awareness, and Markdown collaboration.

## Why Anywhere?

- **Runs immediately from source:** Pure Python 3.10+ standard library only — no Node/Electron, no C++ native addons, no build step, works natively on **Linux, macOS, and Windows**.
- **Full OpenCode-style AI-Agent capabilities (`full` mode by default):**
  - Explore & read (multimodal): `read_file` (text, PNG/JPG/WebP/GIF/BMP images, WAV/MP3/OGG audio, PDFs, `.docx`/`.xlsx`/`.pptx`, `.zip`/`.tar.*`), `list_dir`, `glob_files` (newest-first globbing), `search_files` (`ripgrep` with Python fallback), and `web_fetch` (SSRF-hardened doc fetcher).
  - Edit & plan: `write_file`, `edit_file`, `apply_patch` (multi-file OpenCode/Codex `*** Begin Patch` patches), `manage_file` (move/delete), and `todo_list` (persistent checklist).
  - Execute across shells: `exec_command` + `process_io` with foreground/background sessions and selectable `shell` (`pwsh`, `powershell`, `bash`, `zsh`, `wsl`, `cmd`, `sh`).
  - **Opt-in Computer Use (`--computer-use`):** `screen_capture`, `list_windows`, and `desktop_action` (native Win32 `ctypes` on Windows; `screencapture` + CoreGraphics/`System Events` on macOS; `scrot`/`grim`/`spectacle`/`gnome-screenshot` + `xdotool`/`wmctrl` on Linux). Toggle live with `/desktop on|off`.
- **Real-time multi-AI awareness:**
  - Every `read_file` and `list_dir` response includes live file timestamps (`modified` ISO UTC + relative age like `3s ago`), `sha256`, `last_actor`, and workspace `rev`.
  - Background watcher captures both tool edits and external/script edits automatically.
  - Shared Markdown board (`.anywhere-board.md`) lets multiple AIs post notes, bug findings, and handoffs via `agent_board` (and read them as normal `.md` files).
  - Live updates from other AIs are automatically appended to tool responses so normal Gemini chats stay in sync.
- **Model-Agnostic Planner/Worker Orchestrator (v0.2.0 — Save Reasoning Quota):**
  - Save high-reasoning model usage by designating any connected AI as a read-only `planner` (`/planner <agent>`) and faster/cheaper AIs as `worker`s (`/worker <agent>`).
  - Compact 1-call context & binary tools: `repo_map`, `export_artifact`, `write_binary`, and `run_python`.
  - Structured execution loop: `plan_submit` (dependency-aware parallel steps, file-scope locks, `verify_cmd`, `replan_if` triggers) → `worker_claim` → `worker_step` (self-heals up to `max_retries=2`, then escalates) → `plan_review` (compact diff packet) → `plan_decide` (`approve`/`continue`/`revise`/`cancel`).
  - Auto-executes by default; pass `--require-approval` for manual `/approve` gates, and `/planner-edit on` to let the Planner edit directly.
  - **Hybrid Local Worker Loop (`anywhere worker`):** Run unattended local workers using either an OpenAI-compatible HTTP endpoint (`--model`, `--base-url`, `--api-key-env`) or an external CLI command hook (`--cmd`).
- **Multi-Provider OAuth 2.0/2.1 Ready:** Built-in RFC 9728 + RFC 8414 + RFC 9207 `iss` + Dynamic Client Registration + PKCE (`S256`) supporting **ChatGPT**, **Gemini**, **Claude**, and custom hosts (`--allow-redirect-host`). Paired tokens persist per HTTPS URL (`~/.anywhere/oauth/`) across repo switches with a 60s refresh grace window (use `--isolate-oauth` to isolate per folder).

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

## Quick Start (Recommended: Tailscale Funnel — Pair Once)

Using **Tailscale Funnel** gives your machine or VM a **permanent `https://<node>.ts.net` URL**, so your OAuth pairing stays saved in `~/.anywhere/oauth/` and you never need to re-register after restarts or when switching folders. *(No Tailscale? Use `--tunnel cloudflared` for quick ephemeral tests or `--url https://...` with Caddy/Nginx.)*

> [!IMPORTANT]
> Enable **MagicDNS** and **HTTPS Certificates** + **Funnel** once for your tailnet at [login.tailscale.com/admin/dns](https://login.tailscale.com/admin/dns). If Funnel is not enabled yet, Anywhere prints the exact Tailscale activation link for you to click.

### Step 1 — Clone & Set Up by Platform (One-Time)

**Windows 10/11 / Windows Server (PowerShell):**
```powershell
git clone https://github.com/jiraphat-j/anywhere.git
cd anywhere
python -m pip install -e .

# Install Tailscale (then sign in from the system tray icon)
winget install Tailscale.Tailscale
```
*(If `anywhere` is not recognized after `pip install`, your Python `Scripts\` folder is not in `PATH` — run `python -m anywhere ...` from inside the repo, or set `$env:PYTHONPATH="C:\path\to\anywhere"; python -m anywhere ...` from any folder.)*

**macOS (Apple Silicon & Intel):**
```sh
git clone https://github.com/jiraphat-j/anywhere.git ~/anywhere
python3 -m pip install -e ~/anywhere    # or: python3 -m venv .venv && source .venv/bin/activate && pip install -e .

# Install Tailscale (Mac App Store app or Homebrew cask; Anywhere auto-detects Tailscale.app)
brew install --cask tailscale           # open Tailscale and sign in
# Optional: brew install ripgrep
```
*(For `--computer-use` on macOS, grant **Screen & System Audio Recording** and **Accessibility** to your terminal in **System Settings → Privacy & Security**.)*

**Linux — Any Distro (Kali, Ubuntu, Debian, Fedora, Arch):**
Modern Linux distros block system-wide `pip` via PEP 668. Use a shell alias with `PYTHONPATH` so nothing touches system Python:
```sh
git clone https://github.com/jiraphat-j/anywhere.git ~/anywhere
echo "alias anywhere='PYTHONPATH=~/anywhere python3 -m anywhere'" >> ~/.bashrc   # use ~/.zshrc on Kali/zsh
source ~/.bashrc                                                              # or source ~/.zshrc

# Install Tailscale and allow non-root Funnel control once:
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale set --operator=$USER
```
Optional `ripgrep` (faster code search) + `--computer-use` GUI packages:
- **Debian / Ubuntu / Kali:** `sudo apt-get update && sudo apt-get install -y ripgrep xdotool wmctrl scrot`
- **Fedora / RHEL:** `sudo dnf install -y ripgrep xdotool wmctrl scrot`
- **Arch / Manjaro:** `sudo pacman -S --needed ripgrep xdotool wmctrl scrot`

### Step 2 — Start Anywhere on Any Workspace Folder

```sh
# Works identically on Windows PowerShell, macOS, and Linux:
anywhere /path/to/your/project --tunnel tailscale

# Enable opt-in Computer Use (screen capture, window list, mouse/keyboard):
anywhere /path/to/your/project --tunnel tailscale --computer-use
```

*(Anywhere configures `tailscale funnel --bg --https=443` automatically and verifies `https://<node>.ts.net/health`. Pass `--no-auto-funnel` if you prefer managing `tailscale funnel` manually with `sudo`.)*

**Alternative tunnels:**
```sh
# Ephemeral Cloudflare Quick Tunnel (no Tailscale account needed, URL changes every restart)
anywhere /path/to/your/project --tunnel cloudflared

# Own domain + Caddy/Nginx reverse proxy (Option C VM setup)
anywhere /path/to/your/project --url https://your-vm.example.com
```

### Step 3 — Connect Gemini App

1. Wait for the startup banner to print `verified reachable` (first-time Tailscale HTTPS certificate provisioning can take ~10–15 seconds).
2. Copy the printed **MCP URL** (`https://<your-node>.ts.net/mcp`) and **Pairing code** (`XXXX-XXXX-XXXX`) into your Gemini Custom App.
3. With **Tailscale Funnel** or `--url`, you only pair **once** — OAuth credentials persist across restarts in `~/.anywhere/<workspace-hash>/oauth.json`. *(Only ephemeral `--tunnel cloudflared` changes hostname on restart.)*
4. Live `[http]` and `[mcp]` request logs print in your terminal for easy troubleshooting.

### Permission Modes

- `full` *(default)*: read + search + write/edit/patch/delete + `exec_command` & `process_io` + `web_fetch` + `todo_list` + `operator_queue` (plus `screen_capture`, `list_windows`, `desktop_action` when `--computer-use` is enabled)
- `edit`: read + search + write/edit/patch/delete + `web_fetch` + `todo_list` + `operator_queue` (no shell commands; read-only `screen_capture`/`list_windows` only if `--computer-use` is enabled)
- `ro`: read + search + `workspace_changes` + `agent_board` + `operator_queue` (plus `screen_capture`/`list_windows` only if `--computer-use` is enabled)

Switch at startup (`--mode ro|edit|full`) or live in the CLI (`/mode ro|edit|full`).

---

## Docker / Container Quick Start

### Recommended: Docker + Host Tailscale Funnel (Permanent URL)

Keep the container unprivileged on `127.0.0.1:8787` and let Tailscale on your host (Windows, macOS, or Linux) provide permanent HTTPS:

1. Create the workspace directory first (on Linux, letting Docker auto-create `./work` makes it `root`-owned):
   ```sh
   mkdir -p work
   ```
2. Route Funnel on your host to the container port:
   ```sh
   tailscale funnel --bg --https=443 http://127.0.0.1:8787
   ```
3. Start the container with your Tailscale HTTPS URL (`<node>.ts.net`, printed by `tailscale status`):
   - **Linux / macOS:**
     ```sh
     ANYWHERE_UID=$(id -u) ANYWHERE_GID=$(id -g) ANYWHERE_URL=https://your-node.ts.net docker compose up -d --build
     ```
   - **Windows PowerShell:**
     ```powershell
     $env:ANYWHERE_URL="https://your-node.ts.net"; docker compose up -d --build
     ```
4. Read the pairing code from logs: `docker logs anywhere`.

### Quick Throwaway Docker Test (No Tailscale or Domain)

- **Linux / macOS:** `ANYWHERE_TUNNEL=cloudflared docker compose up --build`
- **Windows PowerShell:** `$env:ANYWHERE_TUNNEL="cloudflared"; docker compose up --build`

Or run directly with `docker run`:

```sh
docker build -t anywhere .
docker run --rm -it -p 127.0.0.1:8787:8787 -v "$(pwd)/work:/workspace" anywhere --tunnel cloudflared
```

---

## Common Cross-Platform Issues & Fixes

| Platform | Symptom / Pitfall | Fix |
| --- | --- | --- |
| **All** | `No module named anywhere` | Run `pip install -e .` from repo, or set `PYTHONPATH=/path/to/anywhere` (or use the `alias anywhere=...` above). |
| **Linux (any distro)** | `externally-managed-environment` (PEP 668) on `pip` | Use `alias anywhere='PYTHONPATH=~/anywhere python3 -m anywhere'` — zero system Python edits needed. |
| **Linux (Tailscale)** | `Access denied` when running `tailscale funnel` | Run once: `sudo tailscale set --operator=$USER` (or run `sudo tailscale funnel ...` manually and pass `--no-auto-funnel`). |
| **Linux (`sudo`)** | `sudo apt install` prompts for password and fails | Start with `--allow-sudo` (or run `/sudo on` live) and enter the VM password locally — Anywhere feeds `sudo -S -k` in memory only and never exposes the password to the AI. |
| **Linux (Wayland)** | `--computer-use` clicks fail (`xdotool` requires X11) | Log into an X11 session, or use headless `Xvfb :99 -screen 0 1280x720x24` + `DISPLAY=:99`. |
| **Linux (Docker)** | `bash: UID: readonly variable` or root-owned `./work` | Run `mkdir -p work` before `docker compose up` and use `ANYWHERE_UID=$(id -u) ANYWHERE_GID=$(id -g)` (never `export UID=`). |
| **macOS** | `tailscale: command not found` / Screen Recording denied | Anywhere auto-detects `/Applications/Tailscale.app/Contents/MacOS/Tailscale`; allow your terminal under **Privacy & Security → Screen Recording & Accessibility** for `--computer-use`. |
| **Windows** | `anywhere` not recognized after `pip install` / old PowerShell | Use `python -m anywhere ...` or add Python's `Scripts\` folder to `PATH`; install **PowerShell 7** (`winget install Microsoft.PowerShell`) or Git Bash for `--shell bash`. |
| **Any (`cloudflared`)** | Gemini says *"it can't be reached"* / resets pairing | Wait for `verified reachable` before pasting the MCP URL, or switch to `--tunnel tailscale` for a permanent URL. |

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

## Security & Public Exposure Hardening

- **Zero file serving & minimal `/health`:** Unknown paths return `404`; `/health` returns only `{"ok": true}` without leaking workspace names, modes, versions, or paired client counts.
- **Hidden `Server` & hardening headers:** Suppresses Python/`BaseHTTP` banners, sends `X-Robots-Tag: noindex, nofollow`, and adds `Strict-Transport-Security` on HTTPS issuers.
- **Per-IP rate limiting & quiet logs:** Bounded sliding-window throttling limits `404` scanners, `/mcp` brute-force probes, and `/register` / `/authorize` / `/token` bursts (`429` + `Retry-After`), counts `blocked_probes` (viewable in `/status` and `/_admin/status`), and keeps noisy scanner `404`s out of the live terminal feed.
- **Locked pairing & auto-closing Tailscale Funnel:** `GET /authorize` returns `403` whenever no 5-minute pairing window is active (close early anytime with `/lock` or `/pair close`), and `--tunnel tailscale` automatically runs `tailscale funnel --https=443 off` on exit (pass `--keep-funnel` for always-on servers).

---

## Connecting Gemini App (Custom App)

1. Start `anywhere` with `--tunnel tailscale` (recommended permanent URL), `--url https://...`, or `--tunnel cloudflared`.
2. Wait for `verified reachable`, then copy the printed **MCP URL** and **Pairing code** (`XXXX-XXXX-XXXX`).
3. In Gemini App, create a Custom App pointing to that MCP URL and complete OAuth approval by entering the Pairing code. With Tailscale Funnel or `--url`, you only pair **once** across restarts (credentials persist in `~/.anywhere/<workspace-hash>/oauth.json`).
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

- `/planner <agent>` — Designate an agent as read-only Planner (saves reasoning quota; delegates via `plan_submit`)
- `/worker <agent>` — Designate an agent as executing Worker (`worker_claim` / `worker_step`)
- `/role <agent> <planner|worker|reviewer|general>` — Assign role live
- `/roles` | `/plan` | `/approve` | `/planner-edit [on|off]` — Inspect roles/plan, approve gated plans, or toggle direct Planner edits
- `/steer [@agent] <message>` — Inject an urgent live steering instruction into the AI's very next tool response
- `/queue [@agent] <task>` — Queue an ordered follow-up task for the AI to pull via `operator_queue(action="next")`
- `/queue [list|all|cancel <id>|clear]` — View, cancel, or clear queued tasks and steers
- `/pair [label]` — Open a 5-minute pairing window for another AI client (ChatGPT, Gemini, Claude)
- `/pair manual [label]` — Print manual Client ID, Client Secret, and Pairing code
- `/lock` (or `/pair close`) — Close an open pairing window immediately
- `/mode ro|edit|full` — Switch permission mode live without restarting
- `/desktop [on|off]` — Enable or disable opt-in computer use (`screen_capture`, `list_windows`, `desktop_action`) live
- `/sudo [on|off]` — Enable or disable opt-in elevated `sudo` execution live on Linux/macOS (prompts locally via `getpass`; password stays in memory only, never sent to AI, and is wiped on `/sudo off` or `/quit`)
- `/clients` — List paired OAuth clients and active agents
- `/revoke <id|all>` — Revoke one or all paired clients
- `/changes [n]` — Show recent file changes across the workspace
- `/board [n]` — Show recent Markdown board messages
- `/say [@agent] <message>` — Post a message from you (`human`) onto `.anywhere-board.md`
- `/status` — Show mode, sudo/pairing state, `rev`, `oauth_clients`, and `blocked_probes`
- `/quit` — Clean shutdown (stops watcher, closes Tailscale Funnel unless `--keep-funnel`, wipes sudo, and stops child processes)

---

## Model-Agnostic Planner / Worker Orchestrator (Save High-Tier Quota)

Use any high-reasoning AI (Web UI or API) as your `planner`, and pair faster/cheaper Web UI tabs **or** local workers as `worker`s:

1. **Assign roles in the `anywhere` console:**
   ```text
   /planner planner-1
   /worker worker-1
   /worker worker-2
   ```
2. **Planner turn:** Pass `agent: "planner-1"` — calls `repo_map()` to inspect the repo in 1 turn, then `plan_submit(goal=..., steps=[...], replan_if=[...])`. Workers edit/test while the Planner stays read-only (override with `/planner-edit on` or `--planner-edit`).
3. **Worker loop (Web UI tab):** Pass `agent: "worker-1"` — calls `worker_claim(wait_seconds=20)`, executes & verifies the step (file-scope locked to prevent overlapping edits), self-heals up to `max_retries=2`, and reports via `worker_step(action="complete"|"fail"|"handback")`.
4. **Or run a Hybrid Local Worker (`anywhere worker`):**
   ```sh
   # OpenAI-compatible HTTP endpoint (works with OpenAI, Gemini compat, Ollama, vLLM, OpenRouter)
   anywhere worker --name worker-1 --root /path/to/repo --model <model> --base-url http://localhost:11434/v1

   # External CLI agent hook (substitutes {prompt_file}, {step_json}, {workspace}, {step_id}, {title})
   anywhere worker --name worker-2 --root /path/to/repo --cmd 'my-agent-cli --prompt-file "{prompt_file}"'
   ```
5. **Planner review:** Once steps finish, hit a `review_after` checkpoint, exhaust retries, or trigger `handback`, the Planner calls `plan_review()` for a compact digest + trimmed git diff, then finishes with `plan_decide(decision="approve"|"continue"|"revise"|"cancel")`.
