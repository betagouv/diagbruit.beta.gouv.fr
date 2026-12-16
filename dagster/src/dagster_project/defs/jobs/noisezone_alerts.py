"""Copy the Strapi `noisezone-alert` documents from one CMS to another
(typically preprod → prod).

Run it from a one-off container, the Strapi (and DB) targets passed as env vars:

    scalingo --app diag-bruit-dagster run \\
      -e DB_HOST=<prod> … \\
      -e STRAPI_SOURCE_URL=… -e STRAPI_SOURCE_TOKEN=… \\
      -e STRAPI_TARGET_URL=… -e STRAPI_TARGET_TOKEN=… \\
      'cd dagster && python run_job.py noisezone_alerts_promote_job [--op-config <json>]'

Safe by default:
- `dry_run` (default true): fetch, plan, report — nothing is written.
- `publish` (default false): writes land as drafts on the target, to be
  reviewed and published in the Strapi admin.
- `create` / `modify` (default true): set one to false to only create the
  missing alerts, or only modify the existing ones.
- Any invalid alert among those to write (see `validate_alert`) blocks every
  write. Alerts already identical on the target are not re-validated.
- The target's alerts are backed up to S3 before the first write.
- Nothing is ever deleted on the target.
"""

import json
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from dagster import Config, Failure, MetadataValue, OpExecutionContext, job, op
from sqlalchemy import create_engine, text

from dagster_project.defs.resources.strapi import StrapiResource
from dagster_project.io.db import db_url
from dagster_project.io.s3 import S3_BUCKET, s3
from dagster_project.sync.noisezone_alerts import (
    COLLECTION,
    SLUG_FIELD,
    SyncPlan,
    build_plan,
    render_report,
    missing_reason,
    polygons_without_alert,
)

BACKUP_PREFIX = "noisezone_alerts/backups/"


class NoisezoneAlertsPromoteConfig(Config):
    dry_run: bool = True
    """Only report what would change; write nothing."""
    publish: bool = False
    """Publish the written alerts on the target (default: drafts)."""
    slugs: list[str] = []
    """alert_slug values to copy; `*` matches any characters
    (`alert-RennesMetropole*`), a leading `!` excludes
    (`!alert-RennesMetropole-test*`). Empty (default) = every alert of the source."""
    create: bool = True
    """Create the alerts missing on the target. False = leave them out (reported)."""
    modify: bool = True
    """Update (and, with `publish`, publish) the alerts already on the target.
    False = leave them out (reported)."""
    check_noisezone_db: bool = True
    """Report `public.noisezone` slugs (DB_HOST) left without a published alert."""


@op
def promote_noisezone_alerts(
    context: OpExecutionContext,
    config: NoisezoneAlertsPromoteConfig,
    strapi_source: StrapiResource,
    strapi_target: StrapiResource,
) -> dict[str, Any]:
    source_host = _host(strapi_source.url)
    target_host = _host(strapi_target.url)
    if not source_host or source_host == target_host:
        raise Failure(
            f"Source and target CMS must be two different hosts "
            f"(source={source_host!r}, target={target_host!r})."
        )
    context.log.info(f"Source: {source_host} → target: {target_host}")

    source_documents = strapi_source.list_documents(COLLECTION, status="published")
    target_drafts = strapi_target.list_documents(COLLECTION, status="draft")
    target_published = strapi_target.list_documents(COLLECTION, status="published")
    context.log.info(
        f"{len(source_documents)} published alerts on the source, "
        f"{len(target_drafts)} on the target ({len(target_published)} published)."
    )

    # build_plan checks every document has a unique slug (clear SyncPlanError
    # otherwise), so the slugs below can be read safely after it.
    plan = build_plan(
        source_documents,
        target_drafts,
        target_published_documents=target_published,
        publish=config.publish,
        # An empty list means "no restriction", not "no alert".
        slugs=[s.strip() for s in config.slugs if s.strip()] or None,
        forbidden_hosts=[source_host],
        create=config.create,
        modify=config.modify,
    )

    published_slugs = {d[SLUG_FIELD] for d in target_published}

    report = render_report(
        plan,
        dry_run=config.dry_run,
        publish=config.publish,
        create=config.create,
        modify=config.modify,
    )
    if config.check_noisezone_db:
        report += _noisezone_coverage_section(context, plan, published_slugs, config.publish)
    context.log.info("\n" + report)

    summary = _summary(plan)
    metadata: dict[str, Any] = {
        "report": MetadataValue.md(report),
        "source": source_host,
        "target": target_host,
        **summary,
    }

    if plan.is_blocked:
        if config.dry_run:
            context.log.warning("Blocking problems found: a real run would write nothing.")
        else:
            raise Failure(
                "Blocking problems found: nothing was written.\n"
                + "\n".join(_blocking_lines(plan)),
                metadata=metadata,
            )

    if config.dry_run or not plan.writes:
        context.add_output_metadata(metadata)
        return {"written": 0, **summary}

    backup_key = _backup_target(context, target_host, target_drafts, target_published)
    metadata["backup"] = MetadataValue.url(f"s3://{S3_BUCKET}/{backup_key}")

    status = "published" if config.publish else "draft"
    written = 0
    for write in plan.writes:
        try:
            if write.action == "create":
                strapi_target.create_document(COLLECTION, write.data, status=status)
            else:  # "update" | "publish": both rewrite the target document
                strapi_target.update_document(
                    COLLECTION, write.document_id, write.data, status=status
                )
        except Exception as err:
            raise Failure(
                f"Write failed on `{write.slug}` ({write.action}) after {written}/"
                f"{len(plan.writes)} writes. Restore from s3://{S3_BUCKET}/{backup_key} "
                f"if needed.",
                metadata={**metadata, "written": written},
            ) from err
        written += 1
        context.log.info(f"{write.action} `{write.slug}` ({status})")

    metadata["written"] = written
    context.add_output_metadata(metadata)
    return {"written": written, **summary}


@job(
    description=(
        "Copy Strapi noisezone-alert documents from STRAPI_SOURCE_* to STRAPI_TARGET_* "
        "(dry-run by default, drafts unless publish=true, never deletes)."
    ),
    tags={"domain": "noisezone", "scope": "cms"},
)
def noisezone_alerts_promote_job():
    promote_noisezone_alerts()


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _blocking_lines(plan: SyncPlan) -> list[str]:
    lines = [
        f"- {selector}: {missing_reason(selector)}" for selector in plan.missing_in_source
    ]
    for slug, problems in sorted(plan.invalid.items()):
        lines += [f"- {slug}: {problem}" for problem in problems]
    return lines


def _summary(plan: SyncPlan) -> dict[str, int]:
    return {
        "to_create": len(plan.create),
        "to_update": len(plan.update),
        "to_publish": len(plan.publish),
        "unchanged": len(plan.unchanged),
        "target_only": len(plan.target_only),
        "skipped": len(plan.skipped_create) + len(plan.skipped_modify),
        "blocking": len(plan.invalid) + len(plan.missing_in_source),
    }


def _noisezone_coverage_section(
    context: OpExecutionContext,
    plan: SyncPlan,
    published_slugs: set[str],
    publish: bool,
) -> str:
    """Polygons of `public.noisezone` (DB_HOST) whose slug has no published
    alert on the target, now and once this run is applied, per slug.
    Informative only: never blocks."""
    try:
        engine = create_engine(db_url())
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT alert_slug, count(*) FROM public.noisezone"
                    " GROUP BY alert_slug"
                )
            ).all()
        engine.dispose()
    except Exception as err:  # the copy itself does not need the DB
        context.log.warning(f"Could not read public.noisezone: {err.__class__.__name__}")
        return "\n\n### Couverture `public.noisezone`\n_Non vérifiée (base inaccessible)._"

    polygons_per_slug: dict[str | None, int] = {slug: int(n) for slug, n in rows}
    total_polygons = sum(polygons_per_slug.values())
    without_slug = polygons_per_slug.get(None, 0)
    slug_count = sum(1 for slug in polygons_per_slug if slug)

    missing_now = polygons_without_alert(polygons_per_slug, published_slugs)
    # A blocked run writes nothing; drafts don't count as published.
    written = set() if plan.is_blocked or not publish else {w.slug for w in plan.writes}
    missing_after = polygons_without_alert(polygons_per_slug, published_slugs | written)

    def _count(missing: dict[str, int]) -> str:
        return f"{sum(missing.values())} polygones ({len(missing)} slugs)"

    summary = (
        f"public.noisezone : {total_polygons} polygones, {slug_count} slugs ; "
        f"sans alerte publiée en cible : {_count(missing_now)} aujourd'hui, "
        f"{_count(missing_after)} après ce run"
    )
    if without_slug:
        summary += f" ; {without_slug} polygones sans alert_slug"
    # One explicit console line, plus the per-slug list, on top of the report.
    log = context.log.warning if missing_after else context.log.info
    log(
        summary
        + "".join(f"\n  - {slug} : {n} polygones" for slug, n in missing_after.items())
    )

    lines = [
        "",
        "",
        "### Couverture `public.noisezone`",
        f"{total_polygons} polygones ({slug_count} slugs) dans la base ; "
        f"sans alerte publiée en cible : {_count(missing_now)} aujourd'hui, "
        f"{_count(missing_after)} après ce run.",
    ]
    if without_slug:
        lines.append(f"{without_slug} polygones sans `alert_slug` (ignorés).")
    lines += [f"- `{slug}` : {n} polygones" for slug, n in missing_after.items()]
    return "\n".join(lines)


def _backup_target(
    context: OpExecutionContext,
    target_host: str,
    target_drafts: list[dict[str, Any]],
    target_published: list[dict[str, Any]],
) -> str:
    """Save the target's alerts to S3 before writing; the run stops if it fails."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = f"{BACKUP_PREFIX}{target_host}/{stamp}_{context.run_id}.json"
    body = json.dumps(
        {
            "target": target_host,
            "run_id": context.run_id,
            "saved_at": stamp,
            "drafts": target_drafts,
            "published": target_published,
        },
        ensure_ascii=False,
        indent=2,
    )
    s3.put_object(
        Bucket=S3_BUCKET,
        Key=key,
        Body=body.encode("utf-8"),
        ContentType="application/json",
    )
    context.log.info(f"Target backed up to s3://{S3_BUCKET}/{key}")
    return key
