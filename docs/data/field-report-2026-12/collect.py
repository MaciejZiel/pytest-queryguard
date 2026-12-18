"""Collect MaciejZiel's pull requests to other people's public repositories, with the
first reply from a person and the outcome of each.

Usage: python collect.py OUT.json [OWNER_TO_SKIP ...]
Needs the GitHub CLI (gh), logged in. Bots are left out of the replies (BOTS below).
"""
import json, subprocess, sys
from datetime import datetime

def gh(*a):
    return json.loads(subprocess.run(["gh", *a], capture_output=True, text=True, check=True).stdout)

def api(path):
    out = subprocess.run(["gh", "api", "--paginate", path, "--jq", ".[]"], capture_output=True, text=True, check=True).stdout
    return [[json.loads(line) for line in out.splitlines() if line.strip()]]

BOTS = {"coveralls", "codecov", "sonarqubecloud", "netlify", "vercel", "cla-assistant", "CLAassistant",
        "github-actions", "dependabot", "pre-commit-ci", "codspeed-hq", "greptile-apps", "coderabbitai",
        "chatgpt-codex-connector", "copilot-pull-request-reviewer", "Copilot", "gemini-code-assist",
        "sourcery-ai", "codeant-ai", "cubic-dev-ai", "qodo-merge-pro", "graphite-app", "deepsource-io",
        "read-the-docs-community", "lgtm-com", "gitguardian", "mergify", "socket-security", "cursor",
        "korbit-ai", "ellipsis-dev", "bito-code-review", "devin-ai-integration", "linear", "changeset-bot",
        "codesandbox", "openhands-ai", "kodiakhq", "allcontributors", "welcome", "boring-cyborg",
        "dosubot", "claude", "github-advanced-security", "codacy-production", "sweep-ai"}

def is_bot(u):
    if not u: return True
    login = u.get("login", "")
    return u.get("type") == "Bot" or login.endswith("[bot]") or login.removesuffix("[bot]") in BOTS

raw = subprocess.run(["gh", "api", "--paginate",
    "search/issues?q=is:pr+author:MaciejZiel+-user:MaciejZiel&per_page=100",
    "--jq", ".items[]"], capture_output=True, text=True, check=True).stdout
items = []
SKIP_OWNERS = {"maciejziel", *(o.lower() for o in sys.argv[2:])}
for line in raw.splitlines():
    it = json.loads(line)
    repo = it["repository_url"].split("/repos/")[1]
    items.append({"repository": {"nameWithOwner": repo}, "number": it["number"], "title": it["title"],
                  "url": it["html_url"]})
out = []
stars = {}
for it in items:
    repo = it["repository"]["nameWithOwner"]
    if repo.split("/")[0].lower() in SKIP_OWNERS: continue
    n = it["number"]
    pr = gh("api", f"repos/{repo}/pulls/{n}")
    if repo not in stars:
        stars[repo] = gh("api", f"repos/{repo}")["stargazers_count"]
    comments = [c for page in api(f"repos/{repo}/issues/{n}/comments") for c in page]
    reviews = [r for page in api(f"repos/{repo}/pulls/{n}/reviews") for r in page]
    rcomments = [c for page in api(f"repos/{repo}/pulls/{n}/comments") for c in page]
    ev = []
    for c in comments + rcomments:
        if not is_bot(c["user"]) and c["user"]["login"] != "MaciejZiel":
            ev.append((c["created_at"], c["user"]["login"], c.get("author_association")))
    for r in reviews:
        if not is_bot(r["user"]) and r["user"]["login"] != "MaciejZiel" and r.get("submitted_at"):
            ev.append((r["submitted_at"], r["user"]["login"], r.get("author_association")))
    ev.sort()
    if pr.get("merged_at") and pr.get("merged_by") and pr["merged_by"]["login"] != "MaciejZiel":
        ev.append((pr["merged_at"], pr["merged_by"]["login"], "MERGER"))
        ev.sort()
    out.append(dict(repo=repo, n=n, url=it["url"], title=it["title"], stars=stars[repo],
        state=pr["state"], merged_at=pr["merged_at"], created=pr["created_at"], closed=pr["closed_at"],
        additions=pr["additions"], deletions=pr["deletions"], files=pr["changed_files"],
        closed_by_me=None, first_human=ev[0] if ev else None, humans=sorted({e[1] for e in ev}),
        approvals=sorted({r["user"]["login"] for r in reviews if r["state"] == "APPROVED" and not is_bot(r["user"])})))
    print(repo, n, file=sys.stderr)
json.dump(out, open(sys.argv[1], "w"), indent=1)
