"""Construct promotion assets from the exact Marketplace ZIP and published image."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import zipfile

from update_feed import MANIFEST, validate_manifest
from package import HOST_COMPONENTS, ROOT


def build(archive, tag, revision, image, out):
    with zipfile.ZipFile(archive) as package:
        template = json.loads(package.read("mainTemplate.json"))
    if template["parameters"]["symphonyImage"]["defaultValue"] != image:
        raise ValueError("The submitted Marketplace package and release image differ.")
    encoded = template["variables"]["hostManifest"]
    lines = base64.b64decode(encoded, validate=True).decode("ascii").splitlines()
    hashes = {}
    for line in lines:
        digest, name = line.split("  ")
        if name in hashes:
            raise ValueError("Duplicate host file.")
        hashes[name] = digest
    expected = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in HOST_COMPONENTS}
    if hashes != expected:
        raise ValueError("The Marketplace ZIP host files differ from the tagged release source.")
    manifest = validate_manifest({"schema": 1, "version": tag, "revision": revision,
                                  "image": image, "hostFiles": hashes}, tag)
    out.mkdir(parents=True, exist_ok=True)
    (out / MANIFEST).write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    enrollment = Path(__file__).with_name("enroll-updates.sh.in").read_text()
    (out / "symphony-enroll-updates.sh").write_text(enrollment.replace("@@VERSION@@", tag)
                                                   .replace("@@IMAGE@@", image).replace("@@FILES@@", encoded))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("tag")
    parser.add_argument("revision")
    parser.add_argument("image")
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    build(args.archive, args.tag, args.revision, args.image, args.out)
