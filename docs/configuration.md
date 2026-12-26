# Configuration

All plugin behaviour is configured through the `PLUGINS_CONFIG["notices"]` dict in `configuration.py`. Every key has a default, so an empty dict is a valid configuration. NetBox must be restarted after any change.

## Settings reference

| Key | Default | Description |
|-----|---------|-------------|
| `allowed_content_types` | `["circuits.Circuit", "dcim.Device", "dcim.PowerFeed", "dcim.Site"]` | Content types that may be the target of an `Impact`. Format: `app_label.ModelName`. |
| `parent_fields` | `{}` | Parent object shown next to each option in the Impact, EventNotification and Template Scope forms' object dropdowns (`device > Gi0/1`), per model. See below. |
| `ical_past_days_default` | `30` | How many days of past events to include in the iCal feed when the request does not specify `past_days`. |
| `ical_cache_max_age` | `900` | `Cache-Control: max-age` (seconds) sent with the iCal subscription feed. |
| `ical_token_placeholder` | `"changeme"` | Placeholder string shown in the calendar UI's iCal subscription URL. Cosmetic only; the user replaces it with their own API token. |
| `event_history_days` | `30` | Window (days, looking back from now) for the event-history widgets shown on Provider, Circuit, Device, etc detail pages. |
| `auto_generate_notifications` | `{"maintenance": [], "outage": []}` | Event statuses for which draft outgoing notifications are generated automatically when an event changes. Empty lists (the default) turn it off. |

The settings are declared in `notices/__init__.py` as the `default_settings` dict on `NoticesConfig`. The defaults for `allowed_content_types` come from `notices/constants.py:DEFAULT_ALLOWED_CONTENT_TYPES`.

## Example: full configuration

```python
PLUGINS_CONFIG = {
    "notices": {
        "allowed_content_types": [
            "circuits.Circuit",
            "dcim.Device",
            "dcim.Interface",
            "dcim.PowerFeed",
            "dcim.PowerPanel",
            "dcim.Rack",
            "dcim.Site",
            "ipam.IPAddress",
            "ipam.Prefix",
            "virtualization.VirtualMachine",
            "virtualization.VMInterface",
        ],
        "ical_past_days_default": 14,
        "ical_cache_max_age": 600,
        "event_history_days": 60,
        "auto_generate_notifications": {
            "maintenance": ["CONFIRMED", "RE-SCHEDULED"],
            "outage": ["REPORTED", "INVESTIGATING"],
        },
    },
}
```

## parent_fields

The Impact, EventNotification and Template Scope forms pick an event, target or scope object in two steps: content type, then object. The object
dropdown is NetBox's API-backed select and shows each object's display name only, so an `Interface`
would appear as just `Gi0/1`. `parent_fields` names a ForeignKey per model whose display is shown next
to each option and on the selected value (`router1 > Gi0/1`). Nothing is shown unless configured.

- Keys are `app_label.ModelName` (case-insensitive), values the ForeignKey name on that model.
- The ForeignKey must also be one of the `brief_fields` of the model's REST serializer, because the
  dropdown fetches `?brief=1` and reads the parent from that payload. `Device`, `Site` and `PowerFeed`
  carry no parent there, so they cannot have an entry.
- Invalid entries (unknown model, field missing, not a ForeignKey or not in the brief serializer, empty
  value, two keys naming the same model) and a setting that is not a dict are ignored at runtime and
  reported at startup as system check `notices.W002`, with the reason.

Independently of this map, every dropdown gets NetBox's object selector button, which opens that
model's own filter form (device, site, role, provider, ...), when the model has one.

Recommended starting point:

```python
"parent_fields": {
    "dcim.Interface": "device",
    "virtualization.VMInterface": "virtual_machine",
    "circuits.Circuit": "provider",
    "notices.Maintenance": "provider",
    "notices.Outage": "provider",
},
```

## allowed_content_types

This is the most important setting. It controls which NetBox object types can be linked to an event via the `Impact` model.

### Behaviour

- Forms (`ImpactForm`) only offer object types from this list.
- The REST API rejects `POST /api/plugins/notices/impacts/` requests where `target_content_type` is not in the list. Validation happens in `Impact.clean()`.
- Object detail pages render the "Maintenance and Outage History" widget only when their type is in the list (the widget is registered dynamically per allowed type at app startup, see `notices/template_content.py`).
- The list is case-insensitive at validation time, but the canonical form is `app_label.ModelName` with the model name in lowercase as Django stores content types.

### Adding a new content type

When you add a new content type to the list:

1. **Restart NetBox.** Template extensions are registered at app-ready time and will not pick up the new type until restart.
2. **Register a site/location resolver** for the new type (see [Site and Location Resolvers](developer/resolvers.md)). Without a resolver, the plugin emits a system check warning at startup, and impacts on objects of that type will not be findable via the site/region/location filters on the maintenance and outage list views.

### Common content types

What each built-in resolver returns is described under [Built-in resolvers](developer/resolvers.md#built-in-resolvers).

| Content type | Notes |
|--------------|-------|
| `circuits.Circuit` | Built-in resolver. |
| `dcim.Device` | Built-in resolver. |
| `dcim.Location` | Built-in resolver. |
| `dcim.PowerFeed` | Built-in resolver. |
| `dcim.PowerPanel` | Built-in resolver. |
| `dcim.Site` | Built-in resolver. |
| `dcim.Interface` | Needs a custom resolver (resolves through `Interface.device`). |
| `dcim.Rack` | Needs a custom resolver (resolves through `Rack.site` / `Rack.location`). |
| `virtualization.VirtualMachine` | Needs a custom resolver (resolves through `VM.site` or `VM.cluster.site`). |
| `ipam.Prefix` / `ipam.IPAddress` | Needs a custom resolver (typically scoped via `vrf` -> `tenant` rather than site). |

## auto_generate_notifications

Opt-in automatic generation of draft outgoing notifications. The value maps an event type to the list of statuses that trigger generation:

```python
PLUGINS_CONFIG = {
    "notices": {
        "auto_generate_notifications": {
            "maintenance": ["CONFIRMED", "RE-SCHEDULED"],
            "outage": ["REPORTED", "INVESTIGATING"],
        },
    },
}
```

An event whose current status is not in its type's list is never generated automatically. Use the status values of the event model (see [Maintenance](events/maintenance.md) and [Outage](events/outage.md)). Automatic runs produce drafts only; nothing is approved or sent.

### What triggers a run

A run is queued when an event changes meaningfully:

- the event is created;
- its `status`, `start`, `end` or `estimated_time_to_repair` changes;
- an impact is added to it, changed on it or removed from it.

Other edits, such as a summary or comment change, do not trigger anything.

Change detection relies on the snapshot NetBox's change logging takes before an edit. A save made without one, such as a plain `save()` in a script or `nbshell` that does not call `snapshot()` first, cannot be compared and always counts as meaningful.

### How it runs

- It runs after the surrounding database transaction commits, so it sees the saved event and impacts.
- It runs once per event per transaction. Creating an event and its impacts in one request produces a single run, not one per save.
- It runs as the system, not as a user, so NetBox object-level permission constraints are not applied. Manual UI and API runs are checked against the requesting user.
- Regeneration rules apply as usual: untouched drafts are refreshed, edited drafts and anything approved or sent are kept. See [Outgoing Notifications](outgoing-notifications.md).
- A failure never breaks the save that triggered it. Render errors and unexpected exceptions are logged and recorded as a warning journal entry on the event.
- A run triggered from the UI or the API happens when that request's transaction commits, while NetBox's change logging is still active, so the drafts it creates are recorded under the user who made the edit and appear on the event timeline. Runs triggered outside a request, from a script or `nbshell`, are not recorded in the change log and do not appear on the timeline.

In a script or `nbshell` there is no surrounding transaction (autocommit), so every save commits on its own. Creating an event and then N impacts therefore runs generation N+1 times. Generation is idempotent on drafts, so the result is the same, only slower; wrap the work in `transaction.atomic()` to get a single run.

## iCal feed settings

Three settings shape the iCal feed behaviour:

- `ical_past_days_default` is the default for the `?past_days=` query parameter. The view caps the user-provided value at 365 days.
- `ical_cache_max_age` controls the `Cache-Control: public, max-age=<n>` header on subscription responses. ETag and `Last-Modified` are always sent and are derived from the maintenance queryset's `last_updated` aggregate. Set lower for fresher feeds, higher to reduce server load.
- `ical_token_placeholder` is shown verbatim in the calendar template's "Subscribe" link. Replace it with a string that hints to your users they need to drop in their own token (for example `your-api-token-here`).

The cache headers, ETag computation, and download-vs-subscribe handshake are documented in [Calendar and iCal Feed](events/calendar-and-ical.md).

## event_history_days

Controls the time window for the per-object event widgets injected onto NetBox detail pages by `notices.template_content`:

- `ProviderEventsExtension` ("Maintenance and Outage Events" on Provider pages).
- The dynamic per-content-type extensions ("Maintenance and Outage History" on Device, Circuit, Site, etc).

Events are included if they meet any of:

- `start >= now - event_history_days`, or
- `end >= now` (still active or scheduled in the future), or
- `end is null` (open-ended Outage with no resolution time).

Lowering this value declutters busy detail pages; raising it gives historical context.

## Settings precedence and changes

Settings are read at app load time and merged with `default_settings`. Restart NetBox (`netbox` and `netbox-rq`) after any change.

Per-tenant or per-deployment overrides (for example, different `allowed_content_types` for staging vs production) are typically managed by templating `configuration.py` from your config-management system; the plugin itself does not provide a runtime override mechanism.
