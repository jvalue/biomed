# WikiPathways release harvesting

The opt-in `src.harvest` entrypoint discovers the current WikiPathways GPML ZIP
and GMT files, plans a bounded snapshot, and downloads it through RabbitMQ into
S3. Every organism in the listings is considered. Each product retains its own
observed release date; GPML and GMT are not assumed to update simultaneously.

`src.main`, the `download-urls` queue, existing environment variables, FTP tables,
S3 key rules, and debug behavior of the general downloader remain unchanged.
The same crawler/downloader images contain both entrypoints. Only the new flow
uses the independent `harvest_*` tables and `harvest-downloads.v1` queue.

```mermaid
flowchart LR
    A[CLI or Argo workflow] --> B[WikiPathways discovery]
    B --> C[PostgreSQL plan and outbox]
    C --> D[RabbitMQ harvest-downloads.v1]
    D --> E[Harvest worker]
    E --> F[S3 raw objects]
    E --> C
    C --> G[Final JSON manifest and run status]
    G --> H[Optional GMT importer]
    F --> H
    H --> I[PostgreSQL pathway and gene tables]
    I --> J[GraphQL wikiPathways query]
```

## Local stack

Run commands from the repository root. Docker Compose uses isolated containers,
volumes, a dedicated database and bucket, and localhost-only published ports.
The default source is a tiny deterministic fixture, not the public website.
SeaweedFS creates the `harvest-local` bucket on startup. The S3 API is available
on `http://127.0.0.1:19010`. If you ran this stack with MinIO, stop the old stack
and set `COMPOSE_PROJECT_NAME` to a new name before running these commands. This
starts a fresh catalog alongside the new object store and retains the old volumes.

```sh
docker compose -f compose.harvest.yaml build crawler worker
docker compose -f compose.harvest.yaml up -d --wait postgres rabbitmq s3 source
docker compose -f compose.harvest.yaml run --rm crawler init-db
docker compose -f compose.harvest.yaml up -d worker
docker compose -f compose.harvest.yaml run --rm crawler plan
docker compose -f compose.harvest.yaml run --rm crawler run --run-id RUN_ID
docker compose -f compose.harvest.yaml run --rm crawler status --run-id RUN_ID
```

Replace `RUN_ID` with the UUID printed by `plan`. `run` without an ID first
creates its own plan. A planned run is not dispatched until explicitly run.
`resume --run-id RUN_ID` retries failed/stale work without changing the original
plan's byte limits or discarding completed files. Interrupted files restart from
the beginning. The coordinator dispatches the durable outbox while waiting for
workers; it finishes only when selected jobs reach terminal states.

The commands print JSON on stdout and diagnostics on stderr. `--output PATH`
also writes a local manifest for plan/run/resume/status. In a container that
path must be mounted if it should remain on the host.
`run` and `resume` accept `--manifest-ref-output PATH` to write the finalized
S3 manifest reference for the optional import step.

## From a GMT manifest to GraphQL

The GMT importer reads one organism from the manifest of a completed harvest.
It verifies the manifest and GMT bytes against their SHA-256 digests, then
replaces that organism's queryable snapshot in one PostgreSQL transaction.
Equal or older snapshots leave the current rows in place. The database keeps
the release date and harvest run ID for each organism. Raw files and release
history remain in S3.

After running the local fixture above, use PowerShell 7 to import the run and
start GraphQL against the local test database:

```powershell
$status = docker compose -f compose.harvest.yaml run --rm crawler status --run-id RUN_ID | ConvertFrom-Json
$ref = $status.manifest | ConvertTo-Json -Compress
docker compose -f compose.harvest.yaml run --rm --entrypoint python crawler -m crawler_common.wikipathways.ingest --manifest-ref $ref --organism "Small species"
docker compose -f compose.harvest.yaml up -d --wait --build graphql
```

In the GraphiQL editor at `http://127.0.0.1:18083/graphql`, the version 1
fixture returns `WP1` for the following query:

```graphql
{
  wikiPathways(organism: "Small species", geneId: "201") {
    wpid
    name
    revision
    release
    runId
  }
}
```

In Dev, the import and GraphQL use the query database (`xml-db`). The
crawler's run catalog uses `crawler-db`. The current query reads GMT gene
memberships. GPML XML and diagram contents remain available as raw objects.

## Bounded live checks

Defaults are **1 MiB per file and 20 MiB of selected file content per run**.
Files whose HEAD response does not provide an exact size are skipped. Large
files are skipped before a body GET, and the body is bounded again while reading.
The limit is a snapshot-size limit, not a cap on network traffic including
retries. Temporary disk usage is bounded by the per-file limit; larger-scale
downloads require separate validation before increasing it.

For a live check, set `WIKIPATHWAYS_BASE_URL` in the invoking shell to
`https://data.wikipathways.org/current`, then run `plan` and inspect the printed
sizes and skips before `run --run-id RUN_ID`. Worker jobs use URLs persisted in
the plan, so a source change does not rewrite already planned URLs. Keep the
default byte limits until larger files have been reviewed.

Skipped files are listed explicitly with a reason. `completed_with_skips` means
the selected subset finished; it does **not** mean a complete source mirror.
Do not feed skipped entries into downstream importers. Failures remain failures
and never produce legacy-style placeholder objects.

## Storage and recovery

New objects have SHA-256 metadata and immutable keys. The catalog reuses matching
content within a source/product and preserves changed versions. Repeated runs
may still fetch small source bodies to verify content; deduplication concerns
stored content, not an unconditional promise of zero network traffic.

Final manifests are retained in S3 and referenced by `status`. Failed runs can
be resumed without overwriting their previous manifest. There is no automatic
deletion of old versions. `init-db` creates only the new catalog and is
idempotent; the legacy entrypoint does not depend on it.

RabbitMQ publication uses a durable database outbox and publisher confirms.
Workers use leases and idempotent completion. Retries are bounded; stale work
can be recovered. Run only one coordinator per source. Multiple invocations are
guarded by a source lease rather than relying on the UI to prevent overlap.

## Tests

The regular suites use fixtures and do not download public datasets:

```sh
uv sync --all-groups
uv run pytest libs/crawler-common/tests
uv run pytest apps/crawler/tests
```

After building images and starting the local services above (including
`graphql`), stop the persistent
worker (`docker compose -f compose.harvest.yaml stop worker`) so the integration
test owns its test consumer. Set `HARVEST_INTEGRATION=1` in the shell and run:

```sh
uv run pytest apps/crawler/tests/integration -q
```

This checks the PostgreSQL, RabbitMQ, and S3 flow, unchanged plans, content
deduplication, changed versions, large-file exclusion, and the original
`python -m src.main` downloader using the same rebuilt image. CI runs the same
isolated integration suite. It does not contact the public WikiPathways source.

Stop this stack with `docker compose -f compose.harvest.yaml down`. Its volumes
are retained for inspection; this command does not delete stored versions.

## Argo integration

The deployment repository provides an opt-in `crawler-wikipathways`
WorkflowTemplate. The default action is `plan`. `run` and `resume` start a harvest
worker sidecar for the duration of the coordinator. Existing templates keep
their existing image pins and entrypoints. No schedule is created automatically.

When management credentials and the Argo run identity are configured, progress
is sent to the existing metrics endpoints. A missing management integration does
not prevent local CLI use. Dev is the deployment target; image publication and
rollout are separate from building and testing this local stack.
