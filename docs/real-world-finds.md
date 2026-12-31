# Real-world finds

pytest-queryguard was run on the test suites of open-source Django and
SQLAlchemy projects. Where a finding grew with the number of rows, I wrote a
test that loads the page with 1 row and with several, fixed the code and
opened a pull request upstream. These are the 37 pull requests so far
that are about query counts; 16 are merged and the rest are waiting for the
maintainers. Merged ones come first.

Statuses were checked on 2026-12-31 and reflect that date, not today. The
links go to the live pull requests.

| Project | What was slow | Queries before → after | Pull request | Status |
|---|---|---|---|---|
| Django Debug Toolbar | history panel refresh, 25 stored requests | 451 → 26 | [#2550](https://github.com/django-commons/django-debug-toolbar/pull/2550) | Merged |
| pretix | organizer order list API, 50 orders | 367 → 25 | [#6856](https://github.com/pretix/pretix/pull/6856) | Merged |
| Galaxy | history export, 30 datasets | 246 → 12 | [#25378](https://github.com/galaxyproject/galaxy/pull/25378) | Merged |
| django-guardian | orphan permission cleanup, 200 permissions | 202 → 3 | [#1080](https://github.com/django-guardian/django-guardian/pull/1080) | Merged |
| ArchiveBox | crawl admin list, 50 crawls | 161 → 11 | [#2017](https://github.com/ArchiveBox/ArchiveBox/pull/2017) | Merged |
| Apache Superset | chart list API, 20 charts | 133 → 55 | [#47365](https://github.com/apache/superset/pull/47365) | Merged |
| doccano | example list API, annotator view | 68 → 13 | [#2513](https://github.com/doccano/doccano/pull/2513) | Merged |
| ephios | log view, 20 entries | 56 → 8 | [#1998](https://github.com/ephios-dev/ephios/pull/1998) | Merged |
| django-oscar | dashboard product alerts, 20 rows | 47 → 7 | [#4660](https://github.com/django-oscar/django-oscar/pull/4660) | Merged |
| SQLAdmin | list page with a dotted column, 10 rows | 39 → 30 | [#1173](https://github.com/smithyhq/sqladmin/pull/1173) | Merged |
| DjangoBlog | category menu, 5 + 13 categories | 38 → 4 | [#1039](https://github.com/liangliangyy/DjangoBlog/pull/1039) | Merged |
| Spirit | admin closed topics, 20 topics | 36 → 6 | [#355](https://github.com/nitely/Spirit/pull/355) | Merged |
| django-silk | requests list page, 10 requests | 27 → 9 | [#947](https://github.com/django-commons/django-silk/pull/947) | Merged |
| django-comments-xtd | comment list API, 6 comments | 23 → 5 | [#600](https://github.com/danirus/django-comments-xtd/pull/600) | Merged |
| FlaskBB | profile topic list, 6 topics | 16 → 6 | [#770](https://github.com/flaskbb/flaskbb/pull/770) | Merged |
| OpenCVE | organizations of the signed-in user on every page, 3 organizations | 8 → 2 | [#856](https://github.com/opencve/opencve/pull/856) | Merged |
| Mealie | seeding 640 foods (`create_many`) | 3026 → 115 | [#9173](https://github.com/mealie-recipes/mealie/pull/9173) | In&nbsp;review |
| calibre-web | book list and OPDS feed, 60 books | 491 → 27 | [#3791](https://github.com/janeczku/calibre-web/pull/3791) | In&nbsp;review |
| django-oscar | catalogue page, 20 products | 122 → 8 | [#4659](https://github.com/django-oscar/django-oscar/pull/4659) | In&nbsp;review |
| django-wiki | article with 20 children | 118 → 7 | [#1433](https://github.com/django-wiki/django-wiki/pull/1433) | In&nbsp;review |
| Tandoor Recipes | food list API, 20 foods | 92 → 14 | [#4997](https://github.com/TandoorRecipes/recipes/pull/4997) | In&nbsp;review |
| Apache Airflow | bulk delete of Dag runs, 20 runs | 89 → 12 | [#78692](https://github.com/apache/airflow/pull/78692) | In&nbsp;review |
| Wagtail CRX | index page, 10 child pages, no cache | 59 → 41 | [#720](https://github.com/coderedcorp/coderedcms/pull/720) | In&nbsp;review |
| ChatterBot | one reply, 50 matching statements | 54 → 5 | [#2512](https://github.com/gunthercox/ChatterBot/pull/2512) | In&nbsp;review |
| Baby Buddy | diaper change list, 21 rows | 52 → 11 | [#1207](https://github.com/babybuddy/babybuddy/pull/1207) | In&nbsp;review |
| CTFd | submissions list API, 6 solves | 48 → 6-7 | [#3172](https://github.com/CTFd/CTFd/pull/3172) | In&nbsp;review |
| django-notifications | live notification list, 15 rows | 39 → 7 | [#419](https://github.com/django-notifications/django-notifications/pull/419) | In&nbsp;review |
| Dify | embedding cache lookup while indexing, 31 chunks | 31 → 1 | [#48894](https://github.com/langgenius/dify/pull/48894) | In&nbsp;review |
| mediacms | search API, 7 results | 26 → 14 | [#1678](https://github.com/mediacms-io/mediacms/pull/1678) | In&nbsp;review |
| wger | ingredient overview, 20 rows | 22 → 2 | [#2630](https://github.com/wger-project/wger/pull/2630) | In&nbsp;review |
| MLflow | `batch_get_trace_infos`, 5 traces | 16 → 4 | [#28458](https://github.com/mlflow/mlflow/pull/28458) | In&nbsp;review |
| Yamtrack | custom list admin, 6 lists | 16 → 4 | [#1847](https://github.com/FuzzyGrim/Yamtrack/pull/1847) | In&nbsp;review |
| I Hate Money | bill export, 6 bills | 14 → 3 | [#1489](https://github.com/spiral-project/ihatemoney/pull/1489) | In&nbsp;review |
| dj-stripe | subscription admin, 6 rows | 14 → 2 | [#2268](https://github.com/dj-stripe/dj-stripe/pull/2268) | In&nbsp;review |
| Flask-Admin | editable list with a relation column, 10 rows | 13 → 4 | [#3029](https://github.com/pallets-eco/flask-admin/pull/3029) | In&nbsp;review |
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
