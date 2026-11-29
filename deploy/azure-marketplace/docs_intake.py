"""Read-only issue intake for the fixed README correction."""
from urllib.parse import urlencode

from docs_draft_broker import PROFILE, issue_revision


def candidates(api, config, approved_repository_id, enabled):
    if not enabled():
        return
    labels = config["labels"]
    if "symphony-approved" not in labels or not approved_repository_id:
        raise ValueError("incomplete operator approval")
    repo = config["githubOwner"] + "/" + config["githubRepo"]
    root = "/repos/" + repo
    if api("GET", root)["node_id"] != approved_repository_id:
        raise ValueError("repository identity changed")
    page = 1
    while enabled():
        query = urlencode(dict(state="open", labels=",".join(labels), sort="created",
                               direction="asc", per_page=30, page=page))
        issues = api("GET", root + "/issues?" + query)
        for listed in issues:
            number = listed["number"]
            if type(number) is not int or number <= 0:
                raise ValueError("invalid tracker response")
            if "pull_request" in listed or listed.get("body") != PROFILE:
                continue
            if not enabled():
                return
            issue = api("GET", f"{root}/issues/{number}")
            if (issue["repository_url"] == "https://api.github.com" + root
                    and issue["number"] == number and issue["state"] == "open"
                    and "pull_request" not in issue and issue["body"] == PROFILE
                    and set(labels).issubset(label["name"] for label in issue["labels"])
                    and issue_revision(issue) == issue_revision(listed) and enabled()):
                yield number, issue_revision(issue)
        if len(issues) < 30:
            break
        page += 1
