# VM Deployment Guide (Option C: Folder on VM + HTTPS Reverse Proxy)

This guide covers running **Anywhere** on a Linux VM with a dedicated workspace folder (`/srv/workspace`) behind **Caddy** or **Nginx** (Option C), as well as testing the exact same folder with **Docker** on the VM.

---

## 1. Prerequisites on the VM

1. Point a DNS `A`/`AAAA` record (e.g. `vm.example.com`) to your VM's public IP.
2. Open only SSH (`22`) and HTTPS (`443`, plus `80` if using ACME HTTP-01) in your VM firewall/security group. **Keep port `8787` closed externally.**
3. Install base tools (`python3` 3.10+, `git`, `ripgrep`):
   ```sh
   sudo apt-get update && sudo apt-get install -y python3 python3-pip git ripgrep
   ```

---

## 2. Primary Setup: Native Folder on VM + `systemd` + Caddy/Nginx

### 2.1 Create user, workspace folder, and state dir
```sh
sudo useradd --system --create-home --shell /bin/bash anywhere
sudo mkdir -p /srv/workspace /var/lib/anywhere /opt/anywhere
sudo chown -R anywhere:anywhere /srv/workspace /var/lib/anywhere
```

### 2.2 Install Anywhere
Copy or clone this repository into `/opt/anywhere`, then install it system-wide (or run directly via `PYTHONPATH=/opt/anywhere`):
```sh
sudo cp -r . /opt/anywhere
sudo pip3 install --no-deps --break-system-packages -e /opt/anywhere
# Or if using a venv, update ExecStart in anywhere.service accordingly.
```

### 2.3 Configure environment and `systemd`
```sh
sudo cp /opt/anywhere/deploy/anywhere.env.example /etc/anywhere.env
sudo chmod 640 /etc/anywhere.env
sudo chown root:anywhere /etc/anywhere.env
# Edit /etc/anywhere.env: set ANYWHERE_URL=https://vm.example.com and ANYWHERE_ROOT=/srv/workspace

sudo cp /opt/anywhere/deploy/anywhere.service /etc/systemd/system/anywhere.service
sudo systemctl daemon-reload
sudo systemctl enable --now anywhere
sudo journalctl -u anywhere -n 50 --no-pager
```

### 2.4 Configure HTTPS reverse proxy (choose Caddy or Nginx)
- **Caddy (recommended, automatic Let's Encrypt TLS):**
  Copy `/opt/anywhere/deploy/Caddyfile` into `/etc/caddy/Caddyfile`, replace `vm.example.com`, and reload:
  ```sh
  sudo systemctl reload caddy
  ```
- **Nginx:**
  Copy `/opt/anywhere/deploy/nginx.conf` to `/etc/nginx/sites-available/anywhere.conf`, set your domain & cert paths, symlink into `sites-enabled`, and reload:
  ```sh
  sudo nginx -t && sudo systemctl reload nginx
  ```

### 2.5 Verify & Pair Gemini
```sh
# Local health check
curl -s http://127.0.0.1:8787/health

# External OAuth discovery check
curl -s https://vm.example.com/.well-known/oauth-protected-resource/mcp

# Read the initial pairing code from logs (or generate a fresh one anytime)
sudo -u anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere anywhere ctl pair gemini-1
```
In Gemini App, add a Custom App with MCP URL `https://vm.example.com/mcp` and approve with the printed pairing code.

---

## 3. Managing a Running Headless VM Instance (`anywhere ctl`)

Run these on the VM as the `anywhere` user (or with `ANYWHERE_STATE_DIR=/var/lib/anywhere`):

```sh
# Check status, workspace rev, and paired client count
sudo -u anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere anywhere ctl status

# Pair a second Gemini chat / agent
sudo -u anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere anywhere ctl pair gemini-2

# Switch permission mode live without restarting (ro | edit | full)
sudo -u anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere anywhere ctl mode ro

# List paired clients and known MCP agents
sudo -u anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere anywhere ctl clients

# Revoke a client
sudo -u anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere anywhere ctl revoke gemini-2

# View recent file changes or post a human note to .anywhere-board.md
sudo -u anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere anywhere ctl changes 20
sudo -u anywhere ANYWHERE_STATE_DIR=/var/lib/anywhere anywhere ctl say "Deploy check complete"
```

---

## 4. Testing with Docker on the Same VM

You can test the exact same `/srv/workspace` folder in Docker behind the same Caddy/Nginx reverse proxy:

1. Stop the native `systemd` service so port `8787` is free:
   ```sh
   sudo systemctl stop anywhere
   ```
2. Start the container pointing at `/srv/workspace` and your Option C domain (matching your VM user's UID/GID so mounted files have clean ownership; avoid `export UID=...` because `UID` is read-only in `bash`):
   ```sh
   ANYWHERE_UID=$(id -u anywhere) \
   ANYWHERE_GID=$(id -g anywhere) \
   ANYWHERE_WORK_DIR=/srv/workspace \
   ANYWHERE_URL=https://vm.example.com \
   ANYWHERE_TUNNEL=none \
   docker compose up -d --build
   ```
   *(Or use Tailscale Funnel on the host: `tailscale funnel --bg --https=443 http://127.0.0.1:8787` and set `ANYWHERE_URL=https://<your-node>.ts.net`.)*
   *(If you only want a quick throwaway test without a domain, set `ANYWHERE_URL="" ANYWHERE_TUNNEL=cloudflared`.)*
3. Check logs and run `ctl` commands inside the running container:
   ```sh
   docker logs anywhere
   docker exec anywhere python3 -m anywhere ctl status
   docker exec anywhere python3 -m anywhere ctl pair gemini-1
   ```
4. To switch back to native `systemd`:
   ```sh
   docker compose down
   sudo systemctl start anywhere
   ```
