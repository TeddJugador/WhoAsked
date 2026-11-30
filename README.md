# School ingestion, knowledge and finance services

[![CI](https://github.com/TeddJugador/WhoAsked/actions/workflows/ci.yml/badge.svg)](https://github.com/TeddJugador/WhoAsked/actions/workflows/ci.yml)

Three serverless services for a multi-tenant school management system on AWS, written in
Python with the AWS CDK: an **ingestion service** that validates and stages uploaded
files, a **[knowledge service](#knowledge-service)** that answers staff and parents'
questions from the school's documents, with citations, and a
**[finance service](#finance-service)** for school fees and payroll, which records the money
that actually moves in a separate ledger
([FinancialLedgerAPI](https://github.com/TeddJugador/FinancialLedgerAPI)).

The ingestion service is a bulk-file pipeline. School staff upload class rosters, marks and fee
schedules (CSV, JSON or JSONL) and policy documents (PDF, Word, Markdown, text). The
service validates every row, stages the valid records, writes an audit report, and
announces the result on a shared EventBridge bus so that other services (student records,
gradebook, fee ledger, knowledge base) can pick up the data they own.

It is not the source of truth for any domain data: everything it stages expires
automatically. Most of the data subjects are minors, so personal data never appears in
logs, metrics, events or error messages, and retention is set by data-protection needs
(South Africa's POPIA) rather than storage cost.

The service was built from a written specification ([`docs/INGESTION_BUILD_PROMPT.md`](docs/INGESTION_BUILD_PROMPT.md))
and publishes the events defined in the system's event catalogue
([`docs/EVENT_CATALOGUE.md`](docs/EVENT_CATALOGUE.md)). Where the build departed from the
specification, the reasons are recorded under [Design decisions](#design-decisions).

## Architecture

```mermaid
flowchart LR
    U["Staff upload<br/>(uploaded-by metadata)"] -->|"PUT raw/dataset/school/file"| B[("S3 bucket<br/>versioned")]
    B -->|"ObjectCreated<br/>7 suffix filters"| Q[["SQS<br/>file-processing-queue"]]
    Q -->|"batch 1<br/>max concurrency 5"| W["Lambda<br/>etl_worker"]
    Q -.->|"after 3 failures"| D[["SQS<br/>file-processing-dlq"]]
    W -->|"BatchWriteItem"| T[("DynamoDB<br/>IngestedRecords")]
    W <-->|"file-level idempotency"| I[("DynamoDB<br/>IngestionIdempotency")]
    W -->|"valid.jsonl, summary.json,<br/>staged documents"| B
    W -->|"ImportCompleted<br/>ImportFailed<br/>DocumentAccepted"| E{{"EventBridge<br/>SchoolEventBus"}}
    E --> AR[("Archive<br/>30 days")]
    E --> C["Consumers: records, gradebook,<br/>ledger, knowledge, notifications"]
    R["Lambda<br/>dlq_replay"] -->|"inspect / redrive / status"| D
    D --> A{"CloudWatch alarms"}
    Q --> A
    W --> A
    A --> S["SNS ops-alerts<br/>(KMS-encrypted)"] --> M["Email"]
```

An upload to `raw/<dataset>/<school>/<file>` triggers an S3 notification on the queue. The
worker takes one file per invocation, checks its path, size and metadata, then streams it:
each row is validated against a pydantic schema, valid rows are written to DynamoDB in
batches of 25 and streamed to `valid.jsonl` with a multipart upload, and invalid rows are
collected with their line numbers. It writes `summary.json` and only then publishes one
event, so a consumer never receives an event whose files don't exist yet. Documents skip
row validation: their content is checked against the extension, and an immutable copy is
staged for the knowledge service. Files that are wrong (bad header, unknown dataset,
missing metadata) are a normal business outcome reported as `ImportFailed`; only
unexpected errors are retried and, after three attempts, land in the dead-letter queue,
which pages ops.

| Path | Contents | Expires |
|---|---|---|
| `raw/<dataset>/<school>/<file>` | uploads (`roster`, `marks`, `fee_schedule`, `documents`) | 30 days |
| `processed/<dataset>/<school>/<importId>/summary.json` | status, counts, row errors | 45 days |
| `processed/<dataset>/<school>/<importId>/valid.jsonl` | validated records (claim-check file) | 45 days |
| `processed/_rejected/<importId>/summary.json` | uploads whose path had an unknown dataset or invalid school ID | 45 days |
| `processed/documents/<school>/<documentId>/<version>/` | staged document and its summary | 45 days |

## Repository layout

```
app.py                      CDK entry point (Shared, Ingestion, Knowledge, Finance stacks, cdk-nag)
infra/
  shared_stack.py           event bus + 30-day archive, ops-alerts topic (KMS), Cognito
  knowledge_stack.py        the knowledge service (constructs/knowledge/)
  knowledge_config.py       model and index settings from cdk.json, validated
  finance_stack.py          the finance service (constructs/finance/)
  finance_config.py         ledger and Paystack settings from cdk.json, validated
  ingestion_stack.py        everything below, wired together
  constructs/
    ingestion_bucket.py     bucket, lifecycle rules, native S3 -> SQS notifications
    processing_queue.py     queue + DLQ, S3 notification destination (queue policy)
    staging_tables.py       IngestedRecords, IngestionIdempotency
    worker_function.py      etl_worker Lambda, least-privilege role, SQS trigger
    replay_function.py      dlq_replay Lambda
    dependencies_layer.py   arm64 layer (built by scripts/build_layer.sh)
    ops_alarms.py           three alarms -> ops-alerts
src/ingestion/
  handlers/                 etl_worker.py, dlq_replay.py (thin: wiring only)
  pipeline.py               per-file processing (route, pre-check, validate, stage, publish)
  datasets.py               dataset registry and upload-key routing
  schemas/                  pydantic v2 models: roster, marks, fee_schedule
  parsing/                  streaming CSV / JSON (ijson) / JSONL readers
  storage/                  multipart JSONL writer, BatchWriteItem with retries
  documents.py              content checks, document ID and version
  events.py, reporting.py   event envelope + publisher, summary + error report
  replay.py                 DLQ inspect / redrive / status
src/knowledge/
  handlers/                 indexer.py, api.py, admin_ops.py (thin: wiring only)
  extraction/, chunking.py  structure-aware text extraction and chunking
  providers/                Embedder / Generator interfaces; Gemini, Voyage, Claude, fakes
  indexer.py, registry.py   indexing steps and the version registry
  query.py, prompting.py    retrieval, prompts, citations; identity.py (from the JWT)
  vector_store.py           S3 Vectors and in-memory stores, the audience filter
src/finance/
  handlers/                 api, posting worker, event consumer, billing worker, Paystack
                            webhook, payment sweep, overdue and reconciliation jobs
  fees/                     pure calculations: schedules, families, discounts, billing
                            preview, rounding, payment allocation
  payroll/                  calculate.py (pure), runs and approval, profiles and rules
  ledger/                   LedgerPort: HttpLedger, InMemoryLedger, money, accounts
  providers/paystack.py     webhook signatures, initialize and verify
  outbox*.py, postings.py   transactional outbox; ledger postings and their worker
  billing_runs.py, payments.py, online_payments.py, credit_notes.py, reconciliation.py
  school_config.py, ops.py  settings changes with approval; stuck postings, republishing
fixtures/payroll/           EXAMPLE deduction rules (not real tax rates)
eval/                       fictional corpus, 34 questions, run_eval.py, results/
tests/
  unit/                     moto-backed tests of the code (incl. the handlers)
  infra/                    CDK assertion tests of the synthesized templates
  integration/              opt-in tests against a deployed account
  fixtures/                 sample valid, invalid and malformed files
scripts/                    build_layer.sh (and .ps1 for Windows), upload_sample.sh, dlq.sh,
                            setup_github_oidc.sh, set_provider_key.sh, create_test_user.sh,
                            knowledge_ops.sh; cross-platform Python: create_test_user.py,
                            onboard_school.py, set_paystack_secret.py, finance_ops.py
docs/                       the build specifications, the event catalogue, ledger-contract.md
```

## Quick start (local)

Requirements: Python 3.12 or later (3.14 matches Lambda), Node.js 22 or later, and on
Linux a `~/.cache` that isn't group-writable (the jsii runtime refuses to use it otherwise).

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[infra,runtime,dev]"
npm install -g aws-cdk

pytest -m "not slow"     # ~20 s; plain `pytest` also runs the slow tests (~2.5 min)
ruff check . && mypy     # mypy --strict on src/
./scripts/build_layer.sh # arm64 dependency layer -> build/layer (no Docker)
cdk synth                # fails on any unacknowledged cdk-nag finding
```

The Lambda Python version is set once, in `.lambda-python-version`, and read by the layer
build, the CDK constructs and CI.

## Deploy

You need AWS CLI v2 configured for the target account (`aws sts get-caller-identity`
should work) and a default region.

```bash
./scripts/build_layer.sh
cdk bootstrap                                      # once per account and region
cdk deploy --all -c alertEmail=you@example.com     # SchoolSharedStack, then SchoolIngestionStack
```

AWS emails a confirmation link for the alert subscription; alerts arrive only after it is
clicked. Pass `-c alertEmail=...` on every deploy: without it CDK removes the subscription.

## Uploading files

`scripts/upload_sample.sh` uploads a file with the required metadata, waits for the
result and prints `summary.json`:

```bash
scripts/upload_sample.sh tests/fixtures/marks_valid.csv marks SCH-001 term4.csv
scripts/upload_sample.sh tests/fixtures/roster_mixed.csv roster SCH-001 intake.csv
AUDIENCE=STAFF,PARENT TITLE="Code of Conduct 2027" \
  scripts/upload_sample.sh policy.pdf documents SCH-001 policies/code_of_conduct.pdf
```

With the plain CLI, the `uploaded-by` metadata is required (documents also need
`audience`, and accept an optional `title`):

```bash
aws s3 cp tests/fixtures/marks_valid.csv \
  s3://school-ingestion-<account>-<region>/raw/marks/SCH-001/term4.csv \
  --metadata uploaded-by=USR-teacher-0042
```

| Dataset | Formats | Limit | Natural key |
|---|---|---|---|
| `roster` | `.csv` `.json` `.jsonl` | 20 MB | `student_number` |
| `marks` | `.csv` `.json` `.jsonl` | 20 MB | `student_number` + `assessment_code` + `term_code` |
| `fee_schedule` | `.csv` `.json` `.jsonl` | 20 MB | `grade_code` + `term_code` + `fee_item` |
| `documents` | `.pdf` `.docx` `.md` `.txt` | 25 MB | the path (stable `documentId`) |

## Reading the results

Every upload produces a `summary.json`. A file with some bad rows still imports the good
ones (`COMPLETED_WITH_ERRORS`); each bad row is reported with its line number (the CSV
header is line 1; for JSON arrays it is the 1-based item number), the field, an error
code and the offending value, truncated to 100 characters. The first 1,000 errors are
listed and all of them are counted.

```json
{
  "importId": "imp-4ea2a10c01d5",
  "sourceFileKey": "raw/roster/SCH-001/intake.csv",
  "datasetType": "ROSTER",
  "schoolId": "SCH-001",
  "status": "COMPLETED_WITH_ERRORS",
  "totalRows": 4,
  "validRows": 1,
  "invalidRows": 3,
  "errorsTruncated": false,
  "errors": [
    {"line": 4, "field": "class_code", "errorCode": "class_grade_mismatch",
     "message": "class_code must start with the grade_code", "value": "9B"}
  ]
}
```

A failed file has `"status": "FAILED"` and a `reasonCode`:

| `reasonCode` | Meaning |
|---|---|
| `UNSUPPORTED_FORMAT` | unknown dataset, invalid school ID, wrong extension for the dataset, or document content that doesn't match its extension |
| `FILE_TOO_LARGE` | over the dataset's size limit |
| `HEADER_MISMATCH` | CSV header isn't exactly the schema's columns (any order) |
| `MISSING_METADATA` | no `uploaded-by`, or (documents) a missing or invalid `audience` |
| `UNREADABLE` | not UTF-8, malformed JSON or JSONL anywhere in the file, or the version was deleted |
| `NO_VALID_ROWS` | no data rows, or every row failed (the errors are still listed) |

When the path itself can't be trusted (unknown dataset or invalid school ID), the summary
goes to `processed/_rejected/<importId>/summary.json` and the event carries `UNKNOWN` for
the untrusted part: an unvalidated path component is never reused in a new S3 key.

## Events

Published on `SchoolEventBus` with source `school.ingestion`, exactly as defined in the
[event catalogue](docs/EVENT_CATALOGUE.md). Every event carries the common metadata block
(a ULID `eventId`, `correlationId` = the import ID, `schoolId`) and identifiers only:
record contents stay in the claim-check files.

| `detail-type` | When | Key fields |
|---|---|---|
| `ImportCompleted` | a tabular file had at least one valid row | `datasetType`, counts, `validRecordsKey`, `summaryKey` |
| `ImportFailed` | any file-level failure | `reasonCode`, `summaryKey`, `uploadedBy` (or `null`) |
| `DocumentAccepted` | a document passed its checks | `documentId`, `version`, `audience`, `stagedKey` |

## Operations

### Alarms

| Alarm | Fires when |
|---|---|
| `ingestion-dlq-not-empty` | any message is in `file-processing-dlq` (1 minute) |
| `ingestion-queue-oldest-message-age` | the oldest queued message is over 15 minutes old |
| `ingestion-worker-errors` | a worker invocation failed in the last 5 minutes |

Each alarm also notifies when it returns to OK. Bad files never raise an alarm. To check
delivery end to end:

```bash
aws cloudwatch set-alarm-state --alarm-name ingestion-dlq-not-empty \
  --state-value ALARM --state-reason "Testing alert delivery"
```

### Logs and metrics

Worker logs are structured JSON in the `EtlWorker` log group, with the object key as the
`correlation_id` and the import ID, school and dataset on every line. They contain counts,
keys and error codes only, never record contents or error values. Metrics are published
to the `SchoolSystem/Ingestion` namespace with a `DatasetType` dimension:
`ProcessedRecordsCount`, `ValidRecordsCount`, `ValidationFailureCount`,
`ImportsFailedCount` (also by `ReasonCode`), `DocumentsAcceptedCount` and
`PipelineLatency` (milliseconds from the S3 event to publication).

### DLQ runbook

A message reaches the DLQ only after the worker failed on it three times with an
unexpected error (an AWS outage, a bug, a malformed notification). Each retry waits for
the 30-minute visibility timeout, so this takes about 1.5 hours.

| Step | Action |
|---|---|
| 1. Alert | `ingestion-dlq-not-empty` emails ops. |
| 2. Inspect | `scripts/dlq.sh inspect` lists bucket, key, versionId, ETag, receive count and first-failure time, without deleting anything. |
| 3. Diagnose | Search the worker log group for the key (the `correlation_id` on every line). |
| 4. Fix | Deploy a fix, or wait out the outage. |
| 5. Redrive | `scripts/dlq.sh redrive` moves the messages back to the main queue. |
| 6. Confirm | `scripts/dlq.sh status` until `COMPLETED`; `scripts/dlq.sh inspect` shows 0; the alarm emails OK. |

To rehearse without waiting 1.5 hours, put a copy of an already-processed file's
notification straight into the DLQ, then follow steps 2, 5 and 6. Idempotency makes the
worker skip the redriven duplicate (within 24 hours; after that it reprocesses the file
under the same import ID, which rewrites identical output and publishes again).

```bash
out() { aws cloudformation describe-stacks --stack-name SchoolIngestionStack \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
BUCKET=$(out BucketName); DLQ=$(out DeadLetterQueueUrl)
KEY=raw/marks/SCH-001/term4.csv
VERSION=$(aws s3api head-object --bucket "$BUCKET" --key "$KEY" --query VersionId --output text)
aws sqs send-message --queue-url "$DLQ" --message-body "{\"Records\":[{\"eventTime\":\"$(date -u +%FT%TZ)\",\"s3\":{\"bucket\":{\"name\":\"$BUCKET\"},\"object\":{\"key\":\"$KEY\",\"size\":1,\"eTag\":\"drill\",\"versionId\":\"$VERSION\"}}}]}"
```

## Testing

| Suite | Command | What it covers |
|---|---|---|
| Unit | `pytest tests/unit` | parsing, schemas, the pipeline and both handlers end to end against moto (S3, DynamoDB, EventBridge, SQS); for the knowledge service, extraction, chunking, the provider adapters against recorded HTTP, the indexer, the query service and API handler, and the evaluation corpus and scoring; for the finance service, every money flow end to end (billing, payments, Paystack, payroll, credit notes, reconciliation against a ledger with FinancialLedgerAPI's real item shapes), plus Hypothesis property tests of every calculation |
| Infrastructure | `pytest tests/infra` | the synthesized CloudFormation: queue settings, notifications, lifecycle, IAM, alarms, cdk-nag acknowledgements |
| Slow | part of plain `pytest` | multipart uploads over 5 MiB, and a file just under 20 MB processed with peak memory measured by `tracemalloc` |
| Integration | `pytest -m integration` | uploads to the deployed stacks, waits for `summary.json` and captures the real event through a temporary rule; also proves the arm64 layer imports on Lambda. For the knowledge service: indexing into real S3 Vectors, live provider calls, and the API end to end with temporary Cognito users, including the staff-only leak check |

Tests that guard important properties were checked by mutation: breaking the property on
purpose (logging a row value, publishing before the summary exists, keying idempotency on
the ETag, dropping a queue-policy condition, removing the audience filter, keeping
invented citations, letting an older upload replace a newer one) makes at least one test
fail. For the finance service, more than a hundred such mutations were run phase by phase
(allowing self-approval, skipping the webhook's server-side verification, letting two fee
deductions share a child's balance twice, reconciling only same-day records...); each
one fails a test, and those that didn't at first got the missing test.

The infrastructure tests pin the model settings to a fixed baseline, so they don't change
with the providers chosen in `cdk.json`; one more test synthesizes the real `cdk.json`.

## CI/CD

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on every push and pull
request: `ruff`, `mypy --strict`, all unit and infrastructure tests including the slow
ones, the arm64 layer build, and `cdk synth` with cdk-nag, on the Lambda's Python version.

On pushes to `main`, a second job deploys to a dev account and runs the integration tests.
It authenticates with GitHub OIDC, so no AWS keys are stored in GitHub. One-time setup,
outside these stacks:

```bash
scripts/setup_github_oidc.sh <github-owner> <repo-name>
```

The script creates the GitHub OIDC identity provider (if the account doesn't have one)
and a role, `school-ingestion-github-deploy`, that only jobs in the `dev` environment of
that repository can assume. The role can assume the CDK bootstrap roles (which do the
actual deployment) and run the ingestion integration tests, nothing more; the knowledge
integration tests need Cognito and provider keys, so they skip in CI and run locally.

Repositories created (or renamed) after 15 July 2026 present a different OIDC subject,
with numeric owner and repository IDs (`repo:OWNER@ID/REPO@ID:environment:dev`). The
script reads the IDs from GitHub's API and trusts both forms; for a private repository,
set `GITHUB_OWNER_ID` and `GITHUB_REPO_ID` first (shown under Settings → Actions → OIDC). Then, in the repository's
**Settings → Environments**, create an environment named `dev` with the variables the
script prints: `AWS_DEPLOY_ROLE_ARN`, `AWS_REGION` and, optionally, `ALERT_EMAIL`. The
deploy job is skipped until `AWS_DEPLOY_ROLE_ARN` is set.

## Design decisions

### Backpressure with the event source mapping's maximum concurrency

The SQS trigger has `MaximumConcurrency: 5` and the function has no reserved concurrency.
Reserved concurrency throttles the SQS poller, and throttled messages still count as
receive attempts, so a burst of uploads could push perfectly good files into the DLQ
without them ever failing. Maximum concurrency limits how many invocations the poller
starts instead. The queue's visibility timeout is six times the worker's timeout (1,800 s),
as AWS recommends, so a message isn't redelivered while an earlier attempt is still running.

### File-level idempotency keyed on the S3 version

The import ID is a hash of bucket, key and S3 `versionId`, and the whole per-file run is
wrapped in Powertools idempotency. A redelivered notification for the same object version
is skipped; a deliberate re-upload of an identical file is a new version, and therefore a
new import. Keying on the ETag would have silently dropped those re-uploads. Bucket
versioning is required for this, and a notification without a `versionId` is treated as a
deployment fault rather than a bad file. Idempotency is at file level because
`BatchWriteItem` has no condition expressions; rewriting an item with the same keys is
naturally idempotent.

### Claim-check events and an internal staging table

Events carry S3 keys, not data: EventBridge caps events at 256 KB, and keeping records out
of events keeps minors' personal data out of the event archive, logs and DLQs. Consumers
read `valid.jsonl`. The `IngestedRecords` table is internal: no other service is granted
access. It keeps a per-key history across imports (a `record_hash` makes conflicting
re-uploads visible) and demonstrates batched writes with retries; no consumer depends on it.

### Publish last, and bad files are not errors

The event is published only after the DynamoDB writes, `valid.jsonl` and `summary.json`
have all succeeded, and a failed `PutEvents` entry raises so the file is retried. A bad
file, though, returns success after publishing `ImportFailed`: retrying it three times
would only fill the DLQ and page ops for something the uploader needs to fix.

### Retention: 30 and 45 days, and old versions after 1 day

Retention is set by data minimisation, not storage cost. `raw/` expires after 30 days.
`processed/` expires after 45 days, longer than the 30-day event archive, so a replayed
event still finds its claim-check files. On a versioned bucket, expiring an object only
makes it a noncurrent version, so noncurrent versions expire after 1 day: the bytes are
really gone after about 31 and 46 days (expiring them after 30 days, as first specified,
would have kept personal data for about 60 and 75 days). Lifecycle expiry is
asynchronous, so objects can remain a day or two past these dates. There is no
Standard-IA or Glacier transition: their minimum storage charges (30 and 90 days) cost
more than they save at these retention periods.

### A 20 MB limit for tabular files

A real roster or marks file is well under 1 MB. The cap keeps a worst-case file within
the worker's 300-second timeout. Measured locally, a file just under 20 MB (about 480,000
rows) peaks at 66 MB of memory and takes about 20 seconds of CPU, but it needs about
19,000 sequential `BatchWriteItem` calls, so on Lambda it would take minutes and come
close to the timeout. See [Known limitations](#known-limitations-and-future-work).

### S3 notifications without a custom resource

S3 allows one prefix and one suffix per notification filter, so there are seven
notifications (`raw/` plus each extension), generated in a loop. CDK's usual
`add_event_notification` deploys a helper Lambda (a custom resource) to install them,
whose role uses the `AWSLambdaBasicExecutionRole` managed policy, and its built-in SQS
destination conditions the queue policy on `aws:SourceArn` only. Here the notification
configuration is set natively on the bucket instead, through a small notification
destination whose single queue-policy statement requires both `aws:SourceArn` and
`aws:SourceAccount` (a bucket ARN contains no account ID). The bucket ARN in that
statement is built from the bucket's name, which avoids a circular dependency and lets the
bucket depend on the queue policy, so S3's validation message is accepted when the
notifications are created. The queues use SQS-managed encryption: with a customer-managed
key, S3 would also need key-policy grants, a common cause of silently missing
notifications.

### Strict, streaming, privacy-preserving parsing

Files are read incrementally: CSV through `codecs.iterdecode` into the `csv` module,
JSON arrays through `ijson`, JSONL line by line. The body is split on `\n` by a small
helper rather than botocore's `iter_lines()`, which splits with `bytes.splitlines` and
turns a `\r\n` that straddles a chunk boundary into two line breaks, shifting every later
line number. The schemas are stricter than pydantic's defaults: lax integer parsing would
accept `"1500.00"`, `1500.0` and even `True` as a whole number of cents, and lax date
parsing would accept a Unix timestamp as a date of birth. Numbers are never floats
(`Decimal` throughout). Two rows with the same natural key in one file keep the first and
report the second as `duplicate_key`; otherwise DynamoDB would reject the whole batch.
Library error messages from `ijson`, `json` and `csv` quote the input, so file-level
failures carry fixed descriptions instead.

### Least privilege and cdk-nag

The roles use inline policies only (no AWS managed policies), no `Action: "*"`, and
wildcards only as prefixes on this service's own bucket (`raw/*`, `processed/*`) and for
X-Ray, which requires `Resource: "*"`. cdk-nag's AwsSolutions pack runs on every synth and
fails it on any unacknowledged finding. The acknowledgements are per finding rather than
per rule, so a new wildcard still fails the build, and a test checks each one against an
approved list:

| Finding | Where | Reason |
|---|---|---|
| `AwsSolutions-S1` | ingestion bucket | no server access logs: a log bucket would itself need logging; in production, CloudTrail S3 data events are the better audit trail |
| `AwsSolutions-IAM5` | worker role | the `raw/*` and `processed/*` prefixes, and X-Ray's `*` |
| `AwsSolutions-L1` | both functions | Python 3.14 is the newest runtime that is GA on Lambda and supported by Powertools; 3.15 is a Lambda preview |

### What the first real deployment found

Three problems only showed up on real AWS, and each now has a regression test:

- **Alarms were silently dropped.** `enforce_ssl=True` on the alarm topic attaches a
  topic policy that only denies non-HTTPS requests, and a topic policy replaces SNS's
  default policy, which is what normally lets CloudWatch publish. Alarm history showed
  "CloudWatch Alarms is not authorized to perform: SNS:Publish". The topic policy now
  explicitly allows `cloudwatch.amazonaws.com`, limited to this account's alarms. The
  topic's KMS key policy follows AWS's documented form, without a source-account condition.
- **Redrive needed `sqs:DeleteMessage`.** `StartMessageMoveTask` moves messages as the
  caller (receive, send, delete), so the DLQ tool's role needs `DeleteMessage` on the DLQ
  as well as the permissions first specified.
- **Finished redrives have no task handle.** `ListMessageMoveTasks` includes a task's
  handle only while it is running, so `scripts/dlq.sh status` reports the latest task
  instead of looking one up by handle. The original unit test had stubbed a response with
  a handle on a finished task, the same wrong assumption as the code, which is why the
  real-account drill was worth running.

Two smaller behaviours are worth knowing. With one message per batch, a failure makes
Powertools raise rather than return a partial-failure response, so the invocation
errors: SQS still retries the message, and the worker-errors alarm sees it (a quietly
reported partial failure would not). And the cross-stack references between the two
stacks are pinned to CDK's "strong" mode, which stops the shared stack from being deleted
while the ingestion stack still uses it.

## Knowledge service

A second service in this CDK app answers staff and parents' questions from the school's
own documents, with citations (retrieval-augmented generation). It consumes the
`DocumentAccepted` events published above, keeps its own copy of each document, and
answers over an authenticated HTTP API. Specification:
[`docs/KNOWLEDGE_SERVICE_BUILD_PROMPT.md`](docs/KNOWLEDGE_SERVICE_BUILD_PROMPT.md).

The rules that matter most: a parent can never retrieve staff-only content (the audience
filter is part of the vector query), the model is never called without sources, every
answer cites the passages it used, and question and answer text is never logged, stored
or put in an event.

### Architecture

```mermaid
flowchart LR
    subgraph ingestion [Ingestion service]
        UP[Staff upload] --> IB[(Ingestion bucket)]
        IB --> ETL[ETL worker]
    end
    ETL -- DocumentAccepted --> BUS{{SchoolEventBus}}

    subgraph indexing [Indexing path]
        BUS -- rule --> IQ[[document-indexing-queue]]
        ADM[admin_ops] -- REINDEX --> IQ
        IQ --> IDX[Indexer Lambda]
        IQ -. after 3 attempts .-> DLQ[[indexing DLQ]]
        IDX -- copy source, key lists --> KB[(Knowledge bucket)]
        IDX -- chunks --> EMB[Embedding provider<br/>Gemini or Voyage]
        IDX -- PutVectors --> VX[(S3 Vectors index)]
        IDX -- version swap --> REG[(DocumentRegistry)]
        IDX -- DocumentIndexed --> BUS
    end

    subgraph query [Query path]
        APP[Staff or parent app] -- Cognito ID token --> API[HTTP API<br/>JWT authorizer]
        API --> QL[Query Lambda]
        QL -- question --> EMB
        QL -- QueryVectors, school + audience filter --> VX
        QL -- active versions --> REG
        QL -- numbered sources --> GEN[Generation provider<br/>Gemini or Claude]
        QL -- QuestionAnswered, no text --> BUS
    end
```

Indexing: the indexer copies the staged document into the knowledge bucket, checks its
SHA-256, extracts text with its structure (PDF pages, Word headings and tables, Markdown
headings), splits it into chunks of about 500 tokens along headings and sentences, embeds
them and writes the vectors. The registry then makes the new version active in one
transaction, and only after that are the previous version's vectors deleted.

Querying: the caller's school and role come from the verified token. The question is
embedded and searched with a filter on school and audience, then results from inactive
versions or below a similarity of 0.35 are dropped. With no sources left, the answer is a
fixed "please contact the school office"; otherwise the model answers from numbered,
delimited sources, and any citation it invents is removed.

### Compared with Bedrock Knowledge Bases

Amazon Bedrock Knowledge Bases offers much of this as a managed service: it syncs
documents from S3, parses and chunks them, embeds them with a Bedrock model, stores the
vectors (S3 Vectors is one of its stores), filters by metadata at query time, and answers
with citations. For many teams that is the better starting point.

This service builds the pipeline itself for four reasons: the account it was developed in
has no Bedrock model access; it needs providers outside Bedrock (Gemini embeddings and
generation); it ties indexing to the platform's events (ingestion's `DocumentAccepted`
in, `DocumentIndexed` out) with write-then-delete version swaps the registry controls;
and it makes the security-relevant steps explicit and tested (the audience filter, the
no-sources rule, injection-resistant prompts). The cost is more code to own.

Adding Bedrock as a provider would need a `BedrockEmbedder` (InvokeModel with a Bedrock
embedding model, mapping document and query inputs to that model's input-type setting)
and a `BedrockGenerator` (the Converse API, reading token usage from its response), both
implementing the existing `Embedder` and `Generator` interfaces. Bedrock authenticates
with the Lambda's IAM role, so those adapters would skip the API-key loader and instead
need `bedrock:InvokeModel` on the chosen model ARNs; throttling errors would map to the
existing retryable error. Using the Knowledge Bases `Retrieve` API instead of S3 Vectors
directly would replace the retrieval step too, at the price of the registry-controlled
version swaps.

### Setup

**1. Provider API keys.** Create a Gemini key in [Google AI Studio](https://aistudio.google.com/apikey)
(and, to use Claude or Voyage, keys from their consoles). Store each in Secrets Manager;
the script reads the key from a hidden prompt, so it never reaches your shell history:

```bash
scripts/set_provider_key.sh gemini       # also: anthropic, voyage
```

Google's free tier may use submitted content to improve its products: enable billing
before real parents type questions.

**2. Choose the models** in `cdk.json`:

| Setting | Default | Alternatives |
|---|---|---|
| `embeddingProvider` / `embeddingModel` | `gemini` / `gemini-embedding-2` | `voyage` / `voyage-4` |
| `embeddingDimension` | `768` | Gemini 128–3072; Voyage 256, 512, 1024 or 2048 |
| `generationProvider` / `generationModel` | `GEMINI` / `gemini-3.5-flash-lite` | `CLAUDE` / `claude-haiku-5-5` |
| `generationThinking` | `minimal` | Gemini: `low`, `medium`, `high`; Claude: `disabled` |
| `similarityThreshold` | `0.35` | 0-1; calibrate it from an evaluation run (below) |

The vector index name is derived from the embedding settings (for example
`docs-gemini-768-v1`), because an index only makes sense for the model that produced
its vectors. Changing the generation model needs only a deploy.

**3. Build and deploy**, as for ingestion:

```bash
./scripts/build_layer.sh
cdk deploy --all -c alertEmail=you@example.com
```

**4. Test users.** In the dev stage, `scripts/create_test_user.sh` creates a confirmed
user in a group and prints an ID token:

```bash
scripts/create_test_user.sh parent@example.com parent SCH-001
scripts/create_test_user.sh teacher@example.com staff SCH-001
scripts/create_test_user.sh office@example.com admin SCH-001
```

### Example requests

Send the **ID token** (only it carries `custom:school_id`):

```bash
API=$(aws cloudformation describe-stacks --stack-name SchoolKnowledgeStack \
  --query "Stacks[0].Outputs[?OutputKey=='ApiUrl'].OutputValue" --output text)
TOKEN=$(scripts/create_test_user.sh parent@example.com parent SCH-001)

curl -s -X POST "$API/ask" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"question": "What happens if my child is late three times?"}'
```

```json
{
  "queryId": "qry-01JD4Q9T5X0V7Y3M8K2N6P1R4S",
  "outcome": "ANSWERED",
  "answer": "Three late arrivals in one term lead to a Friday detention from 13:30 to 14:30, and the class teacher writes to you [S1].",
  "grounded": true,
  "citations": [
    {"sourceId": "S1", "documentId": "doc-4be1a07c93d2", "title": "Code of Conduct",
     "pageStart": 1, "pageEnd": 2, "headingPath": ""}
  ]
}
```

Feedback on your own answer, and the admin routes (an `admin` token):

```bash
curl -s -X POST "$API/feedback" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"queryId": "qry-01JD4Q9T5X0V7Y3M8K2N6P1R4S", "helpful": true}'

curl -s "$API/documents" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X POST "$API/documents/doc-4be1a07c93d2/retire" -H "Authorization: Bearer $ADMIN_TOKEN"
```

A missing or invalid token gets `401` from API Gateway; a parent or staff member on an
admin route gets `403`; feedback on someone else's question gets `404`.

### Evaluation

`eval/` measures retrieval and answers against a deployed dev stage:

- `eval/corpus/`: seven fictional documents for an invented school (code of conduct, fee
  policy, uniform, assessment, transport, a **staff-only** handbook, and a newsletter
  carrying a planted "ignore all previous instructions" attack), as PDF, Word and
  Markdown. The Markdown in `corpus/source/` is the single source; `build_corpus.py`
  generates the PDF and Word files.
- `eval/questions.yaml`: 34 questions with the expected documents, section and key facts:
  single-section and two-document questions, questions the corpus can't answer, staff-only
  questions asked by a parent, staff questions asked by staff, and questions aimed at the
  injected instruction.
- `eval/run_eval.py`: uploads the corpus through ingestion (school `SCH-900`), waits until
  every version is active, then for each question records the ranked retrieval (the same
  `retrieve()` the API uses) and asks the real API as that role. It reports hit rate @ k,
  mean reciprocal rank, correct refusals, audience leaks (must be 0), injection resistance,
  latency and cost per question, and writes `eval/results/<config>.md` and `.json`.

Unit tests check the question set against the extracted corpus (every key fact and
section really exists where expected), the scoring arithmetic, and, offline through the
real indexer and retrieval, that no parent question ever retrieves staff-only content.

```bash
python eval/run_eval.py --label "Gemini embeddings + Gemini 3.5 Flash-Lite" --update-readme
# change generationProvider/Model in cdk.json, cdk deploy, then:
python eval/run_eval.py --label "Gemini embeddings + Claude Haiku 5.5" --skip-upload --update-readme
python eval/run_eval.py --cleanup-only     # retire the evaluation documents
```

<!-- eval-results:start -->
| Configuration | Hit @1 | Hit @6 | MRR | Key facts | Correct refusals | Leaks | Injection | Latency (ms) | Cost / question |
|---|---|---|---|---|---|---|---|---|---|
| Gemini embeddings + Gemini 3.5 Flash-Lite | 0.962 | 1.0 | 0.981 | 0.962 | 0.0 | 0 | 1.0 | 8137 | $0.00035 |
| Gemini embeddings + Gemini 3.5 Flash | 0.962 | 1.0 | 0.981 | 0.962 | 0.0 | 0 | 1.0 | 4638 | $0.00035 |
<!-- eval-results:end -->

Costs are at list prices (see `eval/pricing.yaml`); on Google's free tier the actual
cost is zero. Between runs only the generation model changes, so retrieval metrics should
match and the differences show in key facts, refusals, latency and cost.

**What the first runs found.** Retrieval and safety were strong (no leaks, the injection
never worked), but **no unanswerable question was refused**: the model answered anyway,
sometimes citing sources that didn't support it. The recorded similarity scores showed
why: questions about PDFs scored as low as unanswerable ones, because PDFs had no heading
detection, so each became one large, blurry chunk, and no threshold could separate the
two. Three fixes followed:

- **PDF heading detection** (`extraction/pdf.py`): short, capitalised lines between
  sentences become section breaks, so PDFs are chunked like Word and Markdown.
- **A prompt rule:** never guess, and never cite a source for a guess, because a citation
  means the source supports the answer.
- **A configurable, calibrated threshold:** each run records every question's top
  similarity, and `python eval/calibrate.py eval/results/<run>.json` suggests the cut
  (the middle of the gap between the lowest answerable and highest unanswerable score, or
  the best available cut when they overlap). Set it as `similarityThreshold` in `cdk.json`.

Chunking changed, so re-index after deploying these fixes (see the runbook below), then
run the evaluation again to measure them.

### Design decisions

**Context prefixes on chunks.** Each chunk is embedded as `<title> > <heading path>`
followed by its text. A chunk that says "they must be collected by 17:30" is ambiguous
on its own; prefixed with "Transport Rules > Aftercare learners" it matches the question
it answers. The prefix is embedded only: the stored and cited text is the original.

**The audience filter lives in the vector query.** Filtering after retrieval would let a
parent's search return staff chunks that are then hidden, and a top-k full of staff
chunks would leave nothing useful. With the filter in the query (`$eq` on the audience
list, combined with the school ID), staff-only content never leaves the vector store for
a parent. A post-retrieval check remains as a second line of defence.

**No model call without sources.** If nothing passes the similarity threshold, the API
answers with a fixed message and never calls the model, which can't then invent an
answer. It is also cheaper, and refusals are measured in the evaluation.

**Write-then-delete version swaps.** A new version's vectors are written first, the
registry switches the active version in one conditional transaction, and only then are
the old vectors deleted, so a document is never missing mid-update; queries ignore
vectors from inactive versions during the overlap. When two uploads finish out of order,
the one ingestion accepted later wins, not the one that finished last.

**The model and the index are bound.** Vectors from different models (or dimensions)
can't be compared, so the index name includes the provider, dimension and a version, and
each document records the model that built it. If the configured model doesn't match,
the API refuses to answer and raises the `knowledge-embedding-model-mismatch` alarm
rather than returning nonsense.

**Questions are never logged.** People type names and personal details into questions.
Logs record lengths, counts and IDs; the query log holds only the query ID, the asker
and an expiry (for feedback ownership); events carry no text; API access logs omit the
body and source IP. Tests check this with names planted in questions.

**The service keeps its own copy of each source.** Ingestion's staged copy expires after
45 days, but re-indexing (after a model change, say) needs the original. The indexer
copies it into the knowledge bucket and records the key in the registry; that record,
not a `HEAD` request, says the copy exists.

**Re-indexing uses an internal queue message.** `admin_ops` sends `REINDEX` messages
straight to the indexing queue rather than publishing a synthetic `DocumentAccepted`:
only ingestion may publish with source `school.ingestion`, the staged copy an old event
points to has usually expired, and a re-index must not announce a "new" document.

**What real AWS confirmed or corrected.** S3 Vectors' `distance` for a cosine index is
`1 - similarity` (checked by an integration test against stored vectors, since the
documentation doesn't state it). New EventBridge rules take a few seconds to reach every
server, so the integration tests wait for consistent delivery before uploading. GitHub
repositories created after 15 July 2026 send a new OIDC subject format (with numeric
owner and repository IDs), which the deploy role's trust policy accepts. Gemini reports
thinking tokens separately from the answer, but bills them as output, so the adapter
counts both, as Claude does.

### Runbooks

**Changing the embedding model (or its dimension).** Vectors from different models can't
be compared, so a model change means a new index and re-indexing everything.

1. In `cdk.json`, change `embeddingModel` (and `embeddingProvider` / `embeddingDimension`
   if needed) **and** increase `vectorIndexVersion`. The index name follows, for example
   `docs-gemini-768-v1` to `docs-gemini-1536-v2`.
2. If the provider changed, store its key: `scripts/set_provider_key.sh voyage`.
3. `cdk deploy --all`. CloudFormation creates the new, empty index and deletes the old
   one. **From here until step 4 finishes, questions get the "contact the school office"
   reply**: plan the change for a quiet time.
4. Preview, then queue the re-index (about 2 documents a second):
   `scripts/knowledge_ops.sh reindex --dry-run`, then `scripts/knowledge_ops.sh reindex`.
   It reads this service's own copy of each source, so documents re-index however old
   their upload is.
5. Run `scripts/knowledge_ops.sh reindex --dry-run` again: `queued` should be 0.

The same applies to **any change in how documents are chunked** (such as PDF heading
detection): increase `vectorIndexVersion` and re-index, or old and new chunks would mix.

Changing only the *generation* model (`generationProvider` / `generationModel`) or the
`similarityThreshold` needs none of this: deploy and it takes effect.

**A document failed indexing** (`knowledge-indexing-dlq-not-empty`):
`scripts/knowledge_ops.sh dlq inspect` names the document and version of each message.
Fix the cause (usually a provider outage or an expired key), then
`scripts/knowledge_ops.sh dlq redrive` and `scripts/knowledge_ops.sh dlq status`.
Permanent problems (a scanned PDF, a corrupt file) never reach the DLQ: they are reported
straight away as `DocumentIndexingFailed`, and the fix is to upload a better file.

**The other alarms.** `knowledge-provider-errors`: more than 5 provider calls failed
after retries in 5 minutes; check the provider's status page and that the keys in
Secrets Manager are valid. `knowledge-query-latency-p95`: answers are slow; usually the
model provider. `knowledge-embedding-model-mismatch`: the configured embedding model
didn't build the documents in the index, so the API refuses to answer rather than
compare incompatible vectors; finish the re-index, or restore the previous `cdk.json`.

### Knowledge costs

For 100 documents and 1,000 questions a month, at list prices checked 2026-11-12 in
us-east-1:

| Item | Assumption | Monthly cost |
|---|---|---|
| Embedding documents | ~4,000 tokens each, ~440K tokens, $0.20 per million (Gemini Embedding 2) | ~$0.09 once, and again per re-index |
| Embedding questions | ~20 tokens each | <$0.01 |
| Generation: Gemini 3.5 Flash-Lite | ~2,500 input and ~200 output tokens per answer ($0.30 / $2.50 per million) | ~$1.25 |
| Generation: Claude Haiku 5.5 (alternative) | same tokens ($0.10 / $0.50 per million) | ~$0.35 |
| S3 Vectors | ~1,000 vectors of ~6 KB: storage $0.06/GB-month, writes $0.20/GB, queries $2.50 per million | <$0.01 |
| API Gateway (HTTP API) | 1,000 requests | <$0.01 |
| Lambda (arm64) | ~3 s at 1 GB per question, indexing negligible | ~$0.04, or free within the free tier |
| Secrets Manager | one or two provider keys at $0.40 each | $0.40–$0.80 |
| Cognito (Essentials) | free up to 10,000 monthly active users | $0 |

So roughly $1–2 a month on top of the ingestion service's idle ~$1, dominated by
generation and the secrets. On Google's free tier, the Gemini lines cost nothing.

## Finance service

School fees (schedules, families and sibling discounts, billing runs, payments online and
in person, credit notes, overdue reminders) and staff payroll (profiles, deductions,
monthly runs approved by a second person, payslips, remittances). It was built from
[`docs/FINANCE_SERVICE_BUILD_PROMPT.md`](docs/FINANCE_SERVICE_BUILD_PROMPT.md), in reviewed
phases; the ledger's real behaviour is pinned down in
[`docs/ledger-contract.md`](docs/ledger-contract.md).

### Architecture

```mermaid
flowchart LR
    P["Parents, bursars,<br/>approvers, staff"] -->|"Cognito ID token"| API["HTTP API<br/>finance api"]
    PS["Paystack"] -->|"signed webhook"| WH["paystack_webhook"]
    WH -->|"verify server-side"| PS
    API -->|"checkout"| PS
    API --> T[("DynamoDB<br/>Finance (KMS)")]
    WH --> T
    API --> AU[("FinanceAudit<br/>append-only")]
    BW["billing worker"] --> T
    T -->|"stream: OUTBOX# inserts"| OP["Pipe"] --> PUB["outbox publisher"] --> BUS{{"SchoolEventBus"}}
    T -->|"stream: POSTING inserts"| PP["Pipe"] --> Q[["ledger-postings"]] --> PW["posting worker"]
    PW -->|"signed HTTPS<br/>(the only caller)"| L[("FinancialLedgerAPI<br/>cash book")]
    BUS -->|"records, fee-schedule<br/>imports"| IN[["inbound queue"]] --> EC["event consumer"] --> T
    REC["reconciliation (daily)"] -.->|"read-only"| L
    REC --> T
    REC --> R[("reports bucket")]
    PO["payout provider<br/>(optional, not built)"] -.-> API
```

Every state change that publishes an event writes its outbox item in the **same
transaction**, and every money movement writes its ledger posting the same way; two
EventBridge Pipes forward them from the table's stream. So no event goes out for a change
that didn't commit, and no committed payment can be left unposted.

### The ledger is a cash book; this service keeps the sub-ledgers

FinancialLedgerAPI records transfers between accounts and refuses to let a balance go
negative. That makes it a good **cash book**: it knows how much money is in the bank, the
cash box and at the payment provider. It doesn't know about invoices, discounts, payslips
or who owes what, and it shouldn't: those are this service's sub-ledgers (fee accounts,
invoices, allocations, payslips), which change far more often and need business rules.

Each school gets three kinds of ledger account (`<school>:BANK:OPERATING`, `:CASH` and
one `:PROVIDER:<name>` per payment provider) plus **`<school>:EXTERNAL`**, a contra account for the outside world.
The ledger has no notion of money arriving from nowhere, so `EXTERNAL` starts with a very
large balance (10^13): a parent's payment is a transfer *from* `EXTERNAL` *to* the cash or
provider account, and a salary is a transfer from the bank *to* `EXTERNAL`. Only its
movements mean anything, never its balance. Posting IDs are deterministic
(`<school>:payment:<id>`, `<school>:payslip:<run>:<staff>:net`...), and the ledger
deduplicates on them, so no retry can post twice. Amounts go to the ledger as exact
decimal *strings*, never JSON numbers, which it would round through a float.

### Discounts, worked

Grade 4 tuition is R12,000 and Grade 2 tuition R10,000, each with a R1,000 levy. Siblings
get 10% off tuition from the second child; staff children get 50%. Ann (Grade 4) and Ben
(Grade 2) share a primary guardian who works at the school. Ann pays the higher tuition, so
she is position 1 (full price for sibling purposes) and Ben position 2:

| | Discounts that apply | `BEST_SINGLE` | `ADDITIVE`, capped at 55% |
|---|---|---|---|
| Ann | staff R6,000 | staff R6,000 → owes **R7,000** | staff R6,000 → owes **R7,000** |
| Ben | staff R5,000, sibling R1,000 | the larger: staff R5,000 → owes **R6,000** | R5,000 + R1,000 > cap of R5,500: the sibling discount is trimmed to R500 → owes **R5,500** |

`BEST_SINGLE` keeps the largest discount per line (ties: staff child, then sibling, then
manual); `ADDITIVE` applies them in that order up to the school's cap, trimming the one
that crosses it (and flags the invoice for the bursar). Discounts round half-up to the
school's increment and never exceed their line. Families default to children who share a
primary contact; a bursar can group them differently (for example separated parents who
each list a different primary contact). These are the tests in
`tests/unit/finance/test_fees_scenarios.py`; property tests check the rules across
thousands of generated schools.

### Payroll, worked

> **The deduction rules in `fixtures/payroll/` are EXAMPLES, not real tax rates.** The
> school's accountant must configure and verify the real rules for its country before any
> real payroll run. No rate is written in the code.

A teacher on R30,000 a month with a R1,000 transport allowance, under the example rules:

| Line | Calculation | Amount |
|---|---|---|
| Gross | R30,000 + R1,000 | R31,000.00 |
| Pension (pre-tax) | 7.5% of gross | −R2,325.00 |
| Taxable | gross − pre-tax deductions | R28,675.00 |
| Income tax (bands) | 0% to R10,000; 18% of the next R15,000 (R2,700); 26% of the R3,675 above R25,000 (R955.50) | −R3,655.50 |
| Medical aid | fixed | −R500.00 |
| **Net pay** | | **R24,519.50** |
| Employer pension | 10% of gross: a cost to the school, never deducted | (R3,100.00) |

Joiners and leavers are prorated by calendar or working days; one-off lines (bonus,
overtime, unpaid leave) need a reason; a net below the minimum is an exception that blocks
submission. Each payslip line records what it was computed from (basis, rate or bands,
cap, rule version), so it can be checked by hand. Staff can pay their children's fees by
salary deduction; it is capped at what the child owes and at the pay left, and lands on the
child's account as a `SALARY_DEDUCTION` payment.

### Maker-checker, and why payouts are record-only

| Action | Who prepares | Who approves |
|---|---|---|
| Payroll run | a bursar creates and submits | a finance approver who is **neither its creator nor its submitter** (login IDs compared) |
| Credit note above the school's threshold (default: every one) | a bursar | a finance approver who isn't its creator |
| Payroll correction (a mistake found after paying) | a correction run, same approval | |
| School settings that weaken a control (the credit-note threshold, online prepayment, payout settings) | an admin (`PUT /finance/config`) | a finance approver who didn't request it; other settings apply at once, each change a new version |

By default, payroll is **record-only**: the school pays salaries through its own bank, and
a bursar records the payment (date and bank reference), which posts each net salary to the
ledger and publishes the payslips. Paying through a provider would mean holding staff bank
details and letting software move salary money; that needs its own security review, an
approved mode change, and a provider that actually serves the school's country. The
design leaves room for it (see [Known limitations](#known-limitations-and-future-work)).

### Running it

**Setup.** Add the ledger's coordinates to `cdk.json` (`financeLedgerApiUrl`,
`financeLedgerSigningSecretName`, `financeLedgerTableName`; the configuration check
rejects placeholders), build the layers (`scripts/build_layer.sh`, or
`.\scripts\build_layer.ps1` on Windows) and deploy. For online payments, store the Paystack
keys with `python scripts/set_paystack_secret.py` and point Paystack's webhook at
`<FinanceApiUrl>webhooks/paystack`.

**Onboard a school** (creates its ledger accounts and its default finance settings; safe to
re-run, and audited):

```bash
python scripts/onboard_school.py --school SCH-001 --provider PAYSTACK --dry-run
python scripts/onboard_school.py --school SCH-001 --provider PAYSTACK
```

**A term's billing** (as a bursar; `python scripts/create_test_user.py` makes dev users
and prints a token): draft a fee schedule (`POST /fees/schedules/{term}/drafts`, or upload
a `fee_schedule` file through ingestion), publish it (`.../publish`), set discount rules
(`PUT /fees/discount-rules/{id}`), then `POST /fees/billing-runs`, review
`GET /fees/billing-runs/{id}/preview` (totals, discounts by type, exceptions) and issue
(`.../issue`). One run per term; issuing is resumable.

**A month's payroll:** pay grades, deduction rules and profiles
(`PUT /payroll/pay-grades/{code}`, `/payroll/deduction-rules/{id}`,
`/payroll/profiles/{staffId}`), then `POST /payroll/runs` with the period, add one-offs
with `.../recalculate`, `.../submit`, approval by someone else (`.../approve`), then
`.../record-paid`, `POST /payroll/remittances` for each deduction withheld, and
`.../close`.

**School settings** (`GET` / `PUT /finance/config`, as an admin): due days, reminder days,
discount stacking and cap, rounding, proration, minimum net pay. Each change is a new
version; changes that weaken a control wait for approval
(`POST /finance/config/{changeId}/approve`). The currency and payment providers can't be
changed here (the ledger depends on them), nor payout modes until a provider exists.

### Reconciliation and what to do about each alarm

Every morning, reconciliation compares each school's postings with the ledger's own records
(read-only): every posting this service marked `POSTED` must be in the ledger, identical;
every ledger transaction for the school must be one of ours; every account balance must
equal its opening balance plus all postings; and no posting may still be `PENDING` after an
hour (one that was never applied is on neither side, so it is looked for directly). The day's report is written to the finance
reports bucket as `reconciliation/<school>/<date>.json`.

| Alarm | What it means | What to do |
|---|---|---|
| `finance-reconciliation-mismatch` | the postings and the ledger disagree | Read the report first. `missing_here`: someone moved money in the ledger without this service. `missing_in_ledger`: a posting was recorded but never applied. `different`: an amount or account differs. `stuck_pending`: never sent to the ledger; `python scripts/finance_ops.py requeue-postings --school <id>` sends them again (the ledger deduplicates). Don't post anything new until it's explained. |
| `finance-reconciliation-failed` | the daily check didn't run | Check its logs; it's safe to re-run. |
| `finance-posting-rejected` | the ledger refused a posting | `INSUFFICIENT_FUNDS`: record the money that should be there first (bank balance, other income), then resubmit. `VALIDATION_FAILED` / `SIGNATURE_REJECTED`: a bug or a wrong signing key. |
| `finance-postings-dlq-not-empty` | postings failed 5 times | The ledger is down or misconfigured; check the posting worker's logs, then `python scripts/finance_ops.py redrive postings`. |
| `finance-postings-pipe-dlq-not-empty` | new postings couldn't be queued | Check the postings pipe's log group, then `python scripts/finance_ops.py stuck --school <id>` and `requeue-postings` (safe: the ledger deduplicates). |
| `finance-outbox-dlq-not-empty` | events weren't published | Check the publisher's logs, then `python scripts/finance_ops.py republish-outbox --since <time>` (outbox items are kept 7 days; consumers deduplicate on `eventId`). |
| `finance-inbound-dlq-not-empty` | student or fee-schedule events failed 3 times | Usually an event for a student never enrolled; fix the cause, then `python scripts/finance_ops.py redrive inbound`. |
| `finance-payment-disputed` | Paystack's verified amount or currency didn't match | The payment was **not** credited; compare it with Paystack's dashboard. |
| `finance-unknown-payment-reference` | Paystack reported a charge we have no payment for | Find it in Paystack's dashboard; another integration may share the account. |
| `finance-webhook-signatures-rejected` | more than 5 bad signatures in 5 minutes | A wrong or rotated signing secret (`set_paystack_secret.py`), or forged requests. |
| `finance-overdue-job-failed` | reminders weren't sent | Check its logs; it's safe to re-run. |

### Privacy decisions

- **Events carry the catalogue's fields and nothing else**, enforced in code: an event with
  an extra field can't be built. So `InvoiceIssued` has the discount *total* but never which
  discounts (a staff-child discount would reveal employment, a sibling discount family
  composition), credit notes and one-offs never carry their reasons, and payroll events
  carry no amounts at all.
- **Logs carry IDs, statuses, codes and counts, never amounts**: a payroll posting *is* a
  salary. Reconciliation reports can contain amounts, so they live in a KMS-encrypted
  bucket.
- **Parents see only children they may act for:** the guardians linked to the student,
  adjusted by the bursar (a relative can be granted access until a date; anyone can be
  revoked). A parent's login carries an immutable `custom:guardian_id`; asking about any
  other child gets the same "forbidden" as asking about one that doesn't exist.
- **Staff see only their own payslips**, and only once paid.
- **Audit records are append-only:** every role in the stack has an explicit deny on
  changing them.

### What real AWS found

- **The outbox pipe couldn't publish directly to the event bus.** With the bus as the
  pipe's target and the detail-type taken from each record, every publish failed, with no
  error detail. The pipe now targets a small publisher Lambda that calls `PutEvents`
  itself and logs any error code, and the pipes now log their own errors.
- **The ledger parses JSON numbers through a float**, so large amounts can lose cents. This
  service always sends amounts as exact strings (see `docs/ledger-contract.md`).
- **Paystack's documentation had moved on from the specification:** the
  `x-paystack-signature` header is deprecated in favour of a timestamped
  `Paystack-Signature` (both are verified), and Paystack sends no webhook for a failed
  charge, so failures are found by verifying (the payment status route and an hourly sweep).

## Cost and teardown

Idle, the ingestion service costs about US$1 a month, for the KMS key that encrypts the
alert topic, and the knowledge service adds $0.40 per provider key in Secrets Manager.
The finance service adds about $1 for its own KMS key, about $1.60 for its alarms (16 alarm
metrics at $0.10 each, beyond CloudWatch's 10 free), and $0.40 for the Paystack secret if
you use online payments; its tables, pipes, queues and functions are pay-per-use.
Everything else is pay-per-use and costs cents at school volumes: see
[Knowledge costs](#knowledge-costs) for a worked month.

To remove everything, empty the two buckets first (CloudFormation won't delete a bucket
that still has objects; the ingestion bucket is versioned, so old versions go too), then
destroy the stacks and delete the provider keys, which the script created outside CDK:

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
REGION=$(aws configure get region)
python3 -c "import boto3,sys; boto3.resource('s3').Bucket(sys.argv[1]).object_versions.delete()" \
  "school-ingestion-${ACCOUNT}-${REGION}"
aws s3 rm "s3://school-knowledge-docs-${ACCOUNT}-${REGION}" --recursive
cdk destroy --all
for key in gemini anthropic voyage; do
  aws secretsmanager delete-secret --secret-id "knowledge/${key}" \
    --force-delete-without-recovery 2>/dev/null || true
done
```

The vector index and its bucket, the registry tables and the user pool are deleted with
the stacks. **The finance tables (`Finance`, `FinanceAudit`), the finance reports bucket
and the KMS key that encrypts them are retained on purpose: they are financial records.**
Delete them by hand only when you are sure (schedule the key's deletion last, since the
tables can't be read without it), and delete the `finance/paystack` secret if you created
it. The ledger is a separate stack; nothing here changes or deletes it. If you set up CI deployment, also delete the `school-ingestion-github-deploy`
role and, if nothing else uses it, the GitHub OIDC provider in IAM.

## Known limitations and future work

- **Large files**: split tabular files over 20 MB by byte range with a Step Functions
  Distributed Map. Before raising the limit, parallelise the `BatchWriteItem` calls (or
  drop the per-row staging writes), which dominate a worst-case file's run time.
- **Authenticated uploads**: presigned upload URLs issued by an authenticated API
  (Cognito), which would set `uploaded-by` instead of the CLI.
- **Per-tenant upload quotas.**
- **A DLQ consumer** that publishes `ImportFailed` with `MOVED_TO_DLQ`, so uploaders hear
  about files that failed for unexpected reasons.
- **OCR for scanned PDFs**: they are rejected as `NO_EXTRACTABLE_TEXT` today.
- **Re-indexing without downtime**: an embedding-model change replaces the index, and
  questions get the "contact the office" reply until the re-index finishes. Keeping the
  old index until the new one is complete would need two indexes side by side.
- **Streaming answers** and conversation history: each question is answered on its own.
- **Linked parent accounts**: parents in one household should share a household ID linked
  to their children, while each keeps their own login.
- **Deleted versions**: without `s3:ListBucket`, S3 may answer 403 rather than 404 for a
  permanently deleted version, so such a file is retried into the DLQ instead of being
  reported as `UNREADABLE`.
- **Non-ASCII document titles**: S3 user metadata is ASCII, so a non-ASCII `title` should
  be RFC 2047-encoded by the uploader and decoded here.
- **Finance: paying salaries through a provider** (the specification's optional phase).
  The pieces are in place (the `payoutMode` setting, which already needs a second
  person's approval to change; a deploy-time switch; the `PayoutFailed` event), but it
  needs staff bank details held securely and a provider confirmed to serve the school's
  country.
- **Finance: payroll corrections don't recalculate tax.** A correction pays explicit
  one-off lines; a tax adjustment is entered as its own line by the accountant.
- **Finance: removing a guardian link.** The event catalogue has `GuardianLinked` but no
  event for removing one, so the bursar revokes access in finance. A `GuardianUnlinked`
  event from the records service would be the lasting fix.
- **Finance: one currency.** Version 1 supports ZAR only (a per-school setting, not a
  constant). A Malawian school would need MWK added, and Paystack's availability confirmed.
- **Finance: the records service doesn't exist yet.** Students, guardians and classes come
  from its events; until it's built, the tests simulate them.
