FROM node:22-alpine AS build
# Extra root certificates from ./certs (an antivirus or company proxy that re-signs HTTPS).
COPY --from=certs . /tmp/extra-certs/
RUN set -e; : > /tmp/extra-ca.pem; \
    for f in /tmp/extra-certs/*.cer /tmp/extra-certs/*.crt /tmp/extra-certs/*.pem; do \
      [ -f "$f" ] || continue; \
      grep -q "BEGIN CERTIFICATE" "$f" || { echo "ERROR: $f is not a Base-64 (PEM) certificate"; exit 1; }; \
      sed 's/\r$//' "$f" >> /tmp/extra-ca.pem; \
    done; \
    rm -rf /tmp/extra-certs
# INSECURE_BUILD=1 skips TLS certificate checks for npm downloads only (prefer ./certs).
# Packages are still checked against the integrity hashes in package-lock.json.
ARG INSECURE_BUILD=0
WORKDIR /app
COPY package.json package-lock.json ./
RUN if [ -s /tmp/extra-ca.pem ]; then export NODE_EXTRA_CA_CERTS=/tmp/extra-ca.pem; fi \
 && if [ "$INSECURE_BUILD" = "1" ]; then \
      echo "WARNING: INSECURE_BUILD=1, TLS certificate checks are off for npm"; \
      npm config set strict-ssl false; \
    fi \
 && npm ci
COPY . .
RUN npm run build

FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
