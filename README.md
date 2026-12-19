<p align="center">
  <img src="https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/icon/Anywhere.png" alt="Anywhere Logo" width="112" />
</p>

<h1 align="center">Anywhere</h1>

<p align="center">
  <strong>Turn any folder or VM into an AI-agent workspace — zero dependencies, runs from source on Windows, macOS, and Linux.</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/Dependencies-Zero%20(stdlib)-22C55E" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/OS-Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-6366F1" alt="Windows macOS Linux" />
  <img src="https://img.shields.io/badge/Release-v0.3.0-0EA5E9" alt="Release v0.3.0" />
</p>

<p align="center">
  <a href="#60-second-quick-start">Quick Start</a> ·
  <a href="#which-mode-should-i-use">Choose Your Mode</a> ·
  <a href="#themes--adaptive-terminal-ui-v030">Themes &amp; UI</a> ·
  <a href="#how-it-works">Workflow</a> ·
  <a href="#command-cheat-sheet">Commands</a> ·
  <a href="#deployment--operations">Deploy</a>
</p>

---

## Which Mode Should I Use?

```mermaid
flowchart LR
    Start["Clone Anywhere (--depth 1)"] --> Q{"How do you want to talk to AI?"}
    Q -->|"API Key or Local Ollama / LM Studio"| A["Path A: Terminal Agent"]
    Q -->|"ChatGPT / Gemini / Claude Web UI"| B["Path B: Web AI Bridge (MCP)"]
    A --> A1["anywhere setup"] --> A2["anywhere run ."]
    B --> B1["anywhere . --tunnel tailscale"] --> B2["Paste MCP URL + Pairing Code"]
```

| Mode | Best For | Tunnel / OAuth Needed? | Start Command |
| :--- | :--- | :---: | :--- |
| **Path A — Terminal Agent** | Fastest OpenCode-style coding loop with API providers (OpenAI, Gemini, Anthropic, OpenRouter, Ollama, LM Studio, DeepSeek, Groq, Custom) | No | `anywhere setup` → `anywhere run .` |
| **Path B — Web AI Bridge** | Connecting ChatGPT, Gemini, or Claude Web UIs — plus multi-AI collaboration & Planner/Worker orchestration on one folder | Yes (Tailscale Funnel recommended) | `anywhere . --tunnel tailscale` |

> **Lightweight clone:** All README images are hosted on the separate [`assets`](https://github.com/jiraphat-j/anywhere/tree/assets) branch, so `main` stays pure code and docs (0 image files).

---

## 60-Second Quick Start

### Step 1 — Clone & Install (One-Time)

**Windows 10/11 / Windows Server (PowerShell):**
```powershell
git clone --depth 1 https://github.com/jiraphat-j/anywhere.git
cd anywhere
python -m pip install -e .

# Optional (only for Path B — Web AI Bridge): install Tailscale & sign in from tray
winget install Tailscale.Tailscale
```
*(If `anywhere` is not recognized after `pip install`, run `python -m anywhere ...` inside the repo or set `$env:PYTHONPATH="C:\path\to\anywhere"; python -m anywhere ...` from any folder.)*

**Linux — Any Distro (Kali, Ubuntu, Debian, Fedora, Arch):**
Modern distros block system-wide `pip` (PEP 668). Use a shell alias with `PYTHONPATH`:
```sh
git clone --depth 1 https://github.com/jiraphat-j/anywhere.git ~/anywhere
echo "alias anywhere='PYTHONPATH=~/anywhere python3 -m anywhere'" >> ~/.bashrc   # use ~/.zshrc on Kali/zsh
source ~/.bashrc                                                              # or source ~/.zshrc

# Optional (only for Path B — Web AI Bridge): install Tailscale
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale set --operator=$USER
```
*(Optional packages — Debian/Ubuntu/Kali: `sudo apt-get update && sudo apt-get install -y ripgrep xdotool wmctrl scrot` · Fedora: `sudo dnf install -y ripgrep xdotool wmctrl scrot` · Arch: `sudo pacman -S --needed ripgrep xdotool wmctrl scrot`.)*

**macOS (Apple Silicon & Intel):**
```sh
git clone --depth 1 https://github.com/jiraphat-j/anywhere.git ~/anywhere
python3 -m pip install -e ~/anywhere    # or use a venv

# Optional (only for Path B — Web AI Bridge): install Tailscale
brew install --cask tailscale           # open Tailscale and sign in
# Optional: brew install ripgrep
```
*(For `--computer-use` on macOS, grant **Screen & System Audio Recording** and **Accessibility** to your terminal in **System Settings → Privacy & Security**.)*

---

### Step 2A — Run in Terminal (Fastest: API Key or Local Ollama)

```sh
# 1. Interactive 5-step provider & Planner/Worker wizard
anywhere setup

# 2. Launch the OpenCode-style terminal chat in any repo
anywhere run /path/to/repo

# Optional: run a saved headless worker attached to an Anywhere MCP server
anywhere worker --root /path/to/repo
```
*(Zero plaintext API keys are written to `~/.anywhere/providers.json` — only env-var references or in-memory session keys.)*

---

### Step 2B — Or Bridge to Web AIs (Tailscale Funnel — Pair Once)

> [!IMPORTANT]
> Enable **MagicDNS**, **HTTPS Certificates**, and **Funnel** once for your tailnet at [login.tailscale.com/admin/dns](https://login.tailscale.com/admin/dns). If Funnel isn't enabled yet, Anywhere prints the exact activation link.

```sh
# Standard permanent HTTPS bridge (pair once, auto-closes Funnel on exit)
anywhere /path/to/your/project --tunnel tailscale

# Optional flags: opt-in Computer Use and/or in-memory sudo (Linux/macOS)
anywhere /path/to/your/project --tunnel tailscale --computer-use --allow-sudo
```

**Alternative tunnels:**
```sh
# Ephemeral Cloudflare Quick Tunnel (no Tailscale account; URL changes on restart)
anywhere /path/to/your/project --tunnel cloudflared

# Own domain + Caddy/Nginx reverse proxy
anywhere /path/to/your/project --url https://your-vm.example.com
```

**Connect ChatGPT / Gemini / Claude in 3 steps:**
1. Wait for the startup banner to print `verified reachable` (~10–15s on first TLS cert).
2. Copy the printed **MCP URL** (`https://<your-node>.ts.net/mcp`) and **Pairing code** (`XXXX-XXXX-XXXX`) into your Custom App / MCP connector.
3. Approve OAuth once — tokens persist per HTTPS URL in `~/.anywhere/oauth/` across restarts and folder switches (pass `--isolate-oauth` to isolate per folder).

---

## Themes & Adaptive Terminal UI (v0.3.0)

Switch live anytime with `/theme` (`↑↓` live preview · `Enter` apply · `Esc` cancel), `--theme prism|frost|ember`, or `ANYWHERE_THEME`. Full spec: [docs/design/spec.md](docs/design/spec.md) · Custom example: [docs/design/themes/dusk.json](docs/design/themes/dusk.json) (place custom themes under `~/.anywhere/themes/<id>.json`).

| Prism (default) | Frost | Ember |
| :---: | :---: | :---: |
| ![Prism Theme](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Prism.png) | ![Frost Theme](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Frost.png) | ![Ember Theme](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Ember.png) |

**Live `/` Command Dropdown & Compact Tool Rows (Ctrl+O toggles full output):**
```text
╭─ Anywhere v0.3.0 · Prism · full ───────────────────────────────────╮
│ Workspace: my-app   Shell: bash   MCP: verified reachable          │
╰────────────────────────────────────────────────────────────────────╯
  ▸ read_file   anywhere/tui.py                          14ms   [ok]
  ▸ exec_cmd    python -m unittest discover -s tests     21s    [ok]  (Ctrl+O)

> /th
  ┌─ Commands ───────────────────────────────────────────────────────┐
  │ ▸ /theme [id|list|reset|reload|new]  Switch or preview UI theme  │
  └──────────────────────────────────────────────────────────────────┘
```

### Cross-Distro VM Adaptation

| Feature | How Anywhere Adapts Automatically |
| :--- | :--- |
| **Color tier** | Auto-detects `truecolor` / `ansi256` / `ansi16` / `none` (respects `NO_COLOR`, `COLORTERM`, `TERM=dumb`, and non-TTY pipes). |
| **Glyphs / `--ascii`** | Uses crisp Unicode box/icon glyphs on UTF-8 terminals; auto-falls back to pure ASCII on `C`/`POSIX`/ASCII encodings or with `--ascii`. |
| **Terminal width** | Responsive layout from wide `120+` col desktops down to narrow `<40` col panes (and clean plain `input()` fallback below `20` cols). |
| **Unicode / Thai / CJK** | Width-aware wrapping and eliding (`display_width`) handle Thai combining marks and wide CJK characters without breaking borders. |

---

## How It Works

### Architecture

```mermaid
flowchart LR
    subgraph Clients["AI Clients"]
        TUI["Terminal Chat (anywhere run)"]
        WEB["Web AIs (ChatGPT · Gemini · Claude)"]
        WRK["Local Worker (anywhere worker)"]
    end

    subgraph Bridge["Anywhere Bridge (Zero-Dep Python)"]
        AUTH["OAuth 2.1 + Pairing Lock"]
        SAND["Workspace Sandbox + File Watcher"]
        TOOLS["Files · Patch · Multi-Shell · Multimodal · Computer Use"]
        BOARD[".anywhere-board.md + Live /steer Queue"]
    end

    subgraph Host["Target Host"]
        OS["Windows · macOS · Linux VM · Docker"]
    end

    TUI --> TOOLS
    WEB --> AUTH --> SAND --> TOOLS
    WRK --> AUTH
    TOOLS --> BOARD
    TOOLS --> OS
```

### Save High-Tier Quota: Planner / Worker Orchestrator

Assign any strong reasoning model as a read-only `planner` (`/planner <agent>`) and faster/cheaper models or local workers as `worker`s (`/worker <agent>`):

```mermaid
sequenceDiagram
    actor Human
    participant Planner as Planner (read-only)
    participant Board as Anywhere Orchestrator
    participant Worker as Worker(s) (edit + test)

    Human->>Board: /planner planner-1 & /worker worker-1
    Planner->>Board: repo_map() + plan_submit(steps, verify_cmd)
    Worker->>Board: worker_claim(wait_seconds=20)
    Worker->>Worker: Edit, patch, run tests (file-scope locked, self-heal <= 2 retries)
    Worker->>Board: worker_step(complete | fail | handback)
    Board->>Planner: plan_review() compact diff digest
    Planner->>Board: plan_decide(approve | continue | revise | cancel)
```

- **Auto-executes by default** — pass `--require-approval` for manual `/approve` gates, and `/planner-edit on` (or `--planner-edit`) if you want the Planner to edit directly.
- **Hybrid Local Worker (`anywhere worker`):**
  ```sh
  # Use a saved profile from `anywhere setup`
  anywhere worker --name worker-1 --root /path/to/repo

  # Or pass an OpenAI-compatible / Anthropic endpoint directly
  anywhere worker --name worker-1 --root /path/to/repo --model <model> --base-url http://localhost:11434/v1

  # Or plug in any external CLI agent hook
  anywhere worker --name worker-2 --root /path/to/repo --cmd 'my-agent-cli --prompt-file "{prompt_file}"'
  ```

### Built-In Agent Capabilities

- **Explore & read (multimodal):** `read_file` (text, PNG/JPG/WebP/GIF/BMP images, WAV/MP3/OGG audio, PDFs, `.docx`/`.xlsx`/`.pptx`, `.zip`/`.tar.*`), `list_dir`, `glob_files`, `search_files` (`ripgrep` + Python fallback), `repo_map`, `web_fetch` (SSRF-hardened).
- **Edit & plan:** `write_file`, `edit_file`, `apply_patch` (`*** Begin Patch`), `manage_file`, `write_binary`, `export_artifact`, `todo_list`.
- **Execute across shells:** `exec_command`, `process_io`, and `run_python` with selectable `shell` (`pwsh`, `powershell`, `bash`, `zsh`, `wsl`, `cmd`, `sh`).
- **Opt-in Computer Use (`--computer-use`):** `screen_capture`, `list_windows`, and `desktop_action` (native Win32 `ctypes` on Windows; `screencapture` + CoreGraphics/`System Events` on macOS; `scrot`/`grim`/`spectacle`/`gnome-screenshot` + `xdotool`/`wmctrl` on Linux).
- **Real-time multi-AI sync:** Every `read_file` / `list_dir` includes live `modified` UTC time, relative age (`3s ago`), `sha256`, `last_actor`, and workspace `rev`, with `[Live updates]` footers and shared `.anywhere-board.md`.

---

## Platform Screenshots

| Windows PowerShell (Multi-Shell & `/steer`) | Gemini Custom App & OAuth 2.0 Pairing |
| :---: | :---: |
| ![Anywhere on Windows PowerShell](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/windows-powershell.jpg) | ![Gemini App OAuth Setup](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/gemini-oauth-setup.jpg) |
| **Kali Linux VM (`systemd` + `anywhere ctl`)** | **Docker on VM (`docker compose`)** |
| ![Anywhere on Kali Linux VM](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/kali-linux-vm.jpg) | ![Anywhere in Docker Compose](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/docker-vm.jpg) |

---

## Permission Modes

Switch at startup (`--mode full|edit|ro`) or live (`/mode full|edit|ro`).

| Capability | `full` *(default)* | `edit` | `ro` |
| :--- | :---: | :---: | :---: |
| Read, search, `repo_map`, `agent_board`, `operator_queue` | ✅ | ✅ | ✅ |
| `write_file`, `edit_file`, `apply_patch`, `manage_file`, `todo_list` | ✅ | ✅ | ❌ |
| `web_fetch` | ✅ | ✅ | ❌ |
| `exec_command`, `process_io`, `run_python` | ✅ | ❌ | ❌ |
| `screen_capture` & `list_windows` *(only with `--computer-use`)* | ✅ | ✅ | ✅ |
| `desktop_action` *(only with `--computer-use`)* | ✅ | ❌ | ❌ |

---

## Command Cheat-Sheet

Type `/` in the interactive terminal to open the live filtered dropdown.

| Category | Command | Purpose |
| :--- | :--- | :--- |
| **UI & Session** | `/theme [id\|list\|reset\|reload\|new <id>]` | Live preview & switch Prism, Frost, Ember, or custom themes |
| | `/status` · `/clients` · `/changes [n]` · `/board [n]` | Inspect mode, `rev`, paired clients, recent edits, and board |
| | `/quit` | Clean shutdown (closes Funnel unless `--keep-funnel`, wipes sudo) |
| **Orchestrator** | `/planner <agent>` · `/worker <agent>` | Assign read-only Planner or executing Worker roles |
| | `/role <agent> <planner\|worker\|reviewer\|general>` · `/roles` | Set or list agent roles live |
| | `/plan` · `/approve` · `/planner-edit [on\|off]` | View plan, approve gated steps, or toggle Planner edits |
| **Live Control** | `/steer [@agent] <msg>` | Inject urgent instruction into AI's very next tool response |
| | `/queue [@agent] <task>` · `/queue [list\|all\|cancel <id>\|clear]` | Queue, inspect, or cancel ordered follow-up tasks |
| | `/say [@agent] <msg>` | Post a message from `human` to `.anywhere-board.md` |
| **Access & Safety** | `/pair [label]` · `/pair manual [label]` · `/lock` | Open 5-min OAuth pairing window, show manual creds, or lock |
| | `/revoke <id\|all>` | Revoke one or all paired OAuth clients |
| | `/mode ro\|edit\|full` | Switch permission mode live without restarting |
| | `/desktop [on\|off]` | Toggle opt-in Computer Use live |
| | `/sudo [on\|off]` | Toggle in-memory `sudo` on Linux/macOS (never sent to AI) |

---

## Deployment & Operations

<details>
<summary><strong>Docker / Container Quick Start</strong></summary>

### Recommended: Docker + Host Tailscale Funnel (Permanent URL)

Keep the container unprivileged on `127.0.0.1:8787` and terminate HTTPS via Tailscale on your host:

1. Create the workspace directory first (prevents `root`-owned `./work` on Linux):
   ```sh
   mkdir -p work
   ```
2. Route Funnel on your host to the container port:
   ```sh
   tailscale funnel --bg --https=443 http://127.0.0.1:8787
   ```
3. Start the container with your Tailscale HTTPS URL (`tailscale status`):
   - **Linux / macOS:**
     ```sh
     ANYWHERE_UID=$(id -u) ANYWHERE_GID=$(id -g) ANYWHERE_URL=https://your-node.ts.net docker compose up -d --build
     ```
   - **Windows PowerShell:**
     ```powershell
     $env:ANYWHERE_URL="https://your-node.ts.net"; docker compose up -d --build
     ```
4. Read the pairing code from logs: `docker logs anywhere`.

### Quick Throwaway Docker Test (`cloudflared`)

- **Linux / macOS:** `ANYWHERE_TUNNEL=cloudflared docker compose up --build`
- **Windows PowerShell:** `$env:ANYWHERE_TUNNEL="cloudflared"; docker compose up --build`

Or run directly with `docker run`:
```sh
docker build -t anywhere .
docker run --rm -it -p 127.0.0.1:8787:8787 -v "$(pwd)/work:/workspace" anywhere --tunnel cloudflared
```

</details>

<details>
<summary><strong>VM Deployment &amp; <code>anywhere ctl</code> (Linux / Windows / Kali)</strong></summary>

- **Linux VM (`systemd` + Caddy/Nginx):** [deploy/VM_SETUP.md](deploy/VM_SETUP.md) (templates in `deploy/`: `anywhere.service`, `anywhere.env.example`, `Caddyfile`, `nginx.conf`).
- **Windows VM (Task Scheduler + Caddy + multi-shell):** [deploy/windows/WINDOWS_SETUP.md](deploy/windows/WINDOWS_SETUP.md) (`install-task.ps1`, `start-anywhere.ps1`).
- **Kali Linux VM (PEP 668 + XFCE/Xvfb Computer Use):** [deploy/kali/KALI_SETUP.md](deploy/kali/KALI_SETUP.md).

Manage a running `--headless`, `systemd`, or Docker instance from the host shell:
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

</details>

<details>
<summary><strong>Common Cross-Platform Issues &amp; Fixes</strong></summary>

| Platform | Symptom / Pitfall | Fix |
| :--- | :--- | :--- |
| **All** | `No module named anywhere` | Run `pip install -e .` from repo, or set `PYTHONPATH=/path/to/anywhere` (or use the `alias anywhere=...` above). |
| **Linux (any distro)** | `externally-managed-environment` (PEP 668) on `pip` | Use `alias anywhere='PYTHONPATH=~/anywhere python3 -m anywhere'` — zero system Python edits needed. |
| **Linux (Tailscale)** | `Access denied` when running `tailscale funnel` | Run once: `sudo tailscale set --operator=$USER` (or run `sudo tailscale funnel ...` manually and pass `--no-auto-funnel`). |
| **Linux (`sudo`)** | `sudo apt install` prompts for password and fails | Start with `--allow-sudo` (or `/sudo on`) and enter the VM password locally — fed via `sudo -S -k` in memory only, never exposed to AI. |
| **Linux (Wayland)** | `--computer-use` clicks fail (`xdotool` needs X11) | Log into an X11 session, or use headless `Xvfb :99 -screen 0 1280x720x24` + `DISPLAY=:99`. |
| **Linux (Docker)** | `bash: UID: readonly variable` or root-owned `./work` | Run `mkdir -p work` first and pass `ANYWHERE_UID=$(id -u) ANYWHERE_GID=$(id -g)` (never `export UID=`). |
| **macOS** | `tailscale: command not found` / Screen Recording denied | Anywhere auto-detects `/Applications/Tailscale.app/Contents/MacOS/Tailscale`; allow your terminal under **Privacy & Security → Screen Recording & Accessibility**. |
| **Windows** | `anywhere` not recognized / old PowerShell | Use `python -m anywhere ...` or add Python's `Scripts\` folder to `PATH`; install PowerShell 7 (`winget install Microsoft.PowerShell`) or Git Bash for `--shell bash`. |
| **Any (`cloudflared`)** | Gemini says *"it can't be reached"* / resets pairing | Wait for `verified reachable` before pasting the MCP URL, or switch to `--tunnel tailscale` for a permanent URL. |

</details>

<details>
<summary><strong>Security &amp; Public Exposure Hardening</strong></summary>

- **Zero file serving & minimal `/health`:** Unknown paths return `404`; `/health` returns only `{"ok": true}` without leaking workspace names, modes, versions, or client counts.
- **Hidden `Server` & security headers:** Suppresses Python/`BaseHTTP` banners, sends `X-Robots-Tag: noindex, nofollow`, and adds `Strict-Transport-Security` on HTTPS issuers.
- **Per-IP rate limiting & quiet logs:** Bounded sliding-window throttling limits `404` scanners, `/mcp` brute-force probes, and `/register` / `/authorize` / `/token` bursts (`429` + `Retry-After`), counts `blocked_probes` (visible in `/status` and `/_admin/status`), and keeps noisy scanner `404`s out of the live terminal feed.
- **Locked pairing & auto-closing Funnel:** `GET /authorize` returns `403` whenever no 5-minute pairing window is active (close early anytime with `/lock` or `/pair close`). `--tunnel tailscale` runs `tailscale funnel --https=443 off` on exit (pass `--keep-funnel` for always-on servers).
- **No plaintext API keys:** `anywhere setup` saves only env-var names or in-memory session keys in `~/.anywhere/providers.json` (`chmod 600`).
- **Multi-Provider OAuth 2.0/2.1:** Built-in RFC 9728 + RFC 8414 + RFC 9207 `iss` + Dynamic Client Registration + PKCE (`S256`) for ChatGPT, Gemini, Claude, and custom hosts (`--allow-redirect-host`).

</details>
