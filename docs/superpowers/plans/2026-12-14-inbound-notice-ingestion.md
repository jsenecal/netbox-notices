# Inbound Notice Ingestion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move provider-notice parsing into the plugin: two HTTP intake routes (FastSMTP JSON and raw RFC 5322) store every message as an `InboundNotice`, a background job attributes it to a provider through NetBox-held `ProviderParser` mappings, parses it with the optional `circuit-maintenance-parser`, records maintenances, impacts and notifications, and reports the outcome on the record.

**Architecture:** A new `notices/ingest/` package holds the pure, testable stages: `envelope` (payload -> headers, parts, readable text), `matching` (sender -> mapping), `parser` (the only module that imports the optional library; it returns plain `ParsedMaintenance` dataclasses), `recording` (the SES Lambda's write rules plus the sequence/stamp rule, under an advisory lock), and `intake` (store, dedupe, enqueue, reprocess). `notices/jobs.py` holds the `JobRunner` that runs those stages inside NetBox's `event_tracking`, and the daily retention system job. The REST viewset, UI views and the SES Lambda are thin callers of `intake`.

**Tech Stack:** NetBox 4.5-4.7 plugin (Django 5.2, DRF, `netbox.jobs.JobRunner`, RQ), PostgreSQL advisory locks, `circuit-maintenance-parser` 2.13+ as the optional `[parser]` extra, pytest + pytest-django, AWS SAM Lambda (Python 3.12) with `requests`.

**Spec:** `docs/superpowers/specs/2026-11-28-inbound-notice-ingestion-design.md`

## Global Constraints

Product rules (from the spec, verbatim values):

- NetBox 4.5 to 4.7 (`min_version = "4.5.0"`); CI matrix is 4.5.10, 4.6.10, 4.7.7 on Python 3.12/3.13/3.14. Every API used must exist on 4.5: `JobRunner`, `system_job`, `JobsMixin`, `NetBoxFakeRequest`, `netbox.context_managers.event_tracking`, `core.signals.clear_events` all do. `Job.enqueue(notifications=...)` exists only from 4.6: pass it only when `Job.enqueue` accepts it.
- Routes: `POST /api/plugins/notices/inbound-notices/fastsmtp/` (`application/json`), `POST /api/plugins/notices/inbound-notices/rfc822/` (`message/rfc822`), `POST /api/plugins/notices/inbound-notices/{id}/reprocess/`, plus list/detail/delete and `/api/plugins/notices/provider-parsers/` CRUD.
- Answers: 202 + record (new), 200 + record (duplicate, nothing enqueued, whatever its status), 400, 413, 415 (rfc822 only, wrong content type), 503 `parser not installed`, 409 on reprocess (`queued`/`processing`, or "payload no longer kept").
- Statuses: `queued -> processing -> parsed | no_provider | unparseable | no_maintenance | failed`; the last five are terminal.
- Settings: `inbound_max_bytes` default 25 MiB (26214400); `inbound_payload_retention_days` default 90, 0 keeps forever.
- Truncations: maintenance `name` = provider maintenance ID cut to 100; `EventNotification.subject` cut to 100; `InboundNotice.subject` up to 255; readable body fallback text `(no text body)`; blank subject placeholder `(no subject)` (carried over from the Lambda).
- New maintenances are created with status `UNKNOWN` unless the notice gives one; `NO-CHANGE` never overwrites a stored status; impacts are left alone on `COMPLETED`/`CANCELLED`.
- No provider id, parser name or sender domain is hard-coded in the plugin or read from its settings. The Lambda's `DEFAULT_PROVIDER_MAP` survives only as a docs table.
- The payload never reaches `ObjectChange` rows or the REST API. `EventNotification.email` stays empty (`b""`) for both sources.
- The parser is optional: without it models, UI and mappings work, create/reprocess answer 503, system check `notices.W003` warns.

Repo and publishing rules:

- **This repo is public.** No downstream product or company names, internal hostnames, ticket formats, local filesystem paths, or names of the private dev environment or its make targets in code, comments, docs, commit messages or PR text. Say "a downstream ticketing system" if one is needed.
- ASCII only in code, comments, docs and commit messages (`--` not dashes, straight quotes, `...`).
- No issue numbers in source comments or docstrings (test docstrings may cite them). Issue numbers go in commit messages and `CHANGELOG.md`.
- **Commits need the owner's explicit approval** (the dev environment's rule): stage a task's files, report, and commit only once approved. Batch approvals per task are fine when the owner gives them.
- **Test plugin-owned logic only.** No tests of Django, NetBox, DRF or django-filter behaviour ("does the list endpoint return JSON"). Red-phase scaffolds that lean on framework plumbing are deleted before delivery.
- Conventional Commits, no AI attribution, never `--no-verify`. Feature branch `feat/inbound-notice-ingestion`; never commit to `main`.
- Ruff line length 120 (`pyproject.toml`). Lint: `ruff check notices tests integrations` and `ruff format --check notices tests integrations` (what CI runs).

Dev environment (concrete values are handed to the implementer in their brief, not written here because this repo is public):

- `$PY` is the shared dev virtualenv's Python; `$MANAGE` is `$PY <netbox checkout>/netbox/manage.py`; `$PYTEST` is `$PY -m pytest` launched from the plugin clone **through the dev environment's per-database test-lock wrapper**. Each plugin now has its own test database (`test_notices`, named via `NETBOX_TEST_DB_NAME`) and its own lock; the old shared `test_netbox` database and its single lockfile apply only to trees outside the environment's plugin directory. Never run pytest unlocked, never run two notices test runs at once, never `uv run` inside the plugin tree.
- NetBox is 4.7.6 locally and 4.7.7 in CI: a query-count assertion may differ by one between them. Do not add query-count assertions unless a task asks for one.
- The shared venv has the plugin installed **editable from the plugin clone inside the dev environment**. Implement with `feat/inbound-notice-ingestion` checked out in that clone itself. A separate git worktree is not on the venv, and re-pointing the venv breaks other sessions.
- Installing the `[parser]` extra into the shared venv needs the owner's OK (Task 1 stops and asks). Until then, parser-dependent test modules skip via `pytest.importorskip("circuit_maintenance_parser")`; they must run (not skip) before the branch is called done.
- Migrations: `$MANAGE makemigrations notices --name <name>`; the app label and module are both `notices`. Check with `$MANAGE makemigrations notices --check --dry-run`.
- A manual end-to-end check needs an RQ worker (`$MANAGE rqworker`); tests never need one (`Job.enqueue` defers to `on_commit`, which never fires inside a test transaction).

## Review Focus

1. A FastSMTP payload with no body and no readable attachment, from a mapped sender, must end `no_maintenance` (D2.1), not `unparseable`: the library's generic parser raises on empty data. Pinned in Task 6 (`test_empty_payload_with_mapping_is_no_maintenance`).
2. A raw message missing its `Subject` or `Date` header, or with a non-UTF-8 body, must not end `failed`: the library returns `None` from `init_from_emailmessage` without both headers, which must map to `unparseable`; a latin-1 body must still yield readable text. Pinned in Task 3 (`test_rfc822_latin1_body_is_readable`) and Task 6 (`test_rfc822_without_date_is_unparseable`).
3. A `Message-ID` longer than the column (255) must still store and dedupe, and two different long IDs must not collide. Pinned in Task 3 (`test_long_message_id_hashes_dedup_key`).
4. Mapping domains typed as `@Carrier.Example.NET`, `carrier.example.net.` or with surrounding spaces must match `noc@carrier.example.net`; `bso.co` must not match `bso.com`, and `zayo.com.attacker.example` must not match `zayo.com`. Pinned in Task 2 (`test_domain_normalisation_and_suffix_safety`).
5. Inline attachment `content` that is not valid base64 must be listed in `skipped_parts` with a reason, not fail the notice. Pinned in Task 3 (`test_invalid_base64_attachment_is_skipped`).

---

## Reuse inventory (DRY against the whole repo)

Every task names which of these it uses. Do not re-implement any of them.

| Existing thing | Where | Used for |
|---|---|---|
| `_plugin_setting(name, default)` and the `get_allowed_content_types()` getter pattern, defaults in `constants.py` | `notices/utils.py`, `notices/constants.py`, `NoticesConfig.default_settings` | New settings getters (Task 1) |
| `checks.py` `@register()` + `Warning(id="notices.W00n")` | `notices/checks.py` (W001, W002) | `notices.W003` (Task 1) |
| `ChoiceSet` with `(value, label, color)` | `notices/choices.py` | Status/source choices (Tasks 2, 4) |
| `MaintenanceTypeChoices`, `ImpactTypeChoices` values; `Impact.clean()` terminal-status refusal | `notices/choices.py`, `notices/models/events.py` | Recording rules (Task 5) |
| `snapshot()` before modifying a saved object (see `MaintenanceAcknowledgeView`) | `notices/views.py` | Change-logged updates in jobs (Tasks 5, 6, 8) |
| `schedule_if_meaningful` auto-generation on maintenance save | `notices/auto_generation.py`, `notices/signals.py` | Must keep working for job writes: requires the `snapshot()` above |
| `TokenWriteOnlyPermission` + explicit `has_perm` + `objects.restrict(user, "change")` (`PreparedNotificationViewSet._changeable`) | `notices/api/permissions.py`, `notices/api/views/messaging.py` | Reprocess action (Task 8) |
| `PreparedNotificationResetView` shape (`GetReturnURLMixin`, `PermissionRequiredMixin`, `restrict`, `messages`) | `notices/views.py` | "Process again" button view (Task 10) |
| `NestedMaintenanceSerializer`, `ProviderSerializer(nested=True)` | `notices/api/serializers/events.py`, `circuits.api.serializers` | Inbound notice serializer (Task 7) |
| `NetBoxModelFilterSet` + `provider_id` `ModelMultipleChoiceFilter` + `search()` pattern | `notices/filtersets.py` (`MaintenanceFilterSet`, `EventNotificationFilterSet`) | Both new filtersets (Tasks 2, 7) |
| `register_model_view` + `get_model_urls` mounting | `notices/views.py`, `notices/urls.py` | UI routes (Task 10) |
| `PluginTemplateExtension` for `circuits.provider` (`ProviderEventsExtension`) | `notices/template_content.py` | Provider page mapping panel (Task 10) |
| `EventDetailMixin.get_extra_context` notifications query | `notices/views.py` | Link each notification to its inbound notice (Task 10) |
| Test fixtures `provider`, `circuit` (cid `TEST-001`), `circuit_type`, `make_maintenance`, `maintenance`, `api_client_for`, `admin_api`, `grant_permission` | `tests/conftest.py` | All tests; extend, do not duplicate |
| BCOP iCal + email builders `_ics()`, `_email()` and their test cases | `integrations/aws-ses/tests/test_inbound.py` | **Moved** into `tests/ingest_samples.py` (Task 3); the Lambda copy is deleted in Task 11 |
| Lambda rules `_identify_provider`, `_upsert_maintenance`, `_upsert_impacts`, `_body_text`, `_store_notification` | `integrations/aws-ses/functions/inbound/handler.py` | **Moved** into `notices/ingest/` (Tasks 2, 3, 5); deleted from the Lambda in Task 11 |
| NetBox `NetBoxFakeRequest` stand-in request as built by `extras/management/commands/runscript.py`; `event_tracking`; `clear_events` as used by `extras/jobs.py::ScriptJob` | NetBox core | Job request context (Task 6) |
| NetBox `JobsMixin` (adds the Jobs tab) and `system_job` | `netbox.models.features`, `netbox.jobs` | Tasks 4, 9 |

---

## File Structure

- `pyproject.toml`: `[parser]` extra. `uv.lock`: relocked.
- `.github/workflows/ci.yml`: install `.[dev,parser]` in the NetBox test job.
- `notices/__init__.py`: two `default_settings`; import `jobs` in `ready()`.
- `notices/constants.py`, `notices/utils.py`, `notices/checks.py`, `notices/choices.py`: settings defaults/getters, W003, new choice sets.
- `notices/models/ingest.py` (new, star-imported by `notices/models/__init__.py`): `ProviderParser`, `InboundNotice`, `InboundNoticePayload`, `InboundNoticeMaintenance`.
- `notices/models/events.py`: `EventNotification.inbound_notice` FK.
- `notices/migrations/0013_provider_parser.py`, `0014_inbound_notice.py`.
- `notices/ingest/__init__.py`, `envelope.py`, `matching.py`, `parser.py`, `recording.py`, `intake.py` (new).
- `notices/jobs.py` (new): `InboundNoticeJob`, `InboundPayloadRetentionJob`.
- `notices/api/parsers.py`, `notices/api/exceptions.py`, `notices/api/serializers/ingest.py`, `notices/api/views/ingest.py` (new); `notices/api/urls.py`, the two `__init__.py`, `notices/api/serializers/events.py` (one read-only field).
- `notices/filtersets.py`, `notices/forms.py`, `notices/tables.py`, `notices/views.py`, `notices/urls.py`, `notices/navigation.py`, `notices/template_content.py`.
- Templates: `notices/templates/notices/inboundnotice.html`, `providerparser.html`, `inc/provider_parser_panel.html` (new); `maintenance.html`, `eventnotification.html` (modified).
- Tests (new): `tests/ingest_samples.py`, `tests/test_ingest_settings.py`, `tests/test_provider_parser.py`, `tests/test_ingest_envelope.py`, `tests/test_inbound_notice_model.py`, `tests/test_ingest_recording.py`, `tests/test_inbound_job.py`, `tests/test_inbound_api.py`, `tests/test_inbound_reprocess.py`, `tests/test_inbound_retention.py`, `tests/test_inbound_views.py`. Modified: `tests/conftest.py`, `tests/test_navigation.py`, `tests/test_url_patterns.py`.
- Lambda: `integrations/aws-ses/functions/inbound/handler.py`, `requirements.txt`, `template.yaml`, `README.md`, `tests/test_inbound.py`, `events/inbound_ses.json` (unchanged unless the test needs it).
- Docs: `docs/ingesting-notices.md` (new), `docs/parsers.md`, `docs/integrations_aws_ses.md`, `docs/api/rest-api.md`, `docs/configuration.md`, `docs/permissions.md`, `docs/zensical.toml`, `CHANGELOG.md`.

---

### Task 1: Optional parser extra, settings and the W003 check

**Files:**
- Modify: `pyproject.toml` (`[project.optional-dependencies]`), `uv.lock`, `.github/workflows/ci.yml` (step "Install plugin and NetBox dependencies")
- Modify: `notices/constants.py`, `notices/utils.py`, `notices/__init__.py` (`default_settings`), `notices/checks.py`
- Create: `notices/ingest/__init__.py` (empty docstring), `notices/ingest/parser.py`
- Test: `tests/test_ingest_settings.py`

Reuses: `_plugin_setting`, the `DEFAULT_ALLOWED_CONTENT_TYPES` pattern, `checks.py` registration style.

**Interfaces:**
- Produces: `constants.DEFAULT_INBOUND_MAX_BYTES = 26_214_400`, `constants.DEFAULT_PAYLOAD_RETENTION_DAYS = 90`; `utils.get_inbound_max_bytes() -> int`, `utils.get_payload_retention_days() -> int`; `notices.ingest.parser.parser_available() -> bool`, `notices.ingest.parser.supported_parser_names() -> list[str]` (empty when the library is missing). Later tasks call these by module attribute (`parser.parser_available()`), so tests can monkeypatch them.

- [ ] **Step 1: Create the branch** in the plugin clone the dev venv has installed: `git switch -c feat/inbound-notice-ingestion origin/main`.

- [ ] **Step 2: Write the failing tests** in `tests/test_ingest_settings.py`:

```python
def test_setting_defaults():
    assert get_inbound_max_bytes() == 26_214_400
    assert get_payload_retention_days() == 90

@override_settings(PLUGINS_CONFIG={"notices": {"inbound_max_bytes": 1024, "inbound_payload_retention_days": 0}})
def test_settings_override():
    assert get_inbound_max_bytes() == 1024
    assert get_payload_retention_days() == 0

def test_w003_warns_without_parser(monkeypatch):
    monkeypatch.setattr(parser, "parser_available", lambda: False)
    [warning] = check_parser_installed(None)
    assert warning.id == "notices.W003"
    assert "notices[parser]" in warning.hint

def test_w003_silent_with_parser(monkeypatch):
    monkeypatch.setattr(parser, "parser_available", lambda: True)
    assert check_parser_installed(None) == []

def test_supported_parser_names_empty_without_library(monkeypatch):
    monkeypatch.setattr(parser, "parser_available", lambda: False)
    assert parser.supported_parser_names() == []
```

Plus, guarded by `pytest.importorskip("circuit_maintenance_parser")`: `test_supported_parser_names_lists_genericprovider` asserting `"genericprovider" in supported_parser_names()` and `"zayo" in supported_parser_names()`.

- [ ] **Step 3: Run to verify failure:** `$PYTEST tests/test_ingest_settings.py -v`. Expected: ImportError on `get_inbound_max_bytes`.

- [ ] **Step 4: Implement.**
  - `constants.py`: the two defaults.
  - `utils.py`: the two getters via `_plugin_setting`, coerced with `int()`.
  - `NoticesConfig.default_settings`: `"inbound_max_bytes": DEFAULT_INBOUND_MAX_BYTES`, `"inbound_payload_retention_days": DEFAULT_PAYLOAD_RETENTION_DAYS`.
  - `notices/ingest/parser.py`: `parser_available()` uses `importlib.util.find_spec("circuit_maintenance_parser") is not None`; `supported_parser_names()` returns `circuit_maintenance_parser.SUPPORTED_PROVIDER_NAMES` (imported inside the function) or `[]`. Module docstring: this is the only module that imports the library.
  - `checks.py`: `check_parser_installed(app_configs, **kwargs)` -> `[Warning("circuit-maintenance-parser is not installed; the inbound notice create and reprocess routes answer 503.", hint="pip install netbox-notices[parser]", id="notices.W003")]` when `parser.parser_available()` is False. Update the module docstring's list.
  - `pyproject.toml`: `parser = ["circuit-maintenance-parser>=2.13,<3"]` (2.13 is the first release declaring Python 3.14 support, which the CI matrix needs). Run `uv lock` (resolves only; creates no environment).
  - `ci.yml`: `uv pip install -e ".[dev,parser]"`. The `test-integrations` job is untouched here.

- [ ] **Step 5: Run to verify pass:** `$PYTEST tests/test_ingest_settings.py -v`. Expected: 5 passed, 1 skipped (library absent locally).

- [ ] **Step 6: STOP and ask the owner** to approve installing the extra into the shared dev venv: `uv pip install --python $PY -e "<plugin clone>[dev,parser]"`. It adds numpy, geopy, timezonefinder, lxml, pydantic and others to an environment every plugin shares. If approved, install and re-run Step 5 (expected 6 passed). If declined, continue; parser-dependent tests skip locally and run in CI.

- [ ] **Step 7: Lint and commit**

```bash
ruff check --fix notices tests && ruff format notices tests
git add pyproject.toml uv.lock .github/workflows/ci.yml notices/__init__.py notices/constants.py notices/utils.py notices/checks.py notices/ingest tests/test_ingest_settings.py
git commit -m "feat(ingest): add the optional parser extra, inbound settings and the W003 check"
```

---

### Task 2: `ProviderParser` model, sender matching and its REST CRUD

**Files:**
- Create: `notices/models/ingest.py` (with `ProviderParser` only for now), `notices/ingest/matching.py`, `notices/api/serializers/ingest.py`, `notices/api/views/ingest.py`
- Modify: `notices/models/__init__.py`, `notices/api/serializers/__init__.py`, `notices/api/views/__init__.py`, `notices/api/urls.py`, `notices/filtersets.py`
- Migration: `notices/migrations/0013_provider_parser.py`
- Test: `tests/test_provider_parser.py`; `tests/conftest.py` gets `make_mapping`

Reuses: `NetBoxModelFilterSet` + `provider_id` filter pattern, `ProviderSerializer(nested=True)`, `NetBoxModelViewSet`, Lambda `_identify_provider` (most specific domain wins) -- moved, not copied.

**Interfaces:**
- Consumes: `parser.parser_available()`, `parser.supported_parser_names()` (Task 1).
- Produces:
  - `ProviderParser(NetBoxModel)`: `provider = OneToOneField("circuits.Provider", CASCADE, related_name="notice_parser")`, `parser = CharField(max_length=50)`, `sender_domains = ArrayField(CharField(max_length=255))`; `get_absolute_url()` -> `plugins:notices:providerparser`; `__str__` -> `f"{provider} ({parser})"`.
  - `matching.normalize_domain(value: str) -> str` (strip, lower, drop a leading `@` or `.`, drop a trailing `.`).
  - `matching.domain_of(address: str) -> str` (`parseaddr` then the part after the last `@`, normalised; `""` if none).
  - `matching.find_mapping(address: str) -> ProviderParser | None`.
  - `ProviderParserSerializer`, `ProviderParserViewSet`, `ProviderParserFilterSet` (filters `id`, `provider_id`, `parser`, `q` over parser and domains).
  - conftest `make_mapping(**overrides) -> ProviderParser` (saved with `objects.create`, no `clean()`): defaults `provider=<provider fixture>`, `parser="genericprovider"`, `sender_domains=["carrier.example.net"]`.

- [ ] **Step 1: Write the failing tests** in `tests/test_provider_parser.py` (`@pytest.mark.django_db`):

```python
def test_domains_are_normalised_on_clean(make_mapping):
    m = make_mapping(sender_domains=["@Carrier.Example.NET", " noc.example.org. "])
    m.full_clean()
    assert m.sender_domains == ["carrier.example.net", "noc.example.org"]

def test_domain_in_two_mappings_is_refused(make_mapping, provider):
    make_mapping()
    other = Provider.objects.create(name="Other", slug="other")
    with pytest.raises(ValidationError) as e:
        ProviderParser(provider=other, parser="zayo", sender_domains=["CARRIER.example.net"]).full_clean()
    assert "carrier.example.net" in str(e.value)

def test_one_mapping_per_provider(make_mapping, provider):
    make_mapping()
    with pytest.raises(ValidationError):
        ProviderParser(provider=provider, parser="zayo", sender_domains=["z.example"]).full_clean()

def test_unknown_parser_refused_only_with_library(provider, monkeypatch):
    unsaved = ProviderParser(provider=provider, parser="nosuch", sender_domains=["carrier.example.net"])
    monkeypatch.setattr(parser, "parser_available", lambda: True)
    monkeypatch.setattr(parser, "supported_parser_names", lambda: ["genericprovider"])
    with pytest.raises(ValidationError):
        unsaved.full_clean()
    monkeypatch.setattr(parser, "parser_available", lambda: False)
    unsaved.full_clean()  # free text without the library

@pytest.mark.parametrize(("sender", "expected"), [
    ("NOC <noc@carrier.example.net>", True), ("noc@mail.carrier.example.net", True),
    ("NOC@CARRIER.EXAMPLE.NET", True), ("noc@example.net", False),
    ("noc@notcarrier.example.net", False), ("noc@carrier.example.net.attacker.example", False),
])
def test_domain_normalisation_and_suffix_safety(make_mapping, sender, expected):
    m = make_mapping(sender_domains=["@Carrier.Example.NET."]); m.full_clean(); m.save()
    assert (find_mapping(sender) == m) is expected

def test_most_specific_domain_wins(make_mapping, provider):
    broad = make_mapping(sender_domains=["example.net"])
    other = Provider.objects.create(name="Narrow", slug="narrow")
    narrow = ProviderParser.objects.create(provider=other, parser="zayo", sender_domains=["carrier.example.net"])
    assert find_mapping("noc@mail.carrier.example.net") == narrow
    assert find_mapping("noc@other.example.net") == broad

def test_api_crud(admin_api, provider):
    url = reverse("plugins-api:notices-api:providerparser-list")
    r = admin_api.post(url, {"provider": provider.pk, "parser": "genericprovider",
                             "sender_domains": ["@Carrier.example.net"]}, format="json")
    assert r.status_code == 201 and r.data["sender_domains"] == ["carrier.example.net"]
    assert admin_api.get(url, {"provider_id": provider.pk}).data["count"] == 1
```

Also `test_api_refuses_overlapping_domain` (second POST with an overlapping domain -> 400).

- [ ] **Step 2: Run to verify failure:** `$PYTEST tests/test_provider_parser.py -v`. Expected: ImportError.

- [ ] **Step 3: Implement.**
  - `ProviderParser.clean()`: normalise and de-duplicate `sender_domains` (order kept) with `normalize_domain`, drop empties, require at least one; refuse any domain present in another row: `ProviderParser.objects.exclude(pk=self.pk).filter(sender_domains__overlap=self.sender_domains)` -> `ValidationError({"sender_domains": "... already mapped to <provider>"})`; when `parser.parser_available()`, refuse a `parser` not in `supported_parser_names()` (compare lower-cased).
  - `find_mapping(address)`: build the suffix list of `domain_of(address)` (`mail.carrier.example.net`, `carrier.example.net`, `example.net`, `net`), one query `ProviderParser.objects.filter(sender_domains__overlap=suffixes).select_related("provider")`, return the mapping holding the longest matching suffix. Whole-label suffixes are what makes `bso.co` not match `bso.com`.
  - Serializer: `NetBoxModelSerializer`, `url` `plugins-api:notices-api:providerparser-detail`, `provider = ProviderSerializer(nested=True)`, fields `id, url, display, provider, parser, sender_domains, tags, custom_fields, created, last_updated`, `brief_fields = ("id", "url", "display", "parser")`. Model `clean()` runs through NetBox's `ValidatedModelSerializer`, so no duplicate validation in the serializer.
  - Router: `router.register("provider-parsers", views.ProviderParserViewSet)`.
  - Migration: `$MANAGE makemigrations notices --name provider_parser`.

- [ ] **Step 4: Run to verify pass:** `$PYTEST tests/test_provider_parser.py -v`. Expected: all pass.

- [ ] **Step 5: Lint and commit**

```bash
git add notices/models notices/ingest/matching.py notices/api notices/filtersets.py notices/migrations/0013_provider_parser.py tests/conftest.py tests/test_provider_parser.py
git commit -m "feat(ingest): map senders to providers with ProviderParser"
```

---

### Task 3: Envelope extraction for both inputs

**Files:**
- Create: `notices/ingest/envelope.py`, `tests/ingest_samples.py`, `tests/test_ingest_envelope.py`

Reuses: the Lambda's `_body_text` (plain, else HTML, else first text part, else `(no text body)`) and its `_ics()` / `_email()` builders, moved into `tests/ingest_samples.py` (the Lambda copy is deleted in Task 11).

**Interfaces:**
- Produces:
  - `@dataclass Envelope`: `message_id: str` (brackets stripped, `""` when absent), `sender: str` (the From address only), `subject: str` (decoded, `""` when absent), `date_header: str`, `sent_at: datetime | None` (aware), `parts: list[tuple[str, bytes]]` (content type, bytes; images excluded), `skipped_parts: list[dict]` (`{"filename", "content_type", "reason"}`), `auth_results: dict`, `readable_text: str`, `forwarded_senders: list[str]`, `message: EmailMessage | None` (rfc822 only); property `dedup_key -> str`.
  - `envelope_from_fastsmtp(payload: dict) -> Envelope`; `envelope_from_rfc822(raw: bytes) -> Envelope`.
  - `tests/ingest_samples.py`: `ics(status="CONFIRMED", impact="OUTAGE", maintenance_id="WO-31415", circuit="TEST-001", sequence=1, dtstamp="20260115T115900Z")`, `rfc822(sender="NOC <noc@carrier.example.net>", subject="Maintenance WO-31415", text="Please see the attached maintenance notification.", date="Thu, 15 Jan 2026 11:59:00 +0000", message_id="<wo-31415@carrier.example.net>", **ics_kwargs) -> bytes` (`text=None` gives a calendar-only message; `subject=None`/`date=None`/`message_id=None` omit the header), `fastsmtp(**overrides) -> dict` (the same notice as FastSMTP JSON: `body_text` and one inline `text/calendar` attachment, base64), `forwarded_rfc822(outer_sender, inner_bytes) -> bytes`.

- [ ] **Step 1: Write the failing tests** (no database needed):

```python
def test_fastsmtp_fields():
    env = envelope_from_fastsmtp(fastsmtp())
    assert env.message_id == "wo-31415@carrier.example.net"
    assert env.dedup_key == "wo-31415@carrier.example.net"
    assert env.sender == "noc@carrier.example.net"
    assert env.sent_at == datetime(2026, 1, 15, 11, 59, tzinfo=UTC)
    assert ("text/calendar", ics().encode()) in env.parts
    assert env.readable_text == "Please see the attached maintenance notification."

def test_fastsmtp_all_nulls_is_accepted():
    env = envelope_from_fastsmtp({k: None for k in fastsmtp()})
    assert env.parts == [] and env.sender == "" and env.sent_at is None
    assert env.readable_text == "(no text body)"
    assert len(env.dedup_key) == 64  # sha256 fallback

def test_fastsmtp_s3_attachment_is_skipped_not_fetched():
    p = fastsmtp(attachments=[{"filename": "big.pdf", "content_type": "application/pdf",
                               "bucket": "b", "key": "k", "url": "https://s3.example/k", "content": None}])
    assert envelope_from_fastsmtp(p).skipped_parts == [
        {"filename": "big.pdf", "content_type": "application/pdf", "reason": "no inline content"}]

def test_invalid_base64_attachment_is_skipped():
    p = fastsmtp(attachments=[{"filename": "x.ics", "content_type": "text/calendar", "content": "%%%"}])
    assert envelope_from_fastsmtp(p).skipped_parts[0]["reason"] == "invalid base64"

def test_images_are_dropped_silently():
    p = fastsmtp(attachments=[{"filename": "logo.png", "content_type": "image/png", "content": "aGk="}])
    env = envelope_from_fastsmtp(p)
    assert env.skipped_parts == [] and all(not ct.startswith("image/") for ct, _ in env.parts)

def test_fastsmtp_forwarded_message_is_walked():
    inner = rfc822(sender="noc@carrier.example.net")
    p = fastsmtp(**{"from": "me@corp.example", "attachments": [
        {"filename": "fwd.eml", "content_type": "message/rfc822", "content": b64(inner)}]})
    env = envelope_from_fastsmtp(p)
    assert env.forwarded_senders == ["noc@carrier.example.net"]
    assert any(ct == "text/calendar" for ct, _ in env.parts)

def test_fastsmtp_auth_results_only_present_keys():
    env = envelope_from_fastsmtp(fastsmtp(dkim_result="pass", dkim_domain="carrier.example.net"))
    assert env.auth_results == {"dkim_result": "pass", "dkim_domain": "carrier.example.net"}

def test_rfc822_fields_and_message():
    env = envelope_from_rfc822(rfc822())
    assert env.message is not None and env.subject == "Maintenance WO-31415"
    assert env.auth_results == {}

def test_rfc822_latin1_body_is_readable(): ...   # port of the Lambda's test_non_utf8_email_is_parsed;
                                                 # readable_text == "Travaux planifies." with the accent
def test_rfc822_calendar_only_body_is_the_invite():
    assert "X-MAINTNOTE-MAINTENANCE-ID:WO-31415" in envelope_from_rfc822(rfc822(text=None)).readable_text

def test_rfc822_forwarded_global_sender():  # message/global part: its From is still listed
    ...

def test_long_message_id_hashes_dedup_key():
    a = envelope_from_rfc822(rfc822(message_id="<" + "a" * 300 + "@x>"))
    b = envelope_from_rfc822(rfc822(message_id="<" + "a" * 299 + "b@x>"))
    assert len(a.dedup_key) == 64 and a.dedup_key != b.dedup_key

def test_missing_message_id_falls_back_to_hash_of_sender_subject_date_body():
    a = envelope_from_rfc822(rfc822(message_id=None))
    assert a.dedup_key == envelope_from_rfc822(rfc822(message_id=None)).dedup_key
    assert a.dedup_key != envelope_from_rfc822(rfc822(message_id=None, subject="Other")).dedup_key
```

- [ ] **Step 2: Run to verify failure:** `$PYTEST tests/test_ingest_envelope.py -v`. Expected: ImportError.

- [ ] **Step 3: Implement `notices/ingest/envelope.py`.**
  - Null and absent are the same for every FastSMTP field (`payload.get(key) or default`); a non-list `attachments` is treated as empty.
  - FastSMTP parts: `body_text` -> `("text/plain", body_text.encode("utf-8"))`, `body_html` -> `("text/html", ...)`; each attachment with `content` -> `base64.b64decode(content, validate=True)` (`binascii.Error` -> skipped, `"invalid base64"`); `content` missing -> skipped `"no inline content"`; `image/*` dropped silently; `message/rfc822` and `message/global` -> `email.message_from_bytes(..., policy=policy.default)`, its From appended to `forwarded_senders`, its leaf parts appended (multipart walked, images dropped).
  - rfc822: `email.message_from_bytes(raw, policy=policy.default)`; parts are the leaf parts from `walk()` (images dropped; `get_payload(decode=True)`); a `message/rfc822` or `message/global` part contributes its From to `forwarded_senders` (parse its payload bytes when the policy left it undecoded).
  - `readable_text`: FastSMTP -> `body_text`, else `body_html`, else first `text/*` part decoded with `errors="replace"`, else `"(no text body)"`; rfc822 -> the Lambda's `_body_text` logic, stripped.
  - `sent_at`: one private helper `_parse_date(value) -> datetime | None` (`email.utils.parsedate_to_datetime`, naive -> UTC, any exception -> None), used by both sources.
  - `dedup_key`: `message_id` when 1..255 characters; otherwise `sha256` hex of the `message_id` when present, else of `"\x00".join([sender, subject, date_header, readable_text])`.

- [ ] **Step 4: Run to verify pass:** `$PYTEST tests/test_ingest_envelope.py -v`.

- [ ] **Step 5: Lint and commit**

```bash
git add notices/ingest/envelope.py tests/ingest_samples.py tests/test_ingest_envelope.py
git commit -m "feat(ingest): read FastSMTP payloads and raw messages into one envelope"
```

---

### Task 4: `InboundNotice`, its payload, the maintenance link and the `EventNotification` FK

**Files:**
- Modify: `notices/models/ingest.py`, `notices/models/events.py` (`EventNotification`), `notices/choices.py`
- Migration: `notices/migrations/0014_inbound_notice.py`
- Test: `tests/test_inbound_notice_model.py`; conftest `make_inbound_notice`

Reuses: `ChoiceSet` colours; NetBox `JobsMixin` (Jobs tab for free).

**Interfaces:**
- Produces:
  - `InboundNoticeStatusChoices` (`QUEUED="queued"` gray, `PROCESSING="processing"` blue, `PARSED="parsed"` green, `NO_PROVIDER="no_provider"` yellow, `UNPARSEABLE="unparseable"` orange, `NO_MAINTENANCE="no_maintenance"` cyan, `FAILED="failed"` red) and module constant `INBOUND_TERMINAL_STATUSES` (the last five); `InboundNoticeSourceChoices` (`FASTSMTP="fastsmtp"`, `RFC822="rfc822"`).
  - `InboundNotice(JobsMixin, NetBoxModel)` (JobsMixin first, per its docstring): `source` (choices, max 10), `message_id` (255, blank, `db_index=True`), `dedup_key` (255, `unique=True`), `sender` (254, blank), `original_sender` (254, blank), `subject` (255, blank), `sent_at` (null), `received_at` (`default=timezone.now`, `db_index=True`), `provider_hint` (`PositiveBigIntegerField`, null, blank), `provider` (FK `circuits.Provider`, null, `SET_NULL`, `related_name="inbound_notices"`), `parser` (50, blank), `status` (choices, default `queued`, `db_index=True`), `status_detail` (500, blank), `maintenances` (M2M `notices.Maintenance` through `InboundNoticeMaintenance`, `related_name="inbound_notices"`), `skipped_parts` (`JSONField(default=list, blank=True)`), `auth_results` (`JSONField(default=dict, blank=True)`), `job` (FK `core.Job`, null, `SET_NULL`, `related_name="+"`). `Meta.ordering = ("-received_at",)`. `__str__` -> subject, else message_id, else `f"Inbound notice {pk}"`. `get_absolute_url()` -> `plugins:notices:inboundnotice`. Property `has_payload -> bool`. Method `is_terminal() -> bool`. `get_status_color()`.
  - `InboundNoticePayload(models.Model)` (not a NetBoxModel, so never change-logged): `notice = OneToOneField(InboundNotice, CASCADE, primary_key=True, related_name="payload")`, `content_type` (100), `data = BinaryField()`.
  - `InboundNoticeMaintenance(models.Model)`: `inbound_notice` FK CASCADE, `maintenance` FK CASCADE (`related_name="inbound_links"`), `sequence = IntegerField()`, `stamp = DateTimeField()`, `applied = BooleanField(default=True)`; `unique_together = ("inbound_notice", "maintenance")`.
  - `EventNotification.inbound_notice = ForeignKey("notices.InboundNotice", null=True, blank=True, on_delete=SET_NULL, related_name="event_notifications")`.
  - conftest `make_inbound_notice(payload=b"{}", content_type="application/json", **fields) -> InboundNotice` (defaults `source="fastsmtp"`, unique `dedup_key`).

- [ ] **Step 1: Write the failing tests:**

```python
def test_payload_is_not_in_the_changelog_snapshot(make_inbound_notice):
    n = make_inbound_notice(payload=b"SECRET-PAYLOAD")
    assert "SECRET-PAYLOAD" not in json.dumps(n.serialize_object())
    assert n.has_payload

def test_payload_model_is_not_change_logged():
    assert not hasattr(InboundNoticePayload, "to_objectchange")

def test_dedup_key_is_unique(make_inbound_notice):
    make_inbound_notice(dedup_key="k")
    with pytest.raises(IntegrityError):
        make_inbound_notice(dedup_key="k")

def test_terminal_statuses():
    assert set(INBOUND_TERMINAL_STATUSES) == {"parsed", "no_provider", "unparseable", "no_maintenance", "failed"}

def test_deleting_a_notice_keeps_its_event_notifications(make_inbound_notice, maintenance): ...
    # EventNotification with inbound_notice=n survives n.delete(), inbound_notice becomes None

def test_notice_has_jobs_relation(make_inbound_notice):
    assert make_inbound_notice().jobs.count() == 0
```

- [ ] **Step 2: Run to verify failure:** `$PYTEST tests/test_inbound_notice_model.py -v`.

- [ ] **Step 3: Implement** the models and choices above, then `$MANAGE makemigrations notices --name inbound_notice`.

- [ ] **Step 4: Run to verify pass:** `$PYTEST tests/test_inbound_notice_model.py tests/test_provider_parser.py -v`, then `$MANAGE makemigrations notices --check --dry-run` (expected: "No changes detected").

- [ ] **Step 5: Commit**

```bash
git add notices/models notices/choices.py notices/migrations/0014_inbound_notice.py tests/conftest.py tests/test_inbound_notice_model.py
git commit -m "feat(ingest): add the InboundNotice record, its payload and maintenance links"
```

---

### Task 5: Recording rules, the sequence/stamp rule and the advisory lock

**Files:**
- Create: `notices/ingest/recording.py`; add `ParsedMaintenance` to `notices/ingest/parser.py`
- Test: `tests/test_ingest_recording.py`

Reuses: Lambda `_upsert_maintenance`, `_upsert_impacts`, `_store_notification` rules (moved); `snapshot()`; `MaintenanceTypeChoices`; `Impact(event=..., target=...)`; field lengths read from `Maintenance._meta.get_field("name").max_length` and `EventNotification._meta.get_field("subject").max_length` rather than new constants; fixtures `provider`, `circuit`, `make_maintenance`, `make_inbound_notice`.

**Interfaces:**
- Consumes: `InboundNotice`, `InboundNoticeMaintenance`, `EventNotification.inbound_notice` (Task 4); `Envelope.readable_text`, `.subject`, `.sender` (Task 3).
- Produces:
  - `@dataclass(frozen=True) ParsedMaintenance` in `parser.py`: `maintenance_id: str`, `provider: str`, `status: str`, `start: datetime`, `end: datetime`, `stamp: datetime`, `sequence: int`, `summary: str`, `circuits: tuple[tuple[str, str], ...]` (cid, impact). No library import needed to build one, so this task's tests run without the extra.
  - `recording.lock_maintenance(provider_id: int, name: str) -> None`: `SELECT pg_advisory_xact_lock(%s)` with a signed 64-bit key from the first 8 bytes of `sha256(f"notices.maintenance:{provider_id}:{name}")`. Must be called inside `transaction.atomic()`.
  - `recording.record_maintenances(notice: InboundNotice, provider: Provider, parsed: list[ParsedMaintenance], envelope: Envelope, email_from: str) -> list[str]`: applies the rules, links `notice.maintenances`, returns notes for `status_detail`. Caller owns the transaction.

- [ ] **Step 1: Write the failing tests** (`ParsedMaintenance` built by a local `pm(**overrides)` helper: `maintenance_id="WO-31415"`, `status="CONFIRMED"`, window 2026-02-01 06:00-10:00 UTC, `stamp=2026-01-15 11:59 UTC`, `sequence=1`, `circuits=(("TEST-001", "OUTAGE"),)`):

```python
def test_new_maintenance_impact_and_notification(notice, provider, circuit):
    record_maintenances(notice, provider, [pm()], env(), "noc@carrier.example.net")
    m = Maintenance.objects.get(provider=provider, name="WO-31415")
    assert (m.status, m.start, m.end) == ("CONFIRMED", START, END)
    assert m.impacts.get().impact == "OUTAGE"
    [n] = m.notifications.all()
    assert n.inbound_notice == notice and n.email == b"" and n.email_from == "noc@carrier.example.net"
    assert list(notice.maintenances.all()) == [m]

def test_cid_match_is_case_insensitive_and_within_provider(...)  # "test-001" matches; same CID under another provider ignored
def test_no_change_never_overwrites_status(...)                 # existing CONFIRMED stays after status="NO-CHANGE"
def test_first_notice_without_status_is_unknown(...)            # status="NO-CHANGE" on create -> "UNKNOWN"
def test_long_maintenance_id_is_cut_to_100(...)                 # two notices with the same 120-char id -> one row, name[:100]
def test_terminal_maintenance_impacts_untouched(...)            # CANCELLED: status applied, impact rows unchanged, notification added
def test_new_cancelled_maintenance_has_no_impacts(...)
def test_notification_once_per_message(...)                     # record twice with the same notice -> one EventNotification
def test_subject_cut_and_placeholder(...)                       # 150 x "x" -> 100 x "x"; "  " -> "(no subject)"

def test_older_notice_is_linked_but_not_applied(provider, circuit, make_inbound_notice):
    newer, older = make_inbound_notice(), make_inbound_notice()
    record_maintenances(newer, provider, [pm(sequence=2, status="CANCELLED")], env(), "a@carrier.example.net")
    notes = record_maintenances(older, provider, [pm(sequence=1, status="CONFIRMED")], env(), "a@carrier.example.net")
    m = Maintenance.objects.get(name="WO-31415")
    assert m.status == "CANCELLED"
    assert InboundNoticeMaintenance.objects.get(inbound_notice=older).applied is False
    assert m.notifications.filter(inbound_notice=older).exists()
    assert any("older than" in n for n in notes)

def test_equal_sequence_older_stamp_is_older(...)               # (1, 10:00) after (1, 11:00) -> not applied
def test_reprocessing_the_newest_notice_still_applies(...)      # same notice twice -> applied both times
def test_maintenance_with_no_links_always_applies(...)          # pre-existing manual maintenance is updated

def test_parser_provider_mismatch_is_noted(...)                 # pm(provider="othercarrier") -> note names it; maintenance still under `provider`

def test_lock_takes_a_transaction_advisory_lock(provider):
    with transaction.atomic():
        lock_maintenance(provider.pk, "WO-31415")
        with connection.cursor() as c:
            c.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()")
            assert c.fetchone()[0] == 1

def test_job_writes_are_change_logged_with_snapshot(...)        # under event_tracking with a fake request: an
                                                                # ObjectChange "update" for the maintenance has prechange_data
```

- [ ] **Step 2: Run to verify failure:** `$PYTEST tests/test_ingest_recording.py -v`.

- [ ] **Step 3: Implement `record_maintenances`.** Per parsed maintenance, in order:
  1. `name = maintenance_id[:Maintenance name max_length]`; `lock_maintenance(provider.pk, name)`; `Maintenance.objects.filter(provider=provider, name=name).first()`.
  2. Older test: newest applied link = `InboundNoticeMaintenance.objects.filter(maintenance=m, applied=True).exclude(inbound_notice=notice).order_by("-sequence", "-stamp").first()`; the notice is older when `(sequence, stamp) < (newest.sequence, newest.stamp)`. Equal is not older.
  3. If applying: create (`status` = parsed unless `NO-CHANGE`, else `UNKNOWN`; `summary = (summary.strip() or name)[:200]`) or `snapshot()` then update `start`, `end`, and `status` unless `NO-CHANGE`; `full_clean()` then `save()` so a value NetBox would refuse raises `ValidationError` (the job turns it into `failed`).
  4. If applying and the maintenance status is not `COMPLETED`/`CANCELLED`: per circuit, `Circuit.objects.filter(provider=provider, cid__iexact=cid).first()`; missing -> note `circuit <cid> not found`; existing impact with a different level -> `snapshot()`, update, save; none -> create. `full_clean()` before each save.
  5. `InboundNoticeMaintenance.objects.update_or_create(inbound_notice=notice, maintenance=m, defaults={"sequence", "stamp", "applied"})` (re-processing re-evaluates `applied`; `maintenances` is the union across runs).
  6. If no `EventNotification` exists for `(notice, m)`: create it with `email=b""`, `email_body=envelope.readable_text`, `subject=(envelope.subject.strip() or "(no subject)")[:100]`, `email_from=email_from`, `email_received=notice.received_at`, `inbound_notice=notice`. Saved without `full_clean()`: `email_from` may be blank when the caller named the provider and the message had no From (plan's call).
  7. Notes: older notice skipped (`"<name>: older than an applied notice; status, window and impacts not applied"`), missing circuits, and the D3.4 mismatch when `parsed.provider.lower()` is none of `provider.slug`, `provider.name.lower()`, `notice.parser` (the caller sets `notice.provider` and `notice.parser` on the instance before calling).

- [ ] **Step 4: Run to verify pass:** `$PYTEST tests/test_ingest_recording.py -v`.

- [ ] **Step 5: Commit**

```bash
git add notices/ingest/recording.py notices/ingest/parser.py tests/test_ingest_recording.py
git commit -m "feat(ingest): record parsed maintenances without letting older notices undo newer ones"
```

---

### Task 6: Provider resolution, parsing and the `InboundNoticeJob`

**Files:**
- Modify: `notices/ingest/matching.py` (`resolve_provider`), `notices/ingest/parser.py` (`parse`), `notices/__init__.py` (`ready()` imports `jobs`)
- Create: `notices/jobs.py`
- Test: `tests/test_inbound_job.py` (module-level `pytest.importorskip("circuit_maintenance_parser")`); conftest `run_inbound_job(notice) -> InboundNotice`

Reuses: NetBox `NetBoxFakeRequest` (built exactly as `runscript` builds it), `event_tracking`, `clear_events` (as `ScriptJob` uses them on failure); `snapshot()`; `find_mapping` (Task 2); `record_maintenances` (Task 5); `make_mapping`, `circuit`, `ingest_samples`.

**Interfaces:**
- Consumes: Tasks 2-5.
- Produces:
  - `matching.resolve_provider(notice: InboundNotice, envelope: Envelope) -> ProviderResolution`, `@dataclass ProviderResolution(mapping: ProviderParser | None, original_sender: str, notes: list[str])`. Order: `notice.provider_hint` naming a provider with a mapping wins (sender matching skipped); a hint naming a missing provider, or one without a mapping, adds a note (`"provider 12 does not exist; matched by sender"` / `"provider 12 has no parser mapping; matched by sender"`) and falls back; then `find_mapping(envelope.sender)`; then, only if that fails and `len(envelope.forwarded_senders) == 1`, `find_mapping(forwarded_senders[0])` with `original_sender` set.
  - `parser.parse(envelope: Envelope, parser_name: str) -> list[ParsedMaintenance]`, raising `parser.UnknownParser`, `parser.UnreadableMessage`, `parser.ParseFailed(str)`. rfc822: `NotificationData.init_from_emailmessage(envelope.message)`; FastSMTP: `NotificationData(data_parts=[DataPart(ct, b) for ct, b in parts] + subject/date parts)` using the library's `EMAIL_HEADER_SUBJECT`/`EMAIL_HEADER_DATE` constants, adding each only when present. `None` -> `UnreadableMessage`; `ProviderError` -> `ParseFailed(f"{type(e).__name__}: {first line}")`. Timestamps converted with `datetime.fromtimestamp(ts, tz=UTC)`; enums to `.value`.
  - `jobs.InboundNoticeJob(JobRunner)`, `Meta.name = "Process inbound notice"`, `run(self, *args, **kwargs)`; `jobs.enqueue_kwargs() -> dict` returning `{"notifications": "never"}` only when `"notifications" in inspect.signature(Job.enqueue).parameters`.

- [ ] **Step 1: Write the failing tests.** Two conftest helpers: `queued_notice(source="fastsmtp", payload=None, provider_hint=None, user=None) -> InboundNotice` builds the record from a sample payload (`ingest_samples.fastsmtp()` or `.rfc822()`) and its envelope via `make_inbound_notice`, then attaches a pending job with `InboundNoticeJob.enqueue(instance=notice, user=user, **enqueue_kwargs())` (Task 7's `accept_notice` does not exist yet); `run_inbound_job(notice)` calls `InboundNoticeJob.handle(notice.job)` and returns the refreshed notice.

```python
def test_parsed_fastsmtp(make_mapping, circuit, queued_notice):
    make_mapping()
    n = run_inbound_job(queued_notice("fastsmtp"))
    assert n.status == "parsed" and n.parser == "genericprovider" and n.provider == circuit.provider
    assert n.maintenances.get().name == "WO-31415"

def test_parsed_rfc822(...)                                   # same via rfc822 payload
def test_no_provider(...)                                     # no mapping -> "no_provider", detail names the sender domain
def test_unparseable(...)                                     # mapped sender, plain-text body -> "unparseable", detail starts "ProviderError"
def test_no_maintenance_when_parser_returns_nothing(...)      # monkeypatch parser.parse -> [] -> "no_maintenance"
def test_empty_payload_with_mapping_is_no_maintenance(...)    # fastsmtp all-null + provider_hint of a mapped provider
def test_rfc822_without_date_is_unparseable(...)              # rfc822(date=None)
def test_unknown_parser_is_failed(...)                        # mapping.parser="nosuch" saved without clean -> "failed"
def test_provider_hint_skips_sender_matching(...)             # hint wins even with an unmapped sender
def test_provider_hint_fallback_is_noted(...)                 # hint=999999 -> parsed by sender, detail mentions it
def test_forwarded_notice_matches_inner_sender(...)           # original_sender recorded
def test_write_refused_is_failed_and_rolled_back(monkeypatch, ...):
    # patch recording.record_maintenances to create a Maintenance then raise ValidationError
    assert n.status == "failed" and not Maintenance.objects.exists()
    assert n.job.status == "failed"

def test_status_changes_are_change_logged_as_the_submitter(...):
    oc = ObjectChange.objects.filter(changed_object_id=n.pk, changed_object_type=ct(InboundNotice))
    assert {c.user for c in oc} == {submitter}
    assert any(c.postchange_data["status"] == "parsed" for c in oc)

def test_maintenance_writes_reach_the_changelog(...)          # ObjectChange for the created Maintenance, user = submitter

def test_job_writes_fire_event_rules(monkeypatch, ...):
    rule = EventRule.objects.create(name="r", event_types=["object_created"], action_type="webhook", action_object=webhook)
    rule.object_types.set([ObjectType.objects.get_for_model(Maintenance)])
    calls = []
    monkeypatch.setattr("extras.events.process_event_rules", lambda rules, ot, event: calls.append((list(rules), ot)))
    run_inbound_job(notice)
    assert any(rule in rules and ot == "notices.maintenance" for rules, ot in calls)

def test_job_skips_a_notice_not_queued(...)                   # status "parsed" before the run -> untouched
# The spec wants real notices through the parser for these rules too, not only Task 5's dataclasses:
def test_real_follow_up_updates_impact(...)                   # second notice impact=DEGRADED, one maintenance
def test_real_cancellation_leaves_impacts(...)                # status=CANCELLED notice after CONFIRMED
def test_real_no_change_keeps_status(...)                     # ics(status=None) after CONFIRMED
def test_real_older_notice_after_newer(...)                   # ics(sequence=2, CANCELLED) then ics(sequence=1, CONFIRMED)
def test_enqueue_kwargs_matches_netbox_version():
    assert enqueue_kwargs() == ({"notifications": "never"} if "notifications" in signature(Job.enqueue).parameters else {})
```

(`process_event_rules` is patched rather than draining a shared RQ queue: other plugin suites and a running worker share the dev Redis. Check the `object_type` argument's form in NetBox's `process_event_queue` before fixing the assertion; it may be an `ObjectType`, not a string.)

- [ ] **Step 2: Run to verify failure:** `$PYTEST tests/test_inbound_job.py -v` (skips locally without the extra: run it in CI or after the owner's OK).

- [ ] **Step 3: Implement `InboundNoticeJob.run`.**

```text
request = NetBoxFakeRequest({META: {}, COOKIES: {}, POST: {}, GET: {}, FILES: {}, user: job.user,
                             method: "POST", path: "", id: uuid4()})
failed = False
with event_tracking(request):
    with atomic():  claim: select_for_update the notice; return if status != queued;
                    snapshot(); status = processing; job = self.job; save()
    envelope = envelope_for(notice)            # rebuild from the payload row
    try:
        with atomic():
            resolution = resolve_provider(notice, envelope)
            no mapping                -> outcome no_provider
            envelope.parts == []      -> outcome no_maintenance ("nothing to parse")
            else parsed = parser.parse(envelope, mapping.parser)
                 UnknownParser -> failed; UnreadableMessage/ParseFailed -> unparseable; [] -> no_maintenance
                 else notes += record_maintenances(...); outcome parsed
            snapshot(); set provider, parser, original_sender, status, status_detail ("; ".join(notes)[:500]); save()
    except Exception as e:
        clear_events.send(request)             # drop events queued by the rolled-back writes
        snapshot(); status = failed; status_detail = f"{type(e).__name__}: {e}"[:500]; save(); failed = True
if failed: raise JobFailed()                   # after event_tracking exits, so the status event is flushed
```

  `envelope_for(notice)` lives in `envelope.py` (dispatch on `notice.source`; payload JSON decoded for FastSMTP). `ready()` imports `jobs` (needed for Task 9's `system_job` registration too).

- [ ] **Step 4: Run to verify pass:** `$PYTEST tests/test_inbound_job.py tests/test_ingest_recording.py -v`.

- [ ] **Step 5: Commit**

```bash
git add notices/ingest notices/jobs.py notices/__init__.py tests/conftest.py tests/test_inbound_job.py
git commit -m "feat(ingest): process inbound notices in a background job"
```

---

### Task 7: Intake routes, size limits and the read API

**Files:**
- Create: `notices/ingest/intake.py`, `notices/api/parsers.py`, `notices/api/exceptions.py`
- Modify: `notices/api/serializers/ingest.py`, `notices/api/views/ingest.py`, `notices/api/urls.py`, `notices/api/serializers/events.py` (`EventNotificationSerializer.inbound_notice`), `notices/filtersets.py`
- Test: `tests/test_inbound_api.py`; conftest `ingest_user` (has `add_inboundnotice` + `view_inboundnotice` via `grant_permission`)

Reuses: `NestedMaintenanceSerializer`, `ProviderSerializer(nested=True)`, NetBox `JobSerializer(nested=True)` from `core.api.serializers`, `EventNotificationFilterSet` style, `api_client_for`, `grant_permission`, `get_inbound_max_bytes()`.

**Interfaces:**
- Consumes: `envelope_from_*` (Task 3), models (Task 4), `InboundNoticeJob`, `enqueue_kwargs` (Task 6), `parser.parser_available` (Task 1).
- Produces:
  - `intake.accept_notice(source: str, payload: bytes, content_type: str, envelope: Envelope, provider_hint: int | None, user) -> tuple[InboundNotice, bool]` (bool = created). Atomic: on existing `dedup_key` return it untouched; else create the record (D1 fields from the envelope, `subject[:255]`), the payload row, and `enqueue_processing(notice, user)`. A concurrent duplicate (`IntegrityError` inside a savepoint) returns the winner.
  - `intake.enqueue_processing(notice: InboundNotice, user) -> Job`: `InboundNoticeJob.enqueue(instance=notice, user=user, **enqueue_kwargs())`, then `InboundNotice.objects.filter(pk=notice.pk).update(job=job)` and sets `notice.job` (the job link is not a status change, so it is kept out of the changelog; plan's call).
  - `api.parsers.read_bounded(stream, limit: int) -> bytes` (reads `limit + 1`, raises `PayloadTooLarge`); `BoundedJSONParser(JSONParser)`; `RFC822Parser(BaseParser)` with `media_type = "message/rfc822"` returning bytes.
  - `api.exceptions.PayloadTooLarge` (413), `ParserNotInstalled` (503, `default_detail = "parser not installed"`), `Conflict` (409).
  - `InboundNoticeSerializer` (all read-only): `id, url, display, source, message_id, dedup_key, sender, original_sender, subject, sent_at, received_at, provider_hint, provider, parser, status, status_detail, maintenances (NestedMaintenanceSerializer many), skipped_parts, auth_results, job, has_payload, tags, custom_fields, created, last_updated`; `brief_fields = ("id", "url", "display", "status", "subject")`. No payload field.
  - `InboundNoticeViewSet(NetBoxModelViewSet)`: `http_method_names = ["get", "head", "options", "post", "delete"]`; `create()` raises `MethodNotAllowed`; actions `fastsmtp` and `rfc822` (`detail=False`, POST, default `TokenPermissions` -> `add_inboundnotice`).
  - `InboundNoticeFilterSet`: `id`, `status`, `source` (MultipleChoice), `message_id`, `dedup_key`, `provider_id`, `received_at` (with NetBox's generated `__gte`/`__lte` lookups), `q` over subject, sender, message_id.
  - `EventNotificationSerializer.inbound_notice = PrimaryKeyRelatedField(read_only=True)` (PK, not nested, to avoid a circular import between the two serializer modules; plan's call).

- [ ] **Step 1: Write the failing tests** (URL `reverse("plugins-api:notices-api:inboundnotice-fastsmtp")` etc.):

```python
def test_fastsmtp_new_is_202_and_queued(ingest_api):
    r = ingest_api.post(FASTSMTP_URL, fastsmtp(), format="json")
    assert r.status_code == 202 and r.data["status"] == "queued" and r.data["job"] is not None
    assert "payload" not in r.data

def test_duplicate_is_200_same_record_no_new_job(ingest_api):
    a = ingest_api.post(FASTSMTP_URL, fastsmtp(), format="json")
    b = ingest_api.post(FASTSMTP_URL, fastsmtp(), format="json")
    assert b.status_code == 200 and b.data["id"] == a.data["id"]
    assert Job.objects.filter(name="Process inbound notice").count() == 1

def test_rfc822_new_is_202(...)          # content_type="message/rfc822", raw bytes
def test_rfc822_empty_body_is_400(...)
def test_rfc822_wrong_content_type_is_415(...)
def test_fastsmtp_not_an_object_is_400(...)      # [] and "x"
def test_fastsmtp_malformed_json_is_400(...)
def test_fastsmtp_empty_object_is_recorded(...)  # {} -> 202
def test_payload_of_nulls_is_202(...)
def test_provider_param_not_an_integer_is_400(...)   # ?provider=abc
def test_provider_param_unknown_id_is_accepted(...)  # ?provider=999999 -> 202, provider_hint == 999999

@override_settings(PLUGINS_CONFIG={"notices": {"inbound_max_bytes": 1024}})
def test_content_length_over_limit_is_413_and_nothing_stored(ingest_api):
    r = ingest_api.generic("POST", RFC822_URL, b"x" * 2048, content_type="message/rfc822")
    assert r.status_code == 413 and not InboundNotice.objects.exists()

def test_bounded_read_refuses_a_body_longer_than_declared():
    with pytest.raises(PayloadTooLarge):
        read_bounded(io.BytesIO(b"x" * 2048), 1024)

def test_503_without_parser(ingest_api, monkeypatch):
    monkeypatch.setattr(parser, "parser_available", lambda: False)
    assert ingest_api.post(FASTSMTP_URL, fastsmtp(), format="json").status_code == 503
    assert not InboundNotice.objects.exists()

def test_payload_never_reaches_object_change(ingest_api):
    ingest_api.post(FASTSMTP_URL, fastsmtp(), format="json")
    assert not any(b64(ics()) in json.dumps(c.postchange_data) for c in ObjectChange.objects.all())

def test_add_permission_required(api_client_for, ...)  # view-only user -> 403
def test_plain_create_route_is_405(admin_api)          # POST to the list URL
def test_list_filters(admin_api, ...)                  # status, source, provider_id, received_at__gte, dedup_key
def test_delete_needs_delete_permission(...)
def test_event_notification_exposes_inbound_notice(...)
```

- [ ] **Step 2: Run to verify failure:** `$PYTEST tests/test_inbound_api.py -v`.

- [ ] **Step 3: Implement.** Each intake action, in this order: `if not parser.parser_available(): raise ParserNotInstalled`; `CONTENT_LENGTH` over `get_inbound_max_bytes()` -> `PayloadTooLarge` before touching `request.data`; validate `?provider=` (`int`, else `ValidationError({"provider": "must be an integer"})`); then `request.data` (parsers bound the read); FastSMTP: not a `dict` -> 400 `"body is not a JSON object"`, empty body -> 400; payload stored as `json.dumps(data, separators=(",", ":")).encode()` (plan's call: the parsed object, re-serialized); rfc822: empty -> 400 `"empty body"`. Then `accept_notice(...)`, respond `202` or `200` with `InboundNoticeSerializer(notice, context=...)`. Parsers read via `read_bounded(stream, get_inbound_max_bytes())`, never `request.body`. Router: `router.register("inbound-notices", views.InboundNoticeViewSet)`.

- [ ] **Step 4: Run to verify pass:** `$PYTEST tests/test_inbound_api.py tests/test_provider_parser.py -v`.

- [ ] **Step 5: Commit**

```bash
git add notices/ingest/intake.py notices/api notices/filtersets.py tests/conftest.py tests/test_inbound_api.py
git commit -m "feat(api): accept FastSMTP and raw RFC 822 notices"
```

---

### Task 8: Process again (service and API action)

**Files:**
- Modify: `notices/ingest/intake.py`, `notices/api/views/ingest.py`
- Test: `tests/test_inbound_reprocess.py`

Reuses: `TokenWriteOnlyPermission` and the `_changeable` idiom (`has_perm` then `restrict(user, "change")`), `enqueue_processing`, `snapshot()`.

**Interfaces:**
- Consumes: Tasks 4, 6, 7.
- Produces: `intake.ReprocessRefused(Exception)`; `intake.reprocess_notice(notice: InboundNotice, user) -> InboundNotice` (atomic, `select_for_update`; refuses `queued`/`processing` with `"already queued"`/`"being processed"`, refuses a missing payload with `"payload no longer kept"`; else `snapshot()`, `status = queued`, `status_detail = ""`, save, `enqueue_processing`). API: `@action(detail=True, methods=["post"], permission_classes=[TokenWriteOnlyPermission]) reprocess` -> 202 with the record, 409 (`Conflict`) on `ReprocessRefused`, 503 without the parser, 403 without `change_inboundnotice`, 404 outside the user's constraints.

- [ ] **Step 1: Write the failing tests:**

```python
def test_reprocess_terminal_requeues(admin_api, terminal_notice):
    r = admin_api.post(reprocess_url(terminal_notice))
    assert r.status_code == 202 and r.data["status"] == "queued"
    assert terminal_notice.jobs.count() == 2

@pytest.mark.parametrize("status", ["queued", "processing"])
def test_reprocess_refused_while_active(admin_api, make_inbound_notice, status): ...  # 409

def test_reprocess_refused_without_payload(...)          # payload row deleted -> 409, detail "payload no longer kept"
def test_reprocess_needs_change_permission(...)          # add+view only -> 403
def test_reprocess_503_without_parser(...)

# with the parser (importorskip in this module's parser-dependent tests):
def test_reprocess_after_mapping_added(...)              # no_provider -> add mapping -> reprocess -> run job -> parsed
def test_reprocessed_old_notice_does_not_undo_newer(...) # newer CANCELLED stays after reprocessing the older one
def test_reprocess_keeps_earlier_links(...)              # maintenances is the union
```

- [ ] **Step 2: Run to verify failure:** `$PYTEST tests/test_inbound_reprocess.py -v`.
- [ ] **Step 3: Implement** as in Interfaces.
- [ ] **Step 4: Run to verify pass:** `$PYTEST tests/test_inbound_reprocess.py tests/test_inbound_api.py -v`.
- [ ] **Step 5: Commit** `git commit -m "feat(ingest): process an inbound notice again"` (add the touched files).

---

### Task 9: Payload retention system job

**Files:**
- Modify: `notices/jobs.py`
- Test: `tests/test_inbound_retention.py`

Reuses: NetBox `system_job`; `get_payload_retention_days()`; `INBOUND_TERMINAL_STATUSES`; `make_inbound_notice`.

**Interfaces:**
- Produces: `@system_job(interval=24 * 60) class InboundPayloadRetentionJob(JobRunner)`, `Meta.name = "Inbound notice payload retention"`, `run()` deletes `InboundNoticePayload` rows whose notice is terminal and `received_at < now - days`; logs the count; does nothing when days is 0.

- [ ] **Step 1: Write the failing tests:**

```python
def test_registered_as_daily_system_job():
    assert registry["system_jobs"][InboundPayloadRetentionJob] == {"interval": 1440}

def test_clears_old_terminal_payloads_only(make_inbound_notice):
    old_done = make_inbound_notice(status="parsed", received_at=now() - timedelta(days=91))
    old_queued = make_inbound_notice(status="queued", received_at=now() - timedelta(days=91))
    recent = make_inbound_notice(status="failed", received_at=now() - timedelta(days=89))
    run_retention()
    assert not refresh(old_done).has_payload and refresh(old_queued).has_payload and refresh(recent).has_payload
    assert InboundNotice.objects.count() == 3  # records stay

@override_settings(PLUGINS_CONFIG={"notices": {"inbound_payload_retention_days": 0}})
def test_zero_keeps_forever(...)

def test_event_notifications_survive_retention(...)
```

`run_retention()` = `InboundPayloadRetentionJob(Job.objects.create(name=InboundPayloadRetentionJob.name, job_id=uuid4())).run()`: a saved `Job`, because the runner's log handler writes to it.

- [ ] **Step 2-4:** fail, implement, pass: `$PYTEST tests/test_inbound_retention.py -v`.
- [ ] **Step 5: Commit** `git commit -m "feat(ingest): clear old inbound payloads daily"`.

---

### Task 10: UI -- inbound notices, provider parsers, provider and maintenance pages

**Files:**
- Modify: `notices/views.py`, `notices/urls.py`, `notices/tables.py`, `notices/forms.py`, `notices/navigation.py`, `notices/template_content.py`, `notices/templates/notices/maintenance.html`, `notices/templates/notices/eventnotification.html`
- Create: `notices/templates/notices/inboundnotice.html`, `notices/templates/notices/providerparser.html`, `notices/templates/notices/inc/provider_parser_panel.html`
- Test: `tests/test_inbound_views.py`; modify `tests/test_navigation.py`, `tests/test_url_patterns.py`

Reuses: `register_model_view`/`get_model_urls`; `generic.ObjectListView/ObjectView/ObjectEditView/ObjectDeleteView/BulkDeleteView`; `PreparedNotificationResetView` shape for the button; `ProviderEventsExtension` pattern; `EventDetailMixin`; `ChoiceFieldColumn`; `intake.reprocess_notice` (Task 8) -- the view does not re-implement its rules.

**Interfaces:**
- Produces URL names (add to `EXPECTED_URLS`): `inboundnotice_list` `/plugins/notices/inbound-notices/`, `inboundnotice` `/plugins/notices/inbound-notices/1/`, `inboundnotice_delete`, `inboundnotice_bulk_delete`, `inboundnotice_reprocess` `/plugins/notices/inbound-notices/1/reprocess/`, `providerparser_list` `/plugins/notices/provider-parsers/`, `providerparser_add`, `providerparser`, `providerparser_edit`, `providerparser_delete`, `providerparser_bulk_delete`.
- `InboundNoticeTable`: received_at, sender, subject (linkify), provider, status (`ChoiceFieldColumn`), `maintenance_count` (list queryset annotates `Count("maintenances")`); actions `("delete",)`. `ProviderParserTable`: provider, parser, sender_domains.
- Forms: `ProviderParserForm` (`DynamicModelChoiceField` provider, `parser` text with help listing `supported_parser_names()` when available, `sender_domains` as `SimpleArrayField` comma-separated), `ProviderParserFilterForm`, `InboundNoticeFilterForm` (status, source, provider_id).
- Navigation: a fifth group `("Ingestion", ingestion_items)` with "Inbound Notices" (`notices.view_inboundnotice`, no add button) and "Provider Parsers" (`notices.view_providerparser`, add button). (Plan's call: a group of its own, so "Received" keeps meaning event notifications.)
- Record page: D1 fields, linked maintenances (table of `notice.maintenances` with each link's `applied`), skipped parts, auth results, job link, "Process again" form button shown to `change_inboundnotice` holders when `is_terminal()` and `has_payload`.
- `InboundNoticeReprocessView(GetReturnURLMixin, PermissionRequiredMixin, View)`: `permission_required = "notices.change_inboundnotice"`, POST only, `restrict(user, "change")`, calls `reprocess_notice`, `messages.error` on `ReprocessRefused` or when the parser is missing.
- `ProviderParserExtension(PluginTemplateExtension)`, `models = ["circuits.provider"]`, `right_page` renders the mapping (or an "add mapping" link for `add_providerparser` holders).
- `EventDetailMixin`: `instance.notifications.select_related("inbound_notice")`; `maintenance.html` and `eventnotification.html` link `inbound_notice` when set.

- [ ] **Step 1: Write the failing tests:** list and detail render 200 for a viewer and 403 without permission (both models); reprocess POST requeues and redirects; reprocess refused shows the message and leaves the status; reprocess GET is 405; provider page shows the mapping's domains; maintenance page links the inbound notice; `test_navigation.py` now expects 5 groups and the Ingestion group's two items; `EXPECTED_URLS` entries above resolve.

- [ ] **Step 2: Run to verify failure:** `$PYTEST tests/test_inbound_views.py tests/test_navigation.py tests/test_url_patterns.py -v`.
- [ ] **Step 3: Implement** as in Interfaces; mount `inbound-notices/` and `provider-parsers/` in `urls.py` with `get_model_urls`.
- [ ] **Step 4: Run to verify pass:** same command, plus `tests/test_views.py tests/test_permissions.py tests/test_template_content.py -v` for regressions.
- [ ] **Step 5: Commit** `git commit -m "feat(ui): list inbound notices and edit provider parsers"`.

---

### Task 11: The SES inbound Lambda becomes a forwarder

**Files:**
- Modify: `integrations/aws-ses/functions/inbound/handler.py` (rewrite), `integrations/aws-ses/functions/inbound/requirements.txt` (`requests>=2.31,<3` only), `integrations/aws-ses/template.yaml` (drop `PROVIDER_MAP`), `integrations/aws-ses/README.md` (inbound section, env table, the `PROVIDER_MAP` section removed), `integrations/aws-ses/tests/test_inbound.py` (rewrite)

Reuses: the existing `lambda_handler` S3 read and `tests/conftest.py` env setup. The recording rules, `_identify_provider`, `DEFAULT_PROVIDER_MAP` and the `FakeNetBox` are deleted here: they now live in the plugin (Tasks 2-5) and the docs (Task 12).

**Interfaces:**
- Produces: `forward(raw_email: bytes) -> dict` POSTs to `f"{NETBOX_URL}/api/plugins/notices/inbound-notices/rfc822/"` with `Content-Type: message/rfc822`, the existing `Authorization: Token ...` header, timeout 30. 202 -> `{"status": "accepted", "inbound_notice": id}`; 200 -> `{"status": "duplicate", "inbound_notice": id}`; other 4xx -> logged, `{"status": "rejected", "code": n}`; 5xx -> `raise_for_status()`; timeouts and connection errors propagate (Lambda's async retry). `lambda_handler(event, context)` reads S3 as today and returns `forward(...)`.

- [ ] **Step 1: Write the failing tests** (fake `_session.post` via monkeypatch, recording calls): `test_forwards_raw_bytes_to_the_rfc822_route` (URL, content type, body unchanged), `test_202_is_accepted`, `test_200_is_duplicate`, `test_4xx_is_logged_not_raised` (400 and 415), `test_5xx_raises_for_retry`, `test_timeout_raises`, `test_lambda_handler_reads_the_email_from_s3`, `test_lambda_handler_raises_on_s3_errors_so_lambda_retries` (kept), `test_handler_does_not_import_the_parser` (`"circuit_maintenance_parser" not in sys.modules` after import).
- [ ] **Step 2: Run to verify failure** with the CI recipe in a throwaway venv outside the plugin tree: `uv venv <tmp> && uv pip install --python <tmp>/bin/python -r integrations/aws-ses/functions/inbound/requirements.txt boto3 pytest && <tmp>/bin/pytest -o addopts="" integrations/aws-ses/tests`.
- [ ] **Step 3: Implement** the forwarder; update `template.yaml` and `README.md` (the token's user needs only `add_inboundnotice` and `view_inboundnotice`; mappings live in NetBox).
- [ ] **Step 4: Run to verify pass:** same command as Step 2; `ruff check integrations && ruff format --check integrations`.
- [ ] **Step 5: Commit** `git commit -m "refactor(integrations): forward inbound SES mail to the plugin's rfc822 route"`.

---

### Task 12: Documentation

**Files:**
- Create: `docs/ingesting-notices.md`
- Modify: `docs/zensical.toml` (nav: "Automated Parsers" gains "Ingesting notices" first), `docs/parsers.md`, `docs/integrations_aws_ses.md`, `docs/api/rest-api.md` (Endpoints table, an "Inbound notices" and a "Provider parsers" section, Permissions), `docs/configuration.md` (settings reference: both new settings), `docs/permissions.md`, `CHANGELOG.md` (`[Unreleased]` / `### Added` and `### Changed` for the Lambda)

**Content `docs/ingesting-notices.md` must carry** (D12): installing the `[parser]` extra and the 503 without it; both routes with a curl example each; FastSMTP setup (`FASTSMTP_ATTACHMENT_STORAGE=inline` for recipients pointing here, the token in `webhook_headers`, the webhook URL with `?provider=<id>`); the statuses table (D4.1) and duplicates (200, same record); reprocessing and its 409s; the sequence/stamp rule; retention (`inbound_payload_retention_days`, 0 keeps forever, cleared records cannot be reprocessed); `inbound_max_bytes` and that a reverse proxy's body limit (nginx `client_max_body_size`) must be at least as large; the D6.3 warning in an admonition (processing writes as a system action; grant `add_inboundnotice` to mail pipelines only); a dedicated pipeline user, since the changelog names it; the event-rule example (object type Inbound notice, event "updated", webhook action) for pushes; the Lambda's old `DEFAULT_PROVIDER_MAP` as a starting table of sender domain -> parser name, to enter as `ProviderParser` rows; DKIM/SPF results stored, not enforced.

- [ ] **Step 1:** Write the pages. Build the docs the way `.github/workflows/docs.yml` does; expected: no warnings.
- [ ] **Step 2:** Public-repo check over the whole branch diff, expected empty: grep `git diff origin/main` for the private dev environment's name, its make targets and local absolute paths (patterns in the implementer's brief), and for non-ASCII with `grep -nP "[^\x00-\x7F]"`.
- [ ] **Step 3: Commit** `git commit -m "docs: document inbound notice ingestion"`.

---

### Task 13: Whole-branch verification and DRY review

- [ ] **Step 1:** Full suite with the extra installed (or in CI if the owner declined): `$PYTEST -v`; `$MANAGE makemigrations notices --check --dry-run`; `$MANAGE check` (W003 absent with the extra, present without); `ruff check notices tests integrations && ruff format --check notices tests integrations`.
- [ ] **Step 2:** Manual end-to-end with `$MANAGE rqworker` running: POST a sample to each route with a token, watch the record go `queued -> parsed`, open the record page, press "Process again".
- [ ] **Step 3:** Dispatch a reviewer over `origin/main..HEAD` asking specifically for duplication against the whole repo: a second domain normaliser or body-text extractor, re-implemented permission checks instead of the `_changeable` idiom, status rules enforced in both the view and `intake`, the Lambda still carrying any recording rule, docs asserting behaviour the code no longer has. Apply fixes as separate commits.

---

## Decisions this plan makes (plan's call)

- Payload lives in a separate plain `InboundNoticePayload` model (one-to-one, not a `NetBoxModel`); retention deletes the row.
- The `?provider=` hint is stored on the record (`provider_hint`, an integer, not an FK, so a stale id stays visible as given) so every run, including "Process again", uses it.
- A non-integer `?provider=` is 400 on both routes; an integer naming no provider falls back to sender matching (D3.3), which the spec's D6.1 "unknown provider -> 400" is read as not overriding.
- FastSMTP with a non-JSON content type answers DRF's 415; an empty body or a body that is not a JSON object is 400; `{}` is recorded.
- The FastSMTP payload is stored re-serialized from the parsed object, not as the wire bytes.
- `dedup_key` is the Message-ID when it fits 255 characters, else a SHA-256 hex (of the Message-ID when present, else of sender, subject, `Date` and the readable text).
- The sequence/stamp comparison uses only links marked `applied`; equal `(sequence, stamp)` is not older; a maintenance with no links always applies.
- The advisory lock key is one signed 64-bit integer from SHA-256 of `notices.maintenance:<provider_id>:<name>`.
- A mapping naming a parser the library does not know ends `failed`, not `unparseable` (configuration, not the message). A message with no parts ends `no_maintenance` without calling the parser.
- `InboundNoticeJob` ends `failed` (raises `JobFailed` after `event_tracking` exits) only when the notice ends `failed`; every other outcome completes the job.
- `EventNotification` rows are saved without `full_clean()` (a notice attributed via `?provider=` may have no From address); `EventNotificationSerializer.inbound_notice` is a read-only PK.
- `auth_results` is filled only from FastSMTP's own DKIM/SPF fields; a raw message's `Authentication-Results` headers are not read.
- No GraphQL types and no global-search index for the new models (not in the spec's D11).
- UI navigation gets a fifth "Ingestion" group.
- `circuit-maintenance-parser>=2.13,<3` for the extra.
