"""Collect local Markdown formatting proposals. This process has no GitHub write path."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlencode


def tick(repo, labels, get, db, clock=time.monotonic):
    if "symphony-approved" not in labels:
        raise ValueError("approval label required")
    path = "/repos/" + repo
    required = set(labels)

    def revision(issue):
        if (issue.get("repository_url") != "https://api.github.com" + path
                or issue.get("state") != "open" or "pull_request" in issue
                or not required.issubset(label["name"] for label in issue["labels"])):
            return None
        return hashlib.sha256(json.dumps([issue["node_id"], issue["updated_at"], issue["body"],
                                          issue["title"], sorted(v["name"] for v in issue["labels"])],
                                         ensure_ascii=True).encode()).hexdigest()

    db.execute("CREATE TABLE IF NOT EXISTS drafts(repository TEXT, number INTEGER, revision TEXT, "
               "markdown TEXT, PRIMARY KEY(repository, number, revision))")
    page = 1
    while True:
        query = urlencode(dict(state="open", labels=",".join(labels), page=page, per_page=30,
                               sort="created", direction="asc"))
        issues = get(path + "/issues?" + query)
        for issue in issues:
            expires = clock() + 30
            digest = revision(issue)
            number = issue["number"]
            if not digest or type(number) is not int or number <= 0:
                continue
            if db.execute("SELECT 1 FROM drafts WHERE repository=? AND number=? AND revision=?",
                          (repo, number, digest)).fetchone():
                continue
            # A fixed SQLite expression is the entire worker. Bound text is never parsed
            # as SQL, Markdown, a command or a prompt. No extensions or callbacks are loaded.
            with sqlite3.connect(":memory:") as worker:
                draft, = worker.execute("SELECT rtrim(replace(?, char(13)||char(10), char(10)), "
                                        "char(10)) || char(10)", (issue["body"] or "",)).fetchone()
            current = get(f"{path}/issues/{number}")
            if current["number"] != number or revision(current) != digest or clock() >= expires:
                continue
            with db:
                db.execute("INSERT OR IGNORE INTO drafts VALUES (?, ?, ?, ?)", (repo, number, digest, draft))
        if len(issues) < 30:
            return
        page += 1


def main():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    config = json.loads((credentials / "config").read_text())
    token = (credentials / "github").read_text().strip()

    def get(path):
        conn = http.client.HTTPSConnection("api.github.com", timeout=8)
        try:
            conn.request("GET", path, headers={"Authorization": "Bearer " + token,
                         "User-Agent": "Symphony-Markdown-Drafts"})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"GitHub issue read returned HTTP {response.status}")
            data = response.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024:
                raise ValueError("issue response exceeds limit")
            return json.loads(data)
        finally:
            conn.close()

    with sqlite3.connect(Path(os.environ["STATE_DIRECTORY"]) / "drafts.sqlite") as db:
        tick(config["githubOwner"] + "/" + config["githubRepo"], config["labels"], get, db)


if __name__ == "__main__":
    main()
