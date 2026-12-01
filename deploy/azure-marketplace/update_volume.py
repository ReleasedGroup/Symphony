"""Snapshot or restore fixed installation files inside an offline, unprivileged container."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tarfile
import tempfile

ROOT = Path("/var/lib/symphony")
CODEX = Path("/home/symphony/.codex")
DB = ROOT / "data/symphony.db"
FILES = {"workflow": ROOT / "config/WORKFLOW.md", "settings": ROOT / "config/appsettings.json",
         "codex": CODEX / "config.toml"}


def safe(path):
    base = ROOT if path.is_relative_to(ROOT) else CODEX
    if any(parent.is_symlink() for parent in (path, *path.parents) if parent == base or parent.is_relative_to(base)):
        raise ValueError("Unexpected link in installation storage.")


def backup(out):
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "database"
        # Dispatch is drained and the engine is stopped. Recover SQLite's offline journal in
        # scratch space so a read-only customer volume never needs to create a new WAL index.
        for suffix in ("", "-wal", "-journal"):
            part = Path(str(DB) + suffix)
            safe(part)
            if not suffix or part.exists():
                if not part.is_file():
                    raise ValueError("Unexpected database file type.")
                shutil.copyfile(part, Path(str(snapshot) + suffix))
        with closing(sqlite3.connect(snapshot)) as db:
            if db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("Offline SQLite journal could not be checkpointed.")
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("SQLite snapshot failed its integrity check.")
            if db.execute("SELECT Paused FROM management_control WHERE Id=1").fetchone() != (1,):
                raise ValueError("Dispatch resumed before the offline snapshot. The image switch was canceled.")
        with tarfile.open(fileobj=out, mode="w|") as tar:
            tar.add(snapshot, arcname="database", recursive=False)
            for name, path in FILES.items():
                safe(path)
                if path.exists():
                    if not path.is_file():
                        raise ValueError("Unexpected configuration file type.")
                    tar.add(path, arcname=name, recursive=False)


def restore(source):
    seen = set()
    destinations = {"database": DB, **FILES}
    with tarfile.open(fileobj=source, mode="r|") as archive:
        for entry in archive:
            if not entry.isfile() or entry.name not in destinations or entry.name in seen:
                raise ValueError("Unexpected entry in the private backup.")
            path = destinations[entry.name]
            safe(path)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                target = Path(tmp.name)
                try:
                    shutil.copyfileobj(archive.extractfile(entry), tmp)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    if path == DB:
                        for suffix in ("-wal", "-shm", "-journal"):
                            Path(str(path) + suffix).unlink(missing_ok=True)
                    os.replace(target, path)
                finally:
                    target.unlink(missing_ok=True)
            seen.add(entry.name)
    if "database" not in seen:
        raise ValueError("Backup is missing the instance database.")
    for name, path in FILES.items():
        if name not in seen:
            safe(path)
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["backup"]:
        backup(sys.stdout.buffer)
    elif sys.argv[1:] == ["restore"]:
        restore(sys.stdin.buffer)
    else:
        sys.exit("Expected backup or restore.")
