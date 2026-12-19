<p align="center">
  <img src="https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/icon/Anywhere.png" alt="anywhere" width="88" />
</p>

# anywhere

Bridge web AIs (ChatGPT, Gemini, Claude) or API models (OpenAI, Anthropic, Gemini, Ollama) to any local folder or VM. Pure Python 3.10+, zero dependencies.

## Themes

| Prism | Frost | Ember |
| :---: | :---: | :---: |
| ![Prism](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Prism.png) | ![Frost](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Frost.png) | ![Ember](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Ember.png) |

Switch with `/theme`, `--theme prism|frost|ember`, or `ANYWHERE_THEME`. Custom themes live in `~/.anywhere/themes/<id>.json` ([spec](docs/design/spec.md), [example](docs/design/themes/dusk.json)).

## Install

Requires Python 3.10+.

**Linux / macOS** (works on `zsh`, `bash`, Kali, and PEP 668 distros):
```sh
git clone --depth 1 https://github.com/jiraphat-j/anywhere.git
cd anywhere
mkdir -p ~/.local/bin
printf '#!/bin/sh\nPYTHONPATH="%s" exec python3 -m anywhere "$@"\n' "$(pwd)" > ~/.local/bin/anywhere
chmod +x ~/.local/bin/anywhere
export PATH="$HOME/.local/bin:$PATH"   # add to ~/.zshrc or ~/.bashrc
```

**Windows (PowerShell):**
```powershell
git clone --depth 1 https://github.com/jiraphat-j/anywhere.git
cd anywhere
python -m pip install -e .
```

**Optional — Tailscale** (web AI bridge only):
```sh
# Linux:  curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up && sudo tailscale set --operator=$USER
# macOS:  brew install --cask tailscale
# Win:    winget install Tailscale.Tailscale
```

## Quick Start

### 1. Terminal chat (API key or Ollama)
```sh
anywhere setup
anywhere run /path/to/repo
```
Supports OpenAI, Gemini, Anthropic, OpenRouter, Ollama, LM Studio, DeepSeek, Groq, and custom endpoints. `~/.anywhere/providers.json` never stores plaintext API keys.

### 2. Web AI bridge (ChatGPT, Gemini, Claude)
```sh
anywhere /path/to/repo --tunnel tailscale
anywhere /path/to/repo --tunnel tailscale --computer-use --allow-sudo
anywhere /path/to/repo --tunnel cloudflared
anywhere /path/to/repo --url https://your-vm.example.com
```
Enable MagicDNS, HTTPS, and Funnel at [login.tailscale.com/admin/dns](https://login.tailscale.com/admin/dns). Once `verified reachable` appears, paste the MCP URL and pairing code into your connector. Tokens persist in `~/.anywhere/oauth/`.

### 3. Planner + Worker (optional)
```sh
# In the anywhere console:
/planner p1
/worker w1

# Headless local worker:
anywhere worker --name w1 --root /path/to/repo
anywhere worker --name w1 --root /path/to/repo --model <model> --base-url http://localhost:11434/v1
anywhere worker --name w2 --root /path/to/repo --cmd 'my-agent-cli --prompt-file "{prompt_file}"'
```

## Features

- **Workspace tools:** multimodal `read_file`, search (`ripgrep` fallback), edit/patch, multi-shell `exec_command` (`pwsh`, `bash`, `zsh`, `wsl`, `cmd`), `run_python`, and SSRF-safe `web_fetch`.
- **Computer use:** opt-in `--computer-use` for screenshots, window listing, and input control on Windows, macOS, and Linux.
- **Multi-AI sync:** live timestamps and `sha256` on reads, shared `.anywhere-board.md`, and real-time `/steer` + `/queue`.
- **Adaptive TUI:** auto-handles truecolor/256/16-color, `NO_COLOR`, `--ascii`, Thai/CJK width, and narrow VM terminals.
- **Hardened OAuth 2.1:** PKCE, locked pairing windows, rate limiting, in-memory-only `sudo`, and auto-closing Funnel on exit.

## Commands

| Command | Action |
| :--- | :--- |
| `/theme` · `/mode ro\|edit\|full` · `/status` | Theme picker, permission mode, runtime status |
| `/workspace [path...]` · `/cd <path>` | Show or switch workspace folder(s) live |
| `/steer <msg>` · `/queue <task>` · `/say <msg>` | Inject live guidance, queue tasks, post to board |
| `/planner <agent>` · `/worker <agent>` · `/role` | Assign orchestrator roles (`/roles`, `/plan`, `/approve`) |
| `/pair [label]` · `/lock` · `/clients` · `/revoke` | Manage 5-min OAuth pairing windows and clients |
| `/desktop [on\|off]` · `/sudo [on\|off]` | Toggle computer use or in-memory `sudo` |
| `/changes [n]` · `/board [n]` | View recent file edits or board messages |
| `/quit` | Clean exit (closes Funnel, wipes `sudo`) |

## Screenshots

| Windows PowerShell | Gemini OAuth Setup |
| :---: | :---: |
| ![Windows PowerShell](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/windows-powershell.jpg) | ![Gemini OAuth Setup](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/gemini-oauth-setup.jpg) |
| **Kali Linux VM** | **Docker Compose** |
| ![Kali Linux VM](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/kali-linux-vm.jpg) | ![Docker Compose](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/docker-vm.jpg) |

## Deployment & Docs

- **Linux VM (`systemd` + Caddy/Nginx):** [deploy/VM_SETUP.md](deploy/VM_SETUP.md)
- **Windows VM:** [deploy/windows/WINDOWS_SETUP.md](deploy/windows/WINDOWS_SETUP.md)
- **Kali Linux VM:** [deploy/kali/KALI_SETUP.md](deploy/kali/KALI_SETUP.md)
- **Docker:** `mkdir -p work && ANYWHERE_URL=https://your-node.ts.net docker compose up -d --build` (or `ANYWHERE_TUNNEL=cloudflared docker compose up --build`)
- **Headless control:** `anywhere ctl status|pair|revoke|mode|desktop|steer|queue|say|changes|board`
