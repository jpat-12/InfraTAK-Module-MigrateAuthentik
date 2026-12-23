#!/bin/bash
# authentik-repoint-caddy.sh — point the infra-TAK console and Caddy at the
# Authentik instance on its NEW machine. Run as root on the CONSOLE host
# (the machine running Caddy and the infra-TAK web console).
#
# What it does:
#   1. Detects the console install and reads the current Authentik upstream
#   2. Prompts for / accepts the new machine's IP and probes port 9090
#   3. Updates .config/settings.json (authentik_deployment target) — required,
#      or the console would regenerate the Caddyfile with the OLD address
#   4. Rewrites /etc/caddy/Caddyfile upstreams (<old>:9090 → <new>:9090),
#      validates, and reloads Caddy (rolls back the file if validation fails)
#
# Usage:
#   sudo bash authentik-repoint-caddy.sh [NEW_IP] [--allow-plain-http]
#   Pass 127.0.0.1 if Authentik now runs on this same machine (local mode).
#
# Transport: Caddy reaches Authentik on its HTTP port (9090). For another
# machine that traffic (logins, session cookies) is unencrypted, so:
#   - a public address is refused;
#   - a private address (RFC 1918, CGNAT/VPN ranges) needs --allow-plain-http,
#     your statement that the path between the two machines is a private
#     network you trust (same LAN/VLAN, or WireGuard/ZeroTier/Tailscale).
# Local mode (127.0.0.1 or this machine's own address) needs neither.

set -euo pipefail

CADDYFILE=/etc/caddy/Caddyfile
NEW_IP=""
ALLOW_PLAIN_HTTP=0
for arg in "$@"; do
    case "$arg" in
        --allow-plain-http) ALLOW_PLAIN_HTTP=1 ;;
        -*) echo "ERROR: unknown option $arg" >&2; exit 1 ;;
        *) NEW_IP="$arg" ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: run as root (sudo bash $0 ...)" >&2
    exit 1
fi

# --- 1. Locate the console install (app.py + .config/settings.json) ---
CONSOLE_DIR=""
for d in /opt/infra-TAK /opt/infra-tak /opt/infratak /root/infra-TAK /root/infra-tak "$HOME/infra-TAK" "$HOME/infra-tak"; do
    if [ -f "$d/app.py" ] && [ -f "$d/.config/settings.json" ]; then
        CONSOLE_DIR="$d"; break
    fi
done
if [ -z "$CONSOLE_DIR" ]; then
    CONSOLE_DIR="$(find /root /home /opt -maxdepth 3 -name app.py -path '*infra*' 2>/dev/null \
        | while read -r f; do d="$(dirname "$f")"; [ -f "$d/.config/settings.json" ] && echo "$d" && break; done || true)"
fi
if [ -z "$CONSOLE_DIR" ]; then
    echo "ERROR: infra-TAK console install not found on this machine." >&2
    echo "       This script must run on the CONSOLE host (where Caddy runs)." >&2
    exit 1
fi
SETTINGS="$CONSOLE_DIR/.config/settings.json"
echo "==> Console: $CONSOLE_DIR"

OLD_UP="$(python3 - "$SETTINGS" <<'EOF'
import json, sys
s = json.load(open(sys.argv[1]))
cfg = s.get('authentik_deployment') or {}
host = ((cfg.get('remote') or {}).get('host') or '').strip()
print(f'{host}:9090' if cfg.get('target_mode') == 'remote' and host else '127.0.0.1:9090')
EOF
)"
echo "==> Current Authentik upstream: $OLD_UP"

# --- 2. New IP: from arg or prompt; probe it ---
if [ -z "$NEW_IP" ]; then
    if [ ! -t 0 ]; then
        echo "ERROR: no IP argument and no interactive terminal. Usage: $0 NEW_IP" >&2
        exit 1
    fi
    echo ""
    echo "    Enter the IP of the machine now hosting Authentik."
    echo "    (authentik-restore.sh printed the chosen IP; it is also saved on that"
    echo "     machine in ~/authentik/.migration-chosen-ip. Use 127.0.0.1 if Authentik"
    echo "     runs on THIS machine.)"
    read -r -p "    New Authentik IP: " NEW_IP
fi
[[ "$NEW_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "ERROR: '$NEW_IP' is not a valid IPv4 address" >&2; exit 1; }

# Local mode if the IP is loopback or one of this machine's own addresses
TARGET_MODE=remote
if [ "$NEW_IP" = "127.0.0.1" ] || ip -4 -o addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | grep -qx "$NEW_IP"; then
    TARGET_MODE=local
    NEW_UP="127.0.0.1:9090"
else
    NEW_UP="$NEW_IP:9090"
fi
echo "==> New upstream: $NEW_UP (target mode: $TARGET_MODE)"

if [ "$TARGET_MODE" = "remote" ]; then
    SCOPE="$(python3 -c 'import ipaddress,sys; a=ipaddress.ip_address(sys.argv[1]); print("public" if a.is_global else "private")' "$NEW_IP")"
    if [ "$SCOPE" = "public" ]; then
        echo "ERROR: $NEW_IP is a public address. Caddy would send Authentik traffic to it" >&2
        echo "       unencrypted (http, port 9090). Connect the two machines over a private" >&2
        echo "       network (LAN/VLAN or a VPN such as WireGuard/ZeroTier/Tailscale) and use" >&2
        echo "       that address. Nothing was changed." >&2
        exit 1
    fi
    if [ "$ALLOW_PLAIN_HTTP" != "1" ]; then
        echo "ERROR: Caddy will reach Authentik at http://$NEW_UP without encryption." >&2
        echo "       Re-run with --allow-plain-http only if the path between this console and" >&2
        echo "       $NEW_IP is a private network you trust. Nothing was changed." >&2
        exit 1
    fi
    echo "    ! Plain HTTP to $NEW_UP allowed (--allow-plain-http): private network only."
fi

echo "==> Probing http://$NEW_UP ..."
CODE="$(curl -s -o /dev/null -m 8 -w '%{http_code}' "http://$NEW_UP/api/v3/root/config/" 2>/dev/null || true)"
if [ "$CODE" = "000" ] || [ -z "$CODE" ]; then
    echo "    ⚠ No response from $NEW_UP — Authentik may still be starting, or a"
    echo "      firewall is blocking 9090 from this host."
    if [ -t 0 ]; then
        read -r -p "    Continue anyway? [y/N]: " GO
        [ "$GO" = "y" ] || [ "$GO" = "Y" ] || { echo "Aborted — nothing changed."; exit 1; }
    else
        echo "    Continuing (non-interactive)."
    fi
else
    echo "    ✓ Authentik answered (HTTP $CODE)"
fi

# --- 3. settings.json (source of truth — console regenerates Caddyfile from it) ---
SETTINGS_BAK="$SETTINGS.bak-$(date +%Y%m%d-%H%M%S)"
cp -a "$SETTINGS" "$SETTINGS_BAK"
python3 - "$SETTINGS" "$TARGET_MODE" "$NEW_IP" <<'EOF'
import json, sys
path, mode, ip = sys.argv[1], sys.argv[2], sys.argv[3]
s = json.load(open(path))
cfg = s.get('authentik_deployment') or {}
cfg['target_mode'] = mode
if mode == 'remote':
    remote = cfg.get('remote') or {}
    remote['host'] = ip
    cfg['remote'] = remote
    cfg['deployed'] = True
s['authentik_deployment'] = cfg
json.dump(s, open(path, 'w'), indent=2)
print(f"    ✓ settings.json: authentik_deployment -> {mode}" + (f" @ {ip}" if mode == 'remote' else ""))
EOF

# --- 4. Caddyfile: swap upstream, validate, reload ---
if [ ! -f "$CADDYFILE" ]; then
    echo "==> No $CADDYFILE — Caddy not deployed yet; settings updated, done."
    echo "    Deploy/configure Caddy from the console and it will use the new upstream."
    exit 0
fi
if [ "$OLD_UP" = "$NEW_UP" ]; then
    echo "==> Caddyfile upstream unchanged ($NEW_UP) — no rewrite needed."
else
    CADDY_BAK="$CADDYFILE.bak-$(date +%Y%m%d-%H%M%S)"
    cp -a "$CADDYFILE" "$CADDY_BAK"
    # Port 9090 is only ever the Authentik upstream in infra-TAK Caddyfiles,
    # so a plain string swap is safe and catches every vhost that proxies it.
    sed -i "s|$OLD_UP|$NEW_UP|g" "$CADDYFILE"
    N="$(grep -c "$NEW_UP" "$CADDYFILE" || true)"
    echo "==> Caddyfile: $OLD_UP → $NEW_UP ($N reference(s); backup: $CADDY_BAK)"

    if command -v caddy >/dev/null 2>&1; then
        if ! caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null 2>&1; then
            echo "ERROR: caddy validate failed — restoring previous Caddyfile and settings.json" >&2
            cp -a "$CADDY_BAK" "$CADDYFILE"
            # Both or neither: the console rebuilds the Caddyfile from settings.json.
            cp -a "$SETTINGS_BAK" "$SETTINGS"
            exit 1
        fi
        echo "    ✓ Caddyfile validates"
    fi
fi

if systemctl reload caddy 2>/dev/null || systemctl restart caddy 2>/dev/null; then
    echo "    ✓ Caddy reloaded"
else
    echo "    ⚠ Could not reload Caddy via systemctl — reload it manually" >&2
fi

echo ""
echo "✓ Console and Caddy now point at $NEW_UP."
echo ""
echo "  Finish up in the console (https://infratak.<fqdn> or https://<console-ip>:5001):"
echo "   - Authentik page → 'Update Config & Reconnect'  (forward auth, outpost, CoreConfig)"
echo "   - If the ldap container is unhealthy → 'Fix LDAP Token'"
echo "   - Then verify TAK Portal and an ATAK/8446 login."
