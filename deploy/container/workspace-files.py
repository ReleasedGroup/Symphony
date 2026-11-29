"""One credential-free file operation on the issue directory mounted at /work."""
import base64
import fcntl
import hashlib
import json
import os
import secrets
import stat
import sys

MAX_FILE = 256 * 1024
PROTECTED = {".git", ".codex", ".agents"}
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def parts(path, allow_root=False):
    if allow_root and path == ".":
        return []
    if not isinstance(path, str) or not 0 < len(path) <= 4096:
        raise ValueError("Supply a relative worktree path.")
    result = path.split("/")
    if any(p in {"", ".", ".."} or p.casefold() in PROTECTED or "\0" in p for p in result):
        raise ValueError("Path is outside the editable worktree or contains protected metadata.")
    return result


def open_directory(root, components):
    fd = os.open(root, DIRECTORY)
    try:
        for part in components:
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_regular(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_FILE:
            raise ValueError("Only regular, singly linked files up to 256 KiB are supported.")
        content = stream.read(MAX_FILE + 1)
        if len(content) > MAX_FILE:
            raise ValueError("File exceeds 256 KiB.")
        return content, stat.S_IMODE(info.st_mode) & 0o777


def revision(content):
    return hashlib.sha256(content).hexdigest()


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
            if encoding == "utf8":
                return {"text": content.decode("utf-8"), "revision": revision(content)}
            if encoding == "base64":
                return {"text": base64.b64encode(content).decode(), "revision": revision(content)}
            if encoding == "image":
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
            raise ValueError("Unknown file encoding.")
        fcntl.flock(parent, fcntl.LOCK_EX)
        if action == "make_directory":
            os.mkdir(name, mode=0o700, dir_fd=parent)
            return {"created": True}
        if action not in {"write_file", "delete_file"}:
            raise ValueError("Unknown workspace operation.")
        try:
            old, mode = read_regular(parent, name)
            current = revision(old)
        except FileNotFoundError:
            mode, current = 0o600, None
        if args["expectedRevision"] != current:
            raise ValueError("File revision changed. Read it again before saving.")
        if action == "delete_file":
            if current is None:
                raise ValueError("File does not exist.")
            os.unlink(name, dir_fd=parent)
            return {"deleted": True}
        encoding = args.get("encoding", "utf8")
        if encoding not in {"utf8", "base64"} or not isinstance(args["text"], str):
            raise ValueError("Supply UTF-8 text or a base64-encoded file.")
        content = args["text"].encode("utf-8") if encoding == "utf8" else base64.b64decode(args["text"], validate=True)
        if len(content) > MAX_FILE:
            raise ValueError("File exceeds 256 KiB.")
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
