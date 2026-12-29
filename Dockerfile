# Multi-stage Docker build for agency-audit
# Stage 1: builder — installs Python deps + packages the project, then discarded
FROM python:3.15-slim AS builder

WORKDIR /build

# Install build tools: selectolax 0.4 has no pre-built wheel for
# Python 3.15 and needs compilation from source (its 1.0 removes the
# Modest parser, selectolax.parser.HTMLParser, that the audits use).
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy project files needed for installation
COPY pyproject.toml ./
COPY requirements.txt ./
COPY src/ ./src/

# Create a virtualenv and install the project with pinned dependencies.
# Install hatchling first so we can use --no-build-isolation, avoiding
# pip creating a separate build venv that may fail on slim base images.
# Use explicit /opt/venv/bin/pip paths so packages land in the venv
# (not system Python) and the venv has pip available for CI steps.
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir hatchling editables \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt \
    && /opt/venv/bin/pip install --no-cache-dir --no-build-isolation .

# Stage 2: minimal runtime image
FROM python:3.15-slim

# Create non-root app user
RUN groupadd --system app && useradd --system --gid app --create-home app

# Copy virtualenv from builder (includes agency-audit + all deps)
COPY --from=builder /opt/venv /opt/venv

# Install curl for healthcheck and Playwright browsers with system deps.
# playwright install-deps auto-detects the OS and installs all required
# Chromium libraries via apt-get, then we install Chromium itself.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && /opt/venv/bin/playwright install-deps chromium \
    && /opt/venv/bin/playwright install chromium \
    && chown -R app:app /opt/playwright-browsers \
    && rm -rf /var/lib/apt/lists/*

# Set up environment
ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1

# Create app directory.  Ownership is set to app so the non-root user can
# write pytest output files (.coverage, junit.xml, coverage.xml).
# Scoring config ships inside the installed package and does not need a
# separate COPY.
WORKDIR /app
COPY --from=builder --chown=app:app /build/pyproject.toml /app/pyproject.toml
RUN chown app:app /app

# Switch to non-root user
USER app

# DuckDB extensions for the Overture Maps reads (agency_audit.cities): httpfs
# reads S3, spatial tests points against locality polygons.  Installed into the
# app user's extension directory (~/.duckdb/extensions), so a run downloads none.
RUN python -c "import duckdb; duckdb.connect().execute('INSTALL httpfs; INSTALL spatial')"

# Default command: start the web dashboard
CMD ["agency-audit", "serve", "--host", "0.0.0.0", "--port", "8000"]
