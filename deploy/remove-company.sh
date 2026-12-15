#!/bin/bash
# Остановить компанию. База не удаляется: переносится в /var/lib/leadgen/archive.
set -euo pipefail
NAME="${1:-}"
[ -e "/etc/leadgen/$NAME.env" ] || { echo "Компании $NAME нет."; exit 1; }
systemctl disable --now "leadgen@$NAME" >/dev/null 2>&1 || true
install -d -o leadgen -g leadgen -m 700 /var/lib/leadgen/archive
mv "/var/lib/leadgen/companies/$NAME" "/var/lib/leadgen/archive/$NAME-$(date +%Y%m%d-%H%M)"
mv "/etc/leadgen/$NAME.env" "/etc/leadgen/$NAME.env.off"
echo "Компания $NAME остановлена. База в /var/lib/leadgen/archive."
