"""For each repo with a silent PR: merged PRs from outside contributors since the PR was opened."""
import json, subprocess, sys
d = json.load(open(sys.argv[1]))
silent = [p for p in d if p["state"] == "open" and not p["first_human"] and p["created"] < "2026-12-12"]
out = []
for p in silent:
    q = f'repo:{p["repo"]} is:pr is:merged merged:>={p["created"][:10]} -author:MaciejZiel -author:app/dependabot -author:app/renovate -author:app/pre-commit-ci'
    items = json.loads(subprocess.run(["gh", "api", "-X", "GET", "search/issues", "-f", f"q={q}", "-f", "per_page=100", "--jq", "[.items[]|{a:.user.login,assoc:.author_association}]"], capture_output=True, text=True).stdout or "[]")
    outside = [i for i in items if i["assoc"] in ("CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "NONE")]
    out.append((p["repo"], p["n"], len(items), len(outside)))
    print(p["repo"], p["n"], "merged since:", len(items), "from outside:", len(outside))
json.dump(out, open("silent-activity-2026-12-18.json", "w"), indent=1)
