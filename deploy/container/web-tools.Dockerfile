FROM node:24-alpine3.24@sha256:da569d43a16b0fb87cfd57abdbf55e8bf7175a19683ebca4328bbddb68061a4c AS node
FROM php:8.5.13-fpm-alpine3.24@sha256:51414d5291758fe27f58a64c7e8a078465d32cc7dcef7bda803f5b36019802e0
ARG SYMPHONY_UID=1000

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN --mount=type=secret,id=build-ca \
    if [ -f /run/secrets/build-ca ]; then export SSL_CERT_FILE=/run/secrets/build-ca CURL_CA_BUNDLE=/run/secrets/build-ca; fi; \
    apk add --no-cache bash ca-certificates git libstdc++ patch python3 py3-yaml \
    && apk add --no-cache --virtual .php-build $PHPIZE_DEPS \
    && docker-php-ext-install -j2 pcntl \
    && apk del .php-build \
    && curl -fsSL https://getcomposer.org/download/2.10.3/composer.phar -o /usr/local/bin/composer \
    && echo '7a2d379d5b8ffdaa028580ef26494c36d2feef4b178d3dd1473a4dbc5e17c8d6  /usr/local/bin/composer' | sha256sum -c - \
    && chmod 0555 /usr/local/bin/composer \
    && ln -s /usr/local/bin/node /usr/bin/node \
    && ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && addgroup -g "$SYMPHONY_UID" symphony \
    && adduser -D -u "$SYMPHONY_UID" -G symphony symphony \
    && mkdir -p /opt/symphony-check/source /opt/symphony-check/home \
    && chown -R symphony:symphony /opt/symphony-check \
    && chmod 0700 /opt/symphony-check/source /opt/symphony-check/home

COPY deploy/container/check-restore.cjs deploy/container/prepare-check.cjs deploy/container/web-check.cjs deploy/container/workspace-files.py deploy/azure-marketplace/workspace_policy.py /opt/symphony/
RUN mkdir -p /opt/symphony/marketplace-host \
    && mv /opt/symphony/workspace_policy.py /opt/symphony/marketplace-host/ \
    && chmod 0755 /opt/symphony /opt/symphony/marketplace-host \
    && chmod 0444 /opt/symphony/*.cjs /opt/symphony/*.py /opt/symphony/marketplace-host/*.py
USER symphony
WORKDIR /opt/symphony-check/source
ENTRYPOINT ["/usr/bin/node", "/opt/symphony/web-check.cjs"]
