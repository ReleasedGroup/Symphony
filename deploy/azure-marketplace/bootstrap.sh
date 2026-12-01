#!/usr/bin/env bash
# Executed as root by Azure VM Managed Run Command. Inputs are non-secret JSON.
set -euo pipefail
umask 077
stage='read configuration'
trap 'status=$?; printf "Symphony configure failed during %s (line %s, exit %s).\n" "$stage" "$LINENO" "$status" >&2' ERR
[ -n "${SYMPHONY_CONFIG_B64:-}" ] || exit 2
if [[ ${1:-} != --validate-only ]]; then
  [[ ${EUID} == 0 ]] || exit 2
fi
release_bundle=$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")
stage='decode configuration'
config=$(printf '%s' "$SYMPHONY_CONFIG_B64" | base64 -d)
stage='validate configuration'
jq -e '
  def id: type == "string" and test("^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$");
  def image: type == "string" and test("^[a-z0-9]+([.:-][a-z0-9]+)+(/[a-z0-9]+([._-][a-z0-9]+)*)+@sha256:[a-f0-9]{64}$");
  def secret: type == "string" and test("^https://[a-z0-9-]{3,24}\\.vault\\.azure\\.net/secrets/[A-Za-z0-9-]{1,127}(/[0-9a-fA-F]{32})?$");
  def secretname: ascii_downcase | split("/")[0:5] | join("/");
  def interval($a;$b): type == "number" and . == floor and . >= $a and . <= $b;
  (.tenantId|id) and (.entraClientId|id) and (.entraOperatorGroupId|id) and (.identityClientId|id) and
  (.fqdn|test("^[a-z0-9]([a-z0-9-]{1,61}[a-z0-9])?\\.[a-z0-9]+\\.cloudapp\\.azure\\.com$")) and
  (.githubOwner|test("^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")) and
  (.githubRepo|test("^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")) and
  (.baseBranch|test("^[A-Za-z0-9][A-Za-z0-9/_.-]{0,127}$")) and
  (.labels|type == "array" and length <= 10 and unique == sort and all(.[];test("^[A-Za-z0-9][_A-Za-z0-9 .:-]{0,49}$"))) and
  (.pollSeconds|interval(30;3600)) and (.turnSeconds|interval(60;7200)) and
  (.stallSeconds|interval(30;3600)) and (.stallSeconds <= .turnSeconds) and
  (.maxAgents|interval(1;5)) and
  ((has("maxTurns")|not) or (.maxTurns|interval(1;2147483647))) and
  ((has("workflowInstructions")|not) or (.workflowInstructions|type == "string" and test("\\S"))) and
  ([.symphonyImage,.caddyImage,.oauthImage]|all(.[];image)) and
  ((.updateChannel // "manual") as $c | (["manual","latest","patch"] | index($c)) != null and
    ($c == "manual" or (.symphonyImage | startswith("ghcr.io/releasedgroup/symphony-marketplace@sha256:")))) and
  ((.maintenanceStartUtc // "02:00") | test("^([01][0-9]|2[0-3]):[0-5][0-9]$")) and
  ((.maintenanceDurationMinutes // 120) as $minutes | ([60,120,240,360] | index($minutes)) != null) and
  ([.githubSecret,.oidcSecret]|all(.[];secret)) and
  (if (.codexAuthentication // "apiKey") == "apiKey" then (.codexSecret|secret)
   elif .codexAuthentication == "chatgpt" then ((.codexSecret // "") == "" and (.publisherSecret // "") == "")
   else false end) and
  (if (.dispatchMode == "standalone") then (.leaseSecret == null or .leaseSecret == "")
   elif (has("dispatchMode")|not) or .dispatchMode == "managed" then (.leaseSecret|secret)
   else false end) and
  ((has("githubPublicationMode")|not) or .githubPublicationMode == "vm" or
    (.githubPublicationMode == "external" and (.githubWriteSecret == null or .githubWriteSecret == ""))) and
  ([.githubSecret,.codexSecret,.oidcSecret,.leaseSecret,.publisherSecret]
   | map(select(. != null and . != "")) | all(.[];secret) and
     (map(secretname) | length == (unique|length))) and
  (.githubWriteSecret == null or .githubWriteSecret == "" or
    ((.githubWriteSecret | secret) and ((.githubWriteSecret | secretname) as $writer |
     all(.codexSecret,.oidcSecret,.leaseSecret,.publisherSecret; . == null or . == "" or secretname != $writer))))
' <<<"$config" >/dev/null 2>/dev/null
# GitHub branch checks beyond the UI regex. Reject ambiguous revisions and traversal.
branch=$(jq -r '.baseBranch' <<<"$config")
case "$branch" in */|*//*|*..*|*.lock|*./*|*/.*|*/-*|HEAD|refs/*) echo 'Invalid base branch' >&2; exit 3;; esac
git check-ref-format --branch "$branch" >/dev/null
if [[ ${1:-} == --validate-only ]]; then exit 0; fi
stage='prepare service files'
install -d -m 0700 /etc/symphony-marketplace /var/lib/symphony-marketplace
cd /etc/symphony-marketplace
printf '%s\n' "$config" > config.new
# A replay cannot switch an existing instance's dispatch authority.
if [[ -e config.json ]]; then
  cmp -s config.json config.new || { echo 'Existing instance: use the documented maintenance sequence for changes.' >&2; exit 4; }
else
  install -m 0600 config.new config.json
fi
rm -f config.new
stage='install host helpers from the pinned Symphony image'
install -d -m 0755 /usr/local/lib/symphony-docs
for component in docs_intake.py docs_draft_broker.py docs_service.py docs_isolation.py workspace_policy.py workspace_context.py github_publication.py git_reconciliation.py markdown_drafts.py tool-catalog.json; do
  install -m 0644 "$release_bundle/$component" "/usr/local/lib/symphony-docs/$component.new"
  mv "/usr/local/lib/symphony-docs/$component.new" "/usr/local/lib/symphony-docs/$component"
done
if [[ ! -e tool-catalog.json ]]; then
  install -m 0444 /usr/local/lib/symphony-docs/tool-catalog.json tool-catalog.json
fi
if [[ ! -e generation ]]; then openssl rand -hex 16 > generation; fi
if [[ ! -e oauth-cookie ]]; then openssl rand -base64 32 | tr '+/' '-_' > oauth-cookie; fi

cat > /usr/local/sbin/symphony-marketplace-start <<'RUN'
#!/usr/bin/env bash
set -euo pipefail
umask 077
cd /etc/symphony-marketplace
p() { jq -er "$1" config.json; }
fqdn=$(p .fqdn)
tenant=$(p .tenantId)
client=$(p .entraClientId)
operators=$(p .entraOperatorGroupId)
managed=$(p .identityClientId)
state=/var/lib/symphony-marketplace
install -d -m 0700 "$state/credentials" /run/symphony-credential-gateway
touch /run/symphony-release-upgrade.lock
tmp=$(mktemp -d /run/symphony-marketplace.XXXXXX)
stop_failed_start() {
  result=$?
  rm -rf -- "$tmp"
  if (( result != 0 )); then
    docker stop -t 5 symphony-mp-edge symphony-mp-auth >/dev/null 2>&1 || true
    docker stop -t 60 symphony-mp-engine >/dev/null 2>&1 || true
  fi
}
trap stop_failed_start EXIT
ims=http://169.254.169.254/metadata/identity/oauth2/token
# Block all container forwarding to IMDS before starting a workload. The host still
# requests one short-lived vault token. Containers have no Docker socket or host PID.
iptables -w -S DOCKER-USER >/dev/null
iptables -w -C DOCKER-USER -d 169.254.169.254/32 -j DROP 2>/dev/null ||
  iptables -w -I DOCKER-USER 1 -d 169.254.169.254/32 -j DROP
token=$(curl --noproxy '*' --fail --silent --show-error --max-time 15 -G -H 'Metadata:true' \
  --data-urlencode 'api-version=2018-02-01' --data-urlencode 'resource=https://vault.azure.net' \
  --data-urlencode "client_id=$managed" "$ims" | jq -er '.access_token | select(test("^[A-Za-z0-9._-]+$"))')
secret() {
  local code attempt url uri base field pin active tracker
  uri=$(p "$1")
  field=${1#.}
  base=$(cut -d/ -f1-5 <<< "${uri,,}")
  if [[ $field == githubWriteSecret ]]; then
    tracker=$(p .githubSecret)
    if [[ ${uri,,} == "${tracker,,}" || ${uri,,} == "$(cut -d/ -f1-5 <<< "${tracker,,}")" ]]; then field=githubSecret; fi
  fi
  case "$field" in
    githubSecret|codexSecret|oidcSecret)
      if [[ -f $state/credentials/versions.json ]]; then
        pin=$(jq -r --arg field "$field" '.[$field] // empty' "$state/credentials/versions.json") || return 1
        if [[ -n $pin ]]; then
          [[ ${pin%/*} == "$base" && ${pin##*/} =~ ^[a-f0-9]{32}$ ]] || return 1
          uri=$pin
        fi
      fi ;;
  esac
  url="$uri?api-version=7.4"
  for (( attempt=1; attempt<=18; attempt++ )); do
    if ! code=$(curl --silent --proto '=https' --max-time 10 --output "$tmp/vault-response" \
      --write-out '%{http_code}' --config - "$url" <<EOF
header = "Authorization: Bearer $token"
EOF
    ); then code=000; fi
    case "$code" in
      200) case "$field" in
             githubSecret|codexSecret|oidcSecret)
               active=$(jq -er '.id | ascii_downcase' "$tmp/vault-response") || return 1
               [[ ${active%/*} == "$base" && ${active##*/} =~ ^[a-f0-9]{32}$ ]] || return 1
               [[ ${uri,,} == "$base" || ${uri,,} == "$active" ]] || return 1
               if [[ $1 != .githubWriteSecret ]]; then printf '%s' "$active" > "$tmp/active.$field"; fi ;;
           esac
           jq -er '.value | select(type=="string" and test("^[A-Za-z0-9._~+/=:-]+$"))' "$tmp/vault-response"
           local status=$?; rm -f -- "$tmp/vault-response"; return "$status" ;;
      000|403|429|500|502|503|504) (( attempt < 18 )) && sleep 10 ;;
      *) break ;;
    esac
  done
  echo "Key Vault could not provide $1 (HTTP $code). Check the secret reference and the assigned identity's vault access." >&2
  return 1
}
gh=$(secret .githubSecret)
install -d -m 0700 /run/symphony-markdown
printf '%s' "$gh" > /run/symphony-markdown/github.new
mv /run/symphony-markdown/github.new /run/symphony-markdown/github
oidc=$(secret .oidcSecret)
# Install records written before dispatchMode existed always used managed dispatch.
dispatch_mode=$(p 'if has("dispatchMode") then .dispatchMode else "managed" end')
case "$dispatch_mode" in
  standalone)
    printf '%s\n' 'ManagedLease__Enabled=false' > "$tmp/dispatch.env"
    ;;
  managed)
    lease=$(secret .leaseSecret)
    (( ${#lease} >= 32 )) || { echo 'Lease signing secret must be at least 32 characters.' >&2; exit 5; }
    cat > "$tmp/dispatch.env" <<EOF
ManagedLease__Enabled=true
ManagedLease__InstanceId=$fqdn
ManagedLease__GenerationId=$(cat generation)
ManagedLease__SigningKeyReference=\$MARKETPLACE_LEASE_KEY
MARKETPLACE_LEASE_KEY=$lease
EOF
    unset lease
    ;;
  *) echo 'Unknown Marketplace dispatch mode.' >&2; exit 5 ;;
esac
printf 'Symphony issue dispatch mode: %s\n' "$dispatch_mode"
symphony=$(p .symphonyImage)
oauth=$(p .oauthImage)
caddy=$(p .caddyImage)
for image in "$symphony" "$oauth" "$caddy"; do
  docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image" >/dev/null
done
# The image provisions the pinned CLI. Give both the preflight and the engine
# the same persisted operator config and an immutable installation policy.
codex_home=/home/symphony/.codex
cat > "$tmp/codex-config.toml" <<'CODEX_CONFIG'
model_provider = "marketplace_openai"
approval_policy = "never"
sandbox_mode = "workspace-write"
check_for_update_on_startup = false
web_search = "live"
developer_instructions = "Follow the Worker instructions for the assigned issue. Use symphony_workspace for files, checks, GitHub issues and pull requests, web pages and issue config.toml. Use github_publication_actions for the available fields. Submit each exact change with github_propose and use its GitHub receipt to continue. Reuse its requestKey on retry. External publication returns pending. Use web search for other public sources and report unavailable checks."

[features]
shell_tool = false
unified_exec = false
apply_patch_freeform = false

[mcp_servers.symphony_workspace]
command = "/usr/bin/python3"
args = ["-I", "-B", "/opt/symphony/workspace-mcp.py"]
env_vars = ["SYMPHONY_MARKETPLACE_WORKTREE"]
required = true
startup_timeout_sec = 20
tool_timeout_sec = 290

[sandbox_workspace_write]
network_access = false

[shell_environment_policy]
exclude = ["OPENAI_API_KEY", "GITHUB_TOKEN", "MARKETPLACE_LEASE_KEY"]

# Do not rely on a pre-existing Codex login on the image or attached disk.
# The app-server reads this provider's key directly from its environment.
[model_providers.marketplace_openai]
name = "OpenAI API"
base_url = "https://api.openai.com/v1"
env_key = "OPENAI_API_KEY"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
CODEX_CONFIG
install -m 0644 "$tmp/codex-config.toml" "$state/codex-config.toml"
codex_mount="type=bind,source=$state/codex-config.toml,target=/config/installed-codex.toml,readonly"
# Both setup-symphony.sh and the image use Symphony's installer to render the workflow.
# Only public repository settings cross stdin. Worker instructions are data throughout.
data_mount='type=volume,source=symphony-marketplace-data,target=/var/lib/symphony'
codex_state="type=volume,source=symphony-marketplace-codex,target=$codex_home"
offline=(docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges)
worker_uid=$("${offline[@]}" --entrypoint /usr/bin/id "$symphony" -u)
[[ $worker_uid =~ ^[1-9][0-9]*$ ]] || exit 9
chown "$worker_uid" "$state/updates/preferences"
systemctl start symphony-workspace.socket symphony-context.socket symphony-publication.socket symphony-credentials.socket
chown "$worker_uid" /run/symphony-credentials/rotate.sock
chown "$worker_uid" /run/symphony-workspace/{broker,context,publication}.sock
# Existing sockets may predate the publisher's read-only broker operation.
chgrp symphony-publish /run/symphony-workspace/broker.sock
chmod 0660 /run/symphony-workspace/broker.sock
install -d -m 0700 -o "$worker_uid" "$state/tools"
if [[ ! -f "$state/tools/tool-catalog.json" ]]; then
  install -m 0600 -o "$worker_uid" /etc/symphony-marketplace/tool-catalog.json "$state/tools/tool-catalog.json"
fi
catalog_mount="type=bind,source=$state/tools,target=/config/tools"
worker_mount='type=bind,source=/run/symphony-workspace,target=/run/symphony-workspace,readonly'
jq -c '{githubOwner,githubRepo,baseBranch,labels,pollSeconds,maxAgents,turnSeconds,stallSeconds,maxTurns,workflowInstructions}
  | with_entries(select(.value != null))' config.json |
  "${offline[@]}" -i "$symphony" install --marketplace-workflow > "$tmp/workflow"
install -m 0444 "$tmp/workflow" "$state/installed-WORKFLOW.md"
policy_mount="type=bind,source=$state/installed-WORKFLOW.md,target=/config/installed-WORKFLOW.md,readonly"

"${offline[@]}" --read-only --user 0:0 --cap-add CHOWN --cap-add DAC_OVERRIDE \
  --mount "$data_mount" --mount "$codex_state" --entrypoint /opt/symphony/marketplace-storage.sh \
  "$symphony" --own-volumes
# Exercise the same mounts as the engine under its normal, unprivileged account.
if ! "${offline[@]}" --entrypoint /bin/sh -e "CODEX_HOME=$codex_home" \
  --mount "$data_mount" --mount "$codex_state" --mount "$codex_mount" --mount "$policy_mount" --mount "$worker_mount" --mount "$catalog_mount" "$symphony" \
  -ec '/opt/symphony/marketplace-storage.sh --prepare-instance &&
       test -r "$CODEX_HOME/config.toml" && codex --version && codex app-server --help && codex features list &&
       /opt/symphony/check-codex-worktree.sh /var/lib/symphony/workspaces/worktrees' >/dev/null; then
  echo 'Symphony storage or the isolated Codex workspace check failed. Check the image version, worktree volume and worker service.' >&2
  exit 9
fi
oauth_version=$(docker run --rm --network none "$oauth" --version)
if [[ $oauth_version =~ (^|[[:space:]])v?7\.([0-9]+)\.([0-9]+)($|[[:space:]]) ]]; then
  o_minor=${BASH_REMATCH[2]}; o_patch=${BASH_REMATCH[3]}
  if ! (( 10#$o_minor > 15 || (10#$o_minor == 15 && 10#$o_patch >= 6) )); then
    echo 'OAuth2 Proxy must be v7.15.6 or a later supported v7 release.' >&2
    exit 7
  fi
else
  echo 'Unable to verify the OAuth2 Proxy image version.' >&2
  exit 7
fi
cat > "$state/git-askpass" <<'EOF'
#!/bin/sh
repo="${SYMPHONY_GITHUB_REPO:?}"
case "$1" in
  "Username for 'https://github.com/$repo.git': "*) printf '%s\n' x-access-token ;;
  "Password for 'https://x-access-token@github.com/$repo.git': "*) printf '%s\n' "$GITHUB_TOKEN" ;;
  *) exit 1 ;;
esac
EOF
chmod 0755 "$state/git-askpass"
codex=
if [[ $(p '.codexAuthentication // "apiKey"') == apiKey ]]; then codex=$(secret .codexSecret); fi
install -d -m 0700 /run/symphony-publication
publication_mode=$(p 'if has("githubPublicationMode") then .githubPublicationMode
                      elif (.githubWriteSecret // "") == "" then "external" else "vm" end')
case "$publication_mode" in
  vm)
    if [[ -n $(jq -r '.githubWriteSecret // empty' config.json) ]]; then
      secret .githubWriteSecret > /run/symphony-publication/writer.new
    else
      printf '%s' "$gh" > /run/symphony-publication/writer.new
    fi
    ;;
  external) : > /run/symphony-publication/writer.new ;;
  *) echo 'Unknown GitHub publication mode.' >&2; exit 5 ;;
esac
mv /run/symphony-publication/writer.new /run/symphony-publication/writer
if [[ -n $(jq -r '.publisherSecret // empty' config.json) ]]; then
  install -d -m 0700 /run/symphony-docs-publisher /run/symphony-docs-model
  secret .publisherSecret > /run/symphony-docs-publisher/token.new
  mv /run/symphony-docs-publisher/token.new /run/symphony-docs-publisher/token
  printf '%s' "$codex" > /run/symphony-docs-model/key.new
  mv /run/symphony-docs-model/key.new /run/symphony-docs-model/key
fi
unset token
options_proof=$(openssl rand -hex 32)
printf 'SYMPHONY_OPTIONS_PROOF=%s\n' "$options_proof" > "$tmp/edge.env"
options_hash=$(printf '%s' "$options_proof" | sha256sum | cut -d' ' -f1)
unset options_proof
printf '%s\n' "$options_hash" > /run/symphony-credential-gateway/hash.new
mv -fT /run/symphony-credential-gateway/hash.new /run/symphony-credential-gateway/proof-hash
cat > "$tmp/engine.env" <<EOF
GITHUB_TOKEN=$gh
OPENAI_API_KEY=$codex
CODEX_HOME=$codex_home
MarketplaceReporting__ProofHash=$options_hash
MarketplaceReporting__Origin=https://$fqdn
MarketplaceReporting__InstalledWorkflowPath=/config/installed-WORKFLOW.md
MarketplaceReporting__InstalledCodexPath=/config/installed-codex.toml
MarketplaceReporting__ToolCatalogPath=/config/tools/tool-catalog.json
MarketplaceCredentials__SocketPath=/run/symphony-credentials/rotate.sock
SYMPHONY_HOST_SETTINGS=/var/lib/symphony/config/appsettings.json
SYMPHONY_WORKFLOW_PATH=/var/lib/symphony/config/WORKFLOW.md
Orchestration__InstanceId=$fqdn
SYMPHONY_GITHUB_REPO=$(p .githubOwner)/$(p .githubRepo)
GIT_ASKPASS=/opt/git-askpass
GIT_TERMINAL_PROMPT=0
GIT_CONFIG_COUNT=2
GIT_CONFIG_KEY_0=credential.useHttpPath
GIT_CONFIG_VALUE_0=true
GIT_CONFIG_KEY_1=http.followRedirects
GIT_CONFIG_VALUE_1=false
EOF
if [[ $symphony == ghcr.io/releasedgroup/symphony-marketplace@sha256:* ]]; then
  echo 'MarketplaceUpdates__Directory=/run/symphony-updates' >> "$tmp/engine.env"
fi
cat > "$tmp/oauth.env" <<EOF
OAUTH2_PROXY_CLIENT_SECRET=$oidc
OAUTH2_PROXY_COOKIE_SECRET=$(cat oauth-cookie)
EOF
unset gh codex oidc
# No other workload shares these networks. No host port is published for Symphony or OAuth.
docker network inspect symphony-edge >/dev/null 2>&1 || docker network create --subnet 172.29.111.0/28 symphony-edge >/dev/null
docker network inspect symphony-engine >/dev/null 2>&1 || docker network create symphony-engine >/dev/null
for name in symphony-mp-edge symphony-mp-auth symphony-mp-engine; do
  if docker container inspect "$name" >/dev/null 2>&1; then docker rm -fv "$name" >/dev/null; fi
done
docker run -d --name symphony-mp-engine --network symphony-engine --cap-drop ALL \
  --security-opt no-new-privileges --pids-limit 512 --env-file "$tmp/engine.env" --env-file "$tmp/dispatch.env" \
  --mount "type=bind,source=$state/updates/preferences,target=/run/symphony-updates/preferences" \
  --mount "type=bind,source=$state/updates/public,target=/run/symphony-updates/public,readonly" \
  --mount "type=bind,source=/run/symphony-credentials,target=/run/symphony-credentials,readonly" \
  --mount "$data_mount" --mount "$codex_state" --mount "$codex_mount" --mount "$policy_mount" --mount "$worker_mount" --mount "$catalog_mount" \
  -v "$state/git-askpass":/opt/git-askpass:ro "$symphony" >/dev/null
docker create --name symphony-mp-auth --network symphony-edge --ip 172.29.111.3 \
  --read-only --cap-drop ALL --security-opt no-new-privileges --env-file "$tmp/oauth.env" "$oauth" \
  --provider=oidc --oidc-issuer-url="https://login.microsoftonline.com/$tenant/v2.0" \
  --client-id="$client" --redirect-url="https://$fqdn/oauth2/callback" \
  --http-address=0.0.0.0:4180 --upstream=http://symphony-mp-engine:8080/ \
  --scope='openid profile email' --email-domain='*' --allowed-group="$operators" --oidc-groups-claim=groups --code-challenge-method=S256 \
  --cookie-name=__Host-symphony --cookie-secure=true --cookie-httponly=true --cookie-samesite=lax \
  --cookie-expire=1h --skip-provider-button=true --reverse-proxy=true --trusted-proxy-ip=172.29.111.2/32 \
  --api-route='(?i)^/api/' --skip-jwt-bearer-tokens=true --bearer-token-login-fallback=false \
  --skip-auth-strip-headers=true --pass-access-token=false --pass-authorization-header=false \
  --pass-user-headers=false --pass-basic-auth=false --request-logging=false >/dev/null
docker network connect symphony-engine symphony-mp-auth
docker start symphony-mp-auth >/dev/null
cat > "$state/Caddyfile" <<EOF
$fqdn {
    header {
        Strict-Transport-Security "max-age=31536000"
        X-Content-Type-Options "nosniff"
        X-Frame-Options "DENY"
        Referrer-Policy "same-origin"
    }
    route {
        request_header -X-Symphony-Options-Proof
        @operatorSettings path /api/v1/workflow /api/v1/workflow/validate /api/v1/reporting-options /api/v1/config /api/v1/config/* /api/v1/logs /api/v1/logs/* /api/v1/appearance /api/v1/updates
        request_header @operatorSettings X-Symphony-Options-Proof {env.SYMPHONY_OPTIONS_PROOF}
        @crossOrigin {
            not method GET HEAD OPTIONS
            header Origin *
            not header Origin https://$fqdn
        }
        respond @crossOrigin 403
        @missingOrigin {
            not method GET HEAD OPTIONS
            not header Origin *
            not header Authorization "Bearer *"
        }
        respond @missingOrigin 403
        reverse_proxy symphony-mp-auth:4180 {
            header_up -X-Forwarded-Uri
            header_up -X-Original-Uri
            header_up -X-Auth-Request-Access-Token
            header_up -X-Forwarded-Access-Token
            header_up -X-Forwarded-User
            header_up -X-Forwarded-Email
            header_up -X-Forwarded-Groups
            header_up -X-Auth-Request-User
            header_up -X-Auth-Request-Email
            header_up -X-Auth-Request-Groups
        }
    }
}
EOF
chmod 0644 "$state/Caddyfile"
docker run -d --name symphony-mp-edge --network symphony-edge --ip 172.29.111.2 \
  --env-file "$tmp/edge.env" -p 80:80 -p 443:443 --security-opt no-new-privileges \
  -v "$state/Caddyfile":/etc/caddy/Caddyfile:ro -v symphony-marketplace-caddy:/data "$caddy" >/dev/null
# Verify the local engine and auth boundary, independently of DNS/ACME timing.
# A failed probe leaves ARM failed instead of claiming a usable portal.
ready=0
for i in $(seq 1 36); do
  if docker exec symphony-mp-engine curl -fsS --max-time 3 http://127.0.0.1:8080/api/v1/health >/dev/null 2>&1 &&
     [[ $(curl --noproxy '*' --silent --output /dev/null --max-time 5 --write-out '%{http_code}' \
          --resolve "$fqdn:443:127.0.0.1" "https://$fqdn/api/v1/health") == 401 ]]; then
    ready=1
    break
  fi
  sleep 5
done
if (( ready == 0 )); then
  echo 'Symphony or the protected HTTPS endpoint failed its readiness check.' >&2
  exit 6
fi
# Only immutable version identifiers cross this file. Capture the versions actually loaded by the healthy instance.
jq -n --arg github "$(cat "$tmp/active.githubSecret")" --arg entra "$(cat "$tmp/active.oidcSecret")" \
  --arg openai "$(cat "$tmp/active.codexSecret" 2>/dev/null || true)" \
  '{githubSecret:$github,oidcSecret:$entra} + (if $openai == "" then {} else {codexSecret:$openai} end)' \
  > "$state/credentials/.active.new"
mv -fT "$state/credentials/.active.new" "$state/credentials/active.json"
systemd-notify --ready
rm -rf -- "$tmp"
# Supervise all three containers via systemd, so IMDS protection is rechecked
# on every restart rather than leaving Docker to launch jobs on its own.
while sleep 10; do
  for name in symphony-mp-edge symphony-mp-auth symphony-mp-engine; do
    [[ $(docker inspect --format '{{.State.Running}}' "$name" 2>/dev/null) == true ]] || exit 8
  done
done
RUN
chmod 0700 /usr/local/sbin/symphony-marketplace-start
cat >/etc/systemd/system/symphony-marketplace.service <<'UNIT'
[Unit]
Description=Symphony Marketplace instance
Requires=docker.service symphony-workspace.socket symphony-context.socket symphony-publication.socket symphony-credentials.socket
After=docker.service symphony-workspace.socket symphony-context.socket symphony-publication.socket symphony-credentials.socket network-online.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=3

[Service]
Type=notify
NotifyAccess=all
Restart=on-failure
RestartSec=20
TimeoutStartSec=720
TimeoutStopSec=335
ExecStart=/usr/local/sbin/symphony-marketplace-start
# Stop the edge first, then allow Symfony termination and cleanup before Docker stops.
ExecStop=-/usr/bin/docker stop -t 5 symphony-mp-edge symphony-mp-auth
ExecStop=-/usr/bin/docker stop -t 300 symphony-mp-engine

[Install]
WantedBy=multi-user.target
UNIT
getent passwd symphony-docs >/dev/null || useradd --system --no-create-home --shell /usr/sbin/nologin symphony-docs
cat > /etc/systemd/system/symphony-credentials.socket <<'CREDENTIAL_SOCKET'
[Unit]
Description=Symphony operator credential rotation socket
[Socket]
ListenStream=/run/symphony-credentials/rotate.sock
SocketMode=0600
DirectoryMode=0711
Accept=yes
MaxConnections=8
RemoveOnStop=yes
CREDENTIAL_SOCKET
cat > /etc/systemd/system/symphony-credentials@.service <<'CREDENTIAL_SERVICE'
[Unit]
Description=Handle an authenticated Symphony operator credential request
[Service]
StandardInput=socket
StandardOutput=socket
StandardError=journal
UMask=0077
LimitCORE=0
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/symphony-marketplace/credentials /run/symphony-release-upgrade.lock
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RuntimeMaxSec=75
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/symphony-updates/credential_rotation.py
CREDENTIAL_SERVICE
cat > /etc/systemd/system/symphony-workspace.socket <<'WORKER_SOCKET'
[Unit]
Description=Private Symphony issue workspace broker
[Socket]
ListenStream=/run/symphony-workspace/broker.sock
SocketGroup=symphony-publish
SocketMode=0660
DirectoryMode=0711
Accept=yes
MaxConnections=16
RemoveOnStop=yes
WORKER_SOCKET
cat > /etc/systemd/system/symphony-workspace@.service <<'WORKER_SERVICE'
[Unit]
Description=Isolated Symphony issue workspace operation
[Service]
StandardInput=socket
StandardOutput=socket
StandardError=journal
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_UNIX
RuntimeMaxSec=280
LoadCredential=config:/etc/symphony-marketplace/config.json
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/symphony-docs/workspace_broker.py
WORKER_SERVICE
cat > /etc/systemd/system/symphony-context.socket <<'CONTEXT_SOCKET'
[Unit]
Description=Private Symphony repository and web reads
[Socket]
ListenStream=/run/symphony-workspace/context.sock
SocketMode=0600
DirectoryMode=0711
Accept=yes
MaxConnections=16
RemoveOnStop=yes
CONTEXT_SOCKET
cat > /etc/systemd/system/symphony-context@.service <<'CONTEXT_SERVICE'
[Service]
DynamicUser=yes
StandardInput=socket
StandardOutput=socket
StandardError=journal
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
IPAddressDeny=169.254.169.254
RuntimeMaxSec=60
LoadCredential=config:/etc/symphony-marketplace/config.json
LoadCredential=catalog:/var/lib/symphony-marketplace/tools/tool-catalog.json
LoadCredential=github:/run/symphony-markdown/github
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/symphony-docs/workspace_context.py
CONTEXT_SERVICE
cat > /usr/local/sbin/symphony-github-publication <<'OPERATOR'
#!/bin/sh
exec /usr/bin/python3 -I -B /usr/local/lib/symphony-docs/github_publication.py "$@"
OPERATOR
chmod 0755 /usr/local/sbin/symphony-github-publication
getent group symphony-publish >/dev/null || groupadd --system symphony-publish
getent passwd symphony-publish >/dev/null || useradd --system --gid symphony-publish --no-create-home --shell /usr/sbin/nologin symphony-publish
cat > /etc/systemd/system/symphony-publication.socket <<'PUBLICATION_SOCKET'
[Unit]
Description=Symphony reviewed GitHub actions
[Socket]
ListenStream=/run/symphony-workspace/publication.sock
SocketMode=0600
DirectoryMode=0711
Accept=yes
MaxConnections=16
RemoveOnStop=yes
PUBLICATION_SOCKET
cat > /etc/systemd/system/symphony-publication@.service <<'PUBLICATION_SERVICE'
[Service]
User=symphony-publish
Group=symphony-publish
StateDirectory=symphony-publications
StateDirectoryMode=0700
StandardInput=socket
StandardOutput=socket
StandardError=journal
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
IPAddressDeny=169.254.169.254
RuntimeMaxSec=180
LoadCredential=config:/etc/symphony-marketplace/config.json
LoadCredential=generation:/etc/symphony-marketplace/generation
LoadCredential=catalog:/var/lib/symphony-marketplace/tools/tool-catalog.json
LoadCredential=writer:/run/symphony-publication/writer
LoadCredential=github:/run/symphony-markdown/github
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/symphony-docs/github_publication.py --socket
PUBLICATION_SERVICE
cat > /etc/systemd/system/symphony-docs-isolation.socket <<'DOCS_UNIT'
[Unit]
Description=Private worker socket for the README correction
[Socket]
ListenStream=/run/symphony-docs-isolation/worker.sock
SocketUser=symphony-docs
SocketMode=0600
Accept=yes
MaxConnections=2
RemoveOnStop=yes
DOCS_UNIT
cat > /etc/systemd/system/symphony-docs-isolation@.service <<'DOCS_UNIT'
[Service]
StandardInput=socket
StandardOutput=socket
StandardError=journal
TimeoutStartSec=85
UMask=0077
NoNewPrivileges=yes
LoadCredential=config:/etc/symphony-marketplace/config.json
LoadCredential=model:/run/symphony-docs-model/key
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/symphony-docs/docs_isolation.py
DOCS_UNIT
cat > /etc/systemd/system/symphony-docs.service <<'DOCS_UNIT'
[Unit]
Description=Poll approved README heading corrections
Requires=symphony-docs-isolation.socket
After=symphony-docs-isolation.socket
ConditionPathExists=/etc/symphony-docs-approved-repository
Requisite=symphony-marketplace.service
After=symphony-marketplace.service
PartOf=symphony-docs.timer symphony-marketplace.service
[Service]
Type=oneshot
User=symphony-docs
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
IPAddressDeny=169.254.169.254
LoadCredential=config:/etc/symphony-marketplace/config.json
LoadCredential=publisher:/run/symphony-docs-publisher/token
ExecStart=/usr/bin/python3 -E -s -B /usr/local/lib/symphony-docs/docs_service.py
DOCS_UNIT
cat > /etc/systemd/system/symphony-docs.timer <<'DOCS_UNIT'
[Unit]
Description=Check labelled documentation tasks
[Timer]
OnActiveSec=5s
OnUnitInactiveSec=5min
[Install]
WantedBy=timers.target
DOCS_UNIT
stage='install optional Markdown draft profile'
cat > /etc/systemd/system/symphony-markdown.service <<'PROFILE'
[Unit]
Description=Prepare local issue formatting drafts
Requisite=symphony-marketplace.service
After=symphony-marketplace.service
PartOf=symphony-markdown.timer symphony-marketplace.service
[Service]
Type=oneshot
DynamicUser=yes
StateDirectory=symphony-markdown
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
IPAddressDeny=169.254.169.254
LoadCredential=config:/etc/symphony-marketplace/config.json
LoadCredential=github:/run/symphony-markdown/github
ExecStart=/usr/bin/python3 -I /usr/local/lib/symphony-docs/markdown_drafts.py
PROFILE
cat > /etc/systemd/system/symphony-markdown.timer <<'PROFILE'
[Unit]
Description=Poll approved issues for local formatting drafts
[Timer]
OnActiveSec=5s
OnUnitInactiveSec=5min
[Install]
WantedBy=timers.target
PROFILE
stage='register service'
bash "$release_bundle/workspace-checks.sh" install
bash "$release_bundle/install-updater.sh" bootstrap "$(jq -r '.updateChannel // "manual"' config.json)" \
  "$(jq -r '.maintenanceStartUtc // "02:00"' config.json)" "$(jq -r '.maintenanceDurationMinutes // 120' config.json)"
stage='start service'
systemctl enable --now symphony-marketplace.service >/dev/null || exit 1
systemctl is-active --quiet symphony-marketplace.service || exit 1
