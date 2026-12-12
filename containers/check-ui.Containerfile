# Optional UI check image with Node.js 22 LTS, Python 3.12, and pinned Node + Python Playwright sharing one Chromium.
# Build with:
#   podman build -t localhost/aistudio-check-ui:0.1 -f containers/check-ui.Containerfile containers
# Then set "check_image": "localhost/aistudio-check-ui:0.1" and "product_check": {"ui": {...}} in .ai/project.json.
FROM docker.io/library/node:22-slim AS node22
FROM docker.io/library/python:3.12-slim

ARG PLAYWRIGHT_VERSION=1.66.0

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers \
    NODE_PATH=/opt/playwright/node_modules

COPY --from=node22 /usr/local/bin/node /usr/local/bin/node
COPY --from=node22 /usr/local/lib/node_modules /usr/local/lib/node_modules

RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && python -m pip install --no-cache-dir pytest "playwright==${PLAYWRIGHT_VERSION}" \
 && mkdir -p /opt/playwright /opt/playwright-browsers /work \
 && cd /opt/playwright \
 && npm init -y >/dev/null 2>&1 \
 && npm install --no-audit --no-fund "playwright@${PLAYWRIGHT_VERSION}" \
 && npx playwright install --with-deps chromium \
 && chmod -R a+rX /opt/playwright /opt/playwright-browsers \
 && rm -rf /var/lib/apt/lists/* /root/.npm /tmp/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    NO_COLOR=1 \
    CI=1 \
    npm_config_update_notifier=false \
    npm_config_ignore_scripts=true

WORKDIR /work
CMD ["sh"]
