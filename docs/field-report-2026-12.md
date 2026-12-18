# I sent 40 performance fixes to open-source Python projects. Getting a reply was the hard part

*Maciej Zieliński, 18 December 2026. The numbers are as of that day.*

Between 8 November and 18 December 2026 I opened 40 pull requests in 34 open-source Python projects. Each fixed the same kind of problem: a page, an API endpoint or a batch job sent one database query per row, so it got slower with every row added. Each PR came with a test that runs the code with a few rows and with many and fails without the fix.

The projects range from Dify (163k GitHub stars), Apache Superset (76k) and Apache Airflow (48k) to Django apps with a few hundred stars. This is what happened to the PRs after I opened them.

## The numbers

<div style="overflow-x:auto"><svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 150" width="100%" style="min-width:560px;max-width:720px;height:auto" height="150" role="img" aria-label="33 pull requests open for at least a week: 9 merged, 3 with a maintainer reply and not merged yet, 2 closed by me, 2 with only a reply from a passer-by, 17 with no reply from anyone"> <style>text{font:13px system-ui,-apple-system,Segoe UI,sans-serif} .frh{font-size:14px;font-weight:600;fill:#1f2328} .frlab{fill:#59636e} .frp0{fill:#257de0} .frt0{fill:#fff} .frp1{fill:#00b894} .frt1{fill:#191919} .frp2{fill:#8c959f} .frt2{fill:#fff} .frp3{fill:#c4cbd3} .frt3{fill:#191919} .frp4{fill:#f47230} .frt4{fill:#191919} @media (prefers-color-scheme:dark){.frh{fill:#e6edf3} .frlab{fill:#9198a1} .frp0{fill:#338ced} .frp1{fill:#00a888} .frp2{fill:#6e7681} .frp3{fill:#4a525c} .frp4{fill:#e76624} .frt0,.frt2{fill:#fff} .frt1,.frt4{fill:#191919}}</style> <text class="frh" x="0" y="18">What happened to 33 performance pull requests open for at least a week</text> <rect class="frp0" x="0.0" y="34" width="194.4" height="28" rx="4"><title>Merged: 9 of 33</title></rect><text class="frt0" x="8.0" y="53" font-weight="600">9</text><rect class="frp1" x="196.4" y="34" width="63.5" height="28" rx="4"><title>Maintainer replied, not merged yet: 3 of 33</title></rect><text class="frt1" x="204.4" y="53" font-weight="600">3</text><rect class="frp2" x="261.8" y="34" width="41.6" height="28" rx="4"><title>Closed by me: 2 of 33</title></rect><text class="frt2" x="269.8" y="53" font-weight="600">2</text><rect class="frp3" x="305.5" y="34" width="41.6" height="28" rx="4"><title>Only a reply from a passer-by: 2 of 33</title></rect><text class="frt3" x="313.5" y="53" font-weight="600">2</text><rect class="frp4" x="349.1" y="34" width="368.9" height="28" rx="4"><title>No reply from anyone: 17 of 33</title></rect><text class="frt4" x="357.1" y="53" font-weight="600">17</text> <rect class="frp0" x="0" y="82" width="12" height="12" rx="3"/><text class="frlab" x="18" y="92">Merged</text><rect class="frp1" x="0" y="106" width="12" height="12" rx="3"/><text class="frlab" x="18" y="116">Maintainer replied, not merged yet</text><rect class="frp4" x="0" y="130" width="12" height="12" rx="3"/><text class="frlab" x="18" y="140">No reply from anyone</text><rect class="frp2" x="360" y="82" width="12" height="12" rx="3"/><text class="frlab" x="378" y="92">Closed by me</text><rect class="frp3" x="360" y="106" width="12" height="12" rx="3"/><text class="frlab" x="378" y="116">Only a reply from a passer-by</text> </svg></div>

33 of the 40 PRs have been open for at least a week. Of those:

- **9 were merged**, a median of 4.6 days after I opened them. The fastest went in within the hour (ArchiveBox), the slowest after 27 days (SQLAdmin).
- **12 got a reply from a maintainer, and 9 of those 12 were merged.** The other 3 are approved or in review.
- **17 got no reply from any person.** Bots don't count here; coverage reports, CLA checks and AI review bots commented on almost every PR within minutes.
- I closed 2 myself: one because a review bot found a case my change broke, one to fold it into a bigger PR in the same project.

When a person did reply, the first reply came after a median of 45 hours.

The merged PRs weren't the small ones. They changed a median of 82 lines; the others, 61. What the merged ones had was a maintainer who was around that week. Django Debug Toolbar's maintainer reviewed in four hours and merged two days later. pretix took 12 days, and the first reply came with the merge.

Smaller projects merged more. Under 5k stars, 6 of 18 PRs were merged; between 5k and 30k, 3 of 13. Both PRs to projects above 30k stars that are more than a week old are still open. Superset's is approved after a reviewer re-ran the tests on SQLite and PostgreSQL. Airflow's is waiting for a maintainer to approve the CI run.

## Why 17 got no reply

I checked how many pull requests each of those 17 projects merged, from anyone, after I opened mine:

- **10 merged none.** Some of these projects get a burst of work every few months; December may not be their month.
- **4 merged a lot.** Airflow and MLflow each merged more than 100 PRs in that time, Mealie 78, Baby Buddy 8. Outside contributors were among them: 64 in Airflow, 36 in MLflow, 41 in Mealie. My PRs didn't get picked out of the queue.
- **3 merged one to three.**

So "no reply" mostly meant either a quiet project or a crowded queue, not a rejection. I haven't pinged any of them yet. One polite follow-up after a few weeks is fair; more than that isn't.

## What the bugs were

Some of the larger ones:

| Project | Where | Queries before → after | Status |
|---|---|---|---|
| Mealie | seeding 640 foods | 3026 → 115 | open |
| Django Debug Toolbar | history panel, 25 requests | 451 → 26 | merged |
| pretix | organizer order list API, 50 orders | 367 → 25 | merged |
| Galaxy | history export, 30 datasets | 246 → 12 | merged |
| ArchiveBox | crawl admin list, 50 crawls | 161 → 11 | merged |
| Label Studio | export, 30 tasks | 159 → 11 | open |
| Apache Superset | chart list API, 20 charts | 133 → 55 | approved |
| Apache Airflow | bulk delete, 20 Dag runs | 89 → 12 | open |
| Dify | embedding cache lookup while indexing, 31 chunks | 31 → 1 | open |

Most counts cover a whole request, so they include what every request costs anyway (session, user, permissions). That is why "after" is rarely 1.

Three patterns covered most of them. A list serializer, template or admin column reads a related object on every row. A property reads a column that the list query deliberately left out, so every row loads it with its own query. A loop calls `get()` once per id. The earlier post [31 N+1 fixes in 30 projects](https://dev.to/maciejziel/31-n1-fixes-in-30-open-source-python-projects-what-kept-repeating-dl6) goes through the patterns. One fix wasn't about the number of queries: Dagster's sensor page read the latest tick with a `LIMIT 1` query that scanned 300,000 rows on SQLite, 0.5 s per call. Read from an index, it took 4 ms.

## How I found them

I maintain [pytest-queryguard](https://github.com/MaciejZiel/pytest-queryguard), a pytest plugin that records the queries each test sends and flags the ones that repeat per row. I ran each project's own test suite with it in warn mode, on SQLite, and read every finding. Most weren't worth a PR: a loop in a test fixture, a page that will only ever show three rows, a per-object permission check that is slow on purpose. I kept the ones where the query count grows with the data, wrote a test that shows it, fixed the code and measured again.

I used an AI coding assistant for much of the legwork: reading unfamiliar code, drafting tests and fixes, checking my reasoning. I reviewed and ran every change myself before opening the PR, and said in the PR that I'd had help wherever the project asks. The review bots on the other side earned their keep too. On MLflow, Codex pointed out that my change dropped an endpoint's tags and aliases in one case; I reproduced it and closed the PR.

## Projects that came out clean

Finding nothing is a result too. Prefect's server API tests (905 of them) showed no N+1 worth fixing; the repeated queries were all in test setup. Django REST Framework's full suite had one finding, inside a view that a test defines. Langflow's 13 findings were per-flow permission checks that are slow on purpose. healthchecks came out clean on 1,045 tests. Open WebUI's list endpoints, which I read rather than tested, already load their data in batches.

## What projects say about AI

Before opening anything I read each project's `CONTRIBUTING.md` and `AGENTS.md`. At the end of 2026 they fall into three groups:

- **No.** healthchecks does not accept "content generated or touched up by AI tools". paperless-ngx accepts no PRs opened by agents and none that are "entirely or mostly AI-derived". I sent nothing to either.
- **Yes, if a person owns it.** Home Assistant, pip and Hypothesis allow AI tools but expect the contributor to have reviewed and understood the change and to answer for it. Wagtail and Saleor also want the PR description written by a person.
- **Welcome.** Dify ("AI tools are welcome, but you are responsible for understanding and verifying every change you submit") and LlamaIndex say so outright. Dify also caps contributors without write access at three open PRs.

## What I'd tell someone starting

- Put the numbers in the first line of the PR. "451 → 26 queries on the history panel" gets read.
- Bring a test that fails without the fix. It answers "does this matter?" before anyone asks.
- Search the issues and PRs first. Several times the issue I wanted had been claimed by someone else within hours of being filed.
- For a change to shared behaviour, a library default or a backend, open an issue with numbers before the PR. Celery's database result backend runs one query per task when you wait on a group of tasks; I opened an issue with measurements and am waiting for a maintainer's view before sending code.
- Pick projects whose maintainers merged something from outside in the last month. The commit log tells you more than the star count.

## The data

Every PR with its dates, first reply and outcome is in [`prs-2026-12-18.json`](https://github.com/MaciejZiel/pytest-queryguard/blob/main/docs/data/field-report-2026-12/prs-2026-12-18.json), collected from the GitHub API by [`collect.py`](https://github.com/MaciejZiel/pytest-queryguard/blob/main/docs/data/field-report-2026-12/collect.py). [`stats.py`](https://github.com/MaciejZiel/pytest-queryguard/blob/main/docs/data/field-report-2026-12/stats.py) and [`silent_activity.py`](https://github.com/MaciejZiel/pytest-queryguard/blob/main/docs/data/field-report-2026-12/silent_activity.py) produce every number above. If you maintain one of these projects and would rather I closed the PR, tell me and I will.
