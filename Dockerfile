FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src

COPY . .
ARG SYMPHONY_RELEASE_TAG
RUN dotnet publish src/Symphony.Host/Symphony.Host.csproj -c Release -o /app/publish /p:UseAppHost=false "-p:SymphonyReleaseTag=${SYMPHONY_RELEASE_TAG}"

RUN dotnet publish deploy/azure-marketplace/DocsHeadingWorker -c Release -o /app/docs-worker /p:UseAppHost=false

FROM mcr.microsoft.com/dotnet/aspnet:10.0 AS runtime
ARG CODEX_NPM_VERSION=0.135.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash ca-certificates curl git gh nodejs npm openssh-client \
    && npm install -g @openai/codex@${CODEX_NPM_VERSION} \
    && git --version && gh --version && node --version && npm --version && codex --version \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --home-dir /home/symphony --shell /bin/bash symphony \
    && install -d -m 0700 -o symphony -g symphony /home/symphony/.codex \
    && mkdir -p /config /var/lib/symphony/data /var/lib/symphony/workspaces \
    && chown -R symphony:symphony /config /var/lib/symphony /home/symphony

WORKDIR /app
COPY --from=build /app/publish ./
COPY --from=build /app/docs-worker /opt/symphony-docs-worker/
COPY deploy/container/entrypoint.sh /entrypoint.sh
COPY deploy/container/marketplace-storage.sh deploy/container/check-codex-worktree.sh /opt/symphony/
RUN chmod 0555 /entrypoint.sh /opt/symphony/*.sh \
    && chmod -R a+rX /app /opt/symphony-docs-worker

ENV ASPNETCORE_URLS=http://0.0.0.0:8080
ENV DOTNET_EnableDiagnostics=0
ENV HOME=/home/symphony
ENV Persistence__ConnectionString Data Source=/var/lib/symphony/data/symphony.db;Cache=Shared;Mode=ReadWriteCreate
ENV SYMPHONY_WORKFLOW_PATH=/config/WORKFLOW.md

USER symphony

VOLUME ["/config", "/var/lib/symphony", "/home/symphony/.codex"]

EXPOSE 8080

ENTRYPOINT ["/entrypoint.sh"]
