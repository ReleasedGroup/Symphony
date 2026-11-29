"""Read one eligible GitHub issue. Repository and required labels come from installation config."""
import http.client
import json
import re

from maintenance import revision


class GitHubIssues:
    def __init__(self, owner, repo, required_labels, token):
        if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in {".", ".."}
                   for part in (owner, repo)):
            raise ValueError("invalid configured repository")
        if not required_labels or not all(isinstance(v, str) and v.strip() for v in required_labels):
            raise ValueError("required labels missing")
        self.path = f"/repos/{owner}/{repo}"
        self.labels = set(required_labels)
        self.token = token

    def _get(self, path):
        conn = http.client.HTTPSConnection("api.github.com", timeout=8)
        try:
            conn.request("GET", path, headers={"Authorization": "Bearer " + self.token,
                         "User-Agent": "Symphony-Marketplace", "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("GitHub snapshot unavailable")
            raw = response.read(2**20 + 1)
            if len(raw) > 2**20:
                raise ValueError("GitHub response exceeds limit")
            return json.loads(raw)
        finally:
            conn.close()

    def read(self, number):
        if type(number) is not int or not 0 < number < 2**31:
            raise ValueError("invalid issue number")
        repo = self._get(self.path)
        issue = self._get(f"{self.path}/issues/{number}")
        url = "https://api.github.com" + self.path
        if (repo["url"].casefold() != url.casefold() or issue["repository_url"] != repo["url"]
                or issue["url"] != f'{repo["url"]}/issues/{number}' or issue["number"] != number
                or issue["state"] != "open" or "pull_request" in issue):
            raise ValueError("ineligible issue")
        labels = sorted(label["name"] for label in issue["labels"])
        if not self.labels.issubset(labels):
            raise ValueError("required labels missing")
        snapshot = {key: issue[key] for key in ("number", "title", "updated_at", "body")}
        snapshot.update(repository_id=repo["node_id"], issue_id=issue["node_id"], labels=labels)
        if snapshot["body"] is None:
            snapshot["body"] = ""
        if not all(isinstance(snapshot[k], str) and snapshot[k] for k in
                   ("repository_id", "issue_id", "updated_at", "title")) or not isinstance(snapshot["body"], str):
            raise ValueError("invalid GitHub snapshot")
        return snapshot

    def recheck(self, number, approved_revision):
        snapshot = self.read(number)
        if revision(snapshot) != approved_revision:
            raise ValueError("issue changed since preview")
        return snapshot
