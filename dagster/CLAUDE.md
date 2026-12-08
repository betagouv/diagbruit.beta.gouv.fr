# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This component is the **Dagster orchestrator**: it ingests geospatial source data into PostGIS and runs the dbt transforms. The dbt project lives in `dagster/dbt/` (see `dagster/dbt/CLAUDE.md`).

## Commands

Run everything from the `dagster/` folder. Dependencies are managed with `uv` (not pip/requirements.txt).

```bash
uv sync                                              # install deps into .venv
uv run python box_auth.py                            # seed Box OAuth token (one-time)
uv run dagster dev -p 3001                           # Dagster UI on :3001 (avoids frontend :3000)

# Relaunch pipelines end-to-end (ingestion + dbt) by domain × dept
uv run python run_pipelines.py --domain all --dept 033        # see README "Relaunching pipelines"

# Launch a single named ingest job for one partition (dg = dagster-dg-cli)
uv run dg launch --job agglo_ingest_job --partition 033
```

## Environment Variables

Copy `.env.example` to `.env`. Key vars: `DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD` (PostGIS),
`AWS_S3_BUCKET/AWS_DEFAULT_REGION/AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY` (S3),
`BOX_CLIENT_ID/BOX_CLIENT_SECRET` (Box OAuth), `STRAPI_SOURCE_URL/STRAPI_SOURCE_TOKEN`
+ `STRAPI_TARGET_URL/STRAPI_TARGET_TOKEN` (CMS copy job only). Full table in `README.md`.

## Architecture

**Stack:** Dagster 1.13, dagster-dbt, GeoPandas, boto3. Python ≥3.10,<3.15.

**Package layout** — importable package stays `src/dagster_project/` (named to avoid colliding
with the `dagster` library import; the *folder* is `dagster/`):
- `defs/assets/` — assets grouped by domain: `noisemap/{agglo,infra,infra_fastlines}`, `soundclassification`, `osm` (incl. foods/schools/terrasses), `peb`, `bdnb`, `cadastre`, `departements`.
- `defs/jobs/`, `defs/resources/` (`box.py` → `BoxResource`, `strapi.py` → `StrapiResource`), `defs/schedules/` (`box_refresh.py` → `box_token_refresh_sensor`).
- `sync/` — Dagster-agnostic, HTTP-free logic for copying CMS content between environments (`noisezone_alerts.py`).
- `ingestion/` — Dagster-agnostic GeoPandas → PostGIS ingest (`ingest_shapefiles.py`, `ingest_geojson.py`).
- `reference_data/` — committed static fixtures (`departments/depts.shp`) ingested directly by the `departements` asset (no launcher).
- `io/` — shared helpers; `DAGSTER_ROOT` (resolved from `__file__`), S3 client, DB URL.
- `ci_ingest.py` (repo `dagster/` root) — runs an asset job to completion **in-process** (`execute_in_process`) and exits non-zero on failure; used by CI to provision the test DB. The `dg launch` / `dagster asset materialize` CLIs submit asynchronously and don't block, so they're unsuitable for CI.

**Ingest pattern:** every source follows **launcher → landing**. The launcher uploads source files to
S3 (`<path>_source/`) with a `mapping.json` (per-shapefile column map) + `manifest.json` (provenance +
SHA-256); the landing reads the mapping back and ingests each shapefile into `public_workspace.raw_*`.

**Per-dept assets** are generated from a `_registry.py` (territory list) via a `_factory.py`. Asset
bodies look up the territory by partition key, e.g. `AGGLO_BY_DEPT[context.partition_key]` — a direct
dict lookup, so a partition with no matching registry entry raises `KeyError`.

**Partitions:** partitioned assets share `ALL_DEPT_PARTITIONS` (union of every dept across scopes,
in `defs/assets/_partitions.py`) so a single `--partition <dept>` applies across a cross-scope job.
Trade-off: the picker offers depts a given scope can't materialize — see the `KeyError` note above.
**Cadastre is the exception**: it uses `CADASTRE_PARTITIONS` (all 101 Etalab depts, in
`defs/assets/cadastre/_partitions.py`) so parcelle coverage can run ahead of noisemap coverage.
Since a job resolves a single partitions def, cadastre assets cannot be selected in the same job
as the others — mixing them raises `DagsterInvalidDefinitionError` at load time.

**Fan-in markers:** unpartitioned no-op assets (`raw_noisemap`, `raw_soundclassification_*`) depend on
all partitions of their landing assets (`AllPartitionMapping()`); they signal downstream dbt that per-dept
ingest is complete. Their keys match the dbt source names.

**Jobs** (`defs/jobs/defs.py`) are UI convenience handles only: per-scope ingest
(`agglo_ingest_job`, `infra_ingest_job`, `fastline_ingest_job`, `osm_ingest_job`,
`peb_ingest_job`, `soundclassification_ingest_job`, `cadastre_ingest_job`), stage cross-cuts
(`full_launcher_job`, `full_landing_job` — both exclude the `cadastre` group, whose
partitions def differs), and `ci_landing_by_codedept_job`
(landing-only: S3 → PostGIS + committed fixtures, no Box — what CI runs via `ci_ingest.py`).
There are intentionally no per-domain "ingest + dbt" jobs.

**CMS copy: `noisezone_alerts_promote_job`** (`defs/jobs/noisezone_alerts.py`) is the one
job that touches Strapi, not PostGIS. PLU zones in `public.noisezone` only carry an
`alert_slug`; their text is the Strapi `noisezone-alert` collection, resolved by FastAPI
per slug (a slug without a published alert = a PLU zone shown without text). The job
copies those alerts from `strapi_source` (preprod) to `strapi_target` (prod) via the
Strapi 5 REST API. Invariants to keep when changing it:
- manual only (no schedule/sensor), run from a one-off with the `STRAPI_*` vars passed
  as `-e` — the tokens are never stored on the app;
- `slugs` config: `[]` = all; otherwise exact slugs and/or `*` patterns
  (`alert-RennesMetropole*`), `!` excludes (`!alert-RennesMetropole-test*`, always
  wins; only exclusions = all but those), see `select_slugs`; any entry,
  exclusions included, matching nothing blocks;
- `create`/`modify` (both true by default) restrict the writes to creations or to
  modifications (updates + publications); left-out alerts are reported in
  `skipped_create`/`skipped_modify`, never validated nor written;
- `dry_run=true` and `publish=false` (drafts) by default; any invalid alert blocks every
  write; the target is backed up to S3 (`noisezone_alerts/backups/`) before the first
  write, and nothing is written if that fails; it **never deletes** on the target;
- matching by `alert_slug`, never by id/documentId (they differ between environments);
  only `title`/`content`/`source`/`reference`/`label` are copied; source drafts are
  never copied;
- the plan/validation (`sync/noisezone_alerts.py`) stays pure (no Dagster, no HTTP) and
  unit-tested; the job only fetches, reports and writes. `StrapiResource` stays
  collection-agnostic, states `status` explicitly on every write, retries reads only.
Tests: `uv run pytest tests/` (no network: Strapi is faked, S3 and the DB patched). See
the README "Copying noisezone alerts between CMS" section for the procedure.

**Relaunching/resetting** (`run_pipelines.py`): the entrypoint for end-to-end
relaunches by domain × dept (ingestion + matching dbt). `--domain {all|<domain>}
--dept {all|<code>}` (both required). Landing-only by default (`--with-launcher`
for Box), `--full-refresh` for dbt drop+recreate, `--skip-dbt`, `--fail-fast`,
`--dry-run`. `--dept <code>` runs only dept-scoped domains (noisemap,
soundclassification, bdnb). Selects assets by group + `stage` tag and runs them via
the implicit global asset job; multi-unit runs spawn a subprocess per unit. See the
README "Relaunching pipelines" section.

**Runner scripts**: `run_pipelines.py` (above) for relaunches; `run_job.py` runs one
named job for one partition (persisted instance, UI-visible; `--op-config '<json>'`
gives that config to every op of the job); `ci_ingest.py` runs a job in an ephemeral
instance (CI only).

See `README.md` for the full asset/source/S3-path catalog and ingest internals.
