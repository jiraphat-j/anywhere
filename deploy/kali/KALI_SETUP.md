# Kali Linux VM Setup Guide

This guide covers running **Anywhere** on a **Kali Linux VM** — both for **Option C (Caddy/Nginx + local workspace folder)** and **Computer Use** (`--computer-use`) on either a live XFCE desktop or headless `Xvfb`.

---

## 1. Install Prerequisites on Kali Linux

Kali includes `python3` (3.11+) and `git` by default. Clone the repo, install `ripgrep` plus the X11 GUI helpers if you plan to use `--computer-use`, and install Tailscale for a permanent HTTPS URL:

```sh
git clone https://github.com/jiraphat-j/anywhere.git ~/anywhere

sudo apt-get update
sudo apt-get install -y ripgrep git
# Optional: required only if using --computer-use on X11
sudo apt-get install -y xdotool wmctrl scrot

# Recommended: permanent HTTPS URL via Tailscale Funnel (pair once)
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale set --operator=$USER
```

Run Anywhere from any folder without modifying Kali's system Python (recommended — avoids PEP 668 `--break-system-packages`):

```sh
# Add a shell alias once (Kali uses zsh by default; use ~/.bashrc for bash)
echo "alias anywhere='PYTHONPATH=~/anywhere python3 -m anywhere'" >> ~/.zshrc
source ~/.zshrc

# Now run from any working directory:
anywhere ~/workspace --tunnel tailscale
```

Or run one-off without an alias via `PYTHONPATH`:

```sh
PYTHONPATH=~/anywhere python3 -m anywhere ~/workspace --tunnel tailscale
```

*(Security note: when exiting with `/quit` or `Ctrl+C`, Anywhere automatically runs `tailscale funnel --https=443 off` so your VM is not left publicly exposed; pass `--keep-funnel` if you want Funnel to stay open, and run `/lock` in the CLI anytime to close an active pairing window early.)*

---

## 2. Option C: Kali VM Folder + Caddy/Nginx + `systemd`

For a persistent Kali VM with your own domain (`vm.example.com`):

1. Create the workspace and state directory:
   ```sh
   sudo mkdir -p /srv/workspace /var/lib/anywhere
   sudo chown -R kali:kali /srv/workspace /var/lib/anywhere
   ```
2. Copy `deploy/anywhere.env.example` to `/etc/anywhere.env`, set `ANYWHERE_ROOT=/srv/workspace` and `ANYWHERE_URL=https://vm.example.com`.
3. Update `User=kali` / `Group=kali` and `ExecStart=/usr/bin/python3 -m anywhere --headless` (with `Environment=PYTHONPATH=/opt/anywhere`) in `/etc/systemd/system/anywhere.service`, then enable:
   ```sh
   sudo systemctl daemon-reload
   sudo systemctl enable --now anywhere
   ```
4. Front `127.0.0.1:8787` with [deploy/Caddyfile](../Caddyfile) or [deploy/nginx.conf](../nginx.conf) (both block `/_admin*` with `404`), and pair via:
   ```sh
   PYTHONPATH=/opt/anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere python3 -m anywhere ctl pair gemini-1
   ```

---

## 3. Computer Use on Kali Linux (`--computer-use`)

### Option A — Live Kali XFCE / `xrdp` / VNC Session (Recommended)
Run Anywhere inside your logged-in Kali XFCE terminal so `DISPLAY` (usually `:0` or `:10.0`) is inherited automatically:

```sh
PYTHONPATH=~/anywhere python3 -m anywhere ~/workspace --tunnel tailscale --computer-use
```

If starting via SSH while your XFCE session is open on `:0`:
```sh
DISPLAY=:0 XAUTHORITY=/home/kali/.Xauthority python3 -m anywhere /home/kali/workspace --url https://vm.example.com --computer-use
```

### Option B — Headless Kali VM with Virtual Display (`Xvfb`)
If your Kali VM has no monitor/desktop session running, launch a virtual X11 display with `openbox`:

```sh
sudo apt-get install -y xvfb openbox xdotool wmctrl scrot
Xvfb :99 -screen 0 1280x720x24 &
DISPLAY=:99 openbox &
DISPLAY=:99 python3 -m anywhere /home/kali/workspace --url https://vm.example.com --computer-use
```

You can toggle GUI access off or back on anytime with `/desktop off` (or `anywhere ctl desktop off`).

---

## 4. Letting the AI Install Packages & Run `sudo` Safely (`--allow-sudo`)

Need the AI to install missing Kali tools (`apt-get install -y ...`) or run root CLI commands automatically using your VM password?

```sh
PYTHONPATH=~/anywhere python3 -m anywhere ~/workspace --tunnel tailscale --allow-sudo
```

- Anywhere prompts **you locally** at startup (via hidden `getpass`) and verifies the password with `sudo -S -k -p "" -v`.
- Your VM password is stored **only in local Python process memory** — never written to disk, never passed in child environment variables, never sent to Gemini, and automatically redacted if echoed in output.
- The AI uses `exec_command(..., sudo=true)` (every root call is logged as `SUDO: ...` in your terminal) and `DEBIAN_FRONTEND=noninteractive` is set automatically so `apt-get` never hangs.
- Toggle anytime while running with `/sudo on` or `/sudo off` (which immediately wipes the password from memory and clears `sudo -k`).

---

## 5. Docker Testing on Kali VM

```sh
ANYWHERE_WORK_DIR=/home/kali/workspace \
ANYWHERE_URL=https://vm.example.com \
ANYWHERE_TUNNEL=none \
docker compose up -d --build
```
*(Docker containers run headless without a host X11 display; run natively on Kali when using `--computer-use`.)*
