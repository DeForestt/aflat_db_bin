# AFlat document database service

A JSON document API over HTTP, backed by `aflat_db`, with `json_endpoints`
request decorators. `src/main.af` only starts the application.

## Run

Install dependencies with the AFlat installer, then build:

```sh
aflat install aflat_db
aflat install json_endpoints
aflat install flat_log
aflat install af_cache
aflat install dotenv
aflat build
export AFLAT_DB_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export AFLAT_DB_PATH="$PWD/documents.db"
export AFLAT_DB_PORT=8080
./bin/a.out
```

Keep the token secret and the database directory under trusted ownership.
The listener binds to `127.0.0.1`. For access from other machines, put it behind
an HTTPS reverse proxy or use an SSH tunnel. The service itself does not provide
TLS. Every document operation requires `Authorization: Bearer <token>`.
All holders of that token have access to all documents; there are no per-user
permissions in this version.

Configuration is loaded once at startup through `dotenv`. Process environment
variables take precedence over the `.env` file in the working directory. Copy
[.env.example](.env.example) to `.env` and set a random `AFLAT_DB_TOKEN` before
starting. `.env` and local variants are ignored by Git. The token, database
path, port, connection limit and log level all use this configuration path.
Changes to `.env` take effect after restart; authentication does not reread the
file during requests. Keep an existing database's path unchanged when restarting.

## Logging and caching

`flat_log` middleware records matched document requests and their responses,
with generated request IDs and status-based severity. It runs before the auth
gate, so rejected credentials and cache hits are logged too. Logs include the
method, path and status; they do not include document bodies or authorization
headers. Startup, shutdown and startup failures also use `flat_log`. Set
`LOG_LEVEL` to `DEBUG`, `INFO` (default), `WARNING`, or `ERROR`.

`af_cache` runs after authentication and caches successful GET responses for
30 seconds, including their document bytes and ETags. A hit includes
`X-Cache: HIT`. The cache holds at most 1024 entries and bounds claim waits to
one second. POST, PUT, DELETE and error responses are not cached. Client-facing
`Cache-Control: no-store` headers remain in place.

Successful mutations clear all cached responses and in-flight fill claims
before acknowledgment. This also covers query variants of the same document.
Late fills from reads overlapping a write cannot restore an old snapshot.
Storage failures (503) clear the cache as well. Stale-while-revalidate behavior
on TTL expiry never intentionally retains a pre-mutation document after a
successful mutation. Cache contents are process-local and disappear on restart.

## API

Keys contain 1–64 ASCII letters, digits, `_`, or `-`. Each body is a JSON object,
up to 2048 bytes, with at most 32 levels of nesting. Send
`Content-Type: application/json` when creating or replacing a document.

| Method | Path | Required condition | Success |
| --- | --- | --- | --- |
| POST | `/documents/<key>` | `If-None-Match: *` | 201, document and ETag |
| GET | `/documents/<key>` | — | 200, document and ETag |
| PUT | `/documents/<key>` | `If-Match: "<revision>"` | 200, replacement and new ETag |
| DELETE | `/documents/<key>` | `If-Match: "<revision>"` | 204 |

The current standard JSON parser only supports **nonnegative integer numbers
up to 2147483647**. Negative, fractional, exponent, and larger numbers are
rejected. Strings, booleans, null, arrays, and nested objects are supported.
Validated document bytes are stored unchanged, including whitespace and escapes.

```sh
curl -i http://127.0.0.1:8080/documents/example \
  -H "Authorization: Bearer $AFLAT_DB_TOKEN" \
  -H 'Content-Type: application/json' -H 'If-None-Match: *' \
  --data '{"name":"example","count":1}'

curl -i http://127.0.0.1:8080/documents/example \
  -H "Authorization: Bearer $AFLAT_DB_TOKEN"

curl -i -X PUT http://127.0.0.1:8080/documents/example \
  -H "Authorization: Bearer $AFLAT_DB_TOKEN" \
  -H 'Content-Type: application/json' -H 'If-Match: "1"' \
  --data '{"name":"example","count":2}'
```

A missing condition returns 428. A stale revision or a create of an existing
key returns 412. A missing/deleted document returns 404. Read again before
retrying a rejected update. ETags increase across deletion and recreation;
a revision from an earlier incarnation cannot overwrite a recreated document.

## Concurrency and storage

One repository owns one connection. An async lock covers all reads and each
complete read/check/append/fsync operation. Concurrent requests using the same
revision cannot both commit. Database operations never run in independent
processes or worker threads with separate copies of database state.

An exclusive, nonblocking advisory file lock prevents another instance opening
the same database inode, including through a hard link. Cooperating programs
must honor that lock; do not access the database directly while the server runs,
or unlink/replace it. Newly created files have mode 0600. Existing invalid files
cause startup to fail and are never recreated or truncated.

Mutations append revisions; deletes append tombstones. A successful mutation
is synced before the server sends its response. A write/sync error disables
further database access for that process and returns 503. Such an error or a
lost connection can leave the caller uncertain whether a write happened;
there is no automatic retry or exactly-once guarantee.

This is an initial service, **not a crash-recoverable transactional database**.
`aflat_db` has no write-ahead log or rollback API. Appending a record may write
several pages; interruption or power loss during that operation can leave
partial storage changes. Its scan API also represents some read/decoding errors
as end-of-scan, so this version cannot promise detection of every damaged page.
Use backups; durable transactions and corruption-aware scans require storage
library work before relying on this for critical data.

Document keys have a persistent, unique B-tree index on the derived
`document_heads` table. Each head points to the latest revision in the immutable
`documents` history table, including tombstones. Uncached reads use the index
and fetch that revision directly; they no longer scan all history. Writes
update history and the head under the same async lock, then sync before replying.

Before accepting traffic, startup scans history once, validates per-key revision
sequences and reconciles head pointers. Existing history-only databases are
migrated automatically. A complete history append whose pointer was not updated
can be reconciled; this does not provide recovery from partially written pages.
A head newer than readable history, orphaned keys, duplicate heads, and index
lookup errors cause startup to fail rather than silently returning old data.

There are no indexes or query endpoints for fields inside JSON documents yet,
and there is no history compaction. Writes still use the storage library's heap
insertion path, and startup requires time and memory proportional to history
and distinct keys respectively. Storage grows with every mutation.

Limits: 32 active connections, 8192 bytes
per complete HTTP request, 4096 header bytes, and separate five-second request
receive and response send deadlines. Idle clients are closed. Request limits do
not impose a deadline on a database operation already in progress.

## Layout

| Module | Responsibility |
| --- | --- |
| `src/main.af` | Entry point |
| `src/App` | Startup and resource wiring |
| `src/Config` | Environment configuration |
| `src/Models/Document` | Owned snapshots and request entity |
| `src/Data` | Database lifecycle, file ownership, sync and failure state |
| `src/Data/Schema` | Persistent row schema |
| `src/Data/Repositories` | Serialized indexed reads and conditional mutations |
| `src/Data/Indexes` | Native key lookup, head updates and startup reconciliation |
| `src/Auth` | Authentication and request checks before deserialization |
| `src/Server` | Route registration, handlers, responses and bounded transport |
| `src/Server/Middleware` | Logging hooks and bounded caching with write invalidation |

## Verify

```sh
aflat build
aflat test
python3 test/http_e2e.py
aflat -c test/config-fixture.aflat.cfg build -o ./bin/config-fixture
python3 test/configuration_e2e.py
aflat -c test/history-fixture.aflat.cfg build -o ./bin/history-fixture
python3 test/index_e2e.py
# File-only index verification (no local sockets required):
aflat -c test/index-storage.aflat.cfg build -o ./bin/index-storage
python3 test/index_storage.py
```

The validation tests can also run without resolving registry requirements:
`aflat -c test/validation.aflat.cfg test`.

The integration suite starts the real compiled binary with temporary databases.
It checks conditional CRUD, concurrent competing creates and updates, unrelated
writes across multiple pages, persistence after restart, second-process and
hard-link lock rejection, invalid-file preservation, authentication and limits.
It also checks authenticated cache hits, ETag preservation, invalidation after
updates/deletes, overlapping read/write cache fills, request logs, and omission
of credentials and document bodies from logs.
The configuration suite checks `.env` fallback, process overrides, validation,
log-level selection and stable authentication after editing `.env`. The index
suite forces B-tree splits and reopens the database, migrates a history-only
fixture, and reconciles deliberately stale/missing head pointers.
`AFLAT_DB_MAX_CONNECTIONS` optionally bounds accepted connections for a finite
server run; it is unset in normal use.
