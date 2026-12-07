# ── Build ────────────────────────────────────────────────────────────────────
FROM node:22-slim AS build

WORKDIR /app

# Dependency layer first: the lockfile is the contract, so `npm ci` either
# reproduces it exactly or fails.
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY . .
RUN npm run build

# ── Serve ────────────────────────────────────────────────────────────────────
FROM nginx:1.27-alpine

COPY docker-entrypoint.d/40-runtime-config.envsh /docker-entrypoint.d/40-runtime-config.envsh
COPY nginx.conf /etc/nginx/nginx.conf.template
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD wget --spider -q http://127.0.0.1:80/ || exit 1

# The template is rendered by the entrypoint hook above, then this CMD starts
# nginx. CMD's first argument must stay `nginx` (or `nginx-debug`): the image
# entrypoint only runs its /docker-entrypoint.d hooks in that case.
CMD ["nginx", "-g", "daemon off;"]
