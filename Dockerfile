# SPDX-License-Identifier: AGPL-3.0-or-later
# TDBM - TAK Database Manager. Builds on linux/amd64 and linux/arm64 (the base image has both).
ARG BASE=python:3.12-slim-bookworm
FROM ${BASE}

LABEL org.opencontainers.image.title="TDBM" \
      org.opencontainers.image.description="TAK Database Manager: backups, cleanup and maintenance for a TAK Server database" \
      org.opencontainers.image.version="1.0.2" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    TDBM_DATA=/data TDBM_TAK_DIR=/tak

# PostgreSQL client tools 13-17 from the PostgreSQL project's own repository: TDBM uses the pg_dump
# that matches the TAK Server database (an older pg_dump cannot dump a newer server).
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends ca-certificates curl gnupg \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
 && . /etc/os-release \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends postgresql-client-13 postgresql-client-14 postgresql-client-15 postgresql-client-16 postgresql-client-17 \
 && apt-get purge -y -qq curl gnupg && apt-get autoremove -y -qq \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY tdbm ./tdbm
COPY LICENSE ./

# The installer sets the listen address: 127.0.0.1:8098 behind Caddy, or 0.0.0.0:<port> with
# HTTPS (TDBM_TLS=1, certificate in /tls) when there is no Caddy.
CMD ["sh", "-c", "exec gunicorn --no-control-socket --bind ${TDBM_BIND:-127.0.0.1:8098} ${TDBM_TLS:+--certfile /tls/cert.pem --keyfile /tls/key.pem} --workers 1 --threads 8 --timeout 3600 --worker-tmp-dir /dev/shm --access-logfile - 'tdbm.web:create_app()'"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import os,ssl,urllib.request; b=os.environ.get('TDBM_BIND','127.0.0.1:8098').replace('0.0.0.0','127.0.0.1'); s='https' if os.environ.get('TDBM_TLS') else 'http'; urllib.request.urlopen('%s://%s/healthz' % (s, b), timeout=4, context=ssl._create_unverified_context())"
