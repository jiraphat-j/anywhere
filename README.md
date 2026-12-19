<p align="center">
  <img src="https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/icon/Anywhere.png" alt="Anywhere" width="96" />
</p>

# Anywhere

Connect web AIs (ChatGPT, Gemini, Claude) or API models (OpenAI, Anthropic, Gemini, Ollama, etc.) directly to any local folder or VM. Pure Python 3.10+ stdlib — zero pip dependencies, runs from source on Windows, macOS, and Linux. *(README images are hosted on the separate [`assets`](https://github.com/jiraphat-j/anywhere/tree/assets) branch so `main` stays lightweight.)*

## Themes

| Prism (default) | Frost | Ember |
| :---: | :---: | :---: |
| ![Prism](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Prism.png) | ![Frost](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Frost.png) | ![Ember](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/ui/Ember.png) |

Switch live with `/theme` (`↑↓` preview, `Enter` apply), `--theme prism|frost|ember`, or `ANYWHERE_THEME`. Custom themes go in `~/.anywhere/themes/<id>.json` — see [docs/design/spec.md](docs/design/spec.md) and [docs/design/themes/dusk.json](docs/design/themes/dusk.json). Automatically falls back to 256/16-color, `NO_COLOR`, `--ascii`, and narrow VM terminals.

## Install

**Windows (PowerShell):**
```powershell
git clone --depth 1 https://github.com/jiraphat-j/anywhere.git
cd anywhere
python -m pip install -e .
winget install Tailscale.Tailscale   # only needed for web AI bridge
```
*(If `anywhere` isn't on `PATH`, run `python -m anywhere ...` from the repo or set `$env:PYTHONPATH="C:\path\to\anywhere"`.)*

**Linux (Kali, Ubuntu, Debian, Fedora, Arch):**
Uses a shell alias to avoid PEP 668 system Python errors.
```sh
git clone --depth 1 https://github.com/jiraphat-j/anywhere.git ~/anywhere
echo "alias anywhere='PYTHONPATH=~/anywhere python3 -m anywhere'" >> ~/.bashrc   # ~/.zshrc on zsh/Kali
source ~/.bashrc

# Optional (web AI bridge only):
curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up && sudo tailscale set --operator=$USER
```
*(Optional: `ripgrep xdotool wmctrl scrot` via `apt`/`dnf`/`pacman` for faster search and `--computer-use`.)*

**macOS:**
```sh
git clone --depth 1 https://github.com/jiraphat-j/anywhere.git ~/anywhere
python3 -m pip install -e ~/anywhere
brew install --cask tailscale        # optional; web AI bridge only
```
*(For `--computer-use`, allow your terminal under **System Settings → Privacy & Security → Screen Recording & Accessibility**.)*

## Usage

### Terminal chat (API key or local Ollama)

```sh
anywhere setup               # configure providers and planner/worker profiles
anywhere run /path/to/repo   # start interactive chat (type / for filtered command menu)
```

Supports OpenAI, Gemini, Anthropic, OpenRouter, Ollama, LM Studio, DeepSeek, Groq, and custom endpoints. `~/.anywhere/providers.json` only stores env-var references or in-memory session keys — never plaintext API keys.

### Web AI bridge (ChatGPT, Gemini, Claude)

```sh
anywhere /path/to/repo --tunnel tailscale                      # permanent HTTPS (pair once)
anywhere /path/to/repo --tunnel tailscale --computer-use --allow-sudo
anywhere /path/to/repo --tunnel cloudflared                    # quick throwaway URL
anywhere /path/to/repo --url https://your-vm.example.com       # behind Caddy/Nginx
```

Enable **MagicDNS**, **HTTPS Certificates**, and **Funnel** once at [login.tailscale.com/admin/dns](https://login.tailscale.com/admin/dns). Wait for `verified reachable`, then paste the printed MCP URL (`https://<node>.ts.net/mcp`) and pairing code (`XXXX-XXXX-XXXX`) into your Custom App / MCP connector. Tokens persist in `~/.anywhere/oauth/` across restarts and folder switches (pass `--isolate-oauth` to isolate per folder).

### Planner + Worker (optional)

Let one read-only planner delegate steps to faster/cheaper workers:

```mermaid
sequenceDiagram
    actor User
    participant Planner as Planner (read-only)
    participant Bridge as Anywhere
    participant Worker as Worker(s)

    User->>Bridge: /planner p1 & /worker w1
    Planner->>Bridge: repo_map() + plan_submit(steps, verify_cmd)
    Worker->>Bridge: worker_claim(wait_seconds=20)
    Worker->>Worker: Edit, patch, test (file-locked, max 2 retries)
    Worker->>Bridge: worker_step(complete | fail | handback)
    Bridge->>Planner: plan_review() diff digest
    Planner->>Bridge: plan_decide(approve | continue | revise | cancel)
```

```sh
# Inside the Anywhere console:
/planner p1
/worker w1

# Or run a headless local worker:
anywhere worker --name w1 --root /path/to/repo
anywhere worker --name w1 --root /path/to/repo --model <model> --base-url http://localhost:11434/v1
anywhere worker --name w2 --root /path/to/repo --cmd 'my-agent-cli --prompt-file "{prompt_file}"'
```

Plans auto-execute by default. Use `--require-approval` for manual `/approve` gates, and `/planner-edit on` (or `--planner-edit`) to let the planner edit directly.

## What it includes

- **Files & search:** `read_file` (text, images, audio, PDF, `.docx`/`.xlsx`/`.pptx`, archives), `list_dir`, `glob_files`, `search_files` (`ripgrep` with Python fallback), `write_file`, `edit_file`, `apply_patch`, `manage_file`, `repo_map`, `write_binary`, `export_artifact`, `todo_list`, `web_fetch` (SSRF-hardened).
- **Multi-shell execution:** `exec_command`, `process_io`, and `run_python` across `pwsh`, `powershell`, `bash`, `zsh`, `wsl`, `cmd`, and `sh`.
- **Opt-in computer use (`--computer-use`):** `screen_capture`, `list_windows`, and `desktop_action` on Windows (Win32 `ctypes`), macOS (`screencapture` + CoreGraphics/`System Events`), and Linux (`scrot`/`grim`/`spectacle`/`gnome-screenshot` + `xdotool`/`wmctrl`).
- **Multi-AI sync:** Every read includes UTC `modified` time, age, `sha256`, `last_actor`, and workspace `rev`, with live `[Live updates]` footers, a shared `.anywhere-board.md`, and `/steer` + `/queue`.
- **OAuth 2.1 & hardening:** RFC 9728 / 8414 / 9207, DCR, PKCE (`S256`), locked pairing windows, per-IP rate limiting, minimal `/health`, and auto-closing Tailscale Funnel on exit (`--keep-funnel` to leave open).

## Commands

| Command | Description |
| :--- | :--- |
| `/theme [id\|list\|reset\|reload\|new <id>]` | Preview and switch Prism, Frost, Ember, or custom themes |
| `/steer [@agent] <msg>` | Inject an urgent instruction into the AI's next tool response |
| `/queue [@agent] <task>` | Queue a follow-up task (`list`, `all`, `cancel <id>`, `clear`) |
| `/say [@agent] <msg>` | Post a message from `human` to `.anywhere-board.md` |
| `/planner <agent>` / `/worker <agent>` | Assign planner (read-only) or worker roles |
| `/role <agent> <planner\|worker\|reviewer\|general>` | Set an agent's role live (`/roles` to list) |
| `/plan` / `/approve` / `/planner-edit [on\|off]` | View plan, approve gated steps, or toggle planner edits |
| `/pair [label]` / `/pair manual [label]` / `/lock` | Open a 5-min pairing window, print manual creds, or lock |
| `/clients` / `/revoke <id\|all>` | List or revoke paired OAuth clients |
| `/mode ro\|edit\|full` | Switch permission mode without restarting |
| `/desktop [on\|off]` | Toggle opt-in computer use live |
| `/sudo [on\|off]` | Toggle in-memory `sudo` on Linux/macOS (never sent to AI) |
| `/changes [n]` / `/board [n]` / `/status` | Inspect recent file edits, board posts, and runtime status |
| `/quit` | Stop watcher, close Funnel (unless `--keep-funnel`), wipe sudo |

## Screenshots

| Windows PowerShell | Gemini OAuth Setup |
| :---: | :---: |
| ![Windows PowerShell](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/windows-powershell.jpg) | ![Gemini OAuth Setup](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/gemini-oauth-setup.jpg) |
| **Kali Linux VM** | **Docker Compose** |
| ![Kali Linux VM](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/kali-linux-vm.jpg) | ![Docker Compose](https://raw.githubusercontent.com/jiraphat-j/anywhere/assets/screenshots/docker-vm.jpg) |

## More

<details>
<summary>Docker</summary>

With host Tailscale Funnel (permanent URL):
```sh
mkdir -p work
tailscale funnel --bg --https=443 http://127.0.0.1:8787

# Linux / macOS
ANYWHERE_UID=$(id -u) ANYWHERE_GID=$(id -g) ANYWHERE_URL=https://your-node.ts.net docker compose up -d --build
# Windows PowerShell
$env:ANYWHERE_URL="https://your-node.ts.net"; docker compose up -d --build

docker logs anywhere   # read pairing code
```

Quick throwaway test with `cloudflared`:
```sh
ANYWHERE_TUNNEL=cloudflared docker compose up --build
# or:
docker build -t anywhere .
docker run --rm -it -p 127.0.0.1:8787:8787 -v "$(pwd)/work:/workspace" anywhere --tunnel cloudflared
```
</details>

<details>
<summary>VM deployment &amp; <code>anywhere ctl</code></summary>

Guides: [deploy/VM_SETUP.md](deploy/VM_SETUP.md) (`systemd` + Caddy/Nginx), [deploy/windows/WINDOWS_SETUP.md](deploy/windows/WINDOWS_SETUP.md), [deploy/kali/KALI_SETUP.md](deploy/kali/KALI_SETUP.md).

```sh
anywhere ctl status | clients | changes [n] | board [n]
anywhere ctl pair gemini-2 | revoke <id|label|all>
anywhere ctl mode ro|edit|full | desktop [on|off]
anywhere ctl steer [--to agent] <msg> | say <msg>
anywhere ctl queue [--to agent] <task> | queue --list | --cancel <id> | --clear
```
</details>

<details>
<summary>Permission modes &amp; security</summary>

| Capability | `full` (default) | `edit` | `ro` |
| :--- | :---: | :---: | :---: |
| Read, search, `repo_map`, `agent_board`, `operator_queue` | Yes | Yes | Yes |
| File edits, `apply_patch`, `manage_file`, `todo_list`, `web_fetch` | Yes | Yes | — |
| `exec_command`, `process_io`, `run_python` | Yes | — | — |
| `screen_capture`, `list_windows` (with `--computer-use`) | Yes | Yes | Yes |
| `desktop_action` (with `--computer-use`) | Yes | — | — |

- Unknown paths return `404`; `/health` returns only `{"ok": true}` with no metadata.
- Suppresses server banners, sets `X-Robots-Tag: noindex, nofollow`, and adds HSTS on HTTPS.
- `GET /authorize` returns `403` when no 5-minute pairing window is open (`/lock` closes early).
- Rate-limits `404` scans, `/mcp` probes, and OAuth bursts (`429` + `Retry-After`).
- `sudo` passwords stay in memory only, fed via `sudo -S -k`, and wiped on `/sudo off` or `/quit`.
</details>

<details>
<summary>Troubleshooting</summary>

| Platform | Problem | Fix |
| :--- | :--- | :--- |
| All | `No module named anywhere` | Run `pip install -e .` or set `PYTHONPATH=/path/to/anywhere`. |
| Linux | PEP 668 `externally-managed-environment` | Use `alias anywhere='PYTHONPATH=~/anywhere python3 -m anywhere'`. |
| Linux | `Access denied` on `tailscale funnel` | Run `sudo tailscale set --operator=$USER` once, or use `--no-auto-funnel`. |
| Linux | `sudo` fails asking for password | Start with `--allow-sudo` (or `/sudo on`) and enter password locally. |
| Linux | `xdotool` fails on Wayland | Use an X11 session, or `Xvfb :99 -screen 0 1280x720x24` with `DISPLAY=:99`. |
| Linux | Root-owned `./work` or readonly `UID` | Create `mkdir -p work` first and pass `ANYWHERE_UID=$(id -u) ANYWHERE_GID=$(id -g)`. |
| macOS | `tailscale: command not found` | Anywhere auto-detects `Tailscale.app`; grant Screen Recording & Accessibility for `--computer-use`. |
| Windows | `anywhere` not found / old shell | Use `python -m anywhere ...`, install PowerShell 7 or Git Bash for `--shell bash`. |
| Any | `cloudflared` unreachable / resets pairing | Wait for `verified reachable`, or switch to `--tunnel tailscale`. |
</details>
