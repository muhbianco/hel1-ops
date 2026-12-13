# Relay da WuzAPI da POC: stdlib só, um arquivo. Build na hel1 com build.sh <sha12>.
FROM python:3.12-slim-bookworm

RUN useradd --system --uid 10001 --no-create-home relay
WORKDIR /app
COPY relay.py /app/relay.py

USER 10001
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8080

# Sem curl na slim: o próprio Python faz o health.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python", "-I", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"]

ENTRYPOINT ["python", "-I", "/app/relay.py"]
