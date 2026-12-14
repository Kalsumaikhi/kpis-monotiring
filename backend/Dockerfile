FROM python:3.12-slim
# uv comes from its official image, so the build needs no pip download for it.
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
# INSECURE_BUILD=1 skips TLS certificate checks for build downloads only (for networks or
# antivirus that re-sign HTTPS). Python packages are still checked against the hashes in
# uv.lock, so a tampered package fails the build. The running app is not affected.
ARG INSECURE_BUILD=0
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --extra browser --no-emit-project -o /tmp/requirements.txt \
 && if [ "$INSECURE_BUILD" = "1" ]; then \
      echo "WARNING: INSECURE_BUILD=1, TLS certificate checks are off for this build"; \
      export UV_INSECURE_HOST="pypi.org files.pythonhosted.org" NODE_TLS_REJECT_UNAUTHORIZED=0; \
    fi \
 && uv pip install --system --no-cache --require-hashes -r /tmp/requirements.txt \
 && playwright install --with-deps chromium \
 && rm /tmp/requirements.txt
COPY . .
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
