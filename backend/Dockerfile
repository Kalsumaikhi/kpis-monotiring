FROM python:3.12-slim
# uv comes from its official image, so the build needs no pip download for it.
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv

# Extra root certificates from ./certs (an antivirus or company proxy that re-signs HTTPS).
# They join the system bundle, which Python (httpx, Claude, uv), Node and Chromium all use.
COPY --from=certs . /tmp/extra-certs/
RUN set -e; n=0; \
    for f in /tmp/extra-certs/*.cer /tmp/extra-certs/*.crt /tmp/extra-certs/*.pem; do \
      [ -f "$f" ] || continue; \
      if ! grep -q "BEGIN CERTIFICATE" "$f"; then \
        echo "ERROR: $f is not a Base-64 (PEM) certificate. Export it again as 'Base-64 encoded X.509 (.CER)'."; \
        exit 1; \
      fi; \
      sed 's/\r$//' "$f" > "/usr/local/share/ca-certificates/extra-$n.crt"; \
      n=$((n+1)); \
    done; \
    update-ca-certificates; \
    if [ "$n" -gt 0 ]; then \
      apt-get update && apt-get install -y --no-install-recommends libnss3-tools \
      && rm -rf /var/lib/apt/lists/* \
      && mkdir -p /root/.pki/nssdb && certutil -d sql:/root/.pki/nssdb -N --empty-password \
      && for c in /usr/local/share/ca-certificates/extra-*.crt; do \
           certutil -d sql:/root/.pki/nssdb -A -t "C,," -n "$(basename "$c")" -i "$c"; \
         done; \
      echo "Trusting $n extra certificate file(s)"; \
    fi; \
    rm -rf /tmp/extra-certs
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt

# INSECURE_BUILD=1 skips TLS certificate checks for build downloads only (prefer ./certs).
# Python packages are still checked against the hashes in uv.lock, so a tampered package
# fails the build. The running app is not affected.
ARG INSECURE_BUILD=0
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Separate steps, so a failure names the step that broke.
RUN uv export --frozen --no-dev --extra browser --no-emit-project -o /tmp/requirements.txt
RUN if [ "$INSECURE_BUILD" = "1" ]; then \
      echo "WARNING: INSECURE_BUILD=1, TLS certificate checks are off for this download"; \
      export UV_INSECURE_HOST="pypi.org files.pythonhosted.org"; \
    fi \
 && uv pip install --system --no-cache --require-hashes -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt
# Playwright's bundled Node needs libatomic1, which the slim image lacks.
RUN if [ "$INSECURE_BUILD" = "1" ]; then \
      echo "WARNING: INSECURE_BUILD=1, TLS certificate checks are off for this download"; \
      export NODE_TLS_REJECT_UNAUTHORIZED=0; \
    fi \
 && apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 \
 && rm -rf /var/lib/apt/lists/* \
 && playwright install --with-deps chromium
COPY . .
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
