# 0001. Application log in daily files, data changes audited in the database

- Status: Accepted
- Date: 2026-11-27

## Context
Logs went only to the console, so they lasted as long as the container. Data
changes left no trail apart from a few `changed_by` / `when_changed` columns.
The design was ported from parcel_forwarding (its ADR 0006), with changes
where this application differs:

- the database is self-hosted MySQL, not a size-limited free tier;
- several processes write at once: gunicorn (5 workers) and Celery, per tenant;
- the application is the only writer to its database.

## Decision

### Application log
- With `OM_LOG_DIR` set, every root-logger record is also appended to
  `app-YYYY-MM-DD.log` (UTC day) there, in the console format. Empty = console only.
- Timestamps are ISO 8601 UTC with milliseconds (`2026-11-27T08:56:40.698Z`).
- Each record is one `O_APPEND` write, so all processes of a tenant share the file.
  The handler never renames or compresses files.
- A daily Celery beat job (00:30 UTC) gzips days before yesterday and deletes
  files older than `LOG_RETENTION_DAYS` (default **365**), under a file lock so
  one process does it. Yesterday stays plain: a process may still write it.
- The app refuses to start if `OM_LOG_DIR` cannot be written. A later write failure
  (disk full) is reported on stderr and the request is served.
- Files are mode 0640: logs may hold personal data.

### Audit trail of data changes
- Table `audit_log`, one row per changed entity per transaction: `entity`,
  `entity_id` (business id), `action` (created / updated / deleted /
  bulk_updated), `snapshot` / `changes` / `related` as JSON, `actor`,
  `actor_type`, `request_id`, `created_at` (UTC).
- Written by an **ORM hook** (`app/utils/audit_orm.py`) inside the same
  transaction as the change: a rolled-back change leaves no row, a committed one
  always has its row. Credentials are masked. The ORM refuses to change or
  delete audit rows.
- Actor: the logged-in user (admin / user) or anonymous in a request; the task
  name in a Celery task; `system` otherwise. Every request gets an id, returned
  as `X-Request-ID` and logged by nginx.
- Writes that must stay Core statements (the atomic purchase-order claim
  pending → posting) add an explicit row with `audit_bulk()`.
- Bulk `query.delete()` / Core deletes were converted to ORM deletes.

## Rejected alternatives
- **MySQL triggers**: they see no application user (it would have to be passed
  in session variables), list columns explicitly and silently stop auditing new
  columns after a migration, need SUPER or `log_bin_trust_function_creators`
  with binary logging, and cannot be tested on the SQLite unit-test database.
  Worth it only if changes made outside the application had to be captured.
- **Audit lines in log files** (as parcel_forwarding): not transactional and not
  queryable; its reason (1 GB database limit) does not apply here.
- **Compressing in the log handler** (as parcel_forwarding): with several
  processes per file, two could compress the same file or one could remove a
  file another still writes.

## Consequences
- Audit queries are SQL; the trail is backed up with the database. The table
  grows without limit; a retention policy may be needed later.
- Not captured: changes made directly in the database (SQL client, scripts using
  raw SQL), changes rolled back to a savepoint (`begin_nested`, unused today),
  and the network tree copy (`app/network/jobs.py`: TRUNCATE + INSERT…SELECT of
  a mirror that is rebuilt in full).
- New code must change data through the ORM, or call `audit_bulk()` next to a
  Core `update()` / `delete()`. A model can opt out with `__audit__ = False`.
- Masking is by column name; a secret stored as a `settings.value` is not masked.
- Log files exist on one host per tenant volume; backing them up is separate.
- Production must mount `OM_LOG_DIR` on persistent storage, one per tenant.
