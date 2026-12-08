# Claude KPI Assistant: Design

Date: 2026-12-08. Status: draft for the owner's approval.

## Intent

The owner thinks in **KPI + source** ("Inflation rate, IMF", "Military expenditure, SIPRI"), not in links or series codes. Today, adding a KPI means already knowing either:

- a link (Custom sources: Add KPI, or the Excel/CSV import), or
- a series code (the Tracked series editor on built-in portals).

This feature lets them type KPI + source pairs, one at a time or in bulk, and have Claude work out how to track each one. The tool then tests every suggestion, and the owner approves what gets added.

The second part is advice. An **Ask Claude** button on any existing source reviews its configuration and recent runs, and says what is wrong or could be better.

After this ships, the owner will add their keys, including a Claude (Anthropic API) key.

## Goals

- **Add KPIs from Settings in two ways:**
  - **Single:** a form with KPI name, source name, and optional notes (for example a country or a frequency).
  - **Bulk:** paste lines (`KPI, Source`), or upload `.xlsx`/`.csv` with the columns `KPI name`, `Source name` and optional `Notes`. Up to 200 rows per batch.
- **One suggestion per row**, with Claude's reasoning grounded in real data. Each suggestion is one of:
  - **Built-in:** an existing built-in source plus the exact series or indicator id, found through that source's own catalogue.
  - **Custom:** a link to watch (page or JSON API), with a page/API mode and an optional CSS selector.
  - **Not found:** no reliable way found, with the reason.
- **The app verifies every suggestion before showing it as ready:**
  - **Built-in ids:** the connector's validation, plus a small sample fetch where the source supports it.
  - **Custom links:** the existing "Test link" machinery, under the same safety rules.
- **Every row shows:**
  - where the KPI would come from;
  - the test result and a sample value;
  - whether a key or licence is needed (and whether one is already set);
  - Claude's notes and confidence.
- **Review then add.** The owner ticks rows and clicks **Add selected**. Built-in suggestions are appended to that source's tracked series. Custom suggestions become custom KPIs under the given source name. Nothing is added without approval.
- **Ask Claude on a source** (built-in or custom): a one-shot review of the source's config, schedule, key status and the last runs (status, warnings, errors, counts). It returns plain advice and suggested actions. Actions are never applied automatically.
- **The Claude key** lives in the existing Keys section (encrypted, never shown again). A small **Claude assistant** card in Settings picks the key and shows whether the assistant is ready.

## Non-goals

- No chat interface and no free-form conversation.
- Claude never changes sources, keys or schedules by itself. It only proposes.
- No use of Claude in the scheduled change-detection pipeline. Runs, diffs and alerts are untouched.
- No new built-in connectors. A source with no connector can only become a custom link.

## Anti-goals (failure even if it "works")

- A guessed series code or link saved without being tested.
- Secrets sent to Anthropic. This covers key values, login passwords and cookies. Key *names* and "a key is set: yes/no" are fine.
- A bulk import that silently drops rows. Every row ends as ready, needs attention, not found, or error, with a reason.
- Surprise spend. Show a rough cost before a bulk run starts, and stop at a per-batch budget.
- Web content steering the app. Page text Claude reads is data. It can influence a proposal, but proposals still go through tests and the owner's approval.

## Constraints

- **Stack:** FastAPI, SQLAlchemy/Alembic, Postgres, the APScheduler worker, Vue 3. CSRF header `X-Requested-With: kpi-monitor` on every unsafe call. Source config writes happen under `source_lock`.
- **Existing safety rules for fetching URLs apply to the test step unchanged:**
  - `robots.txt`;
  - 1 request per second per host;
  - internal addresses blocked unless they are listed in `WATCH_ALLOWED_HOSTS`;
  - redirects re-checked on every hop.
- **Errors:** run and row errors carry only the exception type and status, never URLs or raw exception text, as elsewhere in the app.
- **Licences and keys are the owner's** (2026-11-26 ruling). Suggestions for keyed or licensed sources say so. Adding a series to a source that is still disabled does not enable it.
- **What leaves the app:** only KPI names, source names, notes, catalogue snippets, test excerpts (trimmed), and redacted run summaries go to the Anthropic API.

## Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| **A. Claude matches each row using the app's own catalogue and test tools, then the owner approves** | Grounded, verifiable suggestions; covers built-in and custom sources; costs API tokens | **Picked by the owner (2026-12-08)** |
| B. Keyword search of built-in catalogues, no AI | Free and predictable; weak matching; can't find links for non-built-in sources; no advice | Rejected |
| C. Claude as advisor only; owner copies results into existing forms | Simplest; all checking and copying is manual | Rejected |

**Hosting (builder's call, stated):** use the Messages API with tool use, run in the worker. Managed Agents was considered and not used, for two reasons:

- Every tool this needs runs inside the app: the catalogue search, the safety-checked link tester and the DB reads. Under Managed Agents each would come back as a custom tool round trip anyway.
- The per-row job is a short, bounded loop.

Model: `claude-opus-5-5` with adaptive thinking.

## How it works

### 1. Settings UI

**Claude assistant card**
- Shows the state: "Ready", or "Add a Claude key".
- A key picker, listing keys from Keys. The owner adds an Anthropic API key there as a header key `x-api-key` on host `api.anthropic.com`, and the card's help text says exactly that.
- Shows month-to-date usage (tokens and an estimated cost).

**Add KPIs with Claude** (a new section next to Custom sources)
- **Single:** a form with KPI, Source and Notes, plus a **Find** button.
- **Bulk:** a paste box or file upload, with a preview of the parsed rows before the run.
- **Before a bulk run:** the panel shows "N rows, about $X, about M minutes", and the owner clicks **Start**.
- **Results table, one row per KPI:**
  - the status: Checking, Ready, Needs attention, Not found, or Error;
  - the proposal: the built-in source and series id with its name, or the link with its mode and selector;
  - the test result and a sample value;
  - any key or licence badges;
  - Claude's note;
  - a checkbox.
- The table updates as the worker finishes rows, so the owner can leave and come back.
- **Add selected** adds the ticked rows. **Edit** lets the owner adjust a proposal (series id, or link and selector) and re-test it before adding.

**Ask Claude** button on each source row (built-in and custom)
- Opens a panel with the advice: a short summary, then a list of findings, each with a suggested action and a "how to do it" pointer to an existing control.

### 2. Data model (new tables, one Alembic migration)

- **`assist_batches`:** id, created_at, status, row counts, token usage, estimated cost, budget.
- **`assist_rows`:**
  - id, batch_id;
  - the input: `kpi_name`, `source_name`, `notes`;
  - status;
  - `proposal` (JSON): its kind is `builtin`, `custom` or `none`, plus the fields for that kind;
  - `test` (JSON): ok, sample, error type;
  - `advice` (text), confidence;
  - `added_at`;
  - `error`.
- **Settings:** a singleton `assistant_settings` row holding the chosen `credential_id` and an optional monthly budget.

### 3. Worker job, per row

The job loops over a fixed set of tools, under a per-row cap on tool calls and tokens.

**Tools (all implemented in the app):**
- **`list_sources()`:** the built-in sources (slug, name, area, `supports_series`, `requires_key`, `requires_licence`, whether a key is set, enabled), plus the existing custom source names.
- **`search_catalogue(source_slug, query)`:** searches that built-in source's indicator catalogue and returns up to 20 matches (id, name, unit, coverage). This needs a new optional connector method, `search(client, query)`, for the curated portals and WDI/IMF. For keyed catalogues (FRED), it uses the owner's key if one is set; otherwise it returns "needs key to search".
- **`check_series(source_slug, series_id)`:** runs the connector's validation, then a small sample fetch where cheap. Returns ok, the series name, the latest period and value.
- **`test_link(url, kind, selector)`:** the existing preflight and test-link path. Returns ok, the detected mode and an excerpt (trimmed to about 2 KB).
- **Web search (Anthropic server tool, `max_uses` capped):** for finding a source's publication page when no built-in connector fits.
- **`propose(...)`:** a strict-schema final answer. It holds the kind; the source slug and series id, or the url, kind and selector; plus confidence, `needs_key`, `needs_licence`, notes, and up to 2 alternatives.

**After `propose`, the app re-runs the matching check itself.** It does not trust the model's account of a test. That result sets the row's status:
- **Ready:** the check passed.
- **Needs attention:** the check passed, but a key or licence is missing, or confidence is low.
- **Not found / Error.**

**Order of preference given to Claude:** an existing built-in source series, then the source's official API or data page as a custom link, then a reputable secondary page, flagged as secondary.

### 4. Adding approved rows

- **Built-in:** append the series id to `Source.config["series"]` through the same code path as the series PATCH, under the source lock. Its first fetch is the existing silent baseline.
- **Custom:** create a watch target through the same path as Add KPI. That path handles name uniqueness and the 409 cases, and the reason shows on the row.
- **Rejected adds:** a duplicate KPI name, or a source that is busy and returns 409. These leave the row ready, with the reason shown.

### 5. Ask Claude on a source

The request builds a redacted context:
- the source config (series list, schedule, enabled);
- the key name and whether one is set (never the value);
- `needs_key` / `needs_licence`;
- the last 10 runs (status, counts, warnings, `error` as stored, which is already redacted);
- for custom sources, the KPI names, links and last test outcome.

It makes one call with a strict output schema: a summary, then findings as a list of {severity, finding, action, where}. The result is shown, not stored, apart from the usage counters.

### 6. Failure and safety

- **No key, or a rejected key:** the card and panel say so. Rows end as Error with "Claude key missing" or "Claude key rejected".
- **API rate limit or overload:** the SDK retries. Rows that still fail end as Error ("Claude unavailable, try again") and can be retried from the table.
- **Refusal stop reason:** the row ends as Error with "Claude declined this request". The server-side fallback is enabled by default.
- **Budget:** each batch has a token budget computed from its rows, and the job stops cleanly when it is reached. The rows left are marked "Not checked (budget)". A monthly cap is optional.
- **Spend visibility:** usage is recorded from each response's `usage`.
- **Prompt injection:** the system prompt says tool results and web text are data. Proposals are re-tested by the app, and nothing is added without a click.

## Settled points

These were raised by the builder check. Each is the builder's call unless it is marked as the owner's.

1. **Model and web search.**
   - The model is a setting on the assistant card. The default is `claude-opus-5-5`, with adaptive thinking and the server-side refusal fallback (`fallbacks: "default"`).
   - Web search is a toggle and is on by default. If the API reports the web-search tool unavailable for the organisation, rows continue without it, and the card shows "web search unavailable".
2. **How the key is used.**
   - The worker loads the chosen credential with `credentials.load` and `credentials.decrypt`, and passes the value to the official `anthropic` Python SDK as `api_key`. The credential must be a header key for `api.anthropic.com`; the card validates that.
   - Anthropic calls go through the SDK directly, not through the watch fetcher. The robots, per-host and internal-address rules are for fetching KPI sources and do not apply to `api.anthropic.com`, which is a fixed host.
   - A 401 from Anthropic marks the credential with `last_error` "key rejected", the same as other keys.
3. **Outbound scrubber, tested.** Everything sent to Anthropic passes one `assist_redact()` step. It:
   - replaces every stored credential's secret forms (`credentials.secret_forms`) and the login passwords;
   - strips the values of query parameters that look like secrets (`key`, `api_key`, `token`, `apikey`, `access_token`, `password`, `sig`, `signature`) from URLs;
   - trims page excerpts to 2 KB.

   `test_link` and `search_catalogue` may still send the owner's key to *that source's own host* (FRED, for example), exactly as scheduled runs do. That traffic never goes to Anthropic.
4. **What a built-in proposal means, per source type.**
   - **Series-list sources** (FRED, OECD, UNCTAD, WHO GHO, UIS, OWID): the proposal is a series id to append. For OECD it is the full series id including its key filter, in the format the series editor already accepts.
   - **Whole-dataset sources** (World Bank WDI, IMF, SIPRI ×2, UCDP, ACLED, UNDP HDR, WHR): the proposal kind is `covered`, meaning "already tracked by <source> as indicator <code>". It is confirmed against the `indicators` table, or against the source's catalogue if the source has never run. The row says "Already tracked". If the source is disabled, the row says "Already tracked once <source> is enabled (needs key / licence)". There is nothing to add.
   - **`check_series`:** each series-list connector gets a small `check(client, id)` that uses a metadata or one-series endpoint (FRED `series`, OECD dataflow metadata, the WHO indicator list, UIS indicator metadata, the OWID chart `.config.json`, the UNCTAD report file list). None of these downloads a full dataset. If a connector can only confirm catalogue membership, the row says "found in catalogue (not fetched)", and that still counts as Ready.
5. **Custom proposals.**
   - These use exactly the Add KPI path. The source is matched by name, ignoring case, and created if missing, so rows in one batch with the same source name land in one source.
   - The KPI uses the custom source's normal schedule. Its first check is the usual silent baseline.
   - Name clashes return the existing 409 reason on the row.
6. **Spend.**
   - A price table for the supported models lives in code, with input, output and search prices per unit.
   - The estimate before Start is rows × a per-row average, from recorded usage once there is some history, and a fixed starting assumption before that.
   - Each batch's budget is 2 × its estimate, shown at Start.
   - **The default monthly cap is the owner's call (see Open question).** The cap applies to batches and to Ask Claude together, and Start is refused once it is reached.
7. **Lifecycle.**
   - The worker polls for queued batches, the same way it polls for queued runs.
   - One batch runs at a time. Rows run sequentially with up to 2 in parallel, and the existing per-host limit still applies to tests.
   - On worker restart, rows left in "checking" go back to "queued".
   - "Add selected" is idempotent: rows that already have `added_at` are skipped.
   - Batches are kept for 90 days, then purged.
8. **Access.** The same dashboard login and CSRF header as the rest of Settings. Only one active batch at a time (409 otherwise). Ask Claude is limited to once a minute per source.
9. **Bulk parsing.**
   - Pasted lines split on a tab if there is one. Otherwise they split on the **last** comma, so "GDP, current prices, IMF" becomes KPI "GDP, current prices" and source "IMF". Quoted CSV is also accepted.
   - Exact duplicates (ignoring case) are run once, and the preview shows "merged duplicates: N".
   - More than 200 rows is refused before Start with "split into batches of 200". Rows are never truncated.
10. **Ask Claude** is counted in usage and the monthly cap. Its `where` field is a fixed list: `keys`, `series_editor`, `schedule`, `enable_toggle`, `custom_kpi`, `run_detail`, `none`. The panel renders each value as a link to that control.

## Open question for the owner

- **Monthly spend cap:** the default cap on Claude spend per month. Proposed: $20, editable on the card, with 0 meaning no cap.

## Decided by the owner

- KPIs are entered as KPI + source pairs, single or bulk.
- Approach A: Claude matches and the app tests, then the owner approves.
- Claude also advises on existing sources.
- Keys, including the Claude key, are added by the owner afterwards.

## Left to the builder

- Exact prompt wording.
- Per-row tool-call and token caps.
- Catalogue search implementation per connector (an API search endpoint, or a cached indicator list).
- Polling versus server push for the results table. Polling is fine.
- Cost-estimate formula.
- Tests: Claude calls are mocked with recorded responses, and there are no network calls in tests.
