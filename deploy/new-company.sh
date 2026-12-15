#!/bin/bash
# Новая компания на сервере: свой бот, своя база, свой порт.
# Запуск (токен бота подаётся на вход, в истории команд его нет):
#   echo "<токен>" | /opt/leadgen/new-company.sh <имя-латиницей>
# Скрипт печатает ссылку-приглашение: кто первым откроет её — тот владелец бота.
set -euo pipefail
NAME="${1:-}"
[[ "$NAME" =~ ^[a-z0-9][a-z0-9-]{1,30}$ ]] || { echo "Имя: латиница, цифры и дефис, например: pixel-studio"; exit 1; }
[ -e "/etc/leadgen/$NAME.env" ] && { echo "Компания $NAME уже есть."; exit 1; }
read -r TOKEN
TOKEN="$(echo -n "$TOKEN" | tr -d '\r\n ')"
BOT=$(curl -s "https://api.telegram.org/bot$TOKEN/getMe" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["result"]["username"] if d.get("ok") else "")')
[ -n "$BOT" ] || { echo "Токен не подошёл: Telegram его не узнал."; exit 1; }
grep -qs "LEADGEN_BOT_TOKEN=$TOKEN" /etc/leadgen/*.env && { echo "Этот бот уже используется другой компанией."; exit 1; }

# свободный порт: 8770, 8771, …
PORT=8770
while grep -qs "LEADGEN_PORT=$PORT" /etc/leadgen/*.env || ss -ltn | grep -q ":$PORT "; do PORT=$((PORT + 1)); done

DATA="/var/lib/leadgen/companies/$NAME"
install -d -o leadgen -g leadgen -m 700 /var/lib/leadgen/companies "$DATA"
umask 077
cat > "/etc/leadgen/$NAME.env" <<EOF
LEADGEN_BOT_TOKEN=$TOKEN
LEADGEN_PORT=$PORT
LEADGEN_DATA=$DATA
LEADGEN_BOT_OWNERS=
EOF

CODE=$(python3 -c 'import secrets; print(secrets.token_urlsafe(9).replace("-", "x").replace("_", "y"))')
cd /opt/leadgen
# пустые «о себе», нейросеть — как у основной программы, код приглашения
sudo -u leadgen env LEADGEN_DATA="$DATA" venv/bin/python - "$CODE" <<'PY'
import os, sys, sqlite3, json
import db
main = "/var/lib/leadgen/data/leadgen.db"
ai = {}
if os.path.exists(main):
    c = sqlite3.connect(f"file:{main}?mode=ro", uri=True)
    for k, v in c.execute("select key, value from settings where key in ('ai_base_url','ai_model','ai_key')"):
        ai[k] = json.loads(v)
db.conn()
db.save_settings(ai | {"me_name": "", "me_company": "", "me_offer": "", "me_prices": "", "me_portfolio": "",
                       "me_rules": "", "parse_cities": "", "parse_queries": "", "bot_claim": sys.argv[1]})
db.ex("insert or replace into settings(key, value) values('imported', '1')")
PY

systemctl enable --now "leadgen@$NAME" >/dev/null 2>&1
sleep 3
systemctl is-active --quiet "leadgen@$NAME" && echo "ГОТОВО: компания $NAME запущена (порт $PORT)." || echo "Не запустилась, смотрите: journalctl -u leadgen@$NAME"
echo "Ссылка для владельца (одноразовая): https://t.me/$BOT?start=$CODE"
