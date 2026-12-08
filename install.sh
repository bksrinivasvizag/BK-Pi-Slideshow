#!/bin/sh
set -eu
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo 'Run with sudo.' >&2; exit 1; }
apt-get update
apt-get install -y --no-install-recommends python3 mpv rsync qrencode iproute2
if ! id pi-slideshow >/dev/null 2>&1; then
  useradd --system --user-group --home-dir /var/lib/pi-zero-slideshow --shell /usr/sbin/nologin pi-slideshow
fi
install -d /opt/pi-zero-slideshow
install -m 0644 app.py index.html /opt/pi-zero-slideshow/
install -m 0755 import-images.sh /opt/pi-zero-slideshow/
install -m 0644 pi-zero-slideshow.service pi-zero-slideshow-import.service pi-zero-slideshow-import.timer /etc/systemd/system/
install -m 0755 network-helper /opt/pi-zero-slideshow/
install -m 0644 pi-slide-network.socket pi-slide-network@.service pi-slide-net-restore.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now pi-slide-network.socket
# After a restart, undo a network change that was not kept (the 3-minute timer does not survive one).
systemctl enable pi-slide-net-restore.service
systemctl enable pi-zero-slideshow.service
systemctl restart pi-zero-slideshow.service
# A fresh installation gets a random password on first start.
password=/var/lib/pi-zero-slideshow/admin-password
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$password" ] && break; sleep 1; done
echo 'Open http://<Pi-IP>:8080 on your LAN or VPN and sign in with the player password.'
if [ -s "$password" ]; then echo "Password: $(cat "$password")"; fi
echo "Read the password again with: sudo cat $password"
