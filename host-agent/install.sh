#!/bin/sh
# Install relay-host from an extracted release package (linux).
#
#   tar xzf relay-host-*-linux-*.tar.gz
#   cd relay-host-*-linux-*
#   ./install.sh
#
# User-local on purpose: no sudo, harnesses need your environment anyway
# (spec §2). Installs to ~/.local/bin, a systemd --user unit, and a
# config skeleton at ~/.config/relay-host/. It does not touch your
# system beyond those three places and prints the start commands.
set -eu

BIN_SRC="$(dirname "$0")/relay-host"
[ -f "$BIN_SRC" ] || { echo "run me from an extracted package (relay-host not found)"; exit 1; }

BIN_DIR="$HOME/.local/bin"
CONF_DIR="$HOME/.config/relay-host"
UNIT_DIR="$HOME/.config/systemd/user"

mkdir -p "$BIN_DIR" "$CONF_DIR" "$UNIT_DIR"
install -m 0755 "$BIN_SRC" "$BIN_DIR/relay-host"
install -m 0644 "$(dirname "$0")/relay-host.service" "$UNIT_DIR/relay-host.service"

if [ ! -f "$CONF_DIR/host-agent.json" ]; then
  printf 'Hub address (from the invite banner, e.g. 192.168.1.10:8765): '
  read -r HUB
  case "$HUB" in
    http://*|https://*) HUB_URL="$HUB" ;;
    *) HUB_URL="http://$HUB" ;;
  esac
  HOSTNAME_DEFAULT="$(hostname 2>/dev/null || echo hostname-here)"
  printf 'Name this host for the hub (e.g. %s): ' "$HOSTNAME_DEFAULT"
  read -r HOST_NAME
  HOST_NAME="${HOST_NAME:-$HOSTNAME_DEFAULT}"
  cat > "$CONF_DIR/host-agent.json" <<EOF
{
  "hub_url": "$HUB_URL",
  "name": "$HOST_NAME",
  "herdr_enabled": true
}
EOF
  echo "wrote $CONF_DIR/host-agent.json — hub_url $HUB_URL (RELAY_HUB_URL overrides it)."
else
  echo "kept existing $CONF_DIR/host-agent.json"
fi

if [ ! -f "$CONF_DIR/secret" ]; then
  umask 077
  printf 'paste-the-host-invite-secret-here\n' > "$CONF_DIR/secret"
  umask 022
  echo "wrote $CONF_DIR/secret — replace the placeholder with the secret from"
  echo "'relay invite <name> --host' on the hub machine (treat it like a password)."
else
  echo "kept existing $CONF_DIR/secret"
fi

echo
echo "Installed. Start it with:"
echo "  systemctl --user daemon-reload"
echo "  systemctl --user enable --now relay-host"
echo "  loginctl enable-linger   # keep it running when you log out"
echo
echo "Check in with:  systemctl --user status relay-host"
echo "The hub shows it with:  relay hosts"
