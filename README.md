# KPI Monitor

Tracks public statistical datasets, detects **added, altered and removed** values between releases, and posts a Mattermost alert when something changes. Plan 1 covers the data pipeline and alerts; Plan 2 adds the web dashboard.

## Sources

| Slug | Source | Notes |
|---|---|---|
| `worldbank-wdi` | World Bank World Development Indicators | about 280 MB download, roughly 9M rows |
| `imf-weo` | IMF World Economic Outlook | |
| `sipri-milex` | SIPRI Military Expenditure Database | about 1 MB workbook |
| `sipri-at` | SIPRI Arms Transfers Database | TIV imports and exports per country per year, about 100 KB |
| `ucdp-ged` | UCDP Georeferenced Event Dataset (GED 26.1 by default) | needs a key: a header key named `x-ucdp-access-token` (no prefix) holding your free UCDP API token. Events and fatalities per country per month, also split by type of violence. About 420 API pages per check (UCDP allows 5,000 requests a day); checked monthly by default. The GED version can be changed in Settings (or `PATCH /api/sources/ucdp-ged {"version": "27.1"}`); a check warns when a newer yearly release is out but never switches on its own |
| `acled` | ACLED (Armed Conflict Location & Event Data) | needs a key: a "username and password" key with your myACLED e-mail and password (each check trades them for a 24-hour token, never stored). Events and fatalities per country per month, also split by event type. The whole event set is paged through on each check; checked weekly by default (ACLED updates weekly) |
| `fred` | FRED, Federal Reserve Bank of St. Louis | needs your FRED API key (a query key named `api_key`); a curated, editable list of about 30 series (G20 GDP, CPI inflation, unemployment) |
| `undp-hdr` | UNDP Human Development Reports | composite indices time series (HDI, GDI, GII, IHDI, PHDI and components) plus the global MPI table; about 2 MB, about 215k rows |
| `owid` | Our World in Data | a curated, editable list of 25 grapher charts (economic, social, conflict/military, political; area `mixed`), one CSV per chart (only the chart's y columns); each tracked series is a chart slug from `ourworldindata.org/grapher/<slug>`. Countries by ISO3, plus World; other aggregates are dropped |
| `whr` | World Happiness Report | the yearly "Data for Figure 2.1" workbook (life evaluation, its confidence interval, rank and the six explanatory factors, 2011 on); the link is found on the WHR data page each check, or set with `PATCH /api/sources/whr {"url": "https://files.worldhappiness.report/..."}` (null goes back to the page). A link set this way pins that edition: newer editions are not looked for until it is cleared, and setting or clearing it makes the next check a silent baseline. Countries by ISO3 (North Cyprus and Somaliland Region by name). About 135 KB, about 13k rows; checked weekly |
| `oecd` | OECD Data Explorer (SDMX API) | curated: 20 dataflows by default (GDP, CPI, unemployment, leading indicators, interest rates, tax revenue, trade, FDI, population, GHG, R&D), each with a key filter; edit the list in Settings. About 110 MB and 1.1M values per check. The OECD caps anonymous use at about 60 downloads an hour, so the connector waits 4 s between series; don't run it many times in one hour |
| `unctad` | UNCTADstat (UNCTAD Data Hub) bulk files | curated: 20 country-level reports by default (GDP, population, prices, merchandise and services trade, FDI, remittances, shipping); edit the list in Settings. About 15 MB of 7z downloads and about 3.1M values per check; checked weekly by default |
| `who-gho` | WHO Global Health Observatory | a curated, editable list of 32 indicator codes (life expectancy, UHC index, mortality, immunisation, risk factors, health spending); per country and WHO aggregate, split by sex, age and similar where WHO does; about 390k rows, about 150 MB fetched per check in about 5 to 8 minutes (the gzipped raw file is about 7 MB) |
| `uis` | UNESCO Institute for Statistics (UIS) | a curated, editable list of 31 indicators (education completion, enrolment, literacy, learning, teachers, spending; cultural employment and heritage spending; R&D); country level, about 96k rows, about 6 MB fetched per check |

**Curated sources** (fred, owid, oecd, unctad, who-gho, uis): when one tracked series fails on its own (an unknown id, an HTTP error, an empty answer), the check is marked incomplete and that series keeps its stored values; every other series is still compared in full, so a real removal elsewhere is still reported (or held for review when it is large). If every series fails, the check fails.

## Architecture

- **db**: PostgreSQL 16 (values, runs, change log).
- **api**: FastAPI app (`app.api.main:app`) on port 8000. It runs `alembic upgrade head` on start, so it is the only service that migrates.
- **worker**: APScheduler process (`python -m app.worker`). It runs each source on its schedule, polls for runs queued from the API, and sends Mattermost alerts. It starts once the api is healthy.

## Setup (Docker Compose)

```sh
cp .env.example .env
# edit .env: set DASHBOARD_PASSWORD and MATTERMOST_WEBHOOK_URL
docker compose up -d --build
docker compose ps          # db, api, worker should be healthy/running
curl localhost:8000/api/health
```

The db port is not published. For local debugging, add `ports: ["5432:5432"]` to the `db` service.

**SSL errors** ("certificate verify failed", "self-signed certificate in certificate chain"; usually antivirus HTTPS scanning or a company proxy that re-signs HTTPS): export that antivirus's or proxy's root certificate as Base-64 X.509 and put it in `certs/` (see `certs/README.md`), then run `docker compose up -d --build` again. The build (Python, Chromium and npm downloads) and the running app (data sources, browser KPIs, Claude, Mattermost) then trust it, with normal certificate checks for everything else. If you can't get the certificate, `INSECURE_BUILD=1` in `.env` turns off certificate checks for the build downloads only (packages are still checked against the hashes in `uv.lock` and `package-lock.json`); the running app keeps full checks, so its data checks will still fail until the certificate is added or the HTTPS scanning is turned off.

Note: the compose file was validated with `docker compose config` only. It was not run in the authoring environment, which has no Docker daemon. The pipeline was checked end to end against a local Postgres instead.

## Configuration (.env)

| Variable | Default | Meaning |
|---|---|---|
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | `kpi` / `kpi` / `kpi` (in `.env.example`) | Database container credentials |
| `DATABASE_URL` | `postgresql+psycopg://kpi:kpi@localhost:5432/kpi` (`.env.example`: host `db`) | SQLAlchemy URL |
| `MATTERMOST_WEBHOOK_URL` | empty | Incoming webhook; empty disables alerts |
| `DASHBOARD_BASE_URL` | `http://localhost:8000` | Base URL used in alert links |
| `DASHBOARD_PASSWORD` | empty | Shared HTTP Basic password; empty or the placeholder `change-me` makes protected routes return 503 |
| `RAW_DIR` | `/data/raw` | Where downloaded raw files are kept |
| `RAW_RETENTION_RUNS` | `5` | Raw files kept per source |
| `SUSPECT_REMOVAL_RATIO` | `0.2` | Removal share above which a run is held as suspect |
| `CONSECUTIVE_FAILURE_ALERT` | `3` | Failed runs in a row before a failure alert |

## CLI

Run from `backend/` (or `docker compose exec worker ...`):

```sh
python -m app.cli sync-sources                       # register the connectors in the DB
python -m app.cli run <slug>                         # download, parse, diff, notify
python -m app.cli run <slug> --from-raw <path>       # test-only: reprocess a local raw file
python -m app.cli backfill-rollup                    # rebuild the change-frequency counts from all changes
python -m app.worker                                 # scheduler
```

`run` prints `slug: status rows=N added=N altered=N removed=N`. Exit codes: 1 failed, 2 bad arguments, 3 source busy. The first run of a source is a `baseline`; later runs report `no_change` or `ok`.

The KPI frequency and explorer views read per-day counts from `change_rollup`. Migration `0006` fills it from existing changes when an older database is upgraded; `backfill-rollup` rebuilds it by hand (safe to repeat).

## API

`GET /api/health` is public. All other routes need HTTP Basic auth (any username, password = `DASHBOARD_PASSWORD`).

Every POST, PUT, PATCH and DELETE under `/api/` must also send `X-Requested-With: kpi-monitor`, or the api answers 403 `missing X-Requested-With`. Browsers resend Basic auth on a form post from another site, but such a form cannot set this header, so it blocks cross-site requests. The dashboard sends it on every call. When scripting with curl:

```sh
curl -u x:$DASHBOARD_PASSWORD -H 'X-Requested-With: kpi-monitor' -X POST localhost:8000/api/sources/{slug}/run
```

- `GET /api/sources`, `PATCH /api/sources/{slug}`, `POST /api/sources/{slug}/run`
- `GET /api/runs`, `GET /api/runs/{id}`, `GET /api/runs/{id}/changes`
- `POST /api/runs/{id}/approve`, `POST /api/runs/{id}/reject`
- Claude assistant (see below): `GET`/`PUT /api/assistant`, `POST /api/sources/{slug}/advice`, `POST /api/assist/parse`, `POST /api/assist/batches`, `POST /api/assist/batches/{id}/start`, `GET /api/assist/batches[/{id}]`, `PATCH /api/assist/rows/{id}`, `POST /api/assist/rows/{id}/retry`, `POST /api/assist/batches/{id}/add`

## Tests

Needs a running Postgres and `TEST_DATABASE_URL` pointing at a database whose name contains `test`:

```sh
cd backend
TEST_DATABASE_URL=postgresql+psycopg://kpi:kpi@localhost:5432/kpi_test uv run pytest -m "not slow"
```

## Data and licensing

**Licences are yours to provide.** The tool does not fetch key-protected data or data that needs your own licence until you say so: a source that needs a key or a login runs only after you add your own (Settings → Keys) and pick it for that source; without one, it does not run. By running a source you accept that source's terms of use. The attribution lines below must stay on anything you show or publish, whatever your licence.

**Sources that need your licence start disabled.** SIPRI Military Expenditure (`sipri-milex`), SIPRI Arms Transfers (`sipri-at`) and the World Happiness Report (`whr`) are created disabled (Settings shows "Needs a licence"); enable them in Settings once you hold the licence or permission. An existing install keeps `sipri-milex` enabled (it was registered before this rule): disable it there unless you hold a SIPRI licence.

One line per source: licence or terms, whether a key is needed, whether it is manual, and the attribution (the dashboard shows each built-in source's attribution line).

- **World Bank WDI** (`worldbank-wdi`): CC BY 4.0. Key: no. Manual: no. Attribution: "Source: World Bank, World Development Indicators (CC BY 4.0)".
- **IMF World Economic Outlook** (`imf-weo`): IMF copyright and terms of use (imf.org); read them before redistributing the data. Key: no. Manual: no. Attribution: "Source: IMF DataMapper".
- **SIPRI Military Expenditure Database** (`sipri-milex`): SIPRI terms and fair-use policy: free to download, cite and use for statistical or analytical purposes if the use is non-commercial and reproduces less than 10 per cent of the data set; commercial use (including internal tools for business advantage) needs a SIPRI licence. **Every check copies the whole data set, more than the 10 per cent fair-use allowance, so running this source needs your own SIPRI licence or SIPRI's permission.** Key: no. Manual: no. Attribution: "Information from the Stockholm International Peace Research Institute (SIPRI) Military Expenditure Database, https://doi.org/10.55163/CQGC9685".
- **SIPRI Arms Transfers Database** (`sipri-at`): the same SIPRI terms and fair-use policy as milex, so the same applies: **every check copies the whole data set, so running this source needs your own SIPRI licence or SIPRI's permission.** Key: no. Manual: no. Attribution: "Information from the Stockholm International Peace Research Institute (SIPRI) Arms Transfers Database, https://www.sipri.org/databases/armstransfers". Values are in millions of SIPRI trend-indicator values (TIV); a stored 0 means less than 0.5 million TIV, not "no deliveries" (an empty SIPRI cell gives no row). The connector uses the public, sign-in-free backend of the SIPRI database web app (the same request as its "Export to CSV" button); it is not a documented API and may change without notice, in which case the run fails with a clear error.
- **UCDP GED** (`ucdp-ged`): CC BY 4.0. Key: yes (your personal UCDP API token, which UCDP issues on request by e-mail to its API maintainer; a header key named `x-ucdp-access-token`, with no prefix). Manual: no. Attribution: cite Sundberg, Ralph and Erik Melander (2013), "Introducing the UCDP Georeferenced Event Dataset", Journal of Peace Research 50(4); and Davies, Shawn, Therése Pettersson and Magnus Öberg (2026), "Organized violence 1989–2025, and violent political protests", Journal of Peace Research (see ucdp.uu.se/downloads for the current citation). The dashboard's attribution line names both, plus the GED version of the data shown.
- **ACLED** (`acled`): ACLED's Terms and Conditions (End User License Agreement, Content Usage Terms, Attribution Policy). Automated access is allowed only through ACLED's API, which is what the connector uses; scraping is prohibited. The data may not be redistributed or republished as-is; some organisations need a separate ACLED licence. Key: yes (your myACLED account, as a "username and password" key). Manual: no. Attribution: "Source: ACLED (Armed Conflict Location & Event Data), www.acleddata.com (accessed <date>)"; the dashboard adds the date of the latest check. The stored rows are monthly totals, not ACLED's events.
- **FRED** (`fred`): FRED API terms of use; many series belong to third parties (those marked "Copyright" in their notes), and using them beyond personal use needs the owner's permission. Key: yes (your own free FRED API key, as a query key named `api_key`). Manual: no. Attribution: "Source: FRED, Federal Reserve Bank of St. Louis".
- **UNDP Human Development Reports** (`undp-hdr`): CC BY 3.0 IGO. Key: no (the public download files; the HDRO DataPRISM API, which needs a key, is not used). Manual: no. Attribution: "Source: UNDP Human Development Report Office, Human Development Reports data (CC BY 3.0 IGO)". UNDP asks users to keep to the latest data: each report recalculates the whole series, so the first check that finds a new edition is stored as a silent baseline (no change alerts); the MPI table has its own yearly edition, and a new MPI edition is stored silently for the MPI values only, and the single-year ranks and groups (HDI rank, GDI group, GII rank, PHDI rank difference) are stored under the period "latest".
- **Our World in Data** (`owid`): OWID's own data and charts are CC BY 4.0, but most data on OWID comes from third parties and stays under their terms. Key: no. Manual: no. Attribution: "Source: Our World in Data (CC BY 4.0) and the original data providers named on each chart". The connector reads each column's licence from OWID's indicator metadata and skips, with a run warning naming the chart and column, every column that OWID marks as non-redistributable or whose licence names carry restrictive terms (NC, ND, SIPRI, ©/copyright, "terms", "policy"). A column with no redistribution flag is used only if all its licences are open (CC BY, CC0, public domain); otherwise its chart fails as "licence unknown". Licence names are stored in each indicator's description. The default charts only use data licensed CC BY, CC0 or CC BY 3.0 IGO; for any chart you add yourself, you are responsible for checking and keeping to its licence.
- **World Happiness Report** (`whr`): the Figure 2.1 data is a free download on the report's Data Sharing page; no open licence is stated, and the underlying Gallup World Poll data is proprietary. Key: no. Manual: no. Attribution: "Source: World Happiness Report (Helliwell, Layard, Sachs, De Neve, Aknin & Wang, eds.), data for Figure 2.1, based on the Gallup World Poll"; cite the report.
- **OECD** (`oecd`): OECD terms and conditions: data may be downloaded and reused, including commercially, with credit to the OECD (content published since July 2024 is CC BY 4.0 by default); some datasets include third-party data with its own terms. Key: no. Manual: no. Attribution: "Source: OECD Data Explorer (sdmx.oecd.org), reused with credit to the OECD". The SDMX API is the OECD's documented access path for developers.
- **UNCTADstat** (`unctad`): CC BY 3.0 IGO ("All data and metadata provided on the UNCTAD Data Hub may be copied freely, duplicated and further distributed provided that United Nations Trade and Development Data Hub is cited as the source"). Key: no (the public bulk-download files; UNCTAD's query API needs a registered client id and secret and is not used). Manual: no. Attribution: "Source: United Nations Trade and Development Data Hub (UNCTADstat), CC BY 3.0 IGO".
- **WHO Global Health Observatory** (`who-gho`): WHO's terms for datasets: free to use, reproduce and distribute for public health purposes; no resale, no use to promote a commercial enterprise, no suggestion of WHO endorsement. Key: no. Manual: no. Attribution: "Source: World Health Organization (WHO), Global Health Observatory" (WHO asks for the dataset title, year and date of access too). The connector uses the GHO OData API, which WHO has said will be replaced by a new "World Health Data Hub" API; until then it keeps working, and when it goes the run fails with a clear error and no data is removed.
- **UNESCO UIS** (`uis`): CC BY-SA 4.0. Key: no (the public UIS Data API). Manual: no. Attribution: "Source: UNESCO Institute for Statistics (UIS), uis.unesco.org (CC BY-SA 4.0)", with the date of extraction; the dashboard's attribution line names the data version shown. A new UIS release revises past values across the board, so the first check that finds one is stored as a silent baseline (Mattermost gets a "new release … values restated, stored as a baseline" note).
- **Freedom House (Freedom in the World)**: no connector. The "All data" Excel files are no longer published: the data is only sent on request through Freedom House's data request form (freedomhouse.org/data-request), which binds you not to resell or redistribute it without written permission. Free for personal, academic, governmental and nonprofit use; commercial use needs a written agreement. Key: no. Manual: yes (a parser can be added once you have the file Freedom House sends you). Attribution: credit Freedom House, the title, the copyright notice and the publication date.
- **V-Dem (Varieties of Democracy)**: no connector. CC BY-SA 4.0 and free, but each download goes through a form (with a bot trap), and the site's robots.txt disallows `/media/datasets/`, so it is not fetched automatically. Key: no. Manual: yes (a parser for the country-year CSV can be added once you provide a real download; the main V-Dem indices are already tracked through Our World in Data). Attribution: "Coppedge et al. 2026, V-Dem Country-Year Dataset v16, Varieties of Democracy (V-Dem) Project, https://doi.org/10.23696/vdemds26"; derivatives must be shared under the same licence.
- **TheGlobalEconomy.com**: no connector (no public API). Licence: the site's own terms; check them before uploading or sharing its data. Key: no. Manual: yes (upload; a parser is added once you provide a real export). Attribution: credit TheGlobalEconomy.com.
- **Global Firepower**: no connector (no API; automated access is not used). Licence: the site's own terms; check them before uploading or sharing its data. Key: no. Manual: yes (upload; a parser is added once you provide a real export). Attribution: credit Global Firepower (globalfirepower.com).

## Dashboard

A Vue 3 single-page app in `frontend/`, served by nginx on <http://localhost:8080> (`docker compose up web`). nginx proxies `/api/` to the `api` service. Sign in with `DASHBOARD_PASSWORD` (any username); the password is kept in `sessionStorage` for the tab.

Local development:

```
cd frontend
npm install
npm run dev      # http://localhost:5173, proxies /api to http://localhost:8000
npx vitest run   # unit tests
npm run build    # type-check and build to dist/
```

All colours are CSS custom properties in `frontend/src/styles/tokens.css`, with light and dark themes.

**Chart colours.** Lines are drawn in a fixed order: Mid Green (the brand colour) first, then blue, magenta, olive, violet and teal, each with its own dash pattern, so lines stay distinguishable for colour-blind readers and in print. The brand's other greens are too light or too dark to tell six lines apart, so they are used for the interface, not for lines. Amber and red are never used for lines: they always mean "altered" and "removed". A chart shows at most 6 lines; pick which ones under the chart.

### Pages

| Page | What it does |
|---|---|
| Overview | One card per source: last run, rows tracked, changes in 30 days, "Run now" |
| Changes | Run feed filtered by source, area, change type (added/altered/removed), status and date; open a run for its change list (page changes show a `+`/`−` text excerpt) |
| Explorer | Source → indicator → country, with a chart, data points and change history |
| KPI frequency | How often each indicator changes (30 days, 12 months, all time) |
| Uploads | Manual uploads |
| Settings | Schedules for built-in sources, keys, the Claude assistant ("Add KPIs with Claude", "Ask Claude" per source), and custom sources (add, test, import, disable, delete) |

![Overview](docs/screenshots/overview-light.png)
![Overview, dark theme](docs/screenshots/overview-dark.png)
![Run detail of a page-change run](docs/screenshots/run-detail.png)
![KPI frequency](docs/screenshots/kpi-frequency.png)
![Explorer chart](docs/screenshots/explorer-chart.png)
![Settings, custom sources](docs/screenshots/settings-custom-sources.png)

## Custom sources

Besides the built-in datasets you can watch any web page or JSON API link (Settings → Custom sources). Each KPI is one link; KPIs are grouped under a source name.

- **Add KPI**: source name, KPI name, link. "Test link" shows what would be read. Under Advanced you can set a CSS selector (focus area), force page/API mode, or ask for a headless browser for JavaScript-built pages.
- **Import from Excel/CSV**: a `.xlsx` or `.csv` with the columns `Source name`, `KPI name`, `Link` and optionally `Key name` (see Keys below; the dialog offers a template). The preview marks each row as new, existing, duplicate (skipped) or invalid before anything is created.
- **Delete a source**: "Delete source" on a custom source removes the source, its KPIs, their history and change records, and its saved page copies. Keys and logins are kept. It is refused while a check of that source is running; try again when it finishes. Nothing is posted to Mattermost.
- **KPI names** are unique within a source (ignoring upper/lower case); adding or renaming to a clashing name is refused, and the import skips such rows with the reason shown.
- **Renaming a KPI** keeps its current value but starts its change history fresh: past changes stay in the change feed and run details under the old name, while the explorer and KPI frequency count only changes recorded after the rename.
- **First check**: a new KPI's first check only records a baseline; no change alert is sent. Alerts (and Mattermost messages) start with the second check that finds a change; built-in sources still post a one-line "baseline loaded" note. The Mattermost message lists the changed KPI pages with a short `+`/`-` excerpt in a code block (page text is shown as code, so it cannot format the message or @mention anyone).
- **Politeness and safety**: `robots.txt` is respected, requests are limited to 1 per second per host, and links to internal addresses (loopback, private ranges) are blocked unless the host is listed in `WATCH_ALLOWED_HOSTS`. Redirects are re-checked on every hop. In browser mode, Chromium sends all its traffic (page, images, scripts, redirects, HTTPS and WebSockets) through a small built-in proxy that applies the same block, and WebRTC UDP is disabled.

Additional environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `WATCH_ALLOWED_HOSTS` | empty | Comma-separated hosts exempt from the internal-address block (for example `127.0.0.1,localhost` for local testing) |
| `KPI_SECRET_KEY` | empty | Encrypts stored keys; required to save or use keys (see Keys) |
| `KPI_CHROMIUM_PATH` | empty | Chromium executable used for "needs a browser" KPIs; empty uses Playwright's own browser |
| `KPI_TEST_TRUSTED_SPKI` | empty | **Tests only, never set it in production.** Base64 SHA-256 of one certificate's public key that the browser accepts without a CA. Honoured only when `KPI_TESTING=1` is also set, and logs a warning when applied. The login-engine tests (`tests/test_logins.py`) set both for their throwaway self-signed site. It trusts only that key, never "any certificate" |

## Keys

A key lets a KPI link read pages or APIs that need a login or an API token. Keys live in Settings → Keys; a KPI (or a built-in source that supports it) then picks one from its "Key" list. Built-in sources can't use a browser login: it is only offered to KPIs. Four types: a header (for example `Authorization: Bearer ...` or `X-Api-Key`), a link parameter (`?api_key=...`), username and password (HTTP Basic), and a browser login (a site's own sign-in page; see Logins below).

**Set `KPI_SECRET_KEY` first.** Secrets are stored encrypted with it. Without it, Settings → Keys shows a setup note, saving a key returns 503, and any fetch that needs a key fails with `key unavailable (KPI_SECRET_KEY not set)`. Generate one and put it in `.env`:

```sh
cd backend && uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Any other string also works (it is hashed into a key), but a generated Fernet key is best. Keep it safe and backed up separately from the database.

- **Changing or losing `KPI_SECRET_KEY` makes every stored key unreadable.** They show "Needs re-entry" in Settings; re-enter each secret with "Replace secret". Nothing else is lost.
- **https only.** A key is only ever sent over `https://`; saving a KPI that has a key and an `http://` link is refused.
- **Same host only.** If a link redirects to a different host, the key is dropped for that hop (it is kept on same-host redirects).
- **Not with "Needs a browser".** Header, link-parameter and HTTP Basic keys cannot be combined with it. Browser logins are the exception: they always use the browser.
- **Rejected keys.** If the site answers 401 or 403 to a request that carried a key, the KPI shows "Key rejected" and counts as "not checked" in the run's `incomplete:` summary. Replace the secret to fix it. If every KPI of a source is rejected, the run fails.
- **Deleting.** A key that is still used by a KPI or source cannot be deleted; the message lists where it is used.
- **Secrets stay secret.** They never appear in API responses, logs, run errors, snapshots, raw files, previews or Mattermost messages (a stored secret is replaced by `***` if a site echoes it back).
- **Import.** The CSV/Excel import accepts an optional fourth column, `Key name` (matched ignoring case and spaces). An unknown name marks the row invalid (`unknown key: ...`).
- **Built-in sources.** Per-source keys appear only for connectors that declare key hosts.
- **Changing a key is quiet.** Picking a different key, or editing what a key sends (secret, type, header, parameter, username, extra hosts, login address), makes the next check of every source and KPI using it a silent baseline: the new data is stored without change alerts, because a different key or licence tier can return different data. If that first check finds far fewer rows than before, nothing is deleted and a warning is posted; if the next check is short too, it again keeps them and warns; from the check after that, missing rows are held for your review as usual. (This applies to built-in sources; for custom KPIs the first check after a key change is simply silent.)
- **Not during a check.** A key change is refused while a check of an affected source is running; try again when it finishes. A batch of changes held for review that was fetched with the old key is set aside, so it can't be approved by mistake.

## Logins

Some sites only show their numbers after you sign in on their own sign-in page, with a username and password, and sometimes a one-time code they email you. A **browser login** lets the monitor do that sign-in for you.

**Adding a login.** In Settings → Keys, click "Add key" and choose "Browser login (site sign-in page)". Fill in:

- **Login page**: the address of the site's sign-in page. It must start with `https://`.
- **Username** and **password**: the ones you use on that site. The password is stored encrypted (set `KPI_SECRET_KEY` first, see Keys) and is never shown again.
- **Advanced** (usually not needed):
  - **Selectors**: if the monitor can't find the sign-in boxes by itself, tell it where the username box, password box, submit button and email code box are (CSS selectors, for example `#email`).
  - **Also used on**: other site names this login covers, separated by commas or spaces (for example `app.example.com, data.example.com`). Use it when you sign in on one site name but the numbers live on another.

Then add a KPI as usual and pick the login in its "Key" list. The KPI's link must be on the login page's site, or on a site listed under "Also used on"; otherwise saving is refused with a message that tells you to add it there. KPIs with a login always use the built-in browser, so "Needs a browser" is ticked for you. A login can only be used by KPIs, not by built-in sources (Settings doesn't offer it there, and the server refuses it).

Editing a login's address or its "Also used on" list is refused if an enabled KPI would no longer be covered; the message lists up to five of those KPIs. Move or disable them first.

**How it works.**

1. The first time, and whenever the site has signed you out, the monitor opens the sign-in page, types the username and password, and submits.
2. If that works, it remembers the signed-in session (stored encrypted) and checks your KPIs. Later checks reuse the session, so most checks don't sign in at all.
3. When the session runs out, the monitor signs in again by itself, as long as the site doesn't ask for a code.

**When the site emails you a code.** The monitor never reads your email. Instead:

1. It stops and marks the KPIs "Login needed". They count as "not checked", so nothing is removed and no false "page changed" alert is sent.
2. You get **one** Mattermost message: "*source* — *login* needs you to sign in", with a link to the dashboard. You won't get one per KPI or per run. KPIs waiting for a sign-in don't make the check fail: even when every KPI of a source is waiting, there is no "check failed" or "failed N times in a row" message, and no separate "incomplete fetch" line for them.
3. Open the link (or Settings → Keys) and click **Sign in now** on the login. The Overview page also shows a "Sign-in needed" flag on the affected source.
4. The monitor signs in again and the site sends you a new code. The dialog says "We sent a code to your email. Enter it within 10:00" and counts down from **10 minutes**.
5. Type the code and click Submit. On success the dialog says "Signed in. Checking your KPIs now", and the KPIs that were waiting are checked straight away.
6. If the code is wrong or too late, or something else goes wrong, the dialog says what happened. Click "Try again" (or "Sign in now") to start over. Only one sign-in per login can run at a time.

Until you sign in, the monitor does not keep trying by itself, so the site doesn't keep emailing you codes or lock your account.

**Status labels.** Each login in Settings → Keys shows one of: "Signed in", "Login needed" or "Signing in…". When a sign-in didn't work, the login shows "Login needed" with the reason (for example "code was not accepted").

**What isn't supported.**

- Reading codes from your email or text messages automatically.
- CAPTCHAs ("I'm not a robot" checks).
- "Sign in with Google/Microsoft/…" and other single sign-on through another company's sign-in page.
- Sign-in pages that aren't `https://`.

**Safety.** The password, codes and the saved session's cookies are never shown, logged, or saved in plain text. They are kept out of run errors, raw files, page snapshots and Mattermost. A code is kept (encrypted) only until it has been typed in, then wiped. The password is only ever typed into the saved login page's site (or an "Also used on" site), and the saved session is only used for those sites. The login site's own page scripts are trusted, as in any browser you sign in with.

**robots.txt.** The KPI pages behind a login are checked against the site's robots.txt as usual, but the sign-in page itself is not: sites often disallow `/login` for crawlers, and signing in is something you asked the monitor to do on your behalf.

## Claude assistant

The Claude assistant helps you add KPIs when you know *what* you want and *where* it comes from ("Inflation rate, IMF"), but not the link or the series code. It also reviews any source on request. It never changes anything by itself: you approve every addition.

**How it works (approach "a").** For each KPI you type:

1. Claude looks for a way to track it with the app's own tools: the list of built-in sources, each source's catalogue search, a series check, the safe "Test link" fetcher and, if you allow it, web search. It ends with one proposal: a series of a built-in source, "already tracked" by a built-in source, a link to watch, or "not found".
2. The app then tests that proposal again itself. It never takes Claude's word for a test.
3. You see the result in a table, tick the rows you want and click **Add selected**. Nothing is added before that click.

### Setting it up: the Claude key

1. Get an API key from the Anthropic console.
2. In Settings → Keys, click "Add key" and choose **Header**. Header name: `x-api-key`. Leave the prefix empty. Paste the Anthropic key as the secret. There is no host to fill in: the assistant only ever sends this key to `api.anthropic.com`, whatever else is configured. (Set `KPI_SECRET_KEY` first, as for every key.)
3. In the **Claude assistant** card (just below Keys), pick that key. Use a key of its own: a key that a source or custom KPI uses is refused with "this key is used by sources or KPIs; add a separate key for Claude", and the Claude key can't be given to a source or KPI ("this is the Claude key; it is only sent to api.anthropic.com"). The card shows "Ready" when it can be used, or "Add a Claude key" when none is picked. Saving a key of another type, or one with a prefix, is refused with "the Claude key must be a header key x-api-key for api.anthropic.com".

The card also has:

- **Model**: `claude-opus-5-5` by default; Sonnet and Haiku are cheaper. If Claude declines a request, Anthropic may answer with a fallback model instead; a model missing from the app's price table is counted at the highest listed price.
- **Web search**: on by default. When on, Claude may search the web (up to 3 searches per step) to find a source's publication page when no built-in source fits. Turn it off to keep Claude to the app's own catalogues and to the links you type. If your Anthropic organisation does not offer web search, the rows carry on without it and the card shows "Web search unavailable for this key/org" next to the switch. That note goes away after the next search that works, or when you switch web search off and on again (or pick another key).
- **Monthly cap (USD)**: $20 by default; 0 means no cap. Below it, "This month: $x.xx of $20.00" is the spend so far (calendar month, UTC), followed by the input and output tokens used this month.

### Adding KPIs: "Add KPIs with Claude"

The panel sits below the Claude assistant card, above Custom sources, and has two tabs:

- **One KPI**: KPI, Source and optional Notes (for example a country or a frequency), then **Find**.
- **Many KPIs**: paste one KPI per line as `KPI, Source`, or upload a `.xlsx` or `.csv` with the columns `KPI name`, `Source name` and optionally `Notes`. Then **Preview**.
  - A pasted line splits on its **last** comma: "GDP, current prices, IMF" is the KPI "GDP, current prices" from "IMF". A tab also separates the two, with an optional third column for notes, and quoted CSV (`"GDP, current prices",IMF`) works too.
  - The preview lists the rows, the invalid lines with the reason (for example a line with no source), and "merged duplicates: N" for repeated lines (ignoring case). No line is dropped silently.
  - **200 rows at most per batch.** More is refused with "split into batches of 200"; nothing is cut off.
  - It then shows "N rows · about $X · about M min". Click **Start**.

The results table fills in as rows finish (about half a minute each, two at a time). You can leave the page and come back: the panel remembers the last batch until you click "Done with this batch". Each row shows its status, the proposal, the app's own test with a sample value, badges ("Needs key", "Needs licence", "Low confidence") and Claude's note, with up to 2 alternatives Claude also considered (shown only; Edit the row to use one). A link row also says "Will be saved as “*KPI name*” in *source*".

| Status | Meaning | Can be added? |
|---|---|---|
| Checking | Waiting or being checked | No |
| Ready | The proposal passed the app's test | Yes |
| Needs attention | Either the test passed but something needs you (a key, a licence, low confidence: see the badges), or the test failed (shown in the Test column) | Only when the test passed; otherwise Edit it first |
| Already tracked | A built-in source already carries this indicator ("Already tracked once *source* is enabled" if that source is still off) | Nothing to add |
| Not found | Claude found no reliable way to track it; its note says why | No |
| Error | Something went wrong for this row (see Troubleshooting) | No; use Retry |
| Not checked (budget) | The batch stopped at its budget or the monthly cap before this row | No; use Retry |

- **Edit** opens a form under the row: "Track as" a built-in source's series (source and series id) or a link to watch (link, mode and CSS selector). **Save and re-test** tests it again straight away.
- **Retry** (on Error and "Not checked" rows) checks the row again with Claude.
- **Add selected** adds the ticked rows and lists any it skipped, with the reason. Adding twice is harmless.
  - A **built-in** proposal appends the series id to that source's tracked series, exactly as the series editor does. Its first fetch is the usual silent baseline.
  - A **link** proposal becomes a custom KPI under the source name you typed (matched ignoring case, created if missing), so rows with the same source name land in one source. Its first check is a silent baseline. A name that already exists in that source is skipped with the usual message.
  - **Adding never turns a source on.** A built-in source that needs your key or licence (FRED, for example) is created disabled if it doesn't exist yet, and an existing one keeps its on/off setting. Add the key or confirm the licence, then enable it yourself.
- Batches are kept for **90 days**, then deleted with their rows. The KPIs and series you added stay; the spend history stays too.

### Ask Claude on a source

Every built-in source (next to "Run now") and every custom source has an **Ask Claude** button. Claude reviews the source's setup, schedule, key status and its last 10 runs, and answers with a short summary and a list of findings, each with a suggested action and a link to the control to use (the Key list, the series editor, the schedule, the on/off switch, the custom KPIs or the latest run). It only advises; it changes nothing. You can ask about each source **once a minute**; sooner, it says "try again in N s".

### Costs

Claude is paid per use on your Anthropic account. The app estimates the cost from each answer's token counts with its own price table, and counts batches and Ask Claude together.

- **Estimate**: about $0.15 per row until 10 rows have been checked, then the average cost of the last 200 checked rows.
- **Batch budget**: 2 × the estimate, shown at Start. The batch stops cleanly when it is reached; the rows left show "Not checked (budget)" and can be retried.
- **Per row**: at most $2. When a row reaches it, Claude must give its answer on the next step.
- **Monthly cap**: $20 by default (0 = no cap). Start is refused when the estimate no longer fits under the cap, and a running batch stops when the cap is reached.
- **One batch at a time**, at most 200 rows. **Ask Claude**: once a minute per source.

### Privacy: what is sent to Anthropic

Sent: the KPI names, source names and notes you type; the list of built-in sources with whether each needs a key or licence and whether one is set; catalogue search and series check results; page excerpts from link tests (at most 2,000 characters each); and, for Ask Claude, the source's settings, its key's *name*, its last 10 runs (status, counts, warnings, errors) and, for a custom source, its KPI names, links, last check result and a 300-character excerpt of the last saved page.

Never sent: key values, login passwords, saved login cookies. Everything passes one scrubber first, which replaces every stored key's secret (in all its forms), every login password and saved-session cookie, and the value of any link parameter that looks secret (a name containing `key`, `token`, `secret`, `password`, `sig`, `signature` or `auth`). Page text that tries to give Claude instructions is treated as data: proposals are still tested by the app and added only by you.

Catalogue searches, series checks and link tests are made by the app itself, with the usual safety rules (robots.txt, no internal addresses, and 1 request per second per host within one link test; link tests for different rows are not paced against each other). A source's own key (for example FRED's) is sent only to that source, as scheduled runs do, never to Anthropic.

### Troubleshooting

| Message | What to do |
|---|---|
| "Claude assistant not ready: no Claude key chosen: pick one on the Claude assistant card" | Pick the key on the card |
| "the Claude key must be a header key x-api-key for api.anthropic.com" | Edit the key: type Header, header name `x-api-key`, no prefix |
| "this key is used by sources or KPIs; add a separate key for Claude" | Add a separate Header key for Claude (`x-api-key`, your Anthropic key) and pick that one on the card |
| "this is the Claude key; it is only sent to api.anthropic.com" | Give the source or KPI its own key |
| "Claude key missing" | The chosen key was deleted or can't be read (`KPI_SECRET_KEY` changed). Add it again and pick it on the card |
| "Claude key rejected" | Anthropic refused the key (the key also shows the error in Keys). Replace the secret, then Retry the rows |
| "monthly Claude cap reached" / "monthly cap reached" | Raise the cap on the card, or wait for next month |
| "a batch is already running" | Wait for the running batch to finish |
| "try again in N s" | Ask Claude was used for this source less than a minute ago |
| "Not checked (budget)" | The batch reached its budget or the monthly cap. Retry the rows you still want |
| "Claude unavailable, try again" | Anthropic was busy or unreachable. Retry later |
| "Claude declined this request" | Claude refused this row. Reword the KPI or notes, or Edit the proposal yourself |
| "no proposal (…)" | Claude ended without an answer (for example it ran out of steps). Retry, or add notes to narrow it down |
| "destination not allowed" | The link points to an internal address. It can't be added; Edit it to a public link |
| "disallowed by robots.txt" | The site asks robots not to read that page. Edit it to another page |
| "the test failed: edit and re-test" | Edit the proposal until its test passes |
| "a check is running for this source; try again when it finishes" | The source was busy; click Add selected again shortly |
| "worker restarted" / "Not checked (batch ended)" | The worker stopped mid-row. Retry the row |
| "Claude gave no usable answer" (Ask Claude) | Claude's answer could not be read. Ask again after a minute |

## Attribution

Every dashboard page that shows data from a built-in source carries that source's attribution line, as listed in "Data and licensing". Keep these when sharing screenshots or exports.

## End-to-end test

`frontend/tests/e2e/smoke.mjs` drives a real browser through the whole stack: login, overview, changes and run detail, explorer chart, KPI frequency, adding and testing a custom KPI, a baseline run then a changed-page run (the `+` excerpt), CSV import with a duplicate, and delete. It needs the api, the worker and the built frontend running. Requirements: Node 20.11 or newer, Playwright with a Chromium it can launch (the test looks for the `playwright` module via normal resolution; set `PLAYWRIGHT_MODULE` to a path if it is installed globally; the browser starts with `--no-sandbox` so it also works as root in containers), and the backend dependencies (`uv`). `dev` below is a **test-only password** for a throwaway local stack; never use it for a real deployment.

```sh
export DATABASE_URL=postgresql+psycopg://kpi:kpi@localhost:5432/kpi
export DASHBOARD_PASSWORD=dev                      # test-only password
export WATCH_ALLOWED_HOSTS=127.0.0.1,localhost     # lets the test watch its local page server
export RAW_DIR=/tmp/kpi-raw && mkdir -p "$RAW_DIR"
# optional: MATTERMOST_WEBHOOK_URL=http://127.0.0.1:8766/hook (a stub server of your own)

(cd backend && uv run alembic upgrade head)
(cd backend && exec uv run uvicorn app.api.main:app --port 8000) & API_PID=$!
(cd backend && exec uv run python -m app.worker) & WORKER_PID=$!
(cd frontend && npm run build && exec ./node_modules/.bin/vite preview --port 8080) & WEB_PID=$!

(cd frontend && npm run e2e)                       # the smoke test
(cd frontend && node tests/e2e/screenshots.mjs)    # optional: regenerate docs/screenshots/

kill $API_PID $WORKER_PID $WEB_PID                 # stop the three background servers
```

Set `KPI_CHROMIUM_PATH` to a Chromium executable if Playwright's own browser is not installed; the smoke test and the worker's "needs a browser" KPIs both use it.

The test serves its own page on 127.0.0.1:8765 (`E2E_PAGE_PORT`), removes the KPIs it creates (also on failure or Ctrl-C), and waits up to 90 s per run for the worker.

### Keys end-to-end test

`frontend/tests/e2e/keys.mjs` (`npm run e2e:keys`) adds a header key in the UI, adds a KPI that uses it, tests the link, runs it, then replaces the secret with a wrong one and checks "Key rejected" plus the `incomplete:` warning. Finally it searches the database, raw files, Mattermost bodies and logs for both secrets. It needs the same stack as above, plus:

- a self-signed certificate for `localhost`; the test serves a small HTTPS stub on 127.0.0.1:8443 (`E2E_KEYS_PORT`) that answers 200 only when it sees the right `X-Api-Key`, else 401;
- the api and worker (only those processes) trusting that certificate through `SSL_CERT_FILE`, which httpx honours: point it at the system CA bundle plus the self-signed certificate;
- a generated `KPI_SECRET_KEY` for the run.

```sh
D=/tmp/kpi-keys-e2e && mkdir -p $D
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=localhost" -addext "subjectAltName=DNS:localhost" -keyout $D/localhost.key -out $D/localhost.crt
cat /etc/ssl/certs/ca-certificates.crt $D/localhost.crt > $D/bundle.pem

export WATCH_ALLOWED_HOSTS=127.0.0.1,localhost   # the stub is on localhost
export KPI_SECRET_KEY=$(cd backend && uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
# plus DATABASE_URL, DASHBOARD_PASSWORD, RAW_DIR as above, and MATTERMOST_WEBHOOK_URL pointing at your stub

# SSL_CERT_FILE only for these two processes, never exported to the shell:
(cd backend && SSL_CERT_FILE=$D/bundle.pem exec uv run uvicorn app.api.main:app --port 8000 > $D/api.log 2>&1) & API_PID=$!
(cd backend && SSL_CERT_FILE=$D/bundle.pem exec uv run python -m app.worker > $D/worker.log 2>&1) & WORKER_PID=$!

(cd frontend && E2E_KEYS_CERT_DIR=$D E2E_MM_LOG=/tmp/mm.log E2E_LOG_FILES=$D/api.log,$D/worker.log \
  E2E_PSQL_URL=postgresql://kpi:kpi@localhost:5432/kpi npm run e2e:keys)
```

The leak scan always covers every place, so these are all required (the test exits with code 2 and names what is missing): `RAW_DIR` (the raw files), `E2E_MM_LOG` (a file your Mattermost stub appends request bodies to), `E2E_LOG_FILES` (comma-separated api/worker log files), `E2E_PSQL_URL` (a plain `postgresql://` URL; needs `psql`) and `E2E_KEYS_CERT_DIR`. The test removes its KPIs and key afterwards; the empty custom source it created stays (there is no API to delete a source).

### Logins end-to-end test

`frontend/tests/e2e/logins.mjs` (`npm run e2e:logins`) checks browser logins on the real stack. It serves a small HTTPS sign-in site with an email-code step. Instead of emailing, the site writes each code to a file and the test reads it, standing in for your inbox. The test:

1. adds a login (through the API);
2. adds a KPI on the protected page;
3. runs it: the site asks for a code, so the KPI becomes "Login needed" and exactly one Mattermost post is sent for the source, the sign-in message (a second run sends nothing: no "check failed");
4. clicks "Sign in now" in the dashboard, types a wrong code (the dialog says it was not accepted), clicks "Try again", types the new code from the file, and waits for "Signed in"; the KPI is then checked straight away and baselined silently in that run (status `no_change`, or `baseline` on a brand-new source);
5. changes the protected page and runs it: `ok`, with a `+` excerpt, reusing the saved session;
6. makes the site sign everyone out and stop asking for codes: the next run signs in again by itself;
7. searches the database, raw files, Mattermost bodies, logs and API responses for the password, every code and every session cookie;
8. removes its KPI and login.

It needs the Keys test's setup (certificate, `KPI_SECRET_KEY`, Mattermost stub), plus a browser for the worker and a test-only trust of the certificate:

```sh
D=/tmp/kpi-logins-e2e && mkdir -p $D   # localhost.crt + localhost.key made as in the Keys test
export KPI_CHROMIUM_PATH=/path/to/chrome   # if Playwright's own browser is not installed
# TEST ONLY, never in production: the worker's browser trusts exactly this certificate's key
SPKI=$(openssl x509 -in $D/localhost.crt -pubkey -noout | openssl pkey -pubin -outform der | openssl dgst -sha256 -binary | base64)
(cd backend && KPI_TESTING=1 KPI_TEST_TRUSTED_SPKI=$SPKI exec uv run python -m app.worker > $D/worker.log 2>&1) & WORKER_PID=$!
# the api as in the Keys test, logging to $D/api.log

(cd frontend && E2E_LOGINS_CERT_DIR=$D E2E_MM_LOG=/tmp/mm.log E2E_LOG_FILES=$D/api.log,$D/worker.log \
  E2E_PSQL_URL=postgresql://kpi:kpi@localhost:5432/kpi_e2e npm run e2e:logins)
```

The site listens on 127.0.0.1:8444 (`E2E_LOGINS_PORT`). The same variables as the Keys test are required (`RAW_DIR`, `E2E_MM_LOG`, `E2E_LOG_FILES`, `E2E_PSQL_URL`, here with `E2E_LOGINS_CERT_DIR`). If `KPI_TEST_TRUSTED_SPKI` is set in the test's own shell, it must match the certificate. Use a throwaway database such as `kpi_e2e`, never your real one. The empty custom source stays afterwards, as in the Keys test.
