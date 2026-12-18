#!/bin/sh
# Install relay-host from an extracted release package (linux).
#
#   tar xzf relay-host-*-linux-*.tar.gz
#   cd relay-host-*-linux-*/     # trailing slash: skip the .tar.gz
#   ./install.sh
#
# User-local on purpose: no sudo, harnesses need your environment anyway
# (spec §2). Installs to ~/.local/bin, a systemd --user unit, and a
# config skeleton at ~/.config/relay-host/. It does not touch your
# system beyond those three places and prints the start commands.
set -eu

PKG_DIR="$(dirname "$0")"
BIN_SRC="$PKG_DIR/relay-host"
[ -f "$BIN_SRC" ] || { echo "run me from an extracted package (relay-host not found)"; exit 1; }

BIN_DIR="$HOME/.local/bin"
CONF_DIR="$HOME/.config/relay-host"
UNIT_DIR="$HOME/.config/systemd/user"
SECRET_PATH="$CONF_DIR/secret"

# One-line JSON string escaping: backslash first, then quotes.
json_escape() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }

mkdir -p "$BIN_DIR" "$CONF_DIR" "$UNIT_DIR"
install -m 0755 "$BIN_SRC" "$BIN_DIR/relay-host"
install -m 0644 "$PKG_DIR/relay-host.service" "$UNIT_DIR/relay-host.service"

if [ ! -f "$CONF_DIR/host-agent.json" ]; then
  # An empty answer or a closed stdin must never write a broken
  # config: re-prompt on empty, fail loudly on EOF. (Under set -eu a
  # bare `read` would otherwise kill the script mid-install, after
  # the binary landed but before any config existed.)
  HUB=""
  while [ -z "$HUB" ]; do
    printf 'Hub address (from the invite banner, e.g. 192.168.1.10:8765): '
    read -r HUB || { echo; echo "no hub address given — rerun ./install.sh in a terminal"; exit 1; }
    [ -z "$HUB" ] && echo "an address is required."
  done
  case "$HUB" in
    http://*|https://*) HUB_URL="$HUB" ;;
    *) HUB_URL="http://$HUB" ;;
  esac
  HOSTNAME_DEFAULT="$(hostname 2>/dev/null || echo hostname-here)"
  printf 'Name this host for the hub (e.g. %s): ' "$HOSTNAME_DEFAULT"
  HOST_NAME=""
  read -r HOST_NAME || HOST_NAME=""
  HOST_NAME="${HOST_NAME:-$HOSTNAME_DEFAULT}"
  cat > "$CONF_DIR/host-agent.json" <<EOF
{
  "hub_url": "$(json_escape "$HUB_URL")",
  "name": "$(json_escape "$HOST_NAME")",
  "secret_file": "$(json_escape "$SECRET_PATH")",
  "herdr_enabled": true
}
EOF
  echo "wrote $CONF_DIR/host-agent.json — hub_url $HUB_URL (RELAY_HUB_URL overrides it)."
else
  echo "kept existing $CONF_DIR/host-agent.json"
fi

if [ ! -f "$SECRET_PATH" ]; then
  umask 077
  printf 'paste-the-host-invite-secret-here\n' > "$SECRET_PATH"
  umask 022
  echo "wrote $SECRET_PATH — replace the placeholder with the secret from"
  echo "'relay invite <name> --host' on the hub machine (treat it like a password)."
else
  echo "kept existing $SECRET_PATH"
fi

echo
echo "Installed. Start it with:"
echo "  systemctl --user daemon-reload"
echo "  systemctl --user enable --now relay-host"
echo "  loginctl enable-linger   # keep it running when you log out"
echo
echo "Check in with:  systemctl --user status relay-host"
echo "The hub shows it with:  relay hosts"
