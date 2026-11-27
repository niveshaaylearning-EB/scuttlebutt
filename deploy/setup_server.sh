#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu 22.04/24.04 server. Run from the uploaded code folder:
#     sudo bash deploy/setup_server.sh sb.niveshaay.com            # install
#     sudo bash deploy/setup_server.sh sb.niveshaay.com --start    # install/update and (re)start
# Safe to re-run: it updates the code and never touches the database or uploads.
set -euo pipefail
DOMAIN="${1:?usage: sudo bash deploy/setup_server.sh YOUR-DOMAIN}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"

apt-get update -y
apt-get install -y python3 python3-venv rsync debian-keyring debian-archive-keyring apt-transport-https curl gnupg
if ! command -v caddy >/dev/null; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y && apt-get install -y caddy
fi

id sbportal >/dev/null 2>&1 || useradd --system --home /var/lib/sbportal --shell /usr/sbin/nologin sbportal
mkdir -p /opt/sbportal /var/lib/sbportal/uploads
rsync -a --delete --exclude .venv --exclude .env --exclude .envv --exclude data --exclude '__pycache__' "$SRC/" /opt/sbportal/
chown -R sbportal:sbportal /var/lib/sbportal
if [ ! -f /opt/sbportal/.env ]; then
  cp /opt/sbportal/deploy/server.env.example /opt/sbportal/.env
  sed -i "s|^SB_SECRET_KEY=.*|SB_SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')|" /opt/sbportal/.env
  sed -i "s|YOUR-DOMAIN|$DOMAIN|g" /opt/sbportal/.env
  echo ">>> Fill in DB_* and EVOLUTION_* in /opt/sbportal/.env, then re-run this script."
fi
chown root:sbportal /opt/sbportal/.env && chmod 640 /opt/sbportal/.env

python3 -m venv /opt/sbportal/.venv
/opt/sbportal/.venv/bin/pip install --quiet --upgrade pip
/opt/sbportal/.venv/bin/pip install --quiet -r /opt/sbportal/requirements.txt

sed "s|YOUR-DOMAIN|$DOMAIN|g" /opt/sbportal/deploy/Caddyfile > /etc/caddy/Caddyfile
cp /opt/sbportal/deploy/sbportal.service /etc/systemd/system/sbportal.service
systemctl daemon-reload
systemctl enable sbportal caddy
# Start only when asked: the laptop data must be copied into Postgres first (tools/copy_to_postgres.py),
# otherwise the portal would set up a fresh empty database and the copy would refuse to run.
if [ "${2:-}" = "--start" ]; then
  grep -q '^DB_HOST=.\+' /opt/sbportal/.env || { echo "DB_HOST is empty in /opt/sbportal/.env"; exit 1; }
  systemctl restart sbportal caddy
  echo ">>> Portal running at https://$DOMAIN  (logs: journalctl -u sbportal -f)"
else
  echo ">>> Installed, not started. After the data copy: sudo bash deploy/setup_server.sh $DOMAIN --start"
fi
