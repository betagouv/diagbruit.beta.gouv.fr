import hashlib
import json
import shutil
from typing import Callable

from datetime import datetime, timezone
from dagster import AssetExecutionContext, MaterializeResult, MetadataValue

from sqlalchemy import create_engine, inspect, text

from dagster_project.ingestion.ingest_shapefiles import ingest_shapefile
from dagster_project.io import DAGSTER_ROOT
from dagster_project.io.db import db_url
from dagster_project.io.s3 import S3_BUCKET, download_extract_upload, download_from_s3, s3

from dagster_project.defs.resources.box import BoxResource

SHAPEFILE_EXTENSIONS = (".shp",)
GEOJSON_EXTENSIONS = (".geojson", ".json")
VECTOR_EXTENSIONS = SHAPEFILE_EXTENSIONS + GEOJSON_EXTENSIONS


def is_vector_file(name: str, extensions: tuple[str, ...] = VECTOR_EXTENSIONS) -> bool:
    return name.lower().endswith(extensions)


def _delete_dept_rows(
    context: AssetExecutionContext,
    db_table: str,
    dept: str,
    schema: str = "public_workspace",
    producer_kind: str | None = None,
    noisemap_pipeline: str | None = None,
) -> int:
    """Delete existing rows for `dept` before re-ingesting.

    Use `producer_kind` and/or `noisemap_pipeline` to narrow the delete to a specific
    pipeline, preventing pipelines that share the same dept from wiping each other's rows.
    """
    engine = create_engine(db_url())
    conditions = ["codedept = :dept"]
    params: dict = {"dept": dept}
    label_parts = [f"dept={dept}"]

    if producer_kind is not None:
        conditions.append("acoustic_producer_kind = :producer_kind")
        params["producer_kind"] = producer_kind
        label_parts.append(f"acoustic_producer_kind={producer_kind}")

    if noisemap_pipeline is not None:
        conditions.append("noisemap_pipeline = :noisemap_pipeline")
        params["noisemap_pipeline"] = noisemap_pipeline
        label_parts.append(f"noisemap_pipeline={noisemap_pipeline}")

    label = ", ".join(label_parts)
    sql = text(f'DELETE FROM "{schema}"."{db_table}" WHERE ' + " AND ".join(conditions))
    try:
        with engine.begin() as conn:
            result = conn.execute(sql, params)
            deleted = result.rowcount or 0
        context.log.info(f"Deleted {deleted} existing rows for {label} from {schema}.{db_table}")
        return deleted
    except Exception as e:
        context.log.warning(f"Pre-ingest DELETE skipped on {schema}.{db_table} ({label}): {e}")
        return 0


def rename_infra(file: str) -> dict:
    return {
        "name": file,
        "mapping": {
            "geometry": True,
            "codedept": True,
            "label": {"from": "codinfra"},
            "campaign": {"from": "annee"},
            "acoustic_producer_kind": {"from": "typeterr"},
            "kind": {"from": "typesource"},
            "acoustic_noisemap_kind": {"from": "cbstype"},
            "acoustic_db_value": {"from": "legende"},
            "acoustic_time_range": {"from": "indicetype"},
            "noisemap_pipeline": {"value": "INFRA"},
        },
    }


def rename_fastline(file: str) -> dict:
    return {
        "name": file,
        "mapping": {
            "geometry": True,
            "codedept": True,
            "label": {"from": "codinfra"},
            "campaign": {"from": "annee"},
            "acoustic_producer_kind": {"from": "typeterr"},
            "kind": {"from": "typesource"},
            "acoustic_noisemap_kind": {"from": "cbstype"},
            "acoustic_db_value": {"from": "legende"},
            "acoustic_time_range": {"from": "indicetype"},
            "noisemap_pipeline": {"value": "FASTLINE"},
        },
    }

def s3_launcher(context: AssetExecutionContext, path: str, arr_url: list[str], callback: Callable[..., dict] = rename_infra):
    source_prefix = path + "_source/"
    mapping_key = path + "mapping.json"

    local_dir = DAGSTER_ROOT / "ingestion" / "inputs" / path
    local_dir.mkdir(parents=True, exist_ok=True)

    mapping_entries = []
    all_sha256 = {}

    for i, url in enumerate(arr_url):
        context.log.info(f"[{i + 1}/{len(arr_url)}] Downloading {url}")
        shp_paths, sha256 = download_extract_upload(url, local_dir / f"zip_{i}", source_prefix, context)
        mapping_entries.extend(callback(p) for p in shp_paths)
        all_sha256.update(sha256)

    manifest_key = path + "manifest.json"
    manifest = {
        "provenance": arr_url,
        "pulled_at": datetime.now(timezone.utc).isoformat(),
        "sha256": all_sha256,
    }

    s3.put_object(
        Bucket=S3_BUCKET,
        Key=manifest_key,
        Body=json.dumps(manifest, indent=2),
        ContentType="application/json",
    )

    context.log.info(f"Uploaded manifest → s3://{S3_BUCKET}/{manifest_key}")

    s3.put_object(
        Bucket=S3_BUCKET,
        Key=mapping_key,
        Body=json.dumps(mapping_entries, indent=2),
        ContentType="application/json",
    )
    context.log.info(f"Uploaded mapping → s3://{S3_BUCKET}/{mapping_key}")

    return MaterializeResult(metadata={
        "bucket": MetadataValue.text(S3_BUCKET),
        "prefix": MetadataValue.text(path),
        "mapping": MetadataValue.json(mapping_entries),
        "manifest": MetadataValue.json(manifest),
    })

def s3_landing(
    context: AssetExecutionContext,
    path: str,
    db_table: str,
    if_exist: str = "append",
    dept: str | None = None,
):
    source_s3_path = path + "_source/"
    mapping_s3_key = path + "mapping.json"

    local_dir = DAGSTER_ROOT / "ingestion" / "inputs" / path
    local_dir.mkdir(parents=True, exist_ok=True)

    mapping_obj = s3.get_object(Bucket=S3_BUCKET, Key=mapping_s3_key)
    mapping = json.loads(mapping_obj["Body"].read())
    context.log.info(f"Loaded mapping: {len(mapping)} entries from s3://{S3_BUCKET}/{mapping_s3_key}")

    downloaded = download_from_s3(bucket=S3_BUCKET, file_path=local_dir, s3_path=source_s3_path, context=context)

    if downloaded == 0:
        context.log.warning(f"No source files found at s3://{S3_BUCKET}/{source_s3_path}")
        shutil.rmtree(local_dir)
        return MaterializeResult(metadata={
            "files_downloaded": MetadataValue.int(0),
            "files_ingested": MetadataValue.int(0),
        })

    # Idempotent re-ingest: clear prior rows for this dept before append.
    if dept is not None and if_exist == "append":
        _delete_dept_rows(context, db_table=db_table, dept=dept)

    ingested = 0
    skipped = 0

    for entry in mapping:
        shp_path = local_dir / entry["name"]
        if not shp_path.exists():
            context.log.warning(f"File not found, skipping: {entry['name']}")
            skipped += 1
            continue
        
        context.log.info(f"Ingesting {entry['name']} → {db_table}")
        success = ingest_shapefile(
            str(shp_path),
            db_table,
            db_url(),
            schema="public_workspace",
            if_exists=if_exist,
            mapping=entry.get("mapping"),
            context=context
        )
        if success:
            ingested += 1
        else:
            context.log.error(f"Failed to ingest {entry['name']} → {db_table} (path: {shp_path})")

    shutil.rmtree(local_dir)
    context.log.info(f"Cleaned up {local_dir}")

    return MaterializeResult(metadata={
        "files_downloaded": MetadataValue.int(downloaded),
        "files_ingested": MetadataValue.int(ingested),
        "files_skipped": MetadataValue.int(skipped),
    })

def _format_label(name: str) -> str:
    return "GeoJSON" if is_vector_file(name, GEOJSON_EXTENSIONS) else "shapefile"


def _box_walk(client, folder_id: str, local_dir, source_prefix: str, context: AssetExecutionContext) -> tuple[dict, list[str]]:
    """Recursively download all files in a Box folder tree to local_dir and upload to S3.

    Returns the sha256 of every file and the names of the vector files
    (.shp, .geojson, .json) found.
    """
    sha256 = {}
    vector_files = []
    items = client.folders.get_folder_items(folder_id)
    for item in items.entries:
        if item.type == "folder":
            sub_sha256, sub_vector = _box_walk(client, item.id, local_dir, source_prefix, context)
            sha256.update(sub_sha256)
            vector_files.extend(sub_vector)
        elif item.type == "file":
            context.log.info(f"Downloading {item.name} from Box")
            stream = client.downloads.download_file(item.id)
            content = stream.read()
            local_path = local_dir / item.name
            local_path.write_bytes(content)
            sha256[item.name] = hashlib.sha256(content).hexdigest()
            s3.upload_file(str(local_path), S3_BUCKET, f"{source_prefix}{item.name}")
            context.log.info(f"Uploaded {item.name} → s3://{S3_BUCKET}/{source_prefix}{item.name}")
            if is_vector_file(item.name):
                vector_files.append(item.name)
    return sha256, vector_files


def box_to_s3_launcher(context: AssetExecutionContext, path: str, box: BoxResource, type:str, dept:str, folder_id: str, mapping: list[dict] | None = None, callback: Callable[..., dict] = rename_infra):
    # Format check up front, before downloading anything from Box.
    if mapping is not None:
        unsupported = [e["name"] for e in mapping if not is_vector_file(e["name"])]
        if unsupported:
            raise ValueError(
                f"Unsupported file format in the registry (expected {', '.join(VECTOR_EXTENSIONS)}): {unsupported}"
            )

    client = box.get_client()

    source_prefix = path + "_source/"
    mapping_key = path + "mapping.json"
    manifest_key = path + "manifest.json"
    local_dir = DAGSTER_ROOT / "ingestion" / "inputs" / f"{type}_{dept}"
    local_dir.mkdir(parents=True, exist_ok=True)

    sha256, vector_files = _box_walk(client, folder_id, local_dir, source_prefix, context)

    context.log.info(f"Found {len(vector_files)} vector file(s) (.shp/.geojson/.json): {vector_files}")
    shutil.rmtree(local_dir)

    if mapping is not None:
        # Registry-driven: shapefiles and GeoJSON alike, as long as the registry
        # names them. A `.json` without mapping entry is most likely metadata, not
        # a layer: skipped without a warning.
        mapping_index = {entry["name"]: entry for entry in mapping}
        mapping_entries = []
        for actual_name in vector_files:
            entry = mapping_index.get(actual_name) or next(
                (e for key, e in mapping_index.items() if actual_name.endswith(key)),
                None,
            )
            if entry is None:
                if not actual_name.lower().endswith(".json"):
                    context.log.warning(f"No mapping entry for {actual_name!r}, skipping")
                continue
            context.log.info(f"Mapped {actual_name} ({_format_label(actual_name)})")
            mapping_entries.append({**entry, "name": actual_name})
    else:
        # Callback pipelines (infra, fastlines) keep their shapefile-only behaviour.
        mapping_entries = [callback(f) for f in vector_files if is_vector_file(f, SHAPEFILE_EXTENSIONS)]
    context.log.info(f"Built {len(mapping_entries)} mapping entries")

    manifest = {
        "provenance": f"box://folder/{folder_id}",
        "pulled_at": datetime.now(timezone.utc).isoformat(),
        "sha256": sha256,
    }

    s3.put_object(Bucket=S3_BUCKET, Key=manifest_key, Body=json.dumps(manifest, indent=2), ContentType="application/json")
    context.log.info(f"Uploaded manifest → s3://{S3_BUCKET}/{manifest_key}")

    s3.put_object(Bucket=S3_BUCKET, Key=mapping_key, Body=json.dumps(mapping_entries, indent=2), ContentType="application/json")
    context.log.info(f"Uploaded mapping → s3://{S3_BUCKET}/{mapping_key}")
    return MaterializeResult(metadata={
        "box_id": MetadataValue.text(folder_id),
        "bucket": MetadataValue.text(S3_BUCKET),
        "prefix": MetadataValue.text(path),
        "files_uploaded": MetadataValue.int(len(sha256)),
        "mapping": MetadataValue.json(mapping_entries),
        "manifest": MetadataValue.json(manifest),
    })

def ingest_from_s3_landing(context: AssetExecutionContext, path: str, type: str, dept: str, db_table: str = "raw_noisemap", producer_kind: str | None = None, noisemap_pipeline: str | None = None):
    source_s3_path = path + "_source/"
    mapping_s3_key = path + "mapping.json"

    local_dir = DAGSTER_ROOT / "ingestion" / "inputs" / f"{type}_{dept}"
    local_dir.mkdir(parents=True, exist_ok=True)

    mapping_obj = s3.get_object(Bucket=S3_BUCKET, Key=mapping_s3_key)
    mapping = json.loads(mapping_obj["Body"].read())
    context.log.info(f"Loaded mapping: {len(mapping)} entries from s3://{S3_BUCKET}/{mapping_s3_key}")

    downloaded = download_from_s3(bucket=S3_BUCKET, file_path=local_dir, s3_path=source_s3_path, context=context)

    if downloaded == 0:
        context.log.warning(f"No source files found at s3://{S3_BUCKET}/{source_s3_path}")
        shutil.rmtree(local_dir)
        return MaterializeResult(metadata={
            "files_downloaded": MetadataValue.int(0),
            "files_ingested": MetadataValue.int(0),
        })

    # Guard: every entry must be a format ingest_shapefile can read, checked
    # before deleting any rows.
    unsupported = [e["name"] for e in mapping if not is_vector_file(e["name"])]
    if unsupported:
        raise ValueError(
            f"Unsupported file format in s3://{S3_BUCKET}/{mapping_s3_key} "
            f"(expected {', '.join(VECTOR_EXTENSIONS)}): {unsupported}"
        )

    # Guard: validate mapping target columns against the existing table schema before deleting any rows. 
    # if no guard during mapping mismatch, the function will delete the old data.
    engine = create_engine(db_url())
    inspector = inspect(engine)
    if db_table in inspector.get_table_names(schema="public_workspace"):
        existing_cols = {col["name"] for col in inspector.get_columns(db_table, schema="public_workspace")}
        target_cols = {col for entry in mapping for col in (entry.get("mapping") or {})}
        missing = target_cols - existing_cols - {"geometry"}
        if missing:
            raise ValueError(
                f"Schema mismatch — mapping targets columns not present in {db_table}: "
                f"{sorted(missing)}. Re-run the launcher to regenerate the S3 mapping, then retry."
            )

    # Idempotent re-ingest: clear prior rows for this dept before append.
    _delete_dept_rows(context, db_table=db_table, dept=dept, producer_kind=producer_kind, noisemap_pipeline=noisemap_pipeline)

    ingested = 0
    skipped = 0
    failed: list[str] = []

    for entry in mapping:
        shp_path = local_dir / entry["name"]
        if not shp_path.exists():
            context.log.warning(f"File not found, skipping: {entry['name']}")
            skipped += 1
            continue

        # ingest_shapefile reads .shp and GeoJSON alike (same mapping, CRS → 2154).
        context.log.info(f"Ingesting {entry['name']} ({_format_label(entry['name'])}) → {db_table}")
        success = ingest_shapefile(
            str(shp_path),
            db_table,
            db_url(),
            schema="public_workspace",
            if_exists="append",
            mapping=entry.get("mapping"),
            context=context
        )
        if success:
            ingested += 1
        else:
            failed.append(entry["name"])
            context.log.error(f"Failed to ingest {entry['name']} → {db_table} (path: {shp_path})")

    shutil.rmtree(local_dir)
    context.log.info(f"Cleaned up {local_dir}")

    # Fail loudly: dept rows were already deleted, so any ingest failure leaves
    # raw_noisemap incomplete. Surface it as a run failure instead of silent success.
    attempted = ingested + len(failed)
    if failed:
        raise RuntimeError(
            f"{len(failed)}/{attempted} shapefile(s) failed to ingest into "
            f"{db_table} (dept={dept}): {failed}. raw_noisemap is now incomplete for "
            f"this dept — check the per-file errors above."
        )

    return MaterializeResult(metadata={
        "files_downloaded": MetadataValue.int(downloaded),
        "files_ingested": MetadataValue.int(ingested),
        "files_skipped": MetadataValue.int(skipped),
    })
