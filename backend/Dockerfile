FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# requirements.txt is a complete lock (every transitive package pinned, with
# hashes). --require-hashes makes pip refuse anything that is not in it or
# does not match, so the image cannot drift from what CI tested.
COPY requirements.txt .
RUN pip install --require-hashes -r requirements.txt

COPY app ./app

# The app needs no write access to its own files; don't run it as root.
RUN useradd --system --uid 10001 --no-create-home jabtracker
USER jabtracker

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/ready', timeout=4).status == 200 else 1)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
