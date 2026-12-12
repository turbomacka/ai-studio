# The check image. Agent-written code runs here: read-only root, no network, no credentials,
# all capabilities dropped, and the host user's id. Projects with other toolchains set "check_image"
# in .ai/project.json to an image of their own built FROM this one.
FROM docker.io/library/python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git nodejs npm ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && python -m pip install --no-cache-dir pytest \
 && mkdir -p /work

ENV PYTHONDONTWRITEBYTECODE=1 NO_COLOR=1 CI=1 npm_config_update_notifier=false npm_config_ignore_scripts=true
WORKDIR /work
CMD ["sh"]
