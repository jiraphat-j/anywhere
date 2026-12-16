# Windows Guide (Desktop PC & Windows Server VM)

**Anywhere** runs natively on Windows 10/11 and Windows Server VMs using Python 3.10+ standard library only. AI agents get full coding tools (`read_file`, `write_file`, `edit_file`, `apply_patch`, `manage_file`, `glob_files`, `search_files`, `todo_list`, `web_fetch`) plus multi-shell `exec_command` supporting **PowerShell (`pwsh` / `powershell`)**, **Linux commands (`bash` via Git Bash or `wsl`)**, and **`cmd`**.

---

## 1. Quick Start on Your Windows PC

Clone and install once so `anywhere` works from any folder (including `C:\Windows\system32` or your project directories):

```powershell
git clone https://github.com/jiraphat-j/anywhere.git
cd anywhere
python -m pip install -e .

# Recommended: permanent HTTPS URL via Tailscale Funnel (sign in via tray icon after install)
winget install Tailscale.Tailscale
```

Then run in PowerShell targeting any folder you want an AI agent to work on:

```powershell
# Permanent HTTPS URL via Tailscale Funnel (pair once, survives restarts)
anywhere C:\path\to\your\work --tunnel tailscale

# Or specify PowerShell / Git Bash as default exec_command shell
anywhere C:\path\to\your\work --tunnel tailscale --shell pwsh
anywhere C:\path\to\your\work --tunnel tailscale --shell bash

# Quick throwaway test without Tailscale (URL changes every restart):
anywhere C:\path\to\your\work --tunnel cloudflared
```

*(Prefer not to `pip install`, or `anywhere` isn't on `PATH`? Set `PYTHONPATH` once: `$env:PYTHONPATH="C:\path\to\anywhere"; python -m anywhere C:\path\to\your\work --tunnel tailscale`.)*

> [!TIP]
> Regardless of `--shell`, AI agents can override `shell` per tool call (`"powershell"`, `"pwsh"`, `"bash"`, `"wsl"`, `"cmd"`, `"sh"`), so one Gemini agent can run PowerShell commands and Linux bash pipelines (`grep`, `awk`, `bash -lc ...`) on the same Windows workspace.

---

## 2. Option C on a Windows VM (Folder on VM + Caddy Reverse Proxy)

### 2.1 Prerequisites
1. Install **Python 3.10+**, **Git for Windows** (provides `git` and `bash.exe` for Linux commands), and optionally **ripgrep** (`winget install BurntSushi.ripgrep.MSVC`) + **PowerShell 7** (`winget install Microsoft.PowerShell`).
2. Point your DNS record (e.g. `vm.example.com`) to the Windows VM's public IP.
3. Configure Windows Defender Firewall (Administrator PowerShell): allow inbound `443` (and `80` for Let's Encrypt), and keep `8787` closed externally:
   ```powershell
   New-NetFirewallRule -DisplayName "HTTPS Inbound" -Direction Inbound -Protocol TCP -LocalPort 443,80 -Action Allow
   ```

### 2.2 Install Background Task (`AnywhereMCP`)
Edit `deploy\windows\anywhere.env.example` (or let the installer copy it to `C:\ProgramData\anywhere\anywhere.env` and edit `ANYWHERE_URL=https://vm.example.com`), then run in an elevated PowerShell:

```powershell
Set-ExecutionPolicy -Scope Process Bypass -Force
.\deploy\windows\install-task.ps1 -WorkspaceDir "C:\srv\workspace" -StateDir "C:\ProgramData\anywhere"
```

This creates `C:\srv\workspace`, locks down `C:\ProgramData\anywhere` ACLs via `icacls`, and registers a startup Scheduled Task with automatic restart on failure. To remove it later:

```powershell
.\deploy\windows\uninstall-task.ps1
```

### 2.3 Front with Caddy for Windows (Automatic HTTPS)
1. Install Caddy (`winget install Caddy.Caddy` or download `caddy.exe`).
2. Copy `deploy\Caddyfile`, replace `vm.example.com` with your domain, and run:
   ```powershell
   caddy run --config .\deploy\Caddyfile
   ```
   (`deploy\Caddyfile` blocks `/_admin*` with `404` and proxies `https://vm.example.com` -> `127.0.0.1:8787`.)

### 2.4 Manage & Pair from PowerShell (`anywhere ctl`)
```powershell
$env:ANYWHERE_STATE_DIR = "C:\ProgramData\anywhere"
python -m anywhere ctl status
python -m anywhere ctl pair gemini-1
python -m anywhere ctl pair gemini-2
python -m anywhere ctl mode ro
python -m anywhere ctl say "Windows VM ready"
```

---

## 3. Testing with Docker Desktop on Windows

If you want container isolation on the same Windows VM/PC using Docker Desktop:

```powershell
$env:ANYWHERE_WORK_DIR = "C:\srv\workspace"
$env:ANYWHERE_URL = "https://vm.example.com"
$env:ANYWHERE_TUNNEL = "none"
docker compose up -d --build
```

*(For a quick ephemeral test without a domain, set `$env:ANYWHERE_URL = ""` and `$env:ANYWHERE_TUNNEL = "cloudflared"`.)*

Inspect logs or administer the container:
```powershell
docker logs anywhere
docker exec anywhere python3 -m anywhere ctl status
docker exec anywhere python3 -m anywhere ctl pair gemini-1
```
