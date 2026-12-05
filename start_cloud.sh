#!/usr/bin/env bash
set -euo pipefail

export HOME=/home/user
export WINEPREFIX=/home/user/.wine
export WINEARCH=win32
export WINEDEBUG=-all
export WINEDLLOVERRIDES="odbc32,msvcr100,msvcp100=n,b;mscoree,mshtml="
export LANG=en_US.UTF-8
unset DISPLAY || true

mkdir -p /home/user/logs /home/user/mysqldata /home/user/TTYXServer
rm -f /tmp/lol_ready

on_shutdown() {
  echo "=== [SIGTERM] Backup DB before container exit ==="
  python3 /app/backup_sync.py dump-and-backup || true
  wineserver -k 2>/dev/null || true
  mysqladmin --socket=/tmp/mysqld.sock -uroot -p123456 shutdown 2>/dev/null || true
  exit 0
}
trap on_shutdown SIGTERM SIGINT

echo "=== [0/6] Starting Unified Proxy + WSS Bridge on 0.0.0.0:${PORT:-7860} ==="
python3 /app/cloud_proxy.py > /home/user/logs/proxy.log 2>&1 &

echo "=== [1/6] Checking/Downloading lol_server_bundle.tar.gz ==="
if [ ! -d "/home/user/TTYXServer/Server" ] && [ -n "${HF_TOKEN:-}" ] && [ -n "${HF_REPO:-}" ]; then
  python3 /app/backup_sync.py download-bundle /home/user/TTYXServer
fi

MEM_MB=$(python3 -c '
import os
lim = None
for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
    try:
        v = open(p).read().strip()
        if v.isdigit() and int(v) < (1 << 50):
            lim = int(v) // (1024 * 1024)
            break
    except Exception:
        pass
if lim is None:
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal:"):
                lim = int(line.split()[1]) // 1024
                break
    except Exception:
        lim = 512
print(lim or 512)
')
echo "=== Detected container RAM limit: ${MEM_MB} MB ==="
if [ "${MEM_MB:-512}" -ge 2000 ]; then
  DB_BP="64M"; DB_LB="8M"; DB_KB="8M"; DB_TMP="16M"; DB_TOC="256"; DB_MC="100"; PHP_MEM="64M"; HIGH_MEM=1
else
  DB_BP="6M"; DB_LB="1M"; DB_KB="512K"; DB_TMP="1M"; DB_TOC="64"; DB_MC="40"; PHP_MEM="24M"; HIGH_MEM=0
fi

echo "=== [2/6] Starting MariaDB (BP=${DB_BP}, MaxConn=${DB_MC}, non-root UID $(id -u)) ==="
if [ ! -d "/home/user/mysqldata/mysql" ]; then
  if command -v mariadb-install-db >/dev/null 2>&1; then
    mariadb-install-db --datadir=/home/user/mysqldata --auth-root-authentication-method=normal > /home/user/logs/mysql_init.log 2>&1
  else
    mysql_install_db --datadir=/home/user/mysqldata --auth-root-authentication-method=normal > /home/user/logs/mysql_init.log 2>&1
  fi
fi

mariadbd \
  --datadir=/home/user/mysqldata \
  --socket=/tmp/mysqld.sock \
  --pid-file=/tmp/mysqld.pid \
  --bind-address=127.0.0.1 \
  --port=3306 \
  --lower-case-table-names=1 \
  --character-set-server=utf8 \
  --collation-server=utf8_general_ci \
  --skip-character-set-client-handshake \
  --innodb-buffer-pool-size="${DB_BP}" \
  --innodb-log-buffer-size="${DB_LB}" \
  --key-buffer-size="${DB_KB}" \
  --aria-pagecache-buffer-size="${DB_KB}" \
  --tmp-table-size="${DB_TMP}" \
  --max-heap-table-size="${DB_TMP}" \
  --performance-schema=OFF \
  --table-open-cache="${DB_TOC}" \
  --table-definition-cache=400 \
  --thread-cache-size=8 \
  --max-connections="${DB_MC}" \
  > /home/user/logs/mariadbd.log 2>&1 &

MARIADB_OK=0
for i in $(seq 1 30); do
  if mysqladmin --socket=/tmp/mysqld.sock ping >/dev/null 2>&1; then
    MARIADB_OK=1
    break
  fi
  sleep 1
done
if [ "$MARIADB_OK" -ne 1 ]; then
  echo "ERROR: MariaDB failed to start:"
  cat /home/user/logs/mariadbd.log || true
  exit 1
fi

mysql --socket=/tmp/mysqld.sock -uroot -e "
  ALTER USER 'root'@'localhost' IDENTIFIED VIA mysql_native_password USING PASSWORD('123456');
  CREATE USER IF NOT EXISTS 'root'@'127.0.0.1' IDENTIFIED VIA mysql_native_password USING PASSWORD('123456');
  ALTER USER 'root'@'127.0.0.1' IDENTIFIED VIA mysql_native_password USING PASSWORD('123456');
  GRANT ALL PRIVILEGES ON *.* TO 'root'@'127.0.0.1' WITH GRANT OPTION;
  CREATE DATABASE IF NOT EXISTS hp_account_head DEFAULT CHARACTER SET utf8;
  CREATE DATABASE IF NOT EXISTS hp_game_head DEFAULT CHARACTER SET utf8;
  CREATE DATABASE IF NOT EXISTS hp_gm_head DEFAULT CHARACTER SET utf8;
  CREATE DATABASE IF NOT EXISTS hp_log_head DEFAULT CHARACTER SET utf8;
  CREATE DATABASE IF NOT EXISTS hp_mall_head DEFAULT CHARACTER SET utf8;
  FLUSH PRIVILEGES;
" >/dev/null 2>&1 || true

TBL_CNT=$(mysql -h127.0.0.1 -P3306 -uroot -p123456 -N -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='hp_game_head';" 2>/dev/null || echo 0)
if [ "${TBL_CNT:-0}" -lt 3 ] && [ -f "/home/user/TTYXServer/lol_db_seed.sql" ]; then
  echo "Importing initial seed DB (lol_db_seed.sql)..."
  mysql -h127.0.0.1 -P3306 -uroot -p123456 < /home/user/TTYXServer/lol_db_seed.sql > /home/user/logs/seed_import.log 2>&1 || {
    echo "Seed import warning/error:"
    tail -n 20 /home/user/logs/seed_import.log || true
  }
fi

echo "=== [3/6] Restoring latest backup DB from Hugging Face (if newer) ==="
python3 /app/backup_sync.py restore-db || true
for db in hp_account_head hp_game_head hp_gm_head hp_log_head; do
  CNT=$(mysql -h127.0.0.1 -P3306 -uroot -p123456 -N -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='$db';" 2>/dev/null || echo 0)
  echo "DB $db table count: ${CNT:-0}"
done
FINAL_GAME_TBL=$(mysql -h127.0.0.1 -P3306 -uroot -p123456 -N -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='hp_game_head';" 2>/dev/null || echo 0)
if [ "${FINAL_GAME_TBL:-0}" -ge 30 ] && [ -f "/home/user/TTYXServer/lol_db_seed.sql" ]; then
  rm -f /home/user/TTYXServer/lol_db_seed.sql
fi

echo "=== [4/6] Starting PHP CLI Web (:8080, mem=${PHP_MEM}) & SePay/AntiCheat (:8088) ==="
php \
  -d auto_prepend_file=/app/mysql_compat.php \
  -d memory_limit="${PHP_MEM}" \
  -S 127.0.0.1:8080 \
  -t /home/user/TTYXServer/wwwroot \
  > /home/user/logs/php.log 2>&1 &

python3 /home/user/TTYXServer/lol_sepay_server.py > /home/user/logs/sepay.log 2>&1 &

echo "=== [5/6] Tuning coreconfig.xml (HIGH_MEM=${HIGH_MEM}) & Booting 5 Console Game Servers via Wine32 ==="
if [ -d "/home/user/TTYXServer/Server" ]; then
  HIGH_MEM="${HIGH_MEM}" python3 -c '
import os, re
p = "/home/user/TTYXServer/Server/coreconfig.xml"
with open(p, "r", encoding="utf-8", errors="ignore") as f:
    s = f.read()
if os.environ.get("HIGH_MEM") == "1":
    reps = [
        ("SM-NMsgBuf", "10000000"),
        ("LOG-NMsgBuf", "4000000"),
        ("SM_DB_READING_THREAD_COUNT", "4"),
        ("battle_thread_count", "4"),
        ("sgw-max-user-count", "1000"),
        ("SM-MaxGuild", "500"),
        ("CompIONetInfoPool", "256"),
        ("CompIOSendPool", "256"),
    ]
else:
    reps = [
        ("SM-NMsgBuf", "2000000"),
        ("LOG-NMsgBuf", "1000000"),
        ("SM_DB_READING_THREAD_COUNT", "2"),
        ("battle_thread_count", "2"),
        ("sgw-max-user-count", "500"),
        ("SM-MaxGuild", "100"),
        ("CompIONetInfoPool", "64"),
        ("CompIOSendPool", "64"),
    ]
for name, val in reps:
    s = re.sub(rf"(<integer\s+name=\"{name}\"\s+value=\")\d+(\")", rf"\g<1>{val}\2", s)
with open(p, "w", encoding="utf-8", errors="ignore") as f:
    f.write(s)
print("coreconfig.xml tuned for HIGH_MEM=" + os.environ.get("HIGH_MEM", "0"))
'
  for d in serverlog servermanager servermail servergateway serverbattle; do
    cp -f /home/user/TTYXServer/Server/coreconfig.xml "/home/user/TTYXServer/Server/$d/coreconfig.xml" 2>/dev/null || true
    if [ -d "/home/user/TTYXServer/Server/$d/config" ]; then
      cp -f /home/user/TTYXServer/Server/coreconfig.xml "/home/user/TTYXServer/Server/$d/config/coreconfig.xml" 2>/dev/null || true
    fi
  done

  if [ ! -f /home/user/.wine/system.reg ]; then
    wineboot --init > /home/user/logs/wineboot.log 2>&1 || true
  fi
  mkdir -p /home/user/.wine/drive_c/windows/system32
  for dll in odbc32.dll odbcint.dll myodbc5.dll myodbc5S.dll; do
    if [ -f "/home/user/TTYXServer/Server/bin/$dll" ]; then
      cp -f "/home/user/TTYXServer/Server/bin/$dll" "/home/user/.wine/drive_c/windows/system32/$dll" || true
    fi
  done
  wine regedit /app/odbc_wine.reg > /home/user/logs/regedit.log 2>&1 || true

  rm -f /home/user/TTYXServer/Server/*/log/*.log /home/user/logs/srv_*.log 2>/dev/null || true

  (cd /home/user/TTYXServer/Server/serverlog && wine ../bin/hp_serverlog.exe > /home/user/logs/srv_log.log 2>&1) &
  for i in $(seq 1 20); do ss -lnt 2>/dev/null | grep -q ":8405 " && break; sleep 1; done

  (cd /home/user/TTYXServer/Server/servermanager && wine ../bin/hp_servermanager.exe > /home/user/logs/srv_manager.log 2>&1) &
  for i in $(seq 1 60); do
    if ss -lnt 2>/dev/null | grep -q ":8400 " && grep -q "Press Alt+F4 to stop server" /home/user/TTYXServer/Server/servermanager/log/*.log 2>/dev/null; then
      echo ">>> ServerManager (:8400) DB+Guild READY after ${i}s!"
      sleep 2
      break
    fi
    sleep 1
  done

  (cd /home/user/TTYXServer/Server/servermail && wine ../bin/hp_servermail.exe > /home/user/logs/srv_mail.log 2>&1) &
  for i in $(seq 1 35); do
    if grep -q "Reg to SM successfully" /home/user/logs/srv_mail.log /home/user/TTYXServer/Server/servermail/log/*.log 2>/dev/null; then
      echo ">>> ServerMail (:8407) Registered with SM & READY after ${i}s!"
      sleep 2
      break
    fi
    sleep 1
  done

  (cd /home/user/TTYXServer/Server/servergateway && wine ../bin/hp_servergateway.exe > /home/user/logs/srv_gateway.log 2>&1) &
  for i in $(seq 1 30); do
    if ss -lnt 2>/dev/null | grep -q ":8902 "; then
      echo ">>> Game Gateway (:8902) READY after ${i}s!"
      break
    fi
    sleep 1
  done

  (cd /home/user/TTYXServer/Server/serverbattle && wine ../bin/hp_serverbattle.exe > /home/user/logs/srv_battle.log 2>&1) &
  sleep 2
  if ss -lnt 2>/dev/null | grep -q ":8902 "; then
    touch /tmp/lol_ready
  fi

  echo "--- Listening TCP Sockets ---"
  ss -lnt || true
  echo "--- Process Check (RSS KB) ---"
  ps -eo pid,rss,comm --sort=-rss | head -n 25 || true
fi

echo "=== [6/6] Running DB Auto-Backup Loop (every 10 min, 0 MB idle) ==="
while true; do
  sleep 600
  python3 /app/backup_sync.py dump-and-backup || true
done
