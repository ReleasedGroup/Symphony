"""Write the MSBuild version fields for a GitHub and OCI release tag."""

import re
import sys


def main(tag):
    match = re.fullmatch(r"[vV]?([0-9]+\.[0-9]+\.[0-9]+)(?:-([0-9A-Za-z.-]+))?", tag)
    if not match or len(tag) > 128:
        sys.exit("Invalid release tag. Use v1.2.3, V1.2.3 or 1.2.3, with an optional "
                 "prerelease such as -rc.1 and at most 128 characters.")

    print(f"version={tag.lstrip('vV')}")
    print(f"version_prefix={match[1]}")
    print(f"version_suffix={match[2] or ''}")


if __name__ == "__main__":
    main(sys.argv[1])
