# Calendar and iCal Feed

The plugin ships two complementary calendar features:

- An **interactive calendar view** in the NetBox UI (Plugins -> Notices -> Calendar) backed by FullCalendar and the REST API.
- An **iCal feed** at `/plugins/notices/ical/maintenances.ics` for subscription from any external calendar app (Google Calendar, Outlook, Apple Calendar, Thunderbird, etc).

## Interactive calendar

Reach it from the menu under **Notices -> Events -> Calendar**, or directly at `/plugins/notices/maintenances/calendar/`.

The view uses FullCalendar with month and week modes. Events are colour-coded by status (`MaintenanceTypeChoices`). Clicking an event opens a quick summary modal with status, provider, timing, and a deep link to the full detail view. The page also shows a "Subscribe" link with a URL template using `ical_token_placeholder` from the plugin settings, so users know where to paste their token.

### Long maintenances

Maintenances longer than 24 hours (facility work announced as one multi-day window, for example) are drawn as light bands behind the other events instead of solid bars, so they do not push short maintenances down the day cell:

- A band is tinted with the maintenance's status colour. It is the height of a normal event, or twice that in a week where a short maintenance sits on it, with the short in the top half and the band's label in the bottom half.
- A solid edge marks the day the maintenance really starts and the day it really ends. Where a band continues into the next week, the cut side has no edge.
- One short maintenance can sit on each band. Further short maintenances on the same day go into the next band's top half, then below the bands, so a band's label is never covered.
- Overlapping long maintenances stack one band per row.
- Clicking a band opens the same summary modal as any other event.

The 24-hour cutoff is fixed.

### Hiding long maintenances

The header has a **Hide longer than [N] h** switch (off by default, N = 24). When it is on, maintenances lasting more than N hours are not loaded at all, and the page URL carries `?duration_max=N`, so the filtered view can be bookmarked or shared; opening such a URL starts with the switch on. The Subscribe and Download links pick up the same `duration_max`, so the feed you copy matches what you see. The switch does not move the band cutoff: with N = 72, maintenances between 24 and 72 hours are still drawn as bands.

The calendar requires `notices.view_maintenance` and renders Maintenance events; Outages are not currently represented in the FullCalendar view (they appear in the dashboard timeline and the iCal feed if you add them later -- track upstream).

## iCal feed

The feed endpoint is:

```
https://your-netbox/plugins/notices/ical/maintenances.ics
```

It returns a `text/calendar; charset=utf-8` response containing every Maintenance event matching the query parameters.

### Authentication

The view tries three authentication methods in order:

1. **URL token** -- `?token=<plaintext>`. Supports both v1 plaintext tokens and v2 `nbt_<key>.<plaintext>` tokens. This is the only mode that works with most calendar apps, since they cannot send custom headers on a subscription URL.
2. **`Authorization` header** -- `Authorization: Token <plaintext>`. Useful for cron jobs and `curl` scripts.
3. **Session cookie** -- works when you open the URL in a logged-in browser.

If `LOGIN_REQUIRED = False` is set in NetBox configuration, anonymous requests are also accepted (the queryset is then unrestricted).

The token's user must have `notices.view_maintenance`. Disabled tokens, expired tokens, and inactive users are rejected with `403 Forbidden`.

### Query parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `token` | -- | API token (see above). |
| `past_days` | `ical_past_days_default` (default 30) | Include events with `start >= now - past_days days`. Capped at 365. |
| `provider` | -- | Filter by provider slug. Mutually exclusive with `provider_id`. |
| `provider_id` | -- | Filter by provider PK. |
| `status` | -- | Comma-separated status list (case-insensitive). Invalid statuses are silently dropped; if all are invalid, no status filter is applied. |
| `duration_min` | -- | Only maintenances lasting at least N hours (`end - start`), inclusive. Fractional values allowed. Invalid or negative values return `400`. |
| `duration_max` | -- | Only maintenances lasting at most N hours, inclusive. Fractional values allowed. Invalid or negative values return `400`. |
| `download` | `false` | If truthy (`true`/`1`/`yes`), set `Content-Disposition: attachment; filename="netbox-maintenance-YYYY-MM-DD.ics"` so browsers download instead of subscribe. |

Unknown parameters are ignored.

### Examples

Subscribe to all events in the last 30 days and beyond:

```
https://netbox.example.com/plugins/notices/ical/maintenances.ics?token=YOUR_TOKEN
```

Only confirmed events from a specific provider, last 7 days:

```
https://netbox.example.com/plugins/notices/ical/maintenances.ics?token=YOUR_TOKEN&provider=zayo&status=CONFIRMED&past_days=7
```

Skip multi-day facility work, keeping only maintenances of 24 hours or less:

```
https://netbox.example.com/plugins/notices/ical/maintenances.ics?token=YOUR_TOKEN&duration_max=24
```

Multiple statuses:

```
.../ical/?token=YOUR_TOKEN&status=CONFIRMED,IN-PROCESS
```

Download as a one-off file:

```
.../ical/?token=YOUR_TOKEN&download=true
```

### Subscription URL guidelines

| Calendar | Where to paste the URL |
|----------|------------------------|
| Google Calendar | Settings -> Add calendar -> From URL |
| Outlook (web) | Calendar -> Add calendar -> Subscribe from web |
| Apple Calendar (macOS / iOS) | File -> New Calendar Subscription |
| Thunderbird | Calendar -> New Calendar -> On the network |

Most clients refresh on their own schedule (Google: every few hours; Apple: configurable). The plugin caches its response for 15 minutes by default (`ical_cache_max_age`), so back-to-back fetches don't query the database repeatedly.

### Caching and conditional requests

The view computes a deterministic ETag from the query parameters, the feed's last-modified instant (below), and the maintenance and impact counts of the matching queryset. The response always includes:

- `ETag: "<md5 hex>"` -- conditional request validator, quoted per RFC 9110.
- `Last-Modified: <RFC 1123 date>` -- the latest instant the feed body could have changed: the most recent `last_updated` across the matching maintenances, their impacts and their providers, the most recent logged deletion of a maintenance or impact, or the most recent moment an event aged out of the `past_days` window.
- `Cache-Control: public, max-age=<ical_cache_max_age>` -- only on subscription mode (not when `download=true`).

Conditional requests are evaluated with Django's `get_conditional_response`, which follows RFC 9110. Every `304 Not Modified` repeats the headers above with no body:

- `If-None-Match: <etag>` -- `304` when any listed tag matches the current ETag (weak `W/"..."` forms and `*` included), otherwise the full feed. An unparseable value is ignored and the date check below applies.
- `If-Modified-Since: <RFC 1123 date>` -- `304` only when the queryset's latest `last_updated` is at or before that date. An unparseable date is ignored and the full feed is sent.
- Both headers together -- a well-formed `If-None-Match` decides and `If-Modified-Since` is ignored, per RFC 9110 section 13.1.3.
- `If-Match` / `If-Unmodified-Since` -- evaluated too; a failed precondition answers `412 Precondition Failed` with no body.

Because HTTP dates have one-second resolution, `last_updated` is truncated to whole seconds before comparison, so a client that echoes back the `Last-Modified` it was given revalidates as unchanged.

### Format details

The feed conforms to RFC 5545 with these conventions:

- Calendar metadata: `PRODID: -//NetBox Vendor Notification Plugin//EN`, `VERSION: 2.0`, `CALSCALE: GREGORIAN`, `X-WR-CALNAME: NetBox Maintenance Events`, `X-WR-TIMEZONE: UTC`.
- Each event: `UID: maintenance-<id>@<host>`, `DTSTAMP: now`, `DTSTART/DTEND` from the maintenance window, `SUMMARY` is `<name> - <summary>`, `LOCATION` is the provider name, `CATEGORIES` is the maintenance status.
- `STATUS` is mapped from the maintenance status:

| Maintenance status | iCal STATUS |
|--------------------|-------------|
| `TENTATIVE` | TENTATIVE |
| `CONFIRMED`, `IN-PROCESS`, `COMPLETED` | CONFIRMED |
| `CANCELLED`, `RE-SCHEDULED` | CANCELLED |
| `UNKNOWN` (or anything else) | TENTATIVE |

- `DESCRIPTION` includes `Provider: ...`, `Status: ...`, optional `Internal Ticket: ...`, the affected-objects list (`<target> (<impact>)`) when the maintenance has impacts, and the `comments` field if non-empty.
- `URL` points at the maintenance detail page using the request's scheme and `Host` header.

The mapping logic lives in `notices/ical_utils.py`. Outages are not currently emitted in the iCal feed; the feed is Maintenance-only by design (calendar apps want bounded windows, and Outages may be open-ended).

## See also

- [Outgoing Notifications](../outgoing-notifications.md) -- a separate, different feature that *generates* iCal attachments for outbound notifications using a customizable BCOP-compliant template per `NotificationTemplate`.
- [REST API](../api/rest-api.md) for the underlying maintenance / outage / impact endpoints.
