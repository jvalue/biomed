# WikiPathways Harvest

The `src.harvest` entrypoint downloads WikiPathways GMT files and GPML archives through RabbitMQ. S3 stores the files and run manifests. The GMT importer verifies their SHA-256 digests and updates the PostgreSQL snapshot for one organism. GraphQL exposes pathway and gene lookups.

## Run Locally

From the repository root, use PowerShell 7 and Docker Compose. The default stack uses a small fixture and a dedicated SeaweedFS bucket.

```powershell
docker compose -f compose.harvest.yaml build crawler worker graphql
docker compose -f compose.harvest.yaml up -d --wait postgres rabbitmq s3 source graphql
docker compose -f compose.harvest.yaml run --rm crawler init-db
docker compose -f compose.harvest.yaml up -d worker
$plan = docker compose -f compose.harvest.yaml run --rm crawler plan | ConvertFrom-Json
$plan.jobs | Format-Table filename, status, expected_size
```

Review the plan, then run it and import the fixture GMT.

```powershell
$harvest = docker compose -f compose.harvest.yaml run --rm crawler run --run-id $plan.run_id | ConvertFrom-Json
$manifestRef = $harvest.manifest | ConvertTo-Json -Compress
docker compose -f compose.harvest.yaml run --rm --entrypoint python crawler -m crawler_common.wikipathways.ingest --manifest-ref $manifestRef --organism "Small species"
```

Query the imported data in [GraphiQL](http://127.0.0.1:18083/graphql).

Use `status --run-id RUN_ID` to inspect a run or `resume --run-id RUN_ID` to retry it with its original limits. Keep the configured S3 bucket available when resuming.

For public releases, set `WIKIPATHWAYS_BASE_URL` to `https://data.wikipathways.org/current`. The default limits are 1 MiB per file and 20 MiB per run. Review file sizes and skip reasons before running the plan.

Stop the stack with `docker compose -f compose.harvest.yaml --profile query down`. The volumes retain the catalog and files.

## Tests

```powershell
uv sync --all-groups
uv run pytest libs/crawler-common/tests
uv run pytest apps/crawler/tests
uv run pytest apps/graphql_api/tests
```

## Dev Deployment

See the [WikiPathways Argo workflow guide](https://github.com/jvalue/biomed-deployment/blob/feat/wikipathways/_k8s/helm/workflow-templates/README.wikipathways.md) for image pins, database settings, and workflow parameters.
