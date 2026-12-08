# link-tracker

Cloud Run service that turns the web addresses in a resource message into tracked links, one
per person, records each tap, and keeps a Google Sheet log of the flow's answers and the taps
(ITDO-584, the food-security week of 2026-12-09 to 2026-12-15).

I built it so the food resources can stay exactly as they are typed in the resource sheet. The
flow fetches the Food text as it does for every resource, sends it here with the contact's
uuid, and sends the person what comes back: the same text, byte for byte, with each `http://`
or `https://` address replaced by a short link to this service. When the person taps it, the
service writes down who, which address and when, then sends their phone on to the real page.

Phone numbers are left as typed. A call can't be counted without a forwarding number, and
this service doesn't try.

## Endpoints

### `POST /wrap` — the flow's webhook

Header `X-Link-Secret: <LINK_SECRET>`. Body, with every string value `url_encode`d the way
every flow webhook body is built:

```json
{"uuid": "@(url_encode(contact.uuid))", "text": "@(url_encode(<the resource text>))",
 "org": "@(url_encode(fields.orgcode))", "source": "food-week"}
```

Answer `200`:

```json
{"text": "<the whole text with tracked links>",
 "text_1": "<first piece>", "text_2": "<second piece>",
 "segments": 2, "links": 3}
```

- `text_1` … `text_N` are the wrapped text cut into pieces of at most 500 characters, with
  `segments` = N, by the same rule sheet-service's `/coordinates` uses for resource cells: split on
  blank lines and before `(1) `, `(2) ` … item markers, trim, drop empty sections, pack sections
  joined by a blank line up to 500 characters, and cut a longer section into 500-character
  pieces. The one difference: a cut never falls inside a tracked link (it moves to just before
  the link). The flow sends `text_1` … in order, so a message never passes the 640-character
  limit TextIt cuts at. Empty text has `segments: 0` and no `text_1`.

- Each address gets its own token for that person. The same person and address always get the
  same token back (a re-run of the flow doesn't make new links), and two people never share one.
- Empty text, whitespace, or `N/A` comes back as sent with `links: 0`, and so does text with no
  web address (both with their pieces). Nothing is stored for those.
- What counts as an address: it starts at `http://` or `https://` and runs to the next space,
  line break or `<>"`. A sentence's closing `.` `,` `;` `:` `!` `?` or quote is not part of it.
  A closing `)` `]` `}` is part of it only when the address opened one itself, so
  `(https://findfood.hungerfreeamerica.org)` loses the `)` and
  `https://www.unitedfoodbank.org/get-help/find-food/#googtrans(en|en)` keeps both of its own.
  An address with no scheme (`www.example.org`) and an email address are left alone.
- `401` wrong or missing secret; `503` no secret configured (it never runs open); `400` a body
  that isn't a JSON object, text over 20,000 characters, more than 25 different addresses, or
  addresses with no uuid; `502` the tokens couldn't be stored (nothing is returned that points
  at a token that wasn't stored). Any non-200 sends the flow down its Failure path.

### `GET /c/<token>` — the tracked link

- A known token: one row in the clicks table, then `302` to the address it was made for. The
  address is sent exactly as stored.
- An unknown or malformed token: one row with `known = false`, then `302` to
  `https://earlyalert.me`.
- Anyone can ask for any code, so codes that don't exist have a fixed cost. An instance looks a
  code up in the table only if it hasn't seen it, remembers a code that isn't there for 5
  minutes (never more than 1,000 of them), and stops looking codes up once 10 lookups in the
  last minute are in flight or came back unknown. Until that minute passes, a code the instance
  hasn't seen gets the home page with no query. A code it has seen is never limited. The price:
  while someone is hammering the service with made-up codes, a real link that this instance
  hasn't seen yet also goes to the home page; its row says `known = false` with the token, and
  the service logs one `unknown_limit` line a minute.
- The target only ever comes from the tokens table. Nothing in the request (a `?url=`, a path,
  a header) can choose where the phone goes, and a stored value that isn't an `http(s)` address
  is never used.
- `HEAD` gets the same redirect with no row (it's a link checker, not a person).
- If writing the click row fails, the person is still sent on; the failure and the row go to the
  service log.
- `Cache-Control: no-store`, so a second tap is a second request and a second row.

A tracked link is the service address plus `/c/` and 8 letters and digits, e.g.
`https://link-tracker-<hash>-ue.a.run.app/c/Ab3dE6gH` — 55 characters on the service's own
`a.run.app` address, so a message with three links grows by about 165 characters less the
length of the addresses it replaces. A shorter custom domain can be put in front later with
`LINK_BASE_URL`; existing links keep working because the token is all the service reads.

### `POST /sync` — the log (Cloud Scheduler, hourly)

The service is public (people tap its links), so Cloud Run doesn't check the scheduler's token.
The service does: the Google signature, the audience (`SERVICE_URL`) and the calling account
(`SYNC_INVOKER`). Anything else is `401`/`403`.

Each sync rebuilds three tabs of the log workbook (`LOG_SHEET_ID`):

| Tab | Rows | Columns |
|---|---|---|
| `Answers` | one per run of each flow in `FLOW_UUIDS`, from the TextIt runs API | `uuid`, `run`, `run start (ET)`, `last change (ET)`, `exited (ET)`, `exit type`, `flow`, then for every result the runs carry: `<result>`, `<result> category`, `<result> time (ET)` |
| `Clicks` | one per tap on a known link of `LINK_SOURCE` | `clicked (ET)`, `uuid`, `org`, `link`, `token`, `user agent` |
| `Sync` | one: the latest sync | `last sync (ET)`, `status`, `runs`, `clicks`, `result columns`, `detail` |

- `FLOW_UUIDS` is a list (the food week is two flows: the check-in and the next-day follow-up).
  Each flow is read on its own, and the `flow` column says which one a row came from, by the
  flow's name.
- Because the tab is rebuilt from the runs every hour, a run is one row however many times it
  changes (an answer the next day updates the same row). The row is keyed by the run's uuid: the
  runs API lists runs by last change, so a run that changes while it is being read can come
  back twice, and the copy that changed last is the one kept.
- The result columns follow the flows: a result added to a flow shows up at the next sync, in
  name order (`Result`, `Result 2` … `Result 10`). Each result's own `time` is when that answer
  was saved, not when the run started.
- Runs with no answer are rows too, so the tab shows who got the question as well as who answered.
- Values are written raw: an answer that starts with `=` stays text.
- The tab is written from A1 in one call and anything past the new end is cleared after, so
  nobody opening the sheet sees it empty. A missing tab is added, and the grid grows as needed.
- Contact names are never written; the uuid is the key. The service drops the name, the phone
  number and the run's steps as each page arrives and keeps only what the tab shows.
- The runs read uses `flow=` only, pages of 250, 1.5 s between pages, and waits out a TextIt
  `429` for the time its message gives.
- The `Sync` row is written as `running`, with the start time, before anything is read. When the
  sync ends the row becomes `ok`, with the runs counted per flow in `detail` (a flow that
  returned nothing shows `0 runs`, which is how a mistyped uuid looks), or `error` with the
  reason, and `/sync` answers `500` so the scheduler job shows the failure too. A sync that is
  stopped part-way (the request limit, the instance) leaves `running` beside an old time.

### Knowing when the log has stopped

I don't watch the workbook, so the project has an alert: a log-based counter of successful syncs
and a Cloud Monitoring policy that emails me when there has been none for 150 minutes (two
hourly runs missed or failed, whatever the reason: an error, a missing setting, a run cut off,
a paused job). The counter's filter:

```
resource.type="cloud_run_revision" AND resource.labels.service_name="link-tracker"
AND httpRequest.status=200 AND httpRequest.requestUrl:"/sync"
```

The policy is a metric-absence condition on `logging.googleapis.com/user/link_tracker_sync_ok`
(sum over 300 s, across revisions). Neither lives in this repository.

The workbook is written by the service's runtime account through the Sheets API (one write per
tab per sync), not through sheet-service, so the log never uses sheet-service's per-minute
Sheets quota that the live resource lookups depend on. Share the workbook with the runtime
service account as Editor.

### `GET /health`

`{"status": "ok", "configured": {...}}` — which settings are present, never their values.

## Storage

Two BigQuery tables, created once from `schema/` (see Deploying):

- `link_tokens` — `token`, `uuid`, `url`, `org`, `source`, `created_at`
- `link_clicks` — `token`, `uuid`, `url`, `org`, `source`, `clicked_at`, `user_agent`, `known`

Rows are streamed in, so a query sees them at once. To keep a tap fast, each instance keeps the
tokens it has seen in memory: a repeat tap needs no query, and a new instance reads a token once
and keeps it. Codes that don't exist are remembered and limited as described under `/c/<token>`.
`/wrap` reads the person's existing rows once (one small query) before making any new token.

Tokens are an HMAC of the uuid and the address under a key derived from `LINK_SECRET`. If the
secret is ever changed, links already sent keep working and the same person and address still
get their old token back (the service looks it up before making a new one).

## Settings

None has a default that points at real infrastructure; set them on the Cloud Run revision.

| Setting | What |
|---|---|
| `LINK_SECRET` | shared secret for `/wrap` (Secret Manager) |
| `SERVICE_URL` | this service's address: the `/sync` audience and the base of the links |
| `LINK_BASE_URL` | optional other base for the links |
| `TOKENS_TABLE`, `CLICKS_TABLE` | `project.dataset.table` of the two tables |
| `SYNC_INVOKER` | the account Cloud Scheduler signs `/sync` calls as |
| `TEXTIT_TOKEN` | API token for the runs read (Secret Manager) |
| `FLOW_UUIDS` | the flows whose runs fill `Answers`: one uuid or several, separated by a comma, a semicolon or a space (use a semicolon inside `--update-env-vars`, where a comma starts the next setting) |
| `FOOD_FLOW_UUID` | the earlier single-flow setting; read only when `FLOW_UUIDS` is empty |
| `LOG_SHEET_ID` | the log workbook |
| `LINK_SOURCE` | the source whose taps fill `Clicks` (default `food-week`) |
| `RUNS_AFTER` | optional ISO time: only runs changed after it |

The runtime account needs BigQuery Data Editor and Job User on the project, Secret Manager
access to the two secrets, and Editor on the workbook.

## Running it

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

The tests stand in for BigQuery, TextIt and the Sheets API; nothing touches the network. They
cover every address shape in the Food row of the resource sheet and the ones around it, token
reuse across calls, instances and a changed secret, the redirect and its row, the open-redirect
cases, the limits on unknown codes, who may call what, the log's rows and tab writes for one flow
and several, the `running` row, and failures on each side.

`requirements.txt` pins the seven packages the service imports and everything they bring in, so
a rebuild installs the code that was tested. `tests/test_requirements.py` fails if a package
the service installs isn't pinned.

Locally:

```bash
export LINK_SECRET=dev SERVICE_URL=http://localhost:8080 TOKENS_TABLE=<project.dataset.link_tokens> CLICKS_TABLE=<project.dataset.link_clicks>
cd src && python main.py
```

## Deploying

The service was created with the Cloud Run "Connect repository" flow (Cloud Build, branch
`^main$`, Dockerfile), so every push to `main` builds and deploys. `cloudbuild.yaml` is not what
the trigger runs. Settings, secrets, memory and timeout live on the revision
(`gcloud run services update`), never in the repository. The service allows unauthenticated
calls because people's phones open `/c/` and the flow can't sign a Google token; `/wrap` and
`/sync` check their own callers as above.

An instance that has been stopped takes about 3 seconds to answer its first tap; a running one
answers in well under a second. For a week when many people will tap, keep one instance warm
and clear it after (an idle 1 vCPU / 512 MiB instance is about 32 cents a day at list price):

```bash
gcloud run services update link-tracker --region=us-east1 --min=1
gcloud run services update link-tracker --region=us-east1 --min=default
```

Tables, once:

```bash
bq mk --table --description "link-tracker tokens" <project>:<dataset>.link_tokens schema/link_tokens.json
bq mk --table --description "link-tracker clicks" <project>:<dataset>.link_clicks schema/link_clicks.json
```

## Undo

Nothing calls the service until a flow's webhook does. To take it away: remove the webhook card
from the flow, delete the scheduler job and the service, then the two tables and the secret if
the data is no longer wanted.
