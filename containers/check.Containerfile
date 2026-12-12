# The check image. Agent-written code runs here: read-only root, no network, no credentials,
# all capabilities dropped, and the host user's id. Projects with other toolchains set "check_image"
# in .ai/project.json to an image of their own built FROM this one.
FROM docker.io/library/node:22-slim AS node22
FROM docker.io/library/python:3.12-slim

COPY --from=node22 /usr/local/bin/node /usr/local/bin/node
COPY --from=node22 /usr/local/lib/node_modules /usr/local/lib/node_modules

RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && python -m pip install --no-cache-dir pytest \
 && mkdir -p /work

ENV PYTHONDONTWRITEBYTECODE=1 NO_COLOR=1 CI=1 npm_config_update_notifier=false npm_config_ignore_scripts=true
WORKDIR /work
CMD ["sh"]
