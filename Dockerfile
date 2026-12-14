FROM mcr.microsoft.com/dotnet/sdk:10.0 AS sdk
FROM node:24-bookworm-slim AS node

FROM sdk AS build
WORKDIR /src

COPY . .
ARG SYMPHONY_RELEASE_TAG
RUN dotnet publish src/Symphony.Host/Symphony.Host.csproj -c Release -o /app/publish /p:UseAppHost=false "-p:SymphonyReleaseTag=${SYMPHONY_RELEASE_TAG}"

RUN dotnet publish deploy/azure-marketplace/DocsHeadingWorker -c Release -o /app/docs-worker /p:UseAppHost=false

FROM sdk AS runtime
ARG CODEX_NPM_VERSION=0.177.4
# The hosted task bridge still needs the legacy list/status/diff commands.
ARG CODEX_CLOUD_NPM_VERSION=0.172.0
ARG PLAYWRIGHT_VERSION=1.65.1
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/symphony-playwright/browsers

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s /usr/local/bin/node /usr/bin/node \
    && ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# Use Ubuntu's signed Azure mirror when the default archive cannot serve the SDK's package indexes.
RUN set -e; \
    if ! apt-get -o APT::Update::Error-Mode=any update; then \
        sed -i -E 's#https?://(archive|security)\.ubuntu\.com/ubuntu#https://azure.archive.ubuntu.com/ubuntu#g' /etc/apt/sources.list.d/ubuntu.sources; \
        apt-get -o APT::Update::Error-Mode=any update; \
    fi; \
    apt-get install -y --no-install-recommends bash bubblewrap ca-certificates curl git gh openssh-client python3 \
    && npm install -g @openai/codex@${CODEX_NPM_VERSION} \
    && npm install --prefix /opt/symphony-cloud-cli @openai/codex@${CODEX_CLOUD_NPM_VERSION} \
    && git --version && gh --version && node --version && npm --version && codex --version \
    && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    npm install --prefix /opt/symphony-playwright --no-audit --no-fund "@playwright/test@${PLAYWRIGHT_VERSION}"; \
    cli=/opt/symphony-playwright/node_modules/.bin/playwright; \
    "$cli" install --with-deps chromium firefox webkit; \
    if [ "$(dpkg --print-architecture)" = amd64 ]; then "$cli" install chrome msedge; fi; \
    rm -rf /var/lib/apt/lists/* /root/.npm

RUN useradd --create-home --home-dir /home/symphony --shell /bin/bash symphony \
    && install -d -m 0700 -o symphony -g symphony /home/symphony/.codex /opt/symphony-check/source /opt/symphony-check/home \
    && mkdir -p /config /var/lib/symphony/data /var/lib/symphony/workspaces \
    && chown -R symphony:symphony /config /var/lib/symphony /home/symphony

WORKDIR /app
COPY --from=build /app/publish ./
COPY --from=build /app/docs-worker /opt/symphony-docs-worker/
COPY deploy/container/entrypoint.sh /entrypoint.sh
COPY deploy/container/marketplace-appsettings.json deploy/container/marketplace-storage.sh deploy/container/check-codex-worktree.sh deploy/container/marketplace-codex /opt/symphony/
COPY deploy/container/dotnet-check.cjs deploy/container/playwright-check.cjs deploy/container/check-restore.cjs deploy/container/prepare-check.cjs deploy/container/cloud_tasks.py deploy/container/workspace-files.py deploy/container/workspace_config.py deploy/container/workspace-mcp.py deploy/container/check-workspace-tools.py /opt/symphony/
COPY deploy/azure-marketplace/workspace-checks.sh deploy/azure-marketplace/bootstrap.sh deploy/azure-marketplace/docs_*.py deploy/azure-marketplace/markdown_drafts.py deploy/azure-marketplace/workspace_broker.py deploy/azure-marketplace/workspace_policy.py deploy/azure-marketplace/workspace_context.py deploy/azure-marketplace/github_publication.py deploy/azure-marketplace/git_reconciliation.py deploy/azure-marketplace/tool-catalog.json /opt/symphony/marketplace-host/
COPY deploy/azure-marketplace/install-updater.sh deploy/azure-marketplace/marketplace_update.py deploy/azure-marketplace/credential_*.py deploy/azure-marketplace/update_*.py /opt/symphony/marketplace-host/
RUN chmod 0555 /entrypoint.sh /opt/symphony/*.sh /opt/symphony/marketplace-codex \
    && chmod 0444 /opt/symphony/*.py /opt/symphony/*.cjs /opt/symphony/marketplace-appsettings.json \
    && chmod 0444 /opt/symphony/marketplace-host/* \
    && chmod -R a+rX /app /opt/symphony-docs-worker

ENV ASPNETCORE_URLS=http://0.0.0.0:8080
ENV DOTNET_EnableDiagnostics=0
ENV HOME=/home/symphony
ENV Persistence__ConnectionString Data Source=/var/lib/symphony/data/symphony.db;Cache=Private;Mode=ReadWriteCreate
ENV SYMPHONY_WORKFLOW_PATH=/config/WORKFLOW.md

USER symphony

VOLUME ["/config", "/var/lib/symphony", "/home/symphony/.codex"]

EXPOSE 8080

ENTRYPOINT ["/entrypoint.sh"]
