# Real-world finds

pytest-queryguard was run on the test suites of open-source Django and
SQLAlchemy projects. Where a finding grew with the number of rows, I wrote a
test that loads the page with 1 row and with several, fixed the code and
opened a pull request upstream. These are the 20 pull requests so far
that are about query counts; 2 are merged and the rest are waiting for the
maintainers.

Statuses were checked on 2026-12-11 and reflect that date, not today. The
links go to the live pull requests.

| Project | What was slow | Queries before → after | Pull request | Status |
|---|---|---|---|---|
| pretix | organizer order and invoice lists in the API, 50 orders | 367 → 25 | [#6856](https://github.com/pretix/pretix/pull/6856) | In&nbsp;review |
| django-guardian | orphan permission cleanup, 200 permissions | 202 → 3 | [#1080](https://github.com/django-guardian/django-guardian/pull/1080) | In&nbsp;review |
| ArchiveBox | crawl admin list, 50 crawls | 161 → 11 | [#2017](https://github.com/ArchiveBox/ArchiveBox/pull/2017) | Merged |
| Apache Superset | chart list API, 20 charts | 133 → 55 | [#47365](https://github.com/apache/superset/pull/47365) | In&nbsp;review |
| django-oscar | catalogue page, 20 products | 122 → 8 | [#4659](https://github.com/django-oscar/django-oscar/pull/4659) | In&nbsp;review |
| django-wiki | article with 20 children | 118 → 7 | [#1433](https://github.com/django-wiki/django-wiki/pull/1433) | In&nbsp;review |
| Tandoor Recipes | food list, 20 foods | 92 → 14 | [#4997](https://github.com/TandoorRecipes/recipes/pull/4997) | In&nbsp;review |
| Apache Airflow | REST API bulk delete of 20 Dag runs | 89 → 12 | [#78692](https://github.com/apache/airflow/pull/78692) | In&nbsp;review |
| CTFd | submissions API, list of submissions | 48 → 7 | [#3172](https://github.com/CTFd/CTFd/pull/3172) | In&nbsp;review |
| django-oscar | dashboard product alerts, 20 rows | 47 → 7 | [#4660](https://github.com/django-oscar/django-oscar/pull/4660) | In&nbsp;review |
| django-notifications | live notification list, 15 rows | 39 → 7 | [#419](https://github.com/django-notifications/django-notifications/pull/419) | In&nbsp;review |
| DjangoBlog | category menu, 5 + 13 categories | 38 → 4 | [#1039](https://github.com/liangliangyy/DjangoBlog/pull/1039) | In&nbsp;review |
| Spirit | admin closed topics, 20 topics | 36 → 6 | [#355](https://github.com/nitely/Spirit/pull/355) | In&nbsp;review |
| mediacms | search, 7 results | 26 → 14 | [#1678](https://github.com/mediacms-io/mediacms/pull/1678) | In&nbsp;review |
| django-comments-xtd | comment list API, 6 comments | 23 → 5 | [#600](https://github.com/danirus/django-comments-xtd/pull/600) | Merged |
| wger | ingredient overview, 20 rows | 22 → 2 | [#2630](https://github.com/wger-project/wger/pull/2630) | In&nbsp;review |
| Yamtrack | custom list admin, 6 lists | 16 → 4 | [#1847](https://github.com/FuzzyGrim/Yamtrack/pull/1847) | In&nbsp;review |
| dj-stripe | subscription admin, 6 rows | 14 → 2 | [#2268](https://github.com/dj-stripe/dj-stripe/pull/2268) | In&nbsp;review |
| django-oauth-toolkit | application admin, 7 apps | 12 → 5 | [#2001](https://github.com/django-oauth/django-oauth-toolkit/pull/2001) | In&nbsp;review |
| django-push-notifications | device admin, 5 devices | 8 → 3 | [#839](https://github.com/django-commons/django-push-notifications/pull/839) | In&nbsp;review |

Each count is the number of SQL statements the page or endpoint sent for the
row count in the second column, measured by the regression test in the pull
request. The fixes are small: a `select_related`, a `prefetch_related`, an
annotation in place of a per-row aggregate, or a lookup done once instead of
once per row.

Not listed: findings that did not grow with the data (a dashboard that runs
one query per hour of the day, a form for a single object), and pull requests
for other things, such as fixes to other tools around SQLAlchemy.

To check your own project, see [Getting started](getting-started.md) or
[Django](django.md). The test that settles whether a finding is real is on
[The query count must not grow with N](recipes-query-count-scaling.md).
