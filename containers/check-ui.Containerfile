# Optional UI check image with Node.js, Playwright and Chromium preinstalled.
# Build with:
#   podman build -t localhost/aistudio-check-ui:0.1 -f containers/check-ui.Containerfile containers
# Then set "check_image": "localhost/aistudio-check-ui:0.1" and "product_check": {"ui": {...}} in .ai/project.json.
FROM docker.io/library/python:3.12-slim

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers \
    NODE_PATH=/opt/playwright/node_modules

RUN apt-get update \
 && apt-get install -y --no-install-recommends git nodejs npm ca-certificates \
 && python -m pip install --no-cache-dir pytest \
 && mkdir -p /opt/playwright /opt/playwright-browsers /work \
 && cd /opt/playwright \
 && npm init -y >/dev/null 2>&1 \
 && npm install --no-audit --no-fund playwright \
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
