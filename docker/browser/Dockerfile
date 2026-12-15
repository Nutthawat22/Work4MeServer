# Built by the operator from this directory, never from a submitted project.
FROM node:22-bookworm-slim
RUN --mount=type=cache,target=/var/cache/apt/archives,sharing=locked \
    mv /etc/apt/apt.conf.d/docker-clean /tmp/docker-clean \
    && apt-get -o Acquire::Retries=5 update \
    && apt-get -o Acquire::Retries=5 -o Acquire::http::Timeout=120 install -y --no-install-recommends chromium-headless-shell fonts-liberation \
    && mv /tmp/docker-clean /etc/apt/apt.conf.d/docker-clean \
    && rm -rf /var/lib/apt/lists/*
ENV WORK4ME_CHROMIUM_EXECUTABLE=/usr/bin/chromium-headless-shell
USER node
