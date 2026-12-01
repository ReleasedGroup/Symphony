"""One credential-free file operation on the issue directory mounted at /work."""
import base64
import fcntl
import codecs
import json
import os
import secrets
from pathlib import Path
import sys

bundle = Path(__file__).resolve().parent / "marketplace-host"
sys.path.insert(0, str(bundle if bundle.is_dir() else Path(__file__).resolve().parents[1] / "azure-marketplace"))
from workspace_policy import MAX_FILE, MAX_INLINE, PROTECTED, open_directory, parts, read_path, read_regular, revision


def page(content, encoding, args):
    offset = args.get("offset", 0)
    limit = args.get("limit", 65536 if len(content) > MAX_INLINE else MAX_INLINE)
    if type(offset) is not int or not 0 <= offset <= len(content) or type(limit) is not int or not 4 <= limit <= MAX_INLINE:
        raise ValueError("Choose a valid byte offset and a limit between 4 and 262144 bytes.")
    digest = revision(content)
    if (offset or "expectedRevision" in args) and args.get("expectedRevision") != digest:
        raise ValueError("File revision changed. Read the first page again.")
    chunk = content[offset:offset + limit]
    end = offset + len(chunk)
    if encoding == "utf8":
        decoder = codecs.getincrementaldecoder("utf8")()
        text = decoder.decode(chunk, final=end == len(content))
        end -= len(decoder.getstate()[0])
    elif encoding == "base64":
        text = base64.b64encode(chunk).decode()
    else:
        raise ValueError("Unknown file encoding.")
    result = {"text": text, "revision": digest}
    if len(content) > MAX_INLINE or "limit" in args or "offset" in args:
        result.update(size=len(content), nextOffset=end if end < len(content) else None)
    return result


def operate(root, action, args):
    path = parts(args["path"], action == "list_directory")
    parent = open_directory(root, path if action == "list_directory" else path[:-1])
    try:
        if action == "list_directory":
            with os.scandir(parent) as entries:
                names = sorted(e.name for e in entries if e.name.casefold() not in PROTECTED)
            offset = args.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise ValueError("Offset must be a nonnegative integer.")
            return {"entries": names[offset:offset + 250],
                    "nextOffset": offset + 250 if len(names) > offset + 250 else None}
        name = path[-1]
        if action == "read_file":
            content, _ = read_regular(parent, name)
            encoding = args.get("encoding", "utf8")
            if encoding == "image":
                if "expectedRevision" in args and args["expectedRevision"] != revision(content):
                    raise ValueError("File revision changed. Read it again.")
                if len(content) > MAX_INLINE or {"offset", "limit"} & args.keys():
                    raise ValueError("Images must fit in one 256 KiB read.")
                if content.startswith(b"\x89PNG\r\n\x1a\n"):
                    mime = "image/png"
                elif content.startswith(b"\xff\xd8\xff"):
                    mime = "image/jpeg"
                elif content.startswith((b"GIF87a", b"GIF89a")):
                    mime = "image/gif"
                elif content.startswith(b"RIFF") and content[8:12] == b"WEBP":
                    mime = "image/webp"
                else:
                    raise ValueError("Use utf8 or base64 for this file type.")
                return {"kind": "image", "mimeType": mime, "data": base64.b64encode(content).decode(),
                        "revision": revision(content)}
            return page(content, encoding, args)
        fcntl.flock(parent, fcntl.LOCK_EX)
        if action == "make_directory":
            os.mkdir(name, mode=0o700, dir_fd=parent)
            return {"created": True}
        if action not in {"write_file", "delete_file", "import_npm_lock"}:
            raise ValueError("Unknown workspace operation.")
        try:
            old, mode = read_regular(parent, name)
            current = revision(old)
        except FileNotFoundError:
            old, mode, current = b"", 0o600, None
        if args["expectedRevision"] != current:
            raise ValueError("File revision changed. Read it again before saving.")
        if action == "delete_file":
            if current is None:
                raise ValueError("File does not exist.")
            os.unlink(name, dir_fd=parent)
            return {"deleted": True}
        if action == "import_npm_lock":
            if name != "package-lock.json":
                raise ValueError("Only the generated npm lockfile can be saved.")
            source = "/opt/symphony-check/source"
            manifest, _ = read_regular(parent, "package.json")
            if manifest != read_path(source, path[:-1] + ["package.json"]):
                raise ValueError("The package manifest changed during lockfile generation. Generate the lock again.")
            content = read_path(source, path)
        else:
            encoding = args.get("encoding", "utf8")
            if encoding not in {"utf8", "base64"} or not isinstance(args["text"], str):
                raise ValueError("Supply UTF-8 text or a base64-encoded file.")
            content = args["text"].encode("utf-8") if encoding == "utf8" else base64.b64decode(args["text"], validate=True)
            if len(content) > MAX_INLINE:
                raise ValueError("Each edit supports up to 256 KiB of new content.")
            if {"offset", "deleteBytes"} & args.keys():
                offset, count = args.get("offset"), args.get("deleteBytes")
                if (current is None or type(offset) is not int or type(count) is not int
                        or not 0 <= offset <= len(old) or not 0 <= count <= len(old) - offset):
                    raise ValueError("Supply a valid byte range for an existing file.")
                content = old[:offset] + content + old[offset + count:]
        if len(content) > MAX_FILE:
            raise ValueError("File exceeds 8 MiB.")
        temporary = ".symphony-edit-" + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     mode, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(fd, mode)
                stream.write(content)
                stream.flush()
                os.fsync(fd)
            if current is None:
                os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            else:
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
        return {"revision": revision(content)}
    finally:
        os.close(parent)


if __name__ == "__main__":
    try:
        request = json.load(sys.stdin)
        print(json.dumps({"result": operate("/work", request["action"], request["arguments"])}))
    except (KeyError, TypeError, ValueError, OSError, AttributeError) as exc:
        print(json.dumps({"error": str(exc)}))
