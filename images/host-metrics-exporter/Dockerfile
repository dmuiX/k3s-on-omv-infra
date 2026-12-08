FROM docker.io/library/python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

RUN apt-get update \
    && apt-get install -y --no-install-recommends smartmontools \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 exporter \
    && useradd --uid 1000 --gid 1000 --home-dir /app --shell /usr/sbin/nologin exporter

WORKDIR /app
COPY --chown=1000:1000 exporter.py /app/exporter.py

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=9634

USER 1000:1000
EXPOSE 9634

ENTRYPOINT ["python3", "-u", "/app/exporter.py"]
