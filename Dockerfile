FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PORT=10000

RUN dpkg --add-architecture i386 && \
    apt-get update && \
    apt-get install -y --no-install-recommends \
      wine wine32 \
      libodbc2:i386 libodbcinst2:i386 odbc-mariadb:i386 unixodbc \
      mariadb-server mariadb-client \
      php-cli php-mysqli \
      python3 curl ca-certificates tar gzip procps iproute2 && \
    rm -rf /var/lib/apt/lists/* && \
    test -f /usr/lib/i386-linux-gnu/odbc/libmaodbc.so && \
    (test -e /usr/lib/i386-linux-gnu/libodbc.so.2 && \
      ln -sf /usr/lib/i386-linux-gnu/libodbc.so.2 /usr/lib/i386-linux-gnu/libodbc.so.1 && \
      ln -sf /usr/lib/i386-linux-gnu/libodbc.so.2 /usr/lib/i386-linux-gnu/libodbc.so || true)

RUN printf '[MySQL ODBC 5.1 Driver]\nDescription = MariaDB Connector/ODBC 32-bit\nDriver = /usr/lib/i386-linux-gnu/odbc/libmaodbc.so\nUsageCount = 1\n\n[MariaDB]\nDescription = MariaDB ODBC 32-bit\nDriver = /usr/lib/i386-linux-gnu/odbc/libmaodbc.so\nUsageCount = 1\n' > /etc/odbcinst.ini && \
    printf '[hp_game_head]\nDriver = MySQL ODBC 5.1 Driver\nServer = 127.0.0.1\nPort = 3306\nUser = root\nPassword = 123456\nDatabase = hp_game_head\nCharset = utf8\nOption = 67108864\n\n[hp_account_head]\nDriver = MySQL ODBC 5.1 Driver\nServer = 127.0.0.1\nPort = 3306\nUser = root\nPassword = 123456\nDatabase = hp_account_head\nCharset = utf8\nOption = 67108864\n\n[hp_log_head]\nDriver = MySQL ODBC 5.1 Driver\nServer = 127.0.0.1\nPort = 3306\nUser = root\nPassword = 123456\nDatabase = hp_log_head\nCharset = utf8\nOption = 67108864\n\n[hp_gm_head]\nDriver = MySQL ODBC 5.1 Driver\nServer = 127.0.0.1\nPort = 3306\nUser = root\nPassword = 123456\nDatabase = hp_gm_head\nCharset = utf8\nOption = 67108864\n' > /etc/odbc.ini

RUN useradd -m -u 1000 -s /bin/bash user && \
    mkdir -p /app /home/user/TTYXServer /home/user/mysqldata /home/user/logs && \
    chown -R 1000:1000 /app /home/user

WORKDIR /app
COPY start_cloud.sh cloud_proxy.py backup_sync.py mysql_compat.php /app/
RUN sed -i 's/\r$//' /app/start_cloud.sh /app/cloud_proxy.py /app/backup_sync.py /app/mysql_compat.php && \
    chmod +x /app/start_cloud.sh && \
    chown -R 1000:1000 /app /home/user

USER 1000
ENV HOME=/home/user \
    WINEPREFIX=/home/user/.wine \
    WINEARCH=win32 \
    WINEDEBUG=-all \
    WINEDLLOVERRIDES="msvcr100,msvcp100=n,b;mscoree,mshtml="

RUN wineboot --init && wineserver -w || true

EXPOSE 10000
CMD ["/app/start_cloud.sh"]
