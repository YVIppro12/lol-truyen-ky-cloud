FROM ubuntu:22.04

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
    rm -rf /var/lib/apt/lists/*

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
