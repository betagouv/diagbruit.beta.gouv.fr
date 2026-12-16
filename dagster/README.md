# dagster_project

Dagster orchestrator for the **Diagbruit** data pipeline. It ingests geospatial noise-map data from external sources (data.gouv.fr, Box, OSM) into S3, then lands it into a PostgreSQL/PostGIS database consumed by the dbt and FastAPI components.

## Architecture

```
External sources
  ├─ data.gouv.fr (ZIP shapefiles)   → s3_launcher        → S3 _source/
  ├─ Box (shapefiles, subfolders)    → box_to_s3_launcher  → S3 _source/
  └─ OSM APIs (GeoJSON / ZIP)        → osm_*_launcher      → S3 _source/
                                              ↓
                                    S3 mapping.json + manifest.json
                                              ↓
                              s3_landing / ingest_from_s3_landing
                                              ↓
                          public_workspace.raw_noisemap (PostGIS)
                          public_workspace.raw_soundclassification_*
                          public_workspace.raw_full_osm_*
```

Every pipeline follows a **launcher → landing** pattern:
- **launcher**: downloads source files, uploads them to S3 under `<path>_source/`, writes a `mapping.json` (column mapping per shapefile) and a `manifest.json` (provenance + SHA-256 checksums).
- **landing**: reads `mapping.json` from S3, downloads source files back, and ingests each shapefile into PostGIS via `ingest_shapefile`.

---

## Asset groups

Assets are grouped by **domain**. The launcher → landing stage is carried on a
`stage` tag (not a group), which is what `full_launcher_job` / `full_landing_job`
select on (minus the `cadastre` group — see below). Per-dept assets are partitioned
and all share `ALL_DEPT_PARTITIONS` (see `defs/assets/_partitions.py`).

| Group | Assets (launcher → landing) | Partitioned | Source | S3 prefix |
|---|---|---|---|---|
| `noisemap_agglo` | `agglo_launcher` → `agglo_landing` | by dept | Box | `noisemap/cbs_agglo/territory={slug}/campaign={campaign}/` |
| `noisemap_infra` | `infra_launcher` → `infra_landing` | by dept | data.gouv.fr | `noisemap/cbs_infra/dept={dept}/campaign={campaign}/` |
| `noisemap_fastline` | `fastline_launcher` → `fastline_landing` | by dept | Box | `noisemap/cbs_infra_fastlines/dept={dept}/campaign={campaign}/` |
| `noisemap` | `raw_noisemap` (fan-in sentinel) | no | — | — |
| `soundclassification` | `soundclassification_launcher` → `soundclassification_landing` | by dept | Box | `soundclassification/dept={dept}/campaign={campaign}/mode={mode}/` |
| `soundclassification` | `raw_soundclassification_{tramway,fer,routier,lgv}` (fan-in markers) | no | — | — |
| `osm` | `osm_foods_launcher` → `raw_full_osm_foods_data`; `osm_schools_launcher` → `raw_full_osm_schools_data`; `terrasses_launcher` → `raw_full_osm_terrasses` | no | data.gouv.fr / Box | `noisesource/osm/{foods,schools,terrasses}/` |
| `peb` | `peb_launcher` → `raw_peb` | no | data.gouv.fr | `peb/scope={scope}/` |
| `cadastre` | `cadastre_parcelles_launcher` → `cadastre_parcelles_landing` → `raw_cadastre_parcelles` (fan-in); `cadastre_parcelles_fixture` (CI seed) | by dept (all 101) | data.gouv.fr (Etalab PCI) | `cadastre/parcelles/release={release}/dept={dept}/` |
| `maintenance` | `box_token_refresh` | no | — | — |

**Partition depts** (all on the shared `ALL_DEPT_PARTITIONS` axis):
- `noisemap_agglo` / `noisemap_infra` / `noisemap_fastline`: `013, 033, 035, 044, 059, 067`
- `soundclassification`: adds `019` → `013, 019, 033, 035, 044, 059, 067`

`cadastre` is the exception: it carries its own `CADASTRE_PARTITIONS` axis covering
all 101 French departments (`001`…`095`, `02A`, `02B`, `971`–`974`, `976`), because
parcel coverage has to be able to run ahead of noise-territory coverage. The Etalab
snapshot is pinned by `CADASTRE_RELEASE` in `defs/assets/cadastre/defs.py` — there is
no "latest" alias upstream, and the sonoscore batch records which release it ran
against. `run_pipelines.py --domain all` deliberately skips it (~20 GB of ZIPs for
the 101 departments); name `--domain cadastre` explicitly.

A real department extract is far too heavy for CI (dept 033 is ~2M parcels / 358 MB),
so `ci_landing_by_codedept_job` seeds `raw_cadastre_parcelles` from the committed
500-parcel fixture in `reference_data/cadastre/` via `cadastre_parcelles_fixture`.
That asset ingests with `if_exists="skip"`, so it is a no-op once a real landing has
created the table; its rows carry `codedept="033"`, which the real 033 landing deletes
before appending. It is tagged `stage=fixture`, not `stage=landing`, so
`run_pipelines.py` never picks it up.

> Because every partitioned asset shares one partition set, the picker offers a
> dept even for a scope that has no territory for it (e.g. `019` for agglo).
> Materializing such a partition raises `KeyError` — the per-dept asset bodies do
> a direct `*_BY_DEPT[context.partition_key]` lookup.

**Landing targets:** noisemap landings (agglo/infra/fastline) all append to
`public_workspace.raw_noisemap`; soundclassification landings write
`public_workspace.raw_soundclassification_<mode>`; osm/peb write their
own `raw_*` tables. The fan-in markers (`raw_noisemap`, `raw_soundclassification_*`)
are unpartitioned no-ops that depend on *all* partitions of their landing assets
(`AllPartitionMapping()`); their keys match the dbt source names.

**Maintenance:** `box_token_refresh` (group `maintenance`) refreshes the Box OAuth
token in the `box_tokens` table; it runs via `box_token_refresh_job`, triggered by
`box_token_refresh_sensor` (~every 50 minutes).

---

## Jobs

These jobs are convenience handles for launching one ingest scope from the
**Dagster UI**. For end-to-end relaunches/resets (ingestion + dbt, by domain and
dept), use [`run_pipelines.py`](#relaunching-pipelines) instead — it selects assets
dynamically and owns the dbt step, so there are no per-domain "ingest + dbt" jobs.

| Job | Selection |
|---|---|
| `full_launcher_job` | every asset tagged `stage=launcher`, except the `cadastre` group |
| `full_landing_job` | every asset tagged `stage=landing`, except the `cadastre` group |
| `cadastre_ingest_job` | `cadastre` group, ingest stages only — separate job because it resolves `CADASTRE_PARTITIONS`, and a job carries a single partitions def |
| `agglo_ingest_job` | `noisemap_agglo` group (launcher + landing) |
| `infra_ingest_job` | `noisemap_infra` group (launcher + landing) |
| `fastline_ingest_job` | `noisemap_fastline` group (launcher + landing) |
| `osm_ingest_job` | `osm` group, ingest stages only |
| `peb_ingest_job` | `peb` group, ingest stages only |
| `soundclassification_ingest_job` | `soundclassification` group, ingest stages only |
| `ci_landing_by_codedept_job` | landing-only (no launchers): S3 `_source/` → PostGIS for one dept + the committed `departements` fixture. Needs only AWS creds. Run in CI via `python ci_ingest.py ci_landing_by_codedept_job 033` |
| `box_token_refresh_job` | `box_token_refresh` (run by the sensor) |
| `noisezone_alerts_promote_job` | not an ingest job: copies the Strapi `noisezone-alert` documents from one CMS to another (preprod → prod). Manual only, see [Copying noisezone alerts between CMS](#copying-noisezone-alerts-between-cms-preprod--prod) |

Run a single named job for one partition from the CLI with
`uv run python run_job.py <job_name> 033`. Pass op config with
`--op-config '<json>'` (given to every op of the job).

---

## Relaunching pipelines

`run_pipelines.py` is the one entrypoint for relaunching ingestion **and** the
matching dbt models, parameterised by two axes — domain and department. Both flags
are **required** (no implicit "everything"), so a full reset must be typed out.

```bash
uv run python run_pipelines.py --domain <DOMAIN> --dept <DEPT> [flags]
```

| | `--domain` | `--dept` |
|---|---|---|
| values | `all`, `noisemap`, `soundclassification`, `bdnb`, `cadastre`, `osm`, `peb`, `noisezone`, `departements` | `all`, or a code like `033` |

The four use cases:

```bash
# 1. Relaunch every pipeline, every department (full reset)
uv run python run_pipelines.py --domain all --dept all --full-refresh

# 2. Relaunch one pipeline, every department
uv run python run_pipelines.py --domain noisemap --dept all

# 3. Relaunch all (dept-scoped) pipelines for one department
uv run python run_pipelines.py --domain all --dept 033

# 4. Relaunch one pipeline for one department
uv run python run_pipelines.py --domain noisemap --dept 033
```

**Department semantics.** A department only exists for the dept-scoped domains
(`noisemap`, `soundclassification`, `bdnb`). So `--dept <code>` runs *only* those;
national domains (`osm`, `peb`, `noisezone`, `departements`) are skipped under
`--domain all` and rejected if named directly (`--domain peb --dept 033` errors —
use `--dept all`). A dept absent from a domain's registry is a no-op skip.

**Flags.**

| Flag | Effect |
|---|---|
| `--with-launcher` | also run the Box launcher stage (Box → S3). Default is landing-only (S3 → PostGIS): no Box, reprocesses existing source. |
| `--full-refresh` | full-refresh the incremental **noisemap** dbt models (drop & rebuild). No-op for other domains (their models aren't incremental). |
| `--skip-dbt` | ingestion only, no dbt. |
| `--fail-fast` | stop at the first failing unit. Default: continue and report a summary at the end. |
| `--dry-run` | print the plan (units + asset keys + dbt selection) without running anything. |

**Everything runs through Dagster** — both ingestion and dbt are materialised via
the implicit global asset job on the configured DagsterInstance, so **every step is
visible in the Dagster UI**. Ingestion fans out one **subprocess per unit** (fault
isolation); dbt then runs per domain — **noisemap dbt is partitioned, so it runs per
dept** (incremental per codedept), other domains' dbt runs once. dbt tests run as
part of `dbt build`. If any ingestion unit fails, dbt is skipped (fix the units and
rerun, or rerun dbt manually).

### On Scalingo (target a specific database)

Both Dagster and dbt read the connection from env vars (`DB_HOST`/`DB_PORT`/
`DB_NAME`/`DB_USER`/`DB_PASSWORD`) — there is no connection string in the command.
A one-off container inherits the app's env; pass `-e` to override/target explicitly:

On Scalingo `uv` is build-only (not on the runtime PATH), so call `python`
directly — the venv is already active and `dbt` is on PATH:

```bash
scalingo --app diag-bruit-dagster --region osc-fr1 run \
  -e DB_HOST=<target> -e DB_PORT=<target> -e DB_NAME=<target> \
  -e DB_USER=<target> -e DB_PASSWORD=<target> \
  --size XL \
  'cd dagster && python run_pipelines.py --domain all --dept all --full-refresh'
```

---

## Copying noisezone alerts between CMS (preprod → prod)

The PLU zones (`public.noisezone`, ingested by the `noisezone` group) only carry
an `alert_slug`. Their text (title, HTML content, source, reference, label) lives
in the Strapi `noisezone-alert` collection, which FastAPI resolves per slug at
diagnostic time. A slug with no published alert in a CMS shows a PLU zone
**without text** in that environment.

`noisezone_alerts_promote_job` copies those alerts from a **source** CMS
(preprod) to a **target** CMS (prod) through the Strapi REST API. It is never
scheduled: it runs on demand, from a one-off container.

Step-by-step walkthrough for non-technical users (in French):
[docs/guide-copie-alertes-preprod-prod.md](docs/guide-copie-alertes-preprod-prod.md).

### What it does

1. Refuses to run if source and target are the same host.
2. Reads the source's **published** alerts (drafts in progress are never
   copied), and the target's alerts (draft versions + published ones).
3. Plans the copy, matching alerts by `alert_slug` (never by id: ids differ
   between environments):
   - **create**: on the source only;
   - **update**: on both, with a difference in `title`, `content`, `source`,
     `reference` or `label` (HTML formatting whitespace is ignored);
   - **publish**: the target's draft already matches, but its live version is
     missing or differs (e.g. a first run wrote drafts); only with
     `publish: true`;
   - **unchanged**;
   - **target only**: reported, **never deleted**.
4. Validates every alert to write. Any problem **blocks every write**:
   - `source`, `reference`, `label` empty (`title` may be empty);
   - `label` other than `ZONE SOUMISE AU BRUIT` / `ZONE CALME`;
   - `content` without text (the zone would show no text);
   - a URL to the source CMS host, to a host containing `preprod`, or to
     `localhost` in any copied field (uploads and links that would break once
     copied — fix them in the source first);
   - an address that is not absolute in an HTML `src`/`href`/`srcset` or a
     Markdown link (`/uploads/x.png`, `//cms…/x.png`, `[Format Lien](url)`):
     only `http(s)://`, `mailto:`, `tel:` and `#` survive the copy;
   - a `slugs` entry matching no published source alert (an exact slug that
     is absent or unpublished, a pattern that matches nothing, or a `!`
     exclusion that matches nothing — most likely a typo).
5. Reports, with `check_noisezone_db`, the `public.noisezone` polygons
   (database `DB_*`) whose `alert_slug` has no published alert on the target,
   now and after the run: totals in polygons and slugs, then the number of
   polygons per missing slug. The summary is also logged as one console line
   (a warning when polygons remain uncovered). Informative only: if the DB is
   unreachable, the report says so and the run goes on.
6. Prints the report (Markdown) in the logs and stores it in the run metadata
   (Dagster UI → run → `promote_noisezone_alerts` → output metadata).
7. **Only when `dry_run: false`** and there is something to write:
   1. backs up the target's alerts (drafts + published) to
      `s3://$AWS_S3_BUCKET/noisezone_alerts/backups/<target host>/<UTC date>_<run_id>.json`
      — if the backup fails, nothing is written;
   2. writes the alerts one by one, as drafts (or published with
      `publish: true`). The run stops at the first failed write; the error
      gives how many were written and the backup path.

### Config

| Key | Default | Description |
|---|---|---|
| `dry_run` | `true` | Fetch, plan and report only; write nothing |
| `publish` | `false` | `false`: write drafts, to review and publish in the target's Strapi admin. `true`: publish directly |
| `slugs` | `[]` | Alerts to copy; empty list = every alert of the source. Exact slugs, `*` patterns and `!` exclusions, see [Selecting alerts](#selecting-alerts-slugs) |
| `create` | `true` | Create the alerts missing on the target, see [Restricting the actions](#restricting-the-actions-create--modify) |
| `modify` | `true` | Update (and, with `publish: true`, publish) the alerts already on the target, see [Restricting the actions](#restricting-the-actions-create--modify) |
| `check_noisezone_db` | `true` | Report `public.noisezone` slugs without a published alert on the target |

With `publish: false`, updating an alert already published on the target only
changes its draft: the live version stays until it is published in the admin.

### Selecting alerts (`slugs`)

Each entry is an exact `alert_slug`, or a pattern where `*` stands for any
characters (none included). Only `*` and a leading `!` are special: `?`, `[`…
are matched literally, and matching is **case-sensitive**
(`*rennes*` does not match `alert-RennesMetropole-01`).

| `slugs` | Selects | e.g. matches |
|---|---|---|
| `[]` | every published alert of the source | – |
| `["alert-01"]` | exactly this slug | `alert-01` |
| `["alert-test*"]` | slugs **starting** with `alert-test` | `alert-test-zone-1` |
| `["*-zone-calme"]` | slugs **ending** with `-zone-calme` | `alert-Lille-zone-calme` |
| `["*Rennes*"]` | slugs **containing** `Rennes` | `alert-RennesMetropole-01` |
| `["alert-*-derogation*"]` | `alert-`, anything, `-derogation`, anything | `alert-BordeauxMetropole-derogation-implantation-generale` |
| `["alert-Lille*calme"]` | starting with `alert-Lille` **and** ending with `calme` | `alert-Lille-zone-calme` |
| `["*"]` | everything — like `[]`, except that `["*"]` blocks when the source has no published alert at all | – |
| `["alert-RennesMetropole*", "*-zone-calme", "alert-01"]` | the union: a slug is kept if **any** entry matches | – |

**Exclusions.** An entry starting with `!` removes the slugs it matches
(`*` works the same after the `!`):

| `slugs` | Selects |
|---|---|
| `["alert-RennesMetropole*", "!alert-RennesMetropole-test*"]` | Rennes, minus its test alerts |
| `["!alert-test*"]` | only exclusions: every alert **but** those |
| `["!*-zone-calme", "!alert-01"]` | every alert but the calm zones and `alert-01` |
| `["!alert-RennesMetropole-test*", "alert-RennesMetropole*"]` | same as the first line: an exclusion **always wins**, whatever the order |
| `["alert-01", "!alert-01"]` | nothing |

**Blocking.** Any entry — exact slug, pattern or exclusion — that matches no
published alert of the source blocks the run (in dry-run: a warning). For an
exclusion it is most likely a typo (`!alert-Lile*`) that would let through what
it was meant to hold back. Alerts only present on the target are filtered by
the same entries in the report.

### Restricting the actions (`create` / `modify`)

By default the job creates the alerts missing on the target and modifies the
existing ones. `modify` covers both the updates and, with `publish: true`, the
publication of a draft already identical to the source (it changes an existing
alert).

| `create` | `modify` | Writes |
|---|---|---|
| `true` | `true` | creations and modifications (default) |
| `false` | `true` | only the alerts **already on** the target: updated (and published with `publish: true`) |
| `true` | `false` | only the alerts **missing from** the target: created; existing ones are left as they are |
| `false` | `false` | nothing is written, but unlike a dry-run the blocking rules still apply: an entry of `slugs` matching nothing fails the run |

Left-out alerts are listed in the report under "Non créées (`create=false`)" /
"Non modifiées (`modify=false`)", counted in the `skipped` output, and **not
validated**: with `create: false`, an invalid new alert on the source does not
block the updates. The mode is recalled at the top of the report
(e.g. "ÉCRITURE en brouillon — modification uniquement").

Everything combines with `slugs` and `publish`, e.g. update and publish only
Rennes' existing alerts, test ones excluded:

```bash
--op-config '{"dry_run": false, "publish": true, "create": false, "slugs": ["alert-RennesMetropole*", "!alert-RennesMetropole-test*"]}'
```

### Prerequisites

- **Target (prod) Strapi**: a *custom* API token (Settings → API Tokens) with,
  on `Noisezone-alert`, only `find`, `findOne`, `create`, `update` — no
  `delete`, no other content type.
- **Source (preprod) Strapi**: a *read-only* API token.
- **Same `noisezone-alert` schema** on both CMS (deploy the CMS to both first).
- The one-off container's AWS credentials (backup) and, for the coverage
  check, `DB_*` pointing to the target environment's database.

The tokens are passed to the one-off only (`-e`), never stored on the app.

### Running it

```bash
# Common env: target DB (coverage check) + both CMS (an array: works in bash and zsh)
ONE_OFF_ENV=(-e DB_HOST=<prod> -e DB_PORT=<prod> -e DB_NAME=<prod> -e DB_USER=<prod> -e DB_PASSWORD=<prod>
  -e STRAPI_SOURCE_URL=https://<cms-preprod> -e STRAPI_SOURCE_TOKEN=<read-only token>
  -e STRAPI_TARGET_URL=https://cms.diagbruit.beta.gouv.fr -e STRAPI_TARGET_TOKEN=<write token>)

# 1. Dry-run (default): read the report
scalingo --app diag-bruit-dagster --region osc-fr1 run "${ONE_OFF_ENV[@]}" \
  'cd dagster && python run_job.py noisezone_alerts_promote_job'

# 2. Write one alert as a draft, check it in the prod Strapi admin
scalingo --app diag-bruit-dagster --region osc-fr1 run "${ONE_OFF_ENV[@]}" \
  'cd dagster && python run_job.py noisezone_alerts_promote_job --op-config "{\"dry_run\": false, \"slugs\": [\"alert-01\"]}"'

# 2b. Or every alert of one territory (pattern with *)
  … --op-config "{\"dry_run\": false, \"slugs\": [\"alert-RennesMetropole*\"]}"
#     …minus some of them (leading !)
  … --op-config "{\"dry_run\": false, \"slugs\": [\"alert-RennesMetropole*\", \"!alert-RennesMetropole-test*\"]}"

# 3. Write everything as drafts (then publish in the admin)…
  … --op-config "{\"dry_run\": false}"
#    …or write and publish directly
  … --op-config "{\"dry_run\": false, \"publish\": true}"

# 4. Only update the alerts already on the target (create nothing)…
  … --op-config "{\"dry_run\": false, \"create\": false}"
#    …or only create the missing ones (touch nothing existing)
  … --op-config "{\"dry_run\": false, \"modify\": false}"
```

Locally: same command without `scalingo … run`
(`uv run python run_job.py noisezone_alerts_promote_job`). `run_job.py` loads
`dagster/.env` (already-set variables win), which must define `DAGSTER_HOME`
(absolute path of `dagster/`) and `DAGSTER_POSTGRES_URL` (see `dagster.yaml`). From the Dagster UI,
the same keys go in the Launchpad under
`ops.promote_noisezone_alerts.config`, the `STRAPI_*` variables being then
those of the Dagster app.

FastAPI caches Strapi reads for a few minutes: a published change may take
that long to show in diagnostics.

### Restoring the target

There is no automatic restore. The backup JSON holds, at the time of the run,
the target's `drafts` and `published` documents (full Strapi REST payloads).
To roll an alert back, copy its fields (`title`, `content`, `source`,
`reference`, `label`) from `published` (live version) or `drafts` back into
the target's Strapi admin, or `PUT` them with the API
(`/api/noisezone-alerts/<documentId>?status=published`). An alert created by
the run is absent from the backup: delete it in the admin if needed.

### Code

| File | Role |
|---|---|
| `src/dagster_project/defs/resources/strapi.py` | `StrapiResource`: generic Strapi 5 REST client (paginated reads, create/update with explicit `status`) |
| `src/dagster_project/sync/noisezone_alerts.py` | Pure logic (no Dagster, no HTTP): `build_plan`, `select_slugs` (exact slugs, `*` patterns, `!` exclusions), `validate_alert`, `render_report`, `slugs_without_alert` |
| `src/dagster_project/defs/jobs/noisezone_alerts.py` | Op `promote_noisezone_alerts` + job: fetch, plan, report, backup, write |
| `tests/test_strapi_resource.py`, `tests/test_noisezone_alerts_sync.py`, `tests/test_noisezone_alerts_job.py` | Unit tests, no network (`uv run pytest tests/`) |

---

## Resources

### `BoxResource`
Authenticates to Box using OAuth2. The access token is persisted in the `box_tokens` table in PostgreSQL so it survives restarts. Requires the token to be seeded once manually via `box_auth.py`.

### `StrapiResource`
Generic Strapi 5 REST client (`defs/resources/strapi.py`), authenticated with an
API token. Registered twice: `strapi_source` (`STRAPI_SOURCE_*`) and
`strapi_target` (`STRAPI_TARGET_*`), used by `noisezone_alerts_promote_job`.
Every write states its `status` (`draft` / `published`) explicitly; only reads
are retried; errors never contain the token.

### S3
Uses boto3. The bucket and credentials are read from environment variables (see below).

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `DB_HOST` | `localhost` | PostgreSQL host |
| `DB_PORT` | `5433` | PostgreSQL port |
| `DB_NAME` | `diagbruit` | Database name |
| `DB_USER` | `user` | Database user |
| `DB_PASSWORD` | `password` | Database password |
| `AWS_S3_BUCKET` | `diagbruit-dagster` | S3 bucket name |
| `AWS_DEFAULT_REGION` | `eu-west-3` | AWS region |
| `AWS_ACCESS_KEY_ID` | — | AWS credentials |
| `AWS_SECRET_ACCESS_KEY` | — | AWS credentials |
| `BOX_CLIENT_ID` | — | Box OAuth app client ID |
| `BOX_CLIENT_SECRET` | — | Box OAuth app client secret |
| `STRAPI_SOURCE_URL` | — | Source CMS for `noisezone_alerts_promote_job` (e.g. preprod) |
| `STRAPI_SOURCE_TOKEN` | — | Read-only Strapi API token of the source CMS |
| `STRAPI_TARGET_URL` | — | Target CMS (e.g. prod) |
| `STRAPI_TARGET_TOKEN` | — | Strapi API token of the target CMS: `find`/`findOne`/`create`/`update` on `noisezone-alert` |

Copy `.env.example` to `.env` and fill in the values before running.

---

## Setup

**Requires Python 3.10–3.13 and a running PostgreSQL 15 + PostGIS instance.** (dbt's toolchain does not yet support Python 3.14.)

```bash
# Install dependencies
uv sync

# Activate the virtual environment
source .venv/bin/activate   # macOS/Linux
.venv\Scripts\activate    # Windows

# Create the dbt profile (read by the DbtProjectComponent from dagster/dbt/)
cp dbt/profiles.yml.example dbt/profiles.yml   # edit if your DB creds differ

# Seed the Box OAuth token (one-time)
python box_auth.py
```

> The dbt profile lives at `dagster/dbt/profiles.yml` — the Dagster dbt
> component reads it from the project directory, not from `~/.dbt`. It is
> committed and env-templated (defaults to the docker-compose DB, reads `DB_*`
> when set), so no setup step is needed.

---

## Running

```bash
# Start the Dagster UI on port 3001 (avoids conflict with the frontend on 3000)
uv run dagster dev -p 3001
```

Open [http://localhost:3001](http://localhost:3001) in your browser.

---

## Key internals

### `ingest_shapefile`
Located in `src/dagster_project/ingestion/ingest_shapefiles.py`. Reads a shapefile with GeoPandas, reprojects to EPSG:2154, applies a whitelist-based column mapping, and writes to PostGIS using `geometry(Geometry, 2154)` — a generic geometry type that accepts both `Polygon` and `MultiPolygon` without type mismatch errors on append.

Column mapping spec per shapefile entry:
```python
{
  "output_col": True,              # keep source column as-is
  "output_col": {"from": "src"},   # rename src → output_col
  "output_col": {"value": "val"},  # inject a constant value
}
```

### `_box_walk`
Recursive helper in `tools.py` that traverses Box folder trees, downloading every file and uploading it to S3, returning SHA-256 checksums and a list of `.shp` filenames found.