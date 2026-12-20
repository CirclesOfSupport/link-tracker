# link-tracker

Cloud Run service that turns the web addresses in a resource message into tracked links, one
per person, records each tap, and keeps a Google Sheet log of the flow's answers and the taps
(ITDO-584, the food-security week of 2026-12-09 to 2026-12-15).

I built it so the food resources can stay exactly as they are typed in the resource sheet. The
flow fetches the Food text as it does for every resource, sends it here with the contact's
uuid, and sends the person what comes back: the same text, byte for byte, with each `http://`
or `https://` address replaced by a short link to this service. When the person taps it, the
service writes down who, which address and when, then sends their phone on to the real page.

Phone numbers are never changed. When `CALL_LINK_NUMBERS` says so, a call link is added after
the sentence that holds a number, so a call can be counted the same way: the person taps the
link, the tap is written down, and their phone opens its dialer on the same number. The number
stays in the text exactly as typed, so anyone who'd rather dial it can.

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

### Call links

With `CALL_LINK_NUMBERS` empty (the default) phone numbers are handled exactly as before: left
alone, no link. Set to `all`, every calling number in the text gets a call link; set to a list
of numbers (any separator, compared by their ten digits, so `866-348-6479`, `(866) 348-6479` and
`+18663486479` are the same number), only those do. The rule, exactly:

- A phone number is ten digits in one of two shapes, `NXX-NXX-XXXX` or `(NXX) NXX-XXXX` (the
  space after the bracket may be left out), where N is 2-9, optionally led by `1` or `+1` and a
  space or a hyphen. It may not touch a letter, a digit, a `+` or a hyphen-and-digit on either
  side, so `211`, `247211`, zip codes, room numbers and street numbers are never numbers, and
  `866.348.6479` (dots) isn't either. A number inside a web address is part of the address.
- A number on a line that tells the reader to text it — the line begins with the word "Text"
  (any case), after any list marker such as `-`, `*`, `(3)` or `3.` — gets no link.
- The number itself is left byte for byte. ` Tap to call: <link>` is added at the end of the
  line that holds it, after the line's last character that isn't a space or a tab (trailing
  spaces stay after the link). A line with two or more calling numbers gets one link per
  number, in order, each naming its number: ` Tap to call 855-444-5556: <link> Tap to call
  (414) 955-8295: <link>`. A line that already holds a call link isn't given another, so
  wrapping a wrapped text changes nothing.
- The token rule is the web rule: per person and per number, the same token on a repeat. The
  stored address is `tel:+1` and the ten digits, which is what the Clicks tab shows for a call
  tap. Call links count in `links`, and the 500-character pieces are cut after every link is in.

So the hotline line reads
`… Call 866-348-6479, Monday-Friday 8AM-8PM EST. Tap to call: https://call.earlyalert.me/Ab3dE6gH`.

### `GET /<token>` — a link

- A known web token: one row in the clicks table, then `302` to the address it was made for.
  The address is sent exactly as stored.
- A known call token: one row in the clicks table, then a small page (`200`): it hands the
  number to the phone's dialer as it loads, and shows "Call 866-348-6479" as one large link to
  the same `tel:` address, so a phone that won't hand off by itself is still one tap from the
  call with the number in view. The page loads nothing from anywhere else and says nothing but
  "Early Alert" and the number. Whether iPhone and Android accept the hand-off from a link
  opened in a text message is checked on both phones before a week goes out.
- An unknown or malformed token: one row with `known = false`, then `302` to
  `https://earlyalert.me`.
- The code is read as the leading run of letters and digits, when that run is exactly 8 long;
  anything after it is ignored. The resources text puts each link in parentheses, and some phones
  take the closing parenthesis (or a full stop or comma) into the link, so `/hungerfree/Ab3dE6gH)`
  answers and records exactly as `/hungerfree/Ab3dE6gH` does, and a known tap records the code
  alone. A plain link (`/Ab3dE6gH`) takes only such punctuation after the code, so other root
  paths stay "not found". A run of 9 or more is not a code, and nothing after the code can change
  where the tap goes.
- Anyone can ask for any code, so codes that don't exist have a fixed cost. An instance looks a
  code up in the table only if it hasn't seen it, remembers a code that isn't there for 5
  minutes (never more than 1,000 of them), and stops looking codes up once 10 lookups in the
  last minute are in flight or came back unknown. Until that minute passes, a code the instance
  hasn't seen gets the home page with no query. A code it has seen is never limited. The price:
  while someone is hammering the service with made-up codes, a real link that this instance
  hasn't seen yet also goes to the home page; its row says `known = false` with the token, and
  the service logs one `unknown_limit` line a minute.
- The target only ever comes from the tokens table. Nothing in the request (a `?url=`, a path,
  a header, the host name) can choose where the phone goes, and a stored value that isn't an
  `http(s)` address or `tel:+1` and ten digits is never used.
- `HEAD` gets the same answer with no row (it's a link checker, not a person).
- If writing the click row fails, the person is still sent on; the failure and the row go to the
  service log.
- `Cache-Control: no-store`, so a second tap is a second request and a second row.

A link is a base address plus `/` and 8 letters and digits, e.g.
`https://go.earlyalert.me/Ab3dE6gH`, or, when the address is on the tracked list, the base, the
destination's word and the code: `https://go.earlyalert.me/hungerfree/Ab3dE6gH`.

### Which addresses become links: `TRACKED_LINKS`

Empty (the default): every web address in the text becomes a link, with no word. Set, it is a
list of `word=destination` entries separated by semicolons (commas or spaces also work), and
only addresses on the list become links; every other address goes out exactly as typed, gets no
code and isn't counted in `links`.

- A destination is a host (`feedingamerica.org`) or a host and the start of a path
  (`earlyalert.me/share-veteran-stories`), so two pages on one site can carry different words.
  `https://` in front is ignored, and so is `www.` on either side: `www.feedingamerica.org`
  and `feedingamerica.org` are the same host. The host must match exactly, so
  `feedingamericaie.org` and `feedingamerica.org.example.com` are not `feedingamerica.org`.
  When several entries match, the one with the longest path start wins.
- A word is 1 to 32 lower-case letters, digits and hyphens, not starting with a hyphen. An entry
  that breaks a rule is skipped and counted in `/health` as `tracked_unusable`.
- The word is for the reader, so they can see where a link goes before they tap it. It decides
  nothing: `GET` and `HEAD` on `/<word>/<token>` answer exactly as `/<token>` does for any word
  of 1 to 32 letters, digits and hyphens, and the code alone chooses the destination and the row.
  A word followed by something that isn't a known code answers as an unknown code does.
- Codes are per person and destination either way, so turning the list on gives a person the
  same codes they already had.

This round's list:
`hungerfree=findfood.hungerfreeamerica.org;feedingamerica=feedingamerica.org`. Only a path of exactly 8 letters and digits is a token;
every other path keeps its own answer (`/health`, `/wrap`, `/sync`, `404`). Web links use
`LINK_BASE_URL` and call links `CALL_LINK_BASE_URL`, each falling back to the service's own
address; both names are Cloud Run domain mappings onto this one service, and the service answers
a token on whichever name it arrives on, because the token is all it reads. Changing a base
changes the links written from then on; links already sent keep working.

`GET /c/<token>` answers exactly as `GET /<token>` does: it is the shape the first version wrote, kept for
links already sent.

### `POST /sync` — the log (Cloud Scheduler, hourly)

The service is public (people tap its links), so Cloud Run doesn't check the scheduler's token.
The service does: the Google signature, the audience (`SERVICE_URL`) and the calling account
(`SYNC_INVOKER`). Anything else is `401`/`403`.

Each sync rebuilds four tabs of the log workbook (`LOG_SHEET_ID`):

| Tab | Rows | Columns |
|---|---|---|
| `Answers` | one per person (contact uuid) with at least one run of a flow in `FLOW_UUIDS` | the 22 headings below, declared in the code |
| `Conversations` | one per run, from the TextIt runs API: the raw record | `uuid`, `user type`, `org code`, `run`, `run start (ET)`, `last change (ET)`, `exited (ET)`, `exit type`, `flow`, then `<result>`, `<result> category`, `<result> time (ET)` for each result in the declared order |
| `Clicks` | one per tap on a known link of `LINK_SOURCE` | `clicked (ET)`, `uuid`, `org`, `link`, `token`, `user agent` |
| `Sync` | one: the latest sync | `last sync (ET)`, `status`, `people`, `runs`, `clicks`, `result columns`, `detail` |

`Answers`, one row per person, first-day and next-day answers side by side:

| # | Heading | From the person's runs |
|---|---|---|
| 1–3 | `uuid`, `user type`, `org code` | the contact; user type and org code from the person's record (below) |
| 4–6 | `food confidence (0-10)`, `confidence band`, `confidence answered (ET)` | `food_confidence` value, `food_confidence_band` category, `food_confidence` time |
| 7–8 | `main concerns`, `main concerns answered (ET)` | `food_concerns` |
| 9 | `resources sent (ET)` | `food_user_type` time (the split straight after the resources are sent) |
| 10–11 | `will reach out (students)`, `will reach out answered (ET)` | `food_will_reach_out` |
| 12 | `next-day question sent (ET)` | start of the latest next-day run |
| 13–15 | `tried a resource`, `tried a resource (reply as typed)`, `tried a resource answered (ET)` | `food_tried` category, value, time |
| 16–17 | `got the help needed`, `got the help answered (ET)` | `food_helped` |
| 18–19 | `what got in the way`, `what got in the way answered (ET)` | `food_barrier` |
| 20–21 | `first-day conversation`, `next-day conversation` | `waiting` / `completed` / `interrupted` / `expired`, from the latest run of each kind (no exit is `waiting`; no run of that kind is blank) |
| 22 | `last change (ET)` | the latest change over the person's runs |

- A run whose `food_follow_up_due` category is `Next Day` is a next-day run; any other run is a
  first-day run. A person can have more than one of either (a conversation restarted by hand):
  for each result the copy saved last, by its own time, is the one shown.
- A wait that timed out saves the category `No Response` with no value: the answer and its time
  stay blank, and `tried a resource` reads `no reply`.
- Rows are in order of `confidence answered (ET)`, then uuid; people who have not answered it
  yet are at the end.
- Nothing in the runs can add, remove or move a heading on `Answers`. On `Conversations` the
  results come in the declared order (`food_confidence`, `food_confidence_band`,
  `food_concerns`, `food_user_type`, `food_will_reach_out`, `food_follow_up_due`, `food_tried`,
  `food_helped`, `food_barrier`); a result the list does not declare goes after them, by name,
  and the `Sync` row names it. Runs with no answer are rows on `Conversations` too.
- User type and org code, on every row of both tabs: one read of `USERS_TABLE` (`uuid`,
  `userType`, `orgCode`; a uuid held twice takes any non-empty value) for every uuid in the
  sync, then TextIt's contacts read for a uuid that table does not hold (someone who signed up
  today), 1.5 s apart and at most 30 a sync. Only those two fields are kept. A person neither
  knows gets blanks; the `Sync` row counts them, and says when the table could not be read.
- At every write of `Answers` and `Conversations` the service sets their formats: row 1 frozen,
  bold and wrapped (a heading longer than its column shows whole on two lines); the typed
  answers wrapped (`main concerns`, `will reach out (students)`,
  `tried a resource (reply as typed)`, `got the help needed`, `what got in the way`, and those
  results' value columns on `Conversations`); every other column clipped; every cell aligned to
  the top; and each column's width: a uuid (`uuid`, `run`) 270 px, a time 140 px or more,
  `user type` and `org code` 140 px, a typed answer 260 px, every other column wide enough for
  its heading on two lines and at least 100 px. A format or width set by hand is replaced at the
  next sync.
- `FLOW_UUIDS` is a list. Each flow is read on its own, and the `flow` column on
  `Conversations` says which one a row came from, by the flow's name.
- Because the tabs are rebuilt from the runs every hour, a run is one row however many times it
  changes. The run is keyed by its uuid: the runs API lists runs by last change, so a run that
  changes while it is being read can come back twice, and the copy that changed last is kept.
  Each result's own `time` is when that answer was saved, not when the run started.
- Values are written raw: an answer that starts with `=` stays text. Times are US Eastern.
- A tab is written from A1 over what was there, 1,000 rows a call, and anything past the new
  end is cleared after, so nobody opening the sheet sees it empty. The formats go in the same
  pieces of 1,000 rows (row 1's formats and the widths with the first). A missing tab is added,
  and the grid grows as needed.
- Each sync talks to Google over a new connection of its own and closes it at the end. A Sheets
  call that times out, loses its connection or gets `429` or `5xx` is sent again on another new
  connection, up to three tries (5 s, then 20 s apart; a minute after a `429`). Every call
  rewrites the same rows or formats, so sending one twice does no harm. Anything else (`400`,
  `403`) fails at once. A call may wait 180 s for Google's answer (at 60 s the first formats piece
  of `Conversations` was cut on its first try every hour). The `Sync` row's `detail` says which
  calls needed another try, and the log names any call that took more than 10 s, with its time.
- Contact names and numbers are never written; the uuid is the key. The service drops the name,
  the phone number and the run's steps as each page arrives and keeps only what the tabs show.
- The runs read uses `flow=` only, pages of 250, 1.5 s between pages, and waits out a TextIt
  `429` for the time its message gives.
- The `Sync` row is written as `running`, with the start time, before anything is read. When the
  sync ends the row becomes `ok`, with the people and runs counted and, in `detail`, the runs
  per flow (a flow that returned nothing shows `0 runs`, which is how a mistyped uuid looks),
  any undeclared result and the people with no user type or org code; or `error` with the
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

The workbook is written by the service's runtime account through the Sheets API (a few calls per
tab per sync), not through sheet-service, so the log never uses sheet-service's per-minute
Sheets quota that the live resource lookups depend on. Share the workbook with the runtime
service account as Editor.

### `GET /health`

`{"status": "ok", "configured": {...}, "flows": N, "call_links": ...}` — which settings are
present, never their values; how many flows are read; `call_links`: `"none"`, `"all"`, or how
many numbers the list holds (0 means the setting holds no number it can read); `tracked`: `"all"`
or how many destinations are listed, and `tracked_unusable`: entries that were skipped.

## Storage

Two BigQuery tables, created once from `schema/` (see Deploying):

- `link_tokens` — `token`, `uuid`, `url`, `org`, `source`, `created_at`
- `link_clicks` — `token`, `uuid`, `url`, `org`, `source`, `clicked_at`, `user_agent`, `known`

Rows are streamed in, so a query sees them at once. To keep a tap fast, each instance keeps the
tokens it has seen in memory: a repeat tap needs no query, and a new instance reads a token once
and keeps it. Codes that don't exist are remembered and limited as described under `/<token>`.
`/wrap` reads the person's existing rows once (one small query) before making any new token.

Memory: the Google Sheets client is built once per process and kept, and one sync runs at a time;
only its connection is new for each sync (the one it was built with had been closed by Google
after an hour idle, and every sync's first call broke on it).
Building it parses Google's description of the Sheets API into about 50 MiB of objects that
Python frees late and the process doesn't give back, so building it for every hourly sync grew a
warm instance by about 50 MiB an hour until it hit its limit. Kept, a process levels off at about
190 MiB however many syncs and wraps it serves (measured: 30 syncs with 900 wraps; 10 syncs of
2,000 runs each, 232 MiB).

Tokens are an HMAC of the uuid and the address under a key derived from `LINK_SECRET`. If the
secret is ever changed, links already sent keep working and the same person and address still
get their old token back (the service looks it up before making a new one).

## Settings

None has a default that points at real infrastructure; set them on the Cloud Run revision.

| Setting | What |
|---|---|
| `LINK_SECRET` | shared secret for `/wrap` (Secret Manager) |
| `SERVICE_URL` | this service's address: the `/sync` audience and the last fallback base of the links |
| `LINK_BASE_URL` | optional base for web links (e.g. `https://go.earlyalert.me`) |
| `TRACKED_LINKS` | which web addresses become links, each with its word (see above); empty: every address, no word |
| `CALL_LINK_BASE_URL` | optional base for call links (e.g. `https://call.earlyalert.me`); empty: `LINK_BASE_URL`, then `SERVICE_URL` |
| `CALL_LINK_NUMBERS` | which calling numbers get a call link: empty (none, the default), `all`, or a list of numbers |
| `TOKENS_TABLE`, `CLICKS_TABLE` | `project.dataset.table` of the two tables |
| `SYNC_INVOKER` | the account Cloud Scheduler signs `/sync` calls as |
| `TEXTIT_TOKEN` | API token for the runs read (Secret Manager) |
| `FLOW_UUIDS` | the flows whose runs fill `Answers` and `Conversations`: one uuid or several, separated by a comma, a semicolon or a space (use a semicolon inside `--update-env-vars`, where a comma starts the next setting) |
| `FOOD_FLOW_UUID` | the earlier single-flow setting; read only when `FLOW_UUIDS` is empty |
| `LOG_SHEET_ID` | the log workbook |
| `LINK_SOURCE` | the source whose taps fill `Clicks` (default `food-week`) |
| `RUNS_AFTER` | optional ISO time: only runs changed after it |
| `USERS_TABLE` | `project.dataset.table` of the people's records (`uuid`, `userType`, `orgCode`) that gives user type and org code on the log; empty: TextIt's contacts read only, 30 a sync |

The runtime account needs BigQuery Data Editor and Job User on the project (read access to
`USERS_TABLE` included), Secret Manager access to the two secrets, and Editor on the workbook.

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
calls because people's phones open the links and the flow can't sign a Google token; `/wrap` and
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
