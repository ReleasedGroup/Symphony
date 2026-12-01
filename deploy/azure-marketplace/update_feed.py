"""Discover and authenticate public Symphony GitHub releases before using their image."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from uuid import uuid4

REPO = "ReleasedGroup/Symphony"
REGISTRY = "ghcr.io/releasedgroup/symphony-marketplace"
API = "https://api.github.com/repos/" + REPO
DOWNLOAD = "https://github.com/" + REPO + "/releases/download/"
WORKFLOW = "https://github.com/" + REPO + "/.github/workflows/release-packages.yml"
ISSUER = "https://token.actions.githubusercontent.com"
MANIFEST = "symphony-update.json"
SIGNATURE = "symphony-update.sigstore.json"
COSIGN_VERSION = "v3.1.6"
COSIGN_SHA256 = "318a99ade4156a0c4113aa983b46c0a0830fa7896a096c63121ee47b610a94c6"
STABLE = re.compile(r"[vV]?(\d+)\.(\d+)\.(\d+)", re.ASCII)
DIGEST = re.compile(r"[0-9a-f]{64}")
LIMIT = 1024 * 1024


class PendingPromotion(RuntimeError):
    """GitHub has published the release, but its signed update assets are still missing."""


def version(tag):
    match = STABLE.fullmatch(tag) if isinstance(tag, str) and len(tag) <= 128 else None
    if not match:
        raise ValueError("Expected a stable Symphony release with a major, minor and patch number.")
    return tuple(map(int, match.groups()))


def open_url(url, timeout, accept):
    headers = {"User-Agent": "Symphony-Marketplace-Updater", "Accept": accept}
    try:
        return urlopen(Request(url, headers=headers), timeout=timeout)
    except HTTPError as error:
        if error.code != 618 or not url.startswith("https://github.com/"):
            raise
        error.close()
        # GitHub's cached release redirect has expired. Keep the asset path and request a fresh redirect.
        return urlopen(Request(url + "?retry=" + uuid4().hex, headers=headers), timeout=timeout)


def fetch(url, limit=LIMIT):
    with open_url(url, 25, "application/json") as response:
        content = response.read(limit + 1)
    if len(content) > limit:
        raise ValueError("The release response exceeded its size limit.")
    return content


def published(row):
    tag = row.get("tag_name")
    return not row.get("draft", True) and not row.get("prerelease", True) and isinstance(tag, str) and STABLE.fullmatch(tag)


def discover(installed, channel, get=fetch):
    current = version(installed)
    if channel != "patch":
        row = json.loads(get(API + "/releases/latest"))
        return row["tag_name"] if published(row) and version(row["tag_name"]) > current else None

    # Tags are smaller than asset-heavy release lists. Scan every page because GitHub orders
    # tags by commit date and Symphony has published multiple spellings of the same version line.
    eligible = set()
    page = 1
    while True:
        rows = json.loads(get(f"{API}/tags?per_page=100&page={page}"))
        for row in rows:
            tag = row["name"]
            if len(tag) <= 128 and STABLE.fullmatch(tag):
                candidate = version(tag)
                if candidate[:2] == current[:2] and candidate > current:
                    eligible.add(tag)
        if len(rows) < 100:
            break
        page += 1
    for tag in sorted(eligible, key=lambda tag: (version(tag), tag), reverse=True):
        try:
            row = json.loads(get(API + "/releases/tags/" + tag))
        except HTTPError as error:
            if error.code == 404:
                continue
            raise
        if published(row) and row["tag_name"] == tag:
            return tag
    return None


def validate_manifest(data, tag):
    version(tag)
    image = data.get("image", "")
    files = data.get("hostFiles")
    if (data.get("schema") != 1 or data.get("version") != tag
            or not re.fullmatch(re.escape(REGISTRY) + r"@sha256:[0-9a-f]{64}", image)
            or not re.fullmatch(r"[0-9a-f]{40}", data.get("revision", ""))):
        raise ValueError("The signed manifest does not describe the requested Symphony image.")
    if not isinstance(files, dict) or "bootstrap.sh" not in files or not 1 <= len(files) <= 128:
        raise ValueError("The release has no valid host file manifest.")
    for name, digest in files.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name) or not DIGEST.fullmatch(digest):
            raise ValueError("Invalid host file entry in the signed release.")
    return data


def verifier(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / ("cosign-" + COSIGN_VERSION)
    if binary.exists():
        with binary.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() == COSIGN_SHA256:
                return binary
    url = f"https://github.com/sigstore/cosign/releases/download/{COSIGN_VERSION}/cosign-linux-amd64"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        path = Path(tmp.name)
    try:
        digest = hashlib.sha256()
        total = 0
        with open_url(url, 60, "application/octet-stream") as response, path.open("wb") as out:
            while chunk := response.read(LIMIT):
                total += len(chunk)
                if total > 200 * LIMIT:
                    raise ValueError("Signature verifier exceeded its size limit.")
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != COSIGN_SHA256:
            raise ValueError("Signature verifier checksum did not match the pinned distribution.")
        path.chmod(0o755)
        os.replace(path, binary)
    finally:
        path.unlink(missing_ok=True)
    return binary


def authenticate(tag, directory):
    version(tag)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        manifest, bundle = (Path(tmp) / name for name in (MANIFEST, SIGNATURE))
        for path in (manifest, bundle):
            try:
                path.write_bytes(fetch(DOWNLOAD + tag + "/" + path.name))
            except HTTPError as error:
                if error.code == 404:
                    raise PendingPromotion(f"Waiting for GitHub release {tag} to publish its signed update files.") from error
                raise
        verify_signature(verifier(directory), tag, manifest, bundle)
        return validate_manifest(json.loads(manifest.read_bytes()), tag)


def verify_signature(binary, tag, manifest, bundle):
    version(tag)
    verify = [str(binary), "verify-blob", "--bundle", str(bundle),
              "--certificate-identity", WORKFLOW + "@refs/tags/" + tag,
              "--certificate-oidc-issuer", ISSUER, str(manifest)]
    result = subprocess.run(verify, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
    if result.returncode:
        raise ValueError("Release signature did not verify against Symphony's tagged GitHub release workflow.")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Install the pinned Sigstore verifier for this release workflow.")
    parser.add_argument("directory", type=Path)
    print(verifier(parser.parse_args().directory))
