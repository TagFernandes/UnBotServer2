# syntax=docker/dockerfile:1
# Versão exata da base (python:3.12-slim de 23/12/2026); trocar o digest de propósito, para atualizar.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=America/Sao_Paulo
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore --require-hashes -r requirements.lock
COPY *.py config.txt ./
COPY static ./static
COPY templates ./templates
# /data é o volume; criado aqui para o volume novo nascer com o dono certo.
RUN useradd --system --uid 10001 --no-create-home app && install -d -o app -g app /data

FROM base AS test
COPY testes ./testes
USER app
CMD ["python", "testes/rodar_todos.py"]

FROM base AS production
ENV DATA_DIR=/data LOG_CONSOLE_JSON=true GUNICORN_ACCESSLOG=
# O que a VPS usa para trocar de versão; ela tira daqui, sem precisar do repositório.
COPY compose.yaml ops/vps.sh /deploy/
COPY ops/vps.mk /deploy/Makefile
USER app
EXPOSE 5000
# No fim: muda a cada commit e, declarado antes, invalidaria o cache das camadas acima.
ARG BUILD_REVISION=unknown
LABEL org.opencontainers.image.revision=$BUILD_REVISION
CMD ["gunicorn", "-c", "gunicorn.conf.py", "app:app"]
