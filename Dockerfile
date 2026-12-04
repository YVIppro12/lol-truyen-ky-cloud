FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PORT=10000

RUN dpkg --add-architecture i386 && \
    apt-get update && \
    apt-get install -y --no-install-recommends \
      wine wine32 \
      mariadb-server mariadb-client \
      php-cli php-mysqli \
      python3 curl ca-certificates tar gzip procps iproute2 && \
    (apt-get install -y --no-install-recommends mariadb-client-compat || true) && \
    (command -v mysql >/dev/null 2>&1 || ln -sf "$(command -v mariadb)" /usr/local/bin/mysql) && \
    (command -v mysqladmin >/dev/null 2>&1 || ln -sf "$(command -v mariadb-admin)" /usr/local/bin/mysqladmin) && \
    (command -v mysqldump >/dev/null 2>&1 || ln -sf "$(command -v mariadb-dump)" /usr/local/bin/mysqldump) && \
    rm -rf /var/lib/apt/lists/* && \
    wine --version && mariadbd --version

RUN useradd -m -u 1000 -s /bin/bash user && \
    mkdir -p /app /home/user/TTYXServer /home/user/mysqldata /home/user/logs && \
    chown -R 1000:1000 /app /home/user

WORKDIR /app
COPY start_cloud.sh cloud_proxy.py backup_sync.py mysql_compat.php odbc_wine.reg /app/
RUN sed -i 's/\r$//' /app/start_cloud.sh /app/cloud_proxy.py /app/backup_sync.py /app/mysql_compat.php /app/odbc_wine.reg && \
    chmod +x /app/start_cloud.sh && \
    chown -R 1000:1000 /app /home/user

USER 1000
ENV HOME=/home/user \
    WINEPREFIX=/home/user/.wine \
    WINEARCH=win32 \
    WINEDEBUG=-all \
    WINEDLLOVERRIDES="odbc32,msvcr100,msvcp100=n,b;mscoree,mshtml="

RUN wineboot --init && wine regedit /app/odbc_wine.reg && wineserver -w || true

EXPOSE 10000
CMD ["/app/start_cloud.sh"]
