FROM python:3.12-slim
# Install Debian's security fixes now, instead of waiting for the official image to be rebuilt.
# The dependency scan (.github/workflows/dependency-scan.yml) checks the result.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
# Every package at an exact version (requirements-lock.txt), installed exactly as listed and
# nothing else (--no-deps), then checked (card M5-03). The UI itself isn't installed: it runs
# from this folder, so pip never resolves anything here. tests/test_lock.py checks the lock
# agrees with pyproject.toml.
COPY requirements-lock.txt .
RUN pip install --no-cache-dir --no-deps -r requirements-lock.txt \
    && pip check

COPY . .
EXPOSE 8501
CMD ["streamlit", "run", "app.py", "--server.address=0.0.0.0", "--server.port=8501"]
