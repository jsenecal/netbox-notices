# Inbound notice ingestion

Date: 2026-11-28

"(decided)" marks a maintainer decision. "(my call)" marks a call made in this document, open to
correction. "(open)" marks a question for the maintainer, with the default this document builds
on until it is answered.

## Intent

The plugin tracks maintenance events but leaves reading the provider's email to something outside
it. Today that is the example AWS SES Lambda under `integrations/aws-ses/`: every deployment runs
its own copy of `circuit-maintenance-parser`, keeps the sender-to-provider map in an environment
variable, and leaves no trace in NetBox of a notice it could not attribute or parse. An operator
asking "why is this maintenance missing?" has CloudWatch logs at best.

This moves parsing into the plugin, behind an API that takes mail in the forms mail pipelines
already produce:

1. **The JSON webhook payload [FastSMTP](https://github.com/jsenecal/fastsmtp) posts**, documented
   in FastSMTP's `docs/webhooks.md`. A FastSMTP recipient can point its webhook straight at
   NetBox.
2. **A raw RFC 5322 message** (`message/rfc822`). The SES Lambda, or anything else holding the
   bytes, forwards them unchanged.

Every message received is kept as a record with its outcome, so a notice that was not recorded as
a maintenance says why, and can be processed again once the cause is fixed.

## Goals

- One parser per NetBox, inside the plugin, fed by any mail source.
- A FastSMTP webhook pointed at NetBox records maintenances with no glue code in between.
- Every received message is visible in NetBox with its outcome: parsed (and into which
  maintenances), no provider, unparseable, no maintenance in it, or an error.
- The sender-to-provider mapping is NetBox data, edited in the UI, not an environment variable.
- A caller can find out, by polling the record it was given, what became of a message it sent.
- Sending the same message twice records it once.

## Non-goals

- **Outages.** `circuit-maintenance-parser` produces maintenances only. Outages stay manual or
  API-created.
- **Fetching mail content from elsewhere.** The plugin never follows an S3 reference or a
  presigned URL in a payload (see D2.2).
- **Receiving SMTP.** The plugin takes HTTP only; FastSMTP, SES or another service receives the
  mail.
- **Inferring reschedules.** A provider that reissues a maintenance under a new ID produces a new
  maintenance; `replaces` stays a human (or API) decision, as today.
- **Pushing results to the caller.** The record is the result. NetBox's own event rules can fire
  a webhook on it for anyone who wants a push (D6.4); the plugin adds no callback mechanism.
- **Authenticating the sender.** DKIM/SPF results a payload carries are stored, not enforced
  (follow-up).

## Anti-goals

- **A message lost because parsing failed.** The record is written before parsing starts; a parser
  error leaves it `failed` with the error, never absent.
- **One message recorded twice** because a pipeline retried.
- **A NetBox worker taken down by one large message.** Size is bounded before parsing (D8).
- **Mail content in the changelog.** A payload can be megabytes of base64; it is never copied into
  `ObjectChange` rows.
- **A hard dependency on the parser** for installations that do not ingest mail.

## D1. The `InboundNotice` model (my call on names)

One row per received message.

| Field | Notes |
|---|---|
| `source` | `fastsmtp` or `rfc822`: which input it arrived through. |
| `message_id` | The `Message-ID` header, angle brackets stripped; blank when absent. Indexed. |
| `dedup_key` | Unique. The `message_id` when present, else a SHA-256 over sender, subject, `Date` and body (D4.3). |
| `sender` | The `From` address. For a forwarded notice, also `original_sender` (D3.2). |
| `subject` | Decoded, up to 255 characters. |
| `sent_at` | The `Date` header, parsed; null when missing or unparseable. |
| `received_at` | When the plugin accepted it. |
| `provider` | FK to `circuits.Provider`, null until resolved. |
| `parser` | The `circuit-maintenance-parser` provider name used, blank until resolved. |
| `status` | D4.1. |
| `status_detail` | A short reason (`no mapping for example.net`, the parser's error class and message). |
| `maintenances` | M2M to `Maintenance`: what this message created or updated. |
| `skipped_parts` | Attachments the plugin could not read (D2.2): filename, content type, why. |
| `auth_results` | DKIM/SPF results when the source supplied them, stored verbatim. Informational. |
| `job` | The NetBox `core.Job` that last processed it. |

The payload itself (the FastSMTP JSON or the raw bytes) is stored **out of the changelog**: in a
separate one-to-one model that is not a `NetBoxModel`, or excluded from `serialize_object`
(builder's choice). It is cleared by retention (D9).

`EventNotification` gains a nullable FK `inbound_notice`, so a notification attached to a
maintenance links back to the message it came from.

`InboundNotice` is a `NetBoxModel` (tags, custom fields, changelog for status changes), read-only
in the UI apart from "Process again" (D4.4) and delete.

## D2. Inputs

Two create routes, one model behind them (D6):

- `POST /api/plugins/notices/inbound-notices/fastsmtp/`, `Content-Type: application/json`.
- `POST /api/plugins/notices/inbound-notices/rfc822/`, `Content-Type: message/rfc822`, the body is
  the message bytes.

Both take an optional `?provider=<id>` (D3.3).

### D2.1 The FastSMTP payload: what is read (my call on the subset)

The plugin accepts FastSMTP's webhook payload from **FastSMTP 0.x** (decided), as documented in
its `docs/webhooks.md`, and reads only fields every 0.x release sends. Before 0.9 a forwarded
message's own parts were hoisted into the top-level `attachments`; the parser still sees them as
parts, so those payloads parse too. It reads only:

| Field | Used for |
|---|---|
| `message_id` | `message_id`, `dedup_key` |
| `from`, `subject`, `date` | `sender`, `subject`, `sent_at`, and the parser's subject and date parts |
| `body_text`, `body_html` | `text/plain` and `text/html` parts |
| `attachments[]` with `content` (base64) | One part each, by `content_type`. `message/rfc822` and `message/global` entries are parsed as messages and walked (D3.2). |
| `dkim_result`, `dkim_domain`, `spf_result`, `spf_domain`, when present | `auth_results` |

Every other field is ignored, present or not, so the plugin keeps working when FastSMTP adds
fields. **Null and absent mean the same thing for every field**, read or not (a sender that
serializes its own defaults, `key: null`, `size: 0`, must not be refused). The only 400 is a body
that is not a JSON object; a payload with no body and no readable attachment is recorded and ends
`no_maintenance`. `body_text` and `body_html` are re-encoded as UTF-8 for the parser. A body FastSMTP
truncated (`... [truncated]`) is parsed as it is.

The parts are handed to `circuit-maintenance-parser` as a `NotificationData` built from
`(content type, bytes)` parts plus the subject and date, which is what
`NotificationData.init_from_emailmessage` itself builds from a message. No MIME is reconstructed.

### D2.2 What the plugin will not fetch (my call)

An attachment with no `content` (FastSMTP's S3 mode, where it carries `bucket`/`key`/`url`, or
metadata only because it was too large) is **skipped and listed in `skipped_parts`**, never
fetched. The `raw_message` block is ignored for the same reason. Following a URL from a request
body would make NetBox fetch addresses a caller chose (SSRF), and reading a bucket would need
storage credentials in NetBox. A FastSMTP deployment that wants attachments parsed sets
`FASTSMTP_ATTACHMENT_STORAGE=inline` for the recipients that point here; the docs say so.

`image/*` parts are skipped silently: the parser ignores them anyway.

### D2.3 The raw message

Parsed with `email.message_from_bytes(..., policy=policy.default)` and handed to
`NotificationData.init_from_emailmessage`, exactly as the Lambda does today. Fields of D1 come
from its headers.

## D3. Which provider

### D3.1 The `ProviderParser` model (my call on names)

| Field | Notes |
|---|---|
| `provider` | FK to `circuits.Provider`, unique: one mapping per provider. |
| `parser` | A `circuit-maintenance-parser` provider name (`zayo`, `colt`, `ical`, ...). Validated against the installed library's registry when it is installed. |
| `sender_domains` | Domains whose senders are this provider. A sender matches a domain or any subdomain of it. |

Validation: a domain may appear in only one mapping (a `clean()` check across rows; there is no
database constraint on array elements). Edited in the UI under the provider's page and in its own
list view; available over the API.

**Matching:** the most specific domain wins, as in the Lambda's `_identify_provider` (a mapping
for `noc.example.net` beats one for `example.net`).

**Provider configuration lives in NetBox data only** (decided): no provider id, parser name or
sender domain is hard-coded in the plugin or read from its settings. A caller's `?provider=`
(D3.3) is likewise the caller's configuration, for FastSMTP the recipient's webhook URL
(`.../inbound-notices/fastsmtp/?provider=12`).

The Lambda's `DEFAULT_PROVIDER_MAP` is not migrated in as data: it names parsers, not NetBox
providers, so there is nothing to attach it to. The docs carry it as a starting table.

### D3.2 Forwarded notices (my call)

When the outer sender matches no mapping and the message carries exactly one forwarded message
(`message/rfc822` or `message/global`), the forwarded message's `From` is matched instead, and
recorded as `original_sender`. A notice someone forwarded from their own mailbox is the common
case this covers.

### D3.3 The caller names the provider

`?provider=<id>` is a preference: the caller already believes it knows which provider sent this
(it routed the mail by recipient address, say). When that provider exists and has a
`ProviderParser`, it is used and sender matching is skipped. When it does not exist, or has no
mapping, the plugin falls back to sender matching and notes it in `status_detail` (my call: a
caller's stale reference must not fail a notice the sender alone would have attributed).

### D3.4 The mapping's provider wins (my call)

The SES Lambda picked each maintenance's NetBox provider from the parser's own `provider` field.
Here the provider resolved by D3.1 to D3.3 is the one every maintenance in the message is
recorded under, and circuits are matched within it. When the parser names a different provider,
that is noted in `status_detail` and not acted on: a sender is mapped to one provider, and a
notice that names several providers is a follow-up, not a guess.

## D4. Processing

### D4.1 States

`queued -> processing -> parsed | no_provider | unparseable | no_maintenance | failed`

| Status | Meaning |
|---|---|
| `queued` | Stored; a job is enqueued. |
| `processing` | A job claimed it. |
| `parsed` | One or more maintenances created or updated; `maintenances` lists them. |
| `no_provider` | No mapping matched (or the named provider has none). |
| `unparseable` | The provider's parser raised (`ProviderError`) or could not read the message. |
| `no_maintenance` | The parser read it and found no maintenance (a "thank you", a newsletter). |
| `failed` | Anything else: a bug, NetBox refusing a write. `status_detail` says what. |

The last five are terminal until "Process again" (D4.4).

### D4.2 The job

A `JobRunner` subclass (`netbox.jobs`), enqueued with the `InboundNotice` as its instance, so the
job shows on the record and in the jobs list. The create route stores the record and enqueues;
it never parses inside the request.

The job runs inside NetBox's `event_tracking` context with a stand-in request carrying the
job's user, as NetBox's own script jobs do (`extras/jobs.py`). Without it nothing a job writes
reaches the changelog or fires event rules (`core/signals.handle_changed_object` returns when no
request is set), and D1's changelog and D6.4's push would both be silent. The changelog therefore
names **the submitting token's user**: a mail pipeline should have a user of its own (the docs
say so).

On NetBox 4.6 and later the job is enqueued with `notifications=never`; 4.5 has no such
parameter. Failures are visible on the inbound notice list, and a notification per message would
flood the pipeline user's inbox.

The job runs the Lambda's recording rules, carried over (D5), in **one transaction**, so a failure
part-way leaves no half-written maintenance. Two messages about the same maintenance processed at
once take a transaction-scoped advisory lock on `(provider, name)` before the upsert (my call), so
they cannot both create it.

### D4.3 Duplicates

`dedup_key` is unique. A create whose key already exists answers **200 with the existing record**
and enqueues nothing, whatever that record's status. The caller learns the outcome from the record
it was given, exactly as for a new one.

A message with no `Message-ID` falls back to a hash of sender, subject, `Date` and body (my call):
two different messages with all four equal are one message for this purpose.

### D4.4 Process again

`POST /api/plugins/notices/inbound-notices/{id}/reprocess/` and a button on the record (change
permission): a terminal record goes back to `queued` and a new job runs. For after a mapping was
added or the parser upgraded. Not allowed while `queued` or `processing` (409), or once retention
has cleared the payload (409, "payload no longer kept").

Reprocessing re-runs the upserts; it does not remove maintenances an earlier run linked, and
`maintenances` becomes the union.

## D5. What processing writes

The rules the SES Lambda applies today (`integrations/aws-ses/functions/inbound/handler.py`),
moved into the job:

1. Each maintenance the parser returns is matched by `(provider, name)`, the provider being
   D3's, `name` being the
   provider's maintenance ID cut to 100 characters, and updated, or created with status `UNKNOWN`
   unless the notice gives one.
2. The parser's `NO-CHANGE` status never overwrites a stored status.
3. Impacts are created or updated per parsed circuit (matched by CID, case-insensitively, within
   the provider), and left alone when the maintenance is `COMPLETED` or `CANCELLED`, whose impacts
   the model refuses to change.
4. **Older notices never undo newer ones** (my call). The parser gives each maintenance a
   `sequence` and a `stamp` (the iCal `SEQUENCE` and `DTSTAMP`). The link between an inbound
   notice and a maintenance records both (a through model on `maintenances`). A notice whose
   `(sequence, stamp)` is older than the newest already applied to that maintenance is recorded,
   linked and attached (rule 5), but its status, window and impacts are **not** applied, and
   `status_detail` says so. This replaces the Lambda's documented limitation ("a retried older
   notice can overwrite the status a newer one set"), and covers a reprocessed old notice too.
5. An `EventNotification` is attached to each maintenance once per message (keyed on the
   `inbound_notice` FK now, not on subject and received time), with `email_body` as the readable
   text (plain, else HTML, else the first text part, else `(no text body)`), `subject` cut to 100,
   and `inbound_notice` set. `email` stays empty for both sources (my call): `EventNotification`
   is change-logged, its `BinaryField` would put the raw message into every `ObjectChange`, and
   the bytes are already on the inbound notice, under retention (D9). `email_body` is logged as it
   is today.

## D6. API and permissions

### D6.1 Routes

| Route | Permission | Answer |
|---|---|---|
| `POST .../inbound-notices/fastsmtp/` | `notices.add_inboundnotice` | 202 with the record (new), 200 with the record (duplicate), 400 (not JSON, not a FastSMTP payload, a `provider` that is not an integer; an unknown provider id falls back to sender matching, D3.3), 413 (too large, D8), 503 (parser not installed, D7) |
| `POST .../inbound-notices/rfc822/` | `notices.add_inboundnotice` | the same, but 400 only for an empty body; 415 for another content type |
| `GET .../inbound-notices/`, `GET .../{id}/` | `notices.view_inboundnotice` | the usual list and detail; filters on `status`, `message_id`, `dedup_key`, `provider_id`, `source`, `received_at` ranges, `id` |
| `POST .../{id}/reprocess/` | `notices.change_inboundnotice` | 202, or 409 (D4.4) |
| `DELETE .../{id}/` | `notices.delete_inboundnotice` | the usual |
| `.../provider-parsers/` | the usual model permissions | standard CRUD |

The record never carries the payload over the API.

### D6.2 Authentication

NetBox's own: a token in `Authorization`. A FastSMTP recipient sets it in its `webhook_headers`
(stored encrypted by FastSMTP). No signing scheme of the plugin's own (my call): NetBox tokens are
what every other client of this API uses.

### D6.3 What the ingest permission can do

Processing writes maintenances, impacts and notifications as a **system action**: the job does not
check the submitting user's permissions on those models. A token with only
`add_inboundnotice` and `view_inboundnotice` therefore cannot write maintenances directly, but it
can make the plugin record what a crafted notice says, for any provider that has a mapping. Grant
it to mail pipelines only. The docs say this plainly.

### D6.4 Getting results pushed

Not built here. A NetBox event rule on `InboundNotice` updates, with a webhook action, already
pushes every status change to any URL; the docs show the rule.

## D7. The parser is an optional dependency (my call)

`circuit-maintenance-parser` moves into an extra: `pip install netbox-notices[parser]`. It brings
numpy, geopy, timezonefinder and lxml, which an installation that does not ingest mail should not
have to carry.

Without it: the models and their UI exist (records stay readable, mappings editable), the create
and reprocess routes answer **503** `parser not installed`, and a system check
(`notices/checks.py`) warns once at startup. `parser` is then a free-text field, validated only
when the library is present.

## D8. Size

- A plugin setting, `inbound_max_bytes` (default 25 MiB), bounds the request body on both
  routes. **The plugin enforces it itself**, from `Content-Length` before reading and by a bounded
  read after (a body over it is a 413 and nothing is stored). Django's
  `DATA_UPLOAD_MAX_MEMORY_SIZE` does not help: NetBox's DRF `JSONParser` reads the request stream
  directly, bypassing the check `HttpRequest.body` makes, so without the plugin's own bound a JSON
  body is unlimited.
- The `rfc822` route needs a DRF parser of its own for `message/rfc822` (DRF has none, and would
  answer 415). It reads the stream under the same bound, never `request.body`, which would be
  capped at 2.5 MiB.
- A reverse proxy's body limit (nginx `client_max_body_size`) must be at least
  `inbound_max_bytes`; the docs say so.

## D9. Retention (decided 2026-12-02: configurable, default 90 days)

A plugin setting, `inbound_payload_retention_days` (default 90; 0 keeps forever). A daily system
job clears the stored payload of terminal records older than that; the record, its outcome and the
`EventNotification`s stay. A cleared record cannot be reprocessed (D4.4).

## D10. The AWS SES integration

PR #104 already deletes the older `parsers/aws-sns-lambda/` example, which targets a
pre-NetBox-4 API. After it, `integrations/aws-ses/functions/inbound/` becomes a forwarder: it reads the message from S3 and
POSTs it to the `rfc822` route with a NetBox token, and stops depending on
`circuit-maintenance-parser`. `PROVIDER_MAP` goes away (the mapping is D3's). Its errors are
NetBox's answers: a 5xx or a timeout raises (Lambda's async retry), a 4xx is logged.

The current rewrite of the Lambda against the NetBox 4 API (PR #104) can merge first: it fixes the
deployed integration today, and its recording rules are what D5 moves into the plugin. This work
then reduces the handler to the forwarder and deletes the copy of the rules.

## D11. UI

- **Inbound notices** list under the plugin menu: received, sender, subject, provider, status,
  maintenance count; filters as the API.
- **Record page**: the D1 fields, the linked maintenances, the skipped parts, the job, and
  "Process again".
- **Maintenance page**: its notifications already show; each now links its inbound notice.
- **Provider parsers** list and form; the provider page shows its mapping.

## D12. Documentation

- A page "Ingesting notices": both routes, the FastSMTP setup (inline attachments, the token in
  `webhook_headers`, the webhook URL), the raw route, statuses, reprocessing, retention, the size
  and proxy limits, the D6.3 warning, the pipeline's own user, the event-rule example.
- `parsers.md` points at it; `integrations_aws_ses.md` describes the forwarder.
- The REST API page lists the new routes.

## Constraints

- NetBox 4.5 to 4.7, as the plugin supports today. `JobRunner` exists across that range.
- Migrations for both models and the `EventNotification` FK.
- Tests prove that a job's writes reach the changelog and fire an event rule (D4.2).
- Tests run real notices through the parser, as `integrations/aws-ses/tests/test_inbound.py` does
  (the BCOP iCal samples), for both inputs: each status, duplicate submission, `?provider=`, a
  `?provider=` fallback, a payload of nulls, a forwarded notice, a skipped S3 attachment, the terminal-status impact rule, an older notice after a newer one (and reprocessed), `NO-CHANGE`,
  reprocess, retention, the 503 without the extra, the 413.

## Left to the builder

- Serializer and route shapes within D6, module names, the job's name.
- Where the payload lives (D1) and how the changelog exclusion is done.
- Whether the record's `maintenances` is shown as a table or a list.
- UI copy.

## Follow-ups (separate issues)

- Enforce DKIM/SPF per provider mapping (refuse a notice whose sender fails authentication).
- A unique constraint on `Maintenance(provider, name)`; needs a data check first, since existing
  installations may hold duplicates.
- A published JSON Schema for FastSMTP's payload, in FastSMTP, which this plugin would then cite.

## Open questions

None open. Retention is configurable, default 90 days (D9, decided 2026-12-02).
