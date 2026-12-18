# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Dates are the date of each
release's tag.

## [Unreleased]

## [0.16.5] - 2026-12-18

### Fixed
- A message added with `POST /tickets/{ticket_id}/messages` to a closed ticket now reopens it, as
  osTicket does when the requester replies; before, the reply was added to a closed ticket and
  could go unnoticed. The ticket gets its closed status's "Reopen Status" (or the default status
  for new tickets), `reopened` is set, it is marked unanswered, and its history gets a "reopened"
  event. It stays assigned.

### Added
- `reopen` (optional, default `true`) on `POST /tickets/{ticket_id}/messages`: `false` keeps a
  closed ticket closed. The response has `reopened`.

## [0.16.4] - 2026-12-17

### Fixed
- Tickets created through the API now have a priority, shown in the "Priority" column of
  osTicket's agent panel lists, which was empty for them. Without `priority_id` the ticket gets
  the "Normal" priority. It is stored as osTicket does: in the Ticket Details form's `priority`
  field and in `ost_ticket__cdata`.

### Added
- `priority_id` (optional) on `POST /tickets`: the ticket's priority (`400` if it doesn't exist).

## [0.16.3] - 2026-12-17

### Fixed
- Tickets created through the API are now listed with a date in the "Last Updated" column of
  osTicket's agent panel. `POST /tickets` didn't set the ticket's `lastupdate`, and neither did new
  messages or status changes, so the column stayed empty. Creating a ticket, adding a message,
  changing its status and closing it now set it, as osTicket does.

### Added
- `POST /tickets/{ticket_id}/lastupdate` fills a missing `lastupdate` on a ticket created
  earlier, with the time of its latest message (or its creation time if it has none); `409` if it
  already has one. To repair tickets created by 0.16.2 and earlier.

## [0.16.2] - 2026-12-16

### Fixed
- Tickets created through the API are now shown in osTicket's agent panel. `POST /tickets` didn't
  record the ticket's "created" event in its thread history, and on some osTicket installs (seen
  on a customised 1.10.4, whose ticket view reads the ticket's creator from that event) the ticket
  page then stopped at the first message: the thread showed "(1)" but the message area was empty
  and the rest of the page was missing. 0.16.1 didn't fix this: the requester on the message was
  not the cause. The event is now recorded as osTicket does, in the requester's name.

### Added
- `staff_id` (optional) on `POST /tickets`: the ticket's "created" event names this agent, as for
  a ticket opened in the agent panel. It must be an active agent (`400` otherwise). The ticket is
  not assigned to them.
- `POST /tickets/{ticket_id}/events/created` adds the missing "created" event to a ticket created
  earlier, dated when the ticket was created (`409` if it already has one), to repair tickets
  created by 0.16.1 and earlier.

## [0.16.1] - 2026-12-16

### Fixed
- Messages created through the API are now shown in osTicket's agent panel. The initial message
  of `POST /tickets` and messages (type `M`) from `POST /tickets/{ticket_id}/messages` were stored
  with neither a user nor an agent (`user_id` and `staff_id` both 0), and on some osTicket installs
  (seen on 1.10.4) the ticket page then stopped where the message should be: the thread showed
  "(1)" but the message area was empty and the rest of the page was missing. These messages are
  now posted by the ticket's requester (`user_id`), as osTicket does. Responses and other entry
  types are unchanged. Messages created earlier keep `user_id` 0; to repair them, set it from
  their ticket's `user_id` in the database.

## [0.16.0] - 2026-12-15

### Added
- `TABLE_PREFIX` environment variable for osTicket installations whose tables don't use the
  default `ost_` prefix (osTicket's own `TABLE_PREFIX` setting). Defaults to `ost_`, so existing
  deployments are unaffected. Only letters, digits and underscores are accepted; any other value
  stops the API at startup.

### Changed
- Updated dependencies: FastAPI 0.168.1, SQLAlchemy 2.1.10, mysqlclient 2.3.2, Uvicorn 0.57.0 and
  httpx2 2.18.1, plus their transitive dependencies. `pip-audit` reports no known
  vulnerabilities in `uv.lock`.

## [0.15.0] - 2026-12-08

### Fixed
- Ticket numbers from `POST /tickets` no longer come out wrong when osTicket doesn't number
  tickets from the configured sequence. The number was read with `LAST_INSERT_ID()` after
  advancing the sequence; when that sequence row didn't exist (osTicket's "Random" numbering, or
  a deleted sequence), MySQL returned the id of the connection's last insert instead, such as the
  e-mail address of a user created just before, so numbers jumped around and could repeat
  existing ones. Numbers are now generated as osTicket does: a help topic with custom numbering
  uses its own sequence and format, other tickets the system's; random digits when the sequence
  is "Random" or doesn't exist; the default format is `######`. A number already used by another
  ticket is skipped (up to 100 attempts, then `500`). Tickets created earlier keep their numbers.

## [0.14.0] - 2026-12-07

### Fixed
- Tickets created with `POST /tickets` now show their subject in osTicket. The subject was stored
  only as the first message's title, but osTicket reads it from the "Ticket Details" form: it is
  now also saved as that form's `subject` answer (`ost_form_entry` + `ost_form_entry_values`)
  and in `ost_ticket__cdata`, which the ticket lists read, when that table exists. The form and
  field are found by type and name. Without a Ticket Details form with a `subject` field, the
  ticket is still created (with a warning in the log), as before. Tickets created earlier are
  not changed: set their subject by editing the ticket in osTicket.

## [0.13.0] - 2026-12-04

### Added
- A Cloud Build config (`cloudbuild.yaml`) builds the Docker image and pushes it to GCP Artifact
  Registry, tagged `latest`, the version from `pyproject.toml` and, on trigger builds,
  `sha-<short-commit>`. The target repository is set with the `_GAR_REPOSITORY` substitution.
- Dependabot opens weekly update PRs against `develop` for the Python packages in `uv.lock`, the
  Docker base image and the GitHub Actions used by the workflows. Minor and patch Python updates
  are grouped into one PR.
- A Dependency Audit workflow runs `pip-audit` on the exact versions in `uv.lock` on every push and
  pull request to `main` and `develop`, and weekly, and fails when any of them has a known
  vulnerability.

### Security
- `http-client.private.env.json`, the JetBrains HTTP Client's private environment file, is now
  ignored by git and Docker, so its credentials can't be committed or copied into the image.

## [0.12.1] - 2026-11-17

### Security
- Upgraded dependencies to fix 12 known vulnerabilities reported by `pip-audit` in packages that
  the direct dependencies pull in: anyio (to 4.16.0), certifi (to 2026.10.23), urllib3 (to 2.8.0)
  and opentelemetry-api (to 1.45.2). FastAPI goes to 0.163.1, SQLAlchemy to 2.1.9 and
  mysqlclient to 2.3.1.

### Fixed
- The Docker image now installs exactly the versions in `uv.lock`, the ones CI tests, verified by
  hash. Before, it installed from `pyproject.toml` and `uv.lock` was excluded from the build, so
  only the directly pinned packages were fixed and everything they pulled in was whatever PyPI had
  at build time. The build now fails if `uv.lock` is out of date with `pyproject.toml`.

### Changed
- `pyproject.toml` declares compatible version ranges instead of exact pins. The exact versions
  are recorded in `uv.lock`.

## [0.12.0] - 2026-11-16

### Added
- `POST /users` creates an osTicket user from a `name` and an `email`, so a client such as an
  email-to-ticket importer can register a new requester before opening their ticket. If the
  address already belongs to a user it returns `409`, with that user's id in the error detail.
- `POST /tickets` now returns the ticket's `thread_id` and the `entry_id` of its initial message
  alongside `ticket_id` and `number`. Files can be attached to that message straight away, without
  first calling `GET /tickets/{ticket_id}/messages` to find it.
- Optional `source` field on `POST /tickets` (`Web`, `Email`, `Phone`, `API` or `Other`), stored on
  the ticket and its initial message. When omitted, tickets keep osTicket's default of `Other`, as
  before.

### Fixed
- Publishing an older release no longer moves the `latest` Docker image tag to it.
  `docker/metadata-action` added `latest` to every semver release by default, bypassing the
  highest-tag check, so publishing 0.10.20 and 0.10.21 after 0.11.0 briefly pointed `latest`
  at 0.10.21.

## [0.11.0] - 2026-11-05

### Added
- `GET /attachments/{attachment_id}/content` downloads one ticket attachment's file as raw bytes,
  with its stored MIME type and a `Content-Disposition` header carrying its name. There is no
  JSON or base64 overhead, and the file is streamed chunk by chunk, so large files are not
  subject to Cloud Run's 32 MiB limit on non-streamed responses. Files stored outside the
  database are fetched through the osTicket fallback, and a failed fetch returns `502`.
- `include_content` parameter on `GET /attachments`, `GET /tickets/attachments` and
  `GET /tickets/{ticket_id}/attachments`. Pass `false` to get only the metadata, with `content`
  null and no file read, then download the files you need with the new endpoint. It defaults to
  `true`, so existing clients are unaffected.

### Changed
- Publishing an older patch release no longer moves the `major.minor` Docker image tag (e.g.
  `0.10`) back to that older version. It now moves only for the newest patch in its line, the
  same check that already guarded `latest`.

## [0.10.21] - 2026-11-05

### Fixed
- `GET /attachments`, `GET /tickets/attachments` and `GET /tickets/{ticket_id}/attachments`
  failed on Cloud Run with "Response size was too large" when the attachments added up to more
  than 32 MiB once base64-encoded. Cloud Run rejects non-streamed responses over that size, and
  the list was built whole in memory. It is now streamed one attachment at a time, so only one
  file's content is held in memory at once. The response body is unchanged. Because it is
  streamed, a failure partway through cuts the connection instead of returning an error status.

## [0.10.20] - 2026-11-05

### Fixed
- Attachments fetched through the osTicket fallback could return the osTicket login page's HTML
  as their `content` once the cached staff session expired, because the download followed
  osTicket's redirect to the login page. Redirects are no longer followed. A redirect to
  `login.php` now logs in again and retries the download once.
- Failed fallback downloads now log a single-line excerpt of the error page (its title and
  visible text) plus the `Content-Type` and `Location` headers. Before, the log kept only the
  first 200 characters of the HTML, and Cloud Logging showed just `<!DOCTYPE html>`.

## [0.10.19] - 2026-10-27

### Changed
- Updated dependencies: FastAPI 0.162.0 (with Starlette 1.10.0), SQLAlchemy 2.1.6, mysqlclient
  2.3.0, Uvicorn 0.54.0 and python-dotenv 1.2.4, now pinned to exact versions.
- Replaced httpx with httpx2, which Starlette's test client now uses. httpx was only needed by the
  test client; the API's own calls to osTicket use `requests`. No change to API behavior.

## [0.10.18] - 2026-10-27

### Added
- `GET /tickets/export` exports every matching ticket in one streamed response, as
  newline-delimited JSON (`application/x-ndjson`), for batch jobs that need all tickets.
  Paging through `GET /tickets` for this runs a count and a deeper offset scan on every page,
  so a full nightly sync took hundreds of increasingly slow requests and could exhaust Cloud Run
  capacity (429). The export accepts the same filters as `GET /tickets`, reads tickets in
  internal batches by `ticket_id`, and returns each ticket once, with its user's default email.

## [0.10.17] - 2026-10-22

### Fixed
- `GET /topics` no longer fails on newer osTicket databases. osTicket 1.10+ dropped the `isactive`
  column from `ost_help_topic` and records whether a topic is active in the `FLAG_ACTIVE` bit of
  `flags` instead, so the old `WHERE isactive = 1` filter broke the endpoint there. The API now
  checks which column the database has: older schemas still filter on `isactive`, and newer ones
  list only topics with `FLAG_ACTIVE` set, so archived and disabled topics stay hidden.

## [0.10.16] - 2026-10-12

### Fixed
- Users without an email address, and their tickets, are no longer missing from the API. The
  queries joined `ost_user_email` with an inner join, so any user with no email row was silently
  dropped from `GET /users` and `GET /users/{user_id}`, and their tickets from `GET /tickets` and
  `GET /tickets/{ticket_id}`. These now use a left join, and the `email` field in user and ticket
  responses is `null` when the user has no email address.

## [0.10.15] - 2026-10-07

### Fixed
- `sql/add_ticket_updated_index.sql` now works on MariaDB 5.5+ and MySQL 5.5+. The 0.10.13 version
  needed MariaDB 10.0+ and failed with a syntax error on MariaDB 5.5 and on MySQL. It is still safe
  to re-run. On MariaDB 5.5 and MySQL 5.5, building the index blocks writes to `ost_ticket` for the
  few seconds it takes.

### Known limitations
- Filtering `GET /tickets` on a custom field alone (e.g. `?priority=...`) is still slow on large
  databases. Combine it with a standard filter such as `status_id` or `updated_after` to keep it
  fast.

## [0.10.14] - 2026-10-07

### Changed
- Unfiltered `GET /tickets` is faster again on large databases, with the same response as before.
  On a production database with ~235k tickets (MariaDB 5.5), the optimizer started the page query
  from the user table and sorted every ticket before applying the page limit. The query now reads
  the requested page straight off the ticket table's `created` index, stopping after `limit` rows:
  the data query dropped from about 3.8s to 0.05s, and the whole unfiltered request from 7–10s to
  2.4–3.3s. The `email` filter keeps the optimizer's own join order, since it is most selective
  through the unique email address key.

## [0.10.13] - 2026-10-07

### Added
- `sql/add_ticket_updated_index.sql` adds an index on `ost_ticket.updated` so the `updated_after` /
  `updated_before` filters on `GET /tickets` no longer scan the whole ticket table. Stock osTicket
  indexes `created` but not `updated`. Run the script once per osTicket database as a user with
  ALTER privilege (see "Recommended Database Index" in the README); the API itself still makes no
  schema changes. On 200k synthetic tickets, filtering a one-week `updated` window went from 0.105s
  to 0.0005s. This version of the script needs MariaDB 10.0+; use the one from 0.10.15 or later on
  MariaDB 5.5 or MySQL.

## [0.10.12] - 2026-10-07

### Changed
- `GET /tickets` is much faster on large databases, with the same response as before. The query
  used to join every matching ticket, including the body of its first message, then sort all of
  them before applying the page limit, so its cost grew with the total number of tickets rather
  than the page size. It now picks the requested page of ticket ids first and joins the status,
  user, topic, department, team and first message only for those rows. On 50k synthetic tickets the
  data query went from 2.48s to 0.03s.

## [0.10.11] - 2026-09-09

### Added
- `GET /attachments` and `GET /tickets/{ticket_id}/attachments` now include a `cid` field: the
  lowercased file key osTicket embeds in inline `<img src="cid:...">` tags within a message's HTML
  body. Use it to relate an inline image in a message back to its attachment; it is `null` for
  attachments not referenced inline.

## [0.10.10] - 2026-09-07

### Changed
- `GET /health` now always returns HTTP 200 and reports the database status in the response body
  (`status: degraded`, `database: error`) instead of returning 503. The endpoint doubles as the
  Cloud Run startup probe, where a non-2xx response during a database outage made Cloud Run refuse
  to start or route traffic to the container, turning it into a 502 for every request. The
  underlying error is now logged server-side instead of being included in the unauthenticated
  response.

## [0.10.9] - 2026-09-03

### Changed
- Message and note bodies (`TicketCreate.message`, `NoteCreate.body`, `MessageCreate.body`,
  `MessageUpdateRequest.body`) are capped at 65535 characters, matching osTicket's underlying TEXT
  column. Oversized input now returns a clean 422 instead of a 500 from a failed database insert.

## [0.10.8] - 2026-09-02

### Added
- Optional HTTP fallback for `GET /attachments` and `GET /tickets/{ticket_id}/attachments`: when a
  file has no database-stored content, the API can fetch it through osTicket itself, so `content`
  is no longer always `null`. Enable it with the new `OSTICKET_BASE_URL`, `OSTICKET_SECRET_SALT`,
  `OSTICKET_STAFF_USERNAME` and `OSTICKET_STAFF_PASSWORD` environment variables. Behavior is
  unchanged when they are unset.

## [0.10.7] - 2026-08-31

### Fixed
- `GET /attachments`, `GET /tickets/{ticket_id}/attachments` and their deprecated equivalents
  returned `content: ""` for files stored outside the database (`ost_file.bk != 'D'`, e.g.
  filesystem storage), which looked like a genuinely empty file. `content` is now `null` in that
  case; check `size` for the real file size.

## [0.10.6] - 2026-08-31

### Fixed
- `GET /users` and `GET /users/{user_id}` could fail with "Input should be a valid datetime" for
  `ost_user` rows with a NULL `updated` column. `UserResponse.updated` is now optional.

## [0.10.5] - 2026-08-31

### Fixed
- `GET /messages` and `GET /tickets/{ticket_id}/messages` returned a 500 ("Input should be a valid
  datetime" on `updated`) for thread entries with a NULL `updated` column, which some osTicket
  installations have on legacy rows. `updated` can now be `null`.

## [0.10.4] - 2026-08-31

### Added
- `PATCH /tickets/{ticket_id}/status`, `.../department`, `.../team`, `.../messages/{entry_id}` and
  `.../attachments/{file_id}`: the same behavior as the `PUT` equivalents, with the correct HTTP
  verb for a partial update.
- `PUT /tickets/{ticket_id}/closed` closes a ticket, replacing the verb-based `.../close`.

### Deprecated
- `PUT /tickets/{ticket_id}/status`, `.../department`, `.../team`, `.../messages/{entry_id}` and
  `.../attachments/{file_id}`: use the `PATCH` equivalents.
- `PUT /tickets/{ticket_id}/close`: use `PUT /tickets/{ticket_id}/closed`.

All deprecated endpoints remain fully functional.

## [0.10.3] - 2026-08-31

### Added
- `POST /tickets/{ticket_id}/messages` creates a message.
- `PUT /tickets/{ticket_id}/messages/{entry_id}` updates a specific message entry, instead of
  implicitly targeting the latest one.
- `POST /tickets/{ticket_id}/messages/{entry_id}/attachments` attaches a file.
- `POST /tickets/{ticket_id}/notes` adds a note.
- `PUT /tickets/{ticket_id}/attachments/{file_id}` replaces an attachment's contents.

### Deprecated
- `POST /tickets/{ticket_id}/message`: use `POST /tickets/{ticket_id}/messages`.
- `PUT /tickets/{ticket_id}/message`: use `PUT /tickets/{ticket_id}/messages/{entry_id}`. The old
  form still edits the latest thread entry.
- `POST /tickets/{ticket_id}/messages/{entry_id}/attach`: use `.../attachments`.
- `POST /tickets/{ticket_id}/note`: use `POST /tickets/{ticket_id}/notes`.
- `PUT /tickets/{ticket_id}/attachment/{file_id}`: use `.../attachments/{file_id}`.

All deprecated endpoints remain fully functional.

## [0.10.2] - 2026-08-31

### Added
- `GET /messages?ticket_ids=...` and `GET /attachments?ticket_ids=...`: messages and attachments
  for one or more tickets, as top-level resources.

### Deprecated
- `GET /tickets/messages?ticket_ids=...`: use `GET /messages`.
- `GET /tickets/attachments?ticket_ids=...`: use `GET /attachments`.

## [0.10.1] - 2026-08-31

### Added
- `GET /tickets/{ticket_id}/messages` and `GET /tickets/{ticket_id}/attachments` are back for the
  single-ticket case, alongside the multi-ticket `?ticket_ids=...` forms.

## [0.10.0] - 2026-08-31

### Added
- `GET /teams` lists available teams.
- `GET /tickets/messages?ticket_ids=...` and `GET /tickets/attachments?ticket_ids=...` return
  messages and attachments for one or more tickets.
- `POST /tickets/{ticket_id}/message` adds a public message or reply to a ticket's thread.
- `GET /tickets` now includes `subject` and `message` for each ticket.

### Changed (breaking)
- `GET /tickets/{ticket_id}/messages` became `GET /tickets/messages?ticket_ids=...`.
- `GET /tickets/{ticket_id}/attachments` became `GET /tickets/attachments?ticket_ids=...`.
- `POST /tickets/{ticket_id}/attach` became `POST /tickets/{ticket_id}/messages/{entry_id}/attach`,
  which targets a specific thread entry instead of always the latest one.

### Fixed
- Attaching a file no longer allows targeting an entry that belongs to a different object type's
  thread with the same numeric id as the ticket.
- `GET /tickets/messages` and `GET /tickets/attachments` return 422 instead of 500 when
  `ticket_ids` is omitted.

## [0.9.3] - 2026-08-26

### Added
- `GET /tickets/{ticket_id}/messages` returns the messages and replies in a ticket's thread.
- `GET /tickets/{ticket_id}/attachments` returns a ticket's attachments, with file metadata and
  base64-encoded content.
- `POST /tickets/{ticket_id}/message` adds a public message or reply to a ticket's thread and
  returns the created thread and entry ids.

## [0.9.2] - 2026-08-23

### Added
- An endpoint to retrieve the messages in a ticket's thread.

## [0.9.1] - 2026-08-20

### Fixed
- Pagination `next` / `previous` URLs now honor `X-Forwarded-Proto` and `X-Forwarded-Host`, so
  clients calling the API through a gateway get links to the host they actually used instead of the
  internal backend host.

## [0.9.0] - 2026-08-14

### Added
- `POST /tickets/{ticket_id}/note` adds an internal, staff-only note to a ticket's thread. Notes are
  never visible to the ticket's owner and send no email.
- `GET /tickets/{ticket_id}` now includes `subject`, `message` (the thread's first entry) and the
  `closed` timestamp.
- `ROOT_PATH` environment variable for deploying behind a reverse proxy under a sub-path.

### Changed
- The minimum supported Python version is now 3.14.

## [0.8.3] - 2026-08-13

### Changed
- Relicensed from MIT to the GNU General Public License v2.0.

## [0.8.2] - 2026-08-11

### Added
- `PUT /tickets/{ticket_id}/status`, `.../department` and `.../team` update a ticket's status,
  department and team.
- `PUT /tickets/{ticket_id}/message` updates the latest message entry in a ticket's thread.
- `PUT /tickets/{ticket_id}/attachment/{file_id}` replaces the contents of an attachment.

## [0.8.1] - 2026-07-31

### Fixed
- Custom field filters on `GET /tickets` failed with `FUNCTION db.JSON_UNQUOTE does not exist` on
  servers without JSON functions (before MariaDB 10.2 / MySQL 5.7.8, e.g. MariaDB 5.5). The API now
  detects JSON function support and falls back to a plain `LIKE` match where it is missing.

## [0.8.0] - 2026-07-14

### Changed
- Switched the MySQL driver from PyMySQL to mysqlclient. PyMySQL encodes passwords as Latin-1 during
  authentication, so non-ASCII passwords (e.g. containing `£`) set with UTF-8 tools failed to
  authenticate even when correct. The Docker image now installs mysqlclient's native build
  dependencies.

## [0.7.1] - 2026-07-14

### Fixed
- The database connection failed when `DB_PASSWORD` contained special characters such as `#`. The
  connection URL is now built with SQLAlchemy's `URL.create()`, which encodes credentials correctly.

## [0.7.0] - 2026-07-13

### Added
- A Docker image is published to the GitHub Container Registry for each GitHub release.

## [0.6.0] - 2026-04-18

### Added
- `MAX_UPLOAD_MB` environment variable caps attachment uploads (default 10 MB).

### Changed
- File fingerprints use SHA-256 instead of SHA-1.
- Open and closed status ids are looked up from `ost_ticket_status` instead of being hardcoded.

### Fixed
- Closing a ticket that does not exist returns 404.
- Adding an attachment to a ticket that does not exist returns 404 instead of failing.
- The `subject` given when creating a ticket is now stored as the first thread entry's title.
- `updated_after` and `updated_before` are no longer mistaken for custom field filters.
- Creating a ticket no longer exposes raw database error details.
- The health check no longer leaks a database connection when it fails.

## [0.5.0] - 2026-02-25

### Added
- `updated_after` and `updated_before` filters on `GET /tickets`.

## [0.4.1] - 2026-02-11

### Fixed
- The version shown in the API docs is now set directly instead of read from package metadata,
  which showed `0.0.0-dev` when the package was not installed.

## [0.4.0] - 2026-02-11

### Removed
- IP address restrictions on API keys (the `ipaddr` column of `ost_api_key`) are no longer
  enforced.

### Added
- Continuous integration running the test suite against MariaDB.

## [0.3.0] - 2026-02-08

### Changed (breaking)
- API keys are now read from osTicket's `ost_api_key` table instead of the `API_KEYS` environment
  variable. Inactive keys are rejected.

### Added
- Custom form fields on tickets, and filtering `GET /tickets` by custom field.
- Ticket ids and typed response models.
- Support for Python 3.13.

### Security
- Attachment upload errors no longer expose internal error details in the response.

## [0.2.0] - 2026-02-02

### Added
- First tagged release: create, search and manage osTicket tickets through a REST API, with
  ReDoc documentation at the root and a health check endpoint.
