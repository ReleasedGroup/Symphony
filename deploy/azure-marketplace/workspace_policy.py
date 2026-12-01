"""Bounded file access shared by the isolated worker and the VM publication broker."""
import hashlib
import os
import re
import shlex
import stat

MAX_INLINE = 256 * 1024
MAX_FILE = 8 * 1024 * 1024
MAX_PROPOSAL_BYTES = 16 * 1024 * 1024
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
            raise ValueError("Only regular, singly linked files up to 8 MiB are supported.")
        content = stream.read(MAX_FILE + 1)
        if len(content) > MAX_FILE:
            raise ValueError("File exceeds 8 MiB.")
        return content, stat.S_IMODE(info.st_mode) & 0o777


def revision(content):
    return hashlib.sha256(content).hexdigest()


def read_path(root, components):
    parent = open_directory(root, components[:-1])
    try:
        return read_regular(parent, components[-1])[0]
    finally:
        os.close(parent)


WEB_TOOLS = "builtin:web-tools"
ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE = re.compile(rf"(?:[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{{1,5}})?/)?(?:{COMPONENT}/)*{COMPONENT}"
                   r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}(?:@sha256:[0-9a-f]{64})?|@sha256:[0-9a-f]{64})")


def label(value, maximum=80):
    return (isinstance(value, str) and 0 < len(value) <= maximum and value.strip() == value
            and not any(ord(c) < 32 or ord(c) == 127 for c in value))


def command_args(command):
    if not label(command, 4096):
        raise ValueError("Enter a check command on one line.")
    try:
        args = shlex.split(command)
    except ValueError as exc:
        raise ValueError("Check the quotes in the check command.") from exc
    if args and args[0].startswith("./"):
        parts(args[0][2:])
    if not args or len(args) > 64 or not re.fullmatch(r"(?:\./|/)?(?:[\w.+-]+/)*[\w.+][\w.+-]*", args[0]):
        raise ValueError("Start the check with an executable name or absolute path.")
    return args


def development_environments(catalog):
    settings = catalog.get("developmentEnvironments", {})
    if not isinstance(settings, dict) or set(settings) - {"images", "cloud", "default"}:
        raise ValueError("Supply images, cloud environments and an optional default image.")
    ids = set()
    for kind in ("images", "cloud"):
        entries = settings.get(kind, [])
        if not isinstance(entries, list) or len(entries) > 24:
            raise ValueError("Choose up to 24 environments of each type.")
        for entry in entries:
            fields = {"id", "name", "image", "checks"} if kind == "images" else {"id", "name", "environmentId", "branch", "allowWorkers"}
            if not isinstance(entry, dict) or set(entry) != fields or not label(entry.get("name")):
                raise ValueError("Each environment needs a name and its connection settings.")
            key = entry["id"]
            if not isinstance(key, str) or not ID.fullmatch(key) or key in ids:
                raise ValueError("Environment IDs must be unique lowercase identifiers.")
            ids.add(key)
            if kind == "cloud":
                if type(entry["allowWorkers"]) is not bool:
                    raise ValueError("Choose whether issue workers can start cloud tasks.")
                branch = entry["branch"]
                if not label(entry["environmentId"], 256):
                    raise ValueError("Enter a published Codex Cloud environment ID or unique name.")
                if (not label(branch, 200) or not re.fullmatch(r"[\w][\w./-]*", branch)
                        or any(s in branch for s in ("..", "//", "/.")) or branch.endswith(("/", "."))
                        or any(s.endswith(".lock") for s in branch.split("/"))):
                    raise ValueError("Enter the Git branch to use for cloud tasks.")
                continue
            ref, checks = entry["image"], entry["checks"]
            if not isinstance(ref, str) or len(ref) > 512 or (ref != WEB_TOOLS and not IMAGE.fullmatch(ref)):
                raise ValueError("Enter a tagged image or a SHA-256 digest, such as python:3.13-slim.")
            if not isinstance(checks, list) or len(checks) > 24 or (not checks and ref != WEB_TOOLS):
                raise ValueError("Give each custom image at least one named check (up to 24).")
            names = set()
            for check in checks:
                if (not isinstance(check, dict) or set(check) != {"name", "directory", "command"}
                        or not label(check["name"]) or check["name"].casefold() in names):
                    raise ValueError("Give each check in an image a unique name, working directory and command.")
                names.add(check["name"].casefold())
                if not label(check["directory"], 1024) or "\\" in check["directory"]:
                    raise ValueError("Use a worktree-relative check directory.")
                parts(check["directory"], allow_root=True)
                command_args(check["command"])
    default = settings.get("default")
    if default is not None and not any(item["id"] == default for item in settings.get("images", [])):
        raise ValueError("Choose a saved container image as the default.")
    return settings


def select_image(settings, key):
    selected = key if key is not None else settings.get("default")
    for entry in settings.get("images", []):
        if entry["id"] == selected:
            return entry
    raise ValueError("Choose an image from list_tool_catalog or set a default under Environments.")
