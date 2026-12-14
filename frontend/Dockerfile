FROM node:22-alpine AS build
# INSECURE_BUILD=1 skips TLS certificate checks for npm downloads only (for networks or
# antivirus that re-sign HTTPS). Packages are still checked against the integrity hashes in
# package-lock.json.
ARG INSECURE_BUILD=0
WORKDIR /app
COPY package.json package-lock.json ./
RUN if [ "$INSECURE_BUILD" = "1" ]; then \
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
