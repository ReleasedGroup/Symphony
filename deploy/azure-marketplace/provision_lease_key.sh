#!/usr/bin/env bash
# Executed by Azure Deployment Scripts using a dedicated, secret-scoped identity.
set +x
set -euo pipefail
umask 077
vault="${SYMPHONY_LEASE_VAULT:?}"
[[ "$vault" =~ ^[a-z0-9]{3,24}$ ]] || exit 2
name=generated-lease-signing-key

# Query only this object. CLI emits a state label; no value leaves the process.
for attempt in {1..30}; do
    if state=$(az keyvault secret show --vault-name "$vault" --name "$name" \
        --query "attributes.enabled && ((value == 'pending' && 'pending') || (length(value) == \`64\` && 'ready'))" \
        --output tsv --only-show-errors 2>/dev/null); then
        case "$state" in
            ready) exit 0 ;;
            pending) break ;;
            *) echo 'Lease secret is disabled or invalid.' >&2; exit 4 ;;
        esac
    fi
    if (( attempt == 30 )); then
        echo 'Unable to read the designated lease secret.' >&2
        exit 3
    fi
    sleep 20
done

file=$(mktemp)
trap 'rm -f -- "$file"' EXIT
openssl rand -hex 32 | tr -d '\n' > "$file"
if ! az keyvault secret set --vault-name "$vault" --name "$name" --file "$file" \
    --output none --only-show-errors >/dev/null 2>&1; then
    echo 'Unable to save the generated managed lease key in Key Vault.' >&2
    exit 5
fi
