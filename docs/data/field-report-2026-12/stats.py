"""Every number in the field report, from prs-*.json (see collect.py).

Usage: python stats.py prs-2026-12-18.json 2026-12-18T18:00:00Z
"""
import json, statistics as st, sys
from datetime import datetime, timezone

NOT_PERF = {"cleder/awesome-python-testing", "dahlia/awesome-sqlalchemy", "pytest-dev/pytest",
            "kvesteri/sqlalchemy-utils", "mjhea0/awesome-flask", "litestar-org/awesome-litestar",
            "conda-forge/staged-recipes", "jowilf/starlette-admin", "pygments/pygments",
            "tconbeer/harlequin", "beeware/toga"}
NOT_PERF_PRS = {("smithyhq/sqladmin", 1182), ("smithyhq/sqladmin", 1183), ("smithyhq/sqladmin", 1201)}

def ts(s): return datetime.fromisoformat(s.replace("Z", "+00:00"))
data = json.load(open(sys.argv[1]))
asof = ts(sys.argv[2]) if len(sys.argv) > 2 else datetime.now(timezone.utc)
perf = [p for p in data if p["repo"] not in NOT_PERF and (p["repo"], p["n"]) not in NOT_PERF_PRS]
merged = [p for p in perf if p["merged_at"]]
closed = [p for p in perf if p["state"] == "closed" and not p["merged_at"]]
opn = [p for p in perf if p["state"] == "open"]
old = [p for p in perf if (asof - ts(p["created"])).total_seconds() >= 7 * 86400 - 12 * 3600]
MAINT = {"OWNER", "MEMBER", "COLLABORATOR", "MERGER"}
# A reply counts as a maintainer's if the PR was merged, if GitHub marks the
# author as an owner, member or collaborator, or for django-oscar, whose
# maintainer replied with the CONTRIBUTOR association.
def maint(p):
    if p["first_human"] is None:
        return False
    return bool(p["merged_at"]) or p["first_human"][2] in MAINT or p["repo"] == "django-oscar/django-oscar"
print("perf PRs", len(perf), "projects", len({p["repo"] for p in perf}))
print("merged", len(merged), "closed", len(closed), "open", len(opn))
d2m = [(ts(p["merged_at"]) - ts(p["created"])).total_seconds() / 86400 for p in merged]
print("days to merge median %.1f min %.1f max %.1f" % (st.median(d2m), min(d2m), max(d2m)))
print("PRs >=7 days old", len(old), "merged", sum(1 for p in old if p["merged_at"]),
      "human reply", sum(1 for p in old if p["first_human"]))
fr = [(ts(p["first_human"][0]) - ts(p["created"])).total_seconds() / 3600 for p in old if p["first_human"]]
print("maintainer reply", sum(1 for p in old if maint(p)))
print("hours to first human median %.0f" % st.median(fr))
silent = [p for p in old if not p["first_human"] and p["state"] == "open"]
print("old open with no human reply", len(silent))
lines = lambda ps: st.median([p["additions"] + p["deletions"] for p in ps])
print("median lines merged %.0f other %.0f" % (lines(merged), lines([p for p in perf if not p["merged_at"]])))
for band, lo, hi in (("<5k", 0, 5000), ("5k-30k", 5000, 30000), (">=30k", 30000, 10**9)):
    ps = [p for p in old if lo <= p["stars"] < hi]
    if ps: print("stars", band, "n", len(ps), "merged", sum(1 for p in ps if p["merged_at"]),
                  "replied", sum(1 for p in ps if p["first_human"]))
print("approved-not-merged", [f'{p["repo"]}#{p["n"]}' for p in opn if p["approvals"]])
print("silent:", ", ".join(f'{p["repo"]}#{p["n"]}' for p in silent))
