#!/usr/bin/env bash
# Disposable hosted runner only. Use packaged modules and the installer's exact unit definitions.
set -euo pipefail
image=$1
profile=$2
source_dir=deploy/azure-marketplace
test "$(id -u)" = 0
. /etc/os-release
printf 'Hosted OS %s; kernel %s\n' "$VERSION_ID" "$(uname -r)"
# Independent probe; keep the actual worker policy regardless of host support.
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --entrypoint /bin/sh "$image" -ec 'if unshare --user --map-root-user true; then echo user_namespace_available; else echo user_namespace_unavailable; fi'

useradd --system --no-create-home --shell /usr/sbin/nologin symphony-docs
install -d /usr/local/lib/symphony-docs /etc/symphony-marketplace /run/symphony-docs-model
install -m 0644 "$profile"/*.py "$source_dir/test_docs_draft_broker.py" tests/docs-heading-fixture/installed_worker.py /usr/local/lib/symphony-docs/
printf '{"symphonyImage":"ghcr.io/releasedgroup/symphony-marketplace@sha256:%064d"}' 0 | tr 0 a > /etc/symphony-marketplace/config.json
printf 'synthetic-model-only' > /run/symphony-docs-model/key
for unit in symphony-docs-isolation.socket symphony-docs-isolation@.service; do
  awk -v unit="$unit" '$0=="DOCS_UNIT"{emit=0} emit{print} index($0, "/etc/systemd/system/"unit" <<")==1+length("cat > "){emit=1}' "$source_dir/bootstrap.sh" > "/etc/systemd/system/$unit"
  test -s "/etc/systemd/system/$unit"
done
install -d /etc/systemd/system/symphony-docs-isolation@.service.d
printf '[Service]\nExecStart=\nExecStart=/usr/bin/python3 /usr/local/lib/symphony-docs/installed_worker.py %s --socket\n' "$image" > /etc/systemd/system/symphony-docs-isolation@.service.d/ci.conf
systemctl daemon-reload
systemctl start symphony-docs-isolation.socket
if ! sudo -u symphony-docs python3 /usr/local/lib/symphony-docs/installed_worker.py "$image"; then
  journalctl -u 'symphony-docs-isolation@*' --no-pager -n 60
  exit 1
fi
