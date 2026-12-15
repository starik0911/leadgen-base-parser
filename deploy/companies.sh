#!/bin/bash
# Список компаний на сервере: статус, бот, память.
for f in /etc/leadgen/*.env; do
  n=$(basename "$f" .env)
  [ "$n" = "bot" ] && continue
  port=$(sed -n 's/^LEADGEN_PORT=//p' "$f")
  st=$(systemctl is-active "leadgen@$n" 2>/dev/null || true)
  mem=$(systemctl show "leadgen@$n" -p MemoryCurrent --value 2>/dev/null)
  [[ "$mem" =~ ^[0-9]+$ ]] && mem="$((mem / 1048576)) МБ" || mem="—"
  echo "$n: $st, порт $port, память $mem"
done
echo "Основная (ваша): $(systemctl is-active leadgen)"
free -m | awk '/Mem:/ {print "Свободно памяти: " $7 " МБ из " $2}'
