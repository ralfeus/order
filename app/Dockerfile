FROM python:3.13-slim AS builder
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    pkg-config \
    default-libmysqlclient-dev \
    && rm -rf /var/lib/apt/lists/*
COPY ./requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir 'setuptools<72' gunicorn -r /tmp/requirements.txt

FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    libmariadb3 \
    curl \
    xvfb \
    xauth \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
# Browser and its system dependencies for headed Patchright sessions.
# Branded Google Chrome is only available for amd64 on Linux; fall back
# to Patchright's bundled Chromium on other architectures.
RUN arch="$(dpkg --print-architecture)"; \
    if [ "$arch" = "amd64" ]; then \
        python -m patchright install chrome --with-deps; \
    else \
        python -m patchright install chromium --with-deps; \
    fi \
    && rm -rf /var/lib/apt/lists/*
COPY ./common /app/common
COPY ./app /app/app
COPY ./migrations /app/migrations
COPY ./product_importer /app/product_importer
RUN chmod +x /app/app/entrypoint.sh

EXPOSE 5000

WORKDIR /app
ENTRYPOINT ["/app/app/entrypoint.sh"]
