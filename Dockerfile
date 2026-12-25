# Use an official Python runtime as a parent image
FROM python:3.11-slim-bookworm

# Environment
ENV TZ=Europe/Lisbon \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Set timezone
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# Install system packages (wkhtmltopdf for imgkit, tzdata for timezone, adb for device control)
RUN apt-get update && \
    apt-get install -y --no-install-recommends wkhtmltopdf tzdata adb git && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# Standalone docker compose v2 binary — used by StackRecovery to force-recreate
# the scanner containers over the host's docker.sock (mounted in prod compose)
ADD https://github.com/docker/compose/releases/download/v2.29.7/docker-compose-linux-x86_64 /usr/local/bin/docker-compose
RUN echo "383ce6698cd5d5bbf958d2c8489ed75094e34a77d340404d9f32c4ae9e12baf0  /usr/local/bin/docker-compose" | sha256sum -c - && \
    chmod +x /usr/local/bin/docker-compose

WORKDIR /app

# Cached pip layer: only invalidated when either requirements file changes.
# Installs dev tooling (pytest, black, vulture) too so make test/make check
# work in every environment, prod included, without an ad hoc pip install.
COPY requirements.txt requirements-dev.txt .
# The base image's pip/setuptools carry known advisories (pip-audit, 2026-09-26).
RUN pip install --upgrade pip setuptools && pip install -r requirements-dev.txt

# Copy the rest of the source (overridden at runtime by the .:/app bind mount)
COPY . /app

# Run the bot
CMD ["python", "main.py"]
