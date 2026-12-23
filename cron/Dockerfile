# syntax=docker/dockerfile:1
# Local builds use scholar-base:latest; Bake supplies the shared base target.
# Cron runs as root; scripts/cron_job.py runs each scheduled command as app_user.
ARG BASE_IMAGE=scholar-base:latest
FROM ${BASE_IMAGE}

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        cron \
    && rm -rf /var/lib/apt/lists/*

COPY --chown=app_user:app_user . .

# Root-owned copies: code that root runs must not be writable by app_user.
COPY --chmod=0755 scripts/cron_job.py /usr/local/lib/scholar/cron_job.py
COPY --chmod=0644 scripts/scholar.cron /etc/cron.d/scholar_cron

CMD ["/usr/sbin/cron", "-f"]
