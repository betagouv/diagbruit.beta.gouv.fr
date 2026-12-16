"""noisezone_alerts_promote_job end to end, with in-memory Strapi instances.

No network: Strapi is faked by subclassing StrapiResource, S3 and the
`public.noisezone` check are patched.
"""

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dagster_project.defs.jobs import noisezone_alerts as job_module
from dagster_project.defs.jobs.noisezone_alerts import noisezone_alerts_promote_job
from dagster_project.defs.resources.strapi import StrapiError, StrapiResource


class _FakeState:
    def __init__(self, drafts, published, fail_on):
        self.docs = {"draft": drafts, "published": published if published is not None else drafts}
        self.fail_on = fail_on
        self.writes: list[tuple] = []


# Dagster rebuilds resources for the run (private attributes are lost), so the
# fake's state lives here, keyed by its token.
_STATES: dict[str, _FakeState] = {}


class FakeStrapi(StrapiResource):
    """In-memory Strapi: documents per status, records writes."""

    def seed(self, drafts, published=None, fail_on=None):
        _STATES[self.token] = _FakeState(drafts, published, fail_on)
        return self

    @property
    def state(self) -> _FakeState:
        return _STATES[self.token]

    @property
    def _writes(self):
        return self.state.writes

    def list_documents(self, collection, *, status="published", filters=None, fields=None):
        return [dict(d) for d in self.state.docs.get(status, [])]

    def create_document(self, collection, data, *, status):
        self._check(data.get("alert_slug"))
        self.state.writes.append(("create", data["alert_slug"], status))
        return {"documentId": "created"}

    def update_document(self, collection, document_id, data, *, status):
        self._check(document_id)
        self.state.writes.append(("update", document_id, status))
        return {"documentId": document_id}

    def _check(self, key):
        if key == self.state.fail_on:
            raise StrapiError("HTTP 500")


def alert(slug, document_id=None, **overrides):
    doc = {
        "documentId": document_id or f"doc{slug.replace('-', '')}",
        "alert_slug": slug,
        "title": "",
        "content": "<p>Zone calme.</p>",
        "source": "PLU",
        "reference": "Règlement",
        "label": "ZONE CALME",
    }
    doc.update(overrides)
    return doc


@pytest.fixture
def s3_put():
    with patch.object(job_module.s3, "put_object") as put:
        yield put


@pytest.fixture(autouse=True)
def no_db():
    with patch.object(job_module, "create_engine", side_effect=RuntimeError("no db")):
        yield


def run(source, target, raise_on_error=True, **config):
    return noisezone_alerts_promote_job.execute_in_process(
        run_config={"ops": {"promote_noisezone_alerts": {"config": config}}},
        resources={"strapi_source": source, "strapi_target": target},
        raise_on_error=raise_on_error,
    )


def make(source_docs, target_drafts, target_published=None, fail_on=None):
    source = FakeStrapi(url="https://cms-preprod.example.fr", token="s").seed(source_docs)
    target = FakeStrapi(url="https://cms.example.fr", token="t").seed(
        target_drafts, target_published, fail_on
    )
    return source, target


def test_dry_run_is_the_default_and_writes_nothing(s3_put):
    source, target = make([alert("new"), alert("a", reference="v2")], [alert("a", "tgta")])

    result = run(source, target)

    assert result.success
    assert result.output_for_node("promote_noisezone_alerts") == {
        "written": 0, "to_create": 1, "to_update": 1, "to_publish": 0,
        "unchanged": 0, "target_only": 0, "skipped": 0, "blocking": 0,
    }
    assert target._writes == []
    s3_put.assert_not_called()


def test_apply_writes_drafts_after_backup(s3_put):
    source, target = make([alert("new"), alert("a", reference="v2")], [alert("a", "tgta")])

    result = run(source, target, dry_run=False)

    assert result.success
    assert target._writes == [("create", "new", "draft"), ("update", "tgta", "draft")]
    s3_put.assert_called_once()
    assert s3_put.call_args.kwargs["Key"].startswith("noisezone_alerts/backups/cms.example.fr/")


def test_create_false_only_modifies(s3_put):
    source, target = make([alert("new"), alert("a", reference="v2")], [alert("a", "tgta")])

    result = run(source, target, dry_run=False, create=False)

    assert result.success
    assert target._writes == [("update", "tgta", "draft")]
    assert result.output_for_node("promote_noisezone_alerts")["skipped"] == 1


def test_modify_false_only_creates(s3_put):
    source, target = make([alert("new"), alert("a", reference="v2")], [alert("a", "tgta")])

    result = run(source, target, dry_run=False, modify=False)

    assert result.success
    assert target._writes == [("create", "new", "draft")]


def test_publish_flag_publishes(s3_put):
    source, target = make([alert("a")], [alert("a", "tgta")], target_published=[])

    run(source, target, dry_run=False, publish=True)

    assert target._writes == [("update", "tgta", "published")]


def test_publish_refreshes_stale_live_version(s3_put):
    source, target = make(
        [alert("a", reference="v2")],
        [alert("a", "tgta", reference="v2")],
        target_published=[alert("a", "tgta", reference="v1")],
    )

    run(source, target, dry_run=False, publish=True)

    assert target._writes == [("update", "tgta", "published")]


def test_slugs_restrict_writes(s3_put):
    source, target = make([alert("a"), alert("b")], [])

    run(source, target, dry_run=False, slugs=["b"])

    assert target._writes == [("create", "b", "draft")]


@pytest.mark.parametrize("slugs", [[], ["", "  "]])
def test_empty_slugs_means_every_alert(s3_put, slugs):
    source, target = make([alert("a"), alert("b")], [])

    run(source, target, dry_run=False, slugs=slugs)

    assert target._writes == [("create", "a", "draft"), ("create", "b", "draft")]


def test_blocking_problem_fails_a_real_run_without_any_write(s3_put):
    source, target = make([alert("ok"), alert("bad", label="NOPE")], [])

    result = run(source, target, raise_on_error=False, dry_run=False)

    assert not result.success
    assert target._writes == []
    s3_put.assert_not_called()
    failure = result.failure_data_for_node("promote_noisezone_alerts")
    assert "- bad: `label` inconnu" in failure.user_failure_data.description


def test_missing_slug_is_named_in_the_failure(s3_put):
    source, target = make([alert("a")], [])

    result = run(source, target, raise_on_error=False, dry_run=False, slugs=["nope"])

    failure = result.failure_data_for_node("promote_noisezone_alerts")
    assert "- nope: requested but not published on the source" in failure.user_failure_data.description


def test_slug_pattern_restricts_writes(s3_put):
    source, target = make([alert("alert-Rennes-a"), alert("alert-Rennes-b"), alert("alert-Lille")], [])

    run(source, target, dry_run=False, slugs=["alert-Rennes*"])

    assert target._writes == [("create", "alert-Rennes-a", "draft"), ("create", "alert-Rennes-b", "draft")]


def test_unmatched_pattern_is_named_in_the_failure(s3_put):
    source, target = make([alert("alert-Lille")], [])

    result = run(source, target, raise_on_error=False, dry_run=False, slugs=["alert-Rennes*"])

    failure = result.failure_data_for_node("promote_noisezone_alerts")
    assert "- alert-Rennes*: no published source alert matches this pattern" in (
        failure.user_failure_data.description
    )
    assert target._writes == []


def test_exclusion_restricts_writes(s3_put):
    source, target = make(
        [alert("alert-Rennes-a"), alert("alert-Rennes-test-1"), alert("alert-Lille")], []
    )

    run(source, target, dry_run=False, slugs=["alert-Rennes*", "!alert-Rennes-test*"])

    assert target._writes == [("create", "alert-Rennes-a", "draft")]


def test_unmatched_exclusion_is_named_in_the_failure(s3_put):
    source, target = make([alert("alert-Lille")], [])

    result = run(source, target, raise_on_error=False, dry_run=False, slugs=["!alert-Lile*"])

    failure = result.failure_data_for_node("promote_noisezone_alerts")
    assert "- !alert-Lile*: exclusion matching no published source alert" in (
        failure.user_failure_data.description
    )
    assert target._writes == []


def test_blocking_problem_only_warns_in_dry_run(s3_put):
    source, target = make([alert("bad", label="NOPE")], [])
    result = run(source, target)
    assert result.success
    assert result.output_for_node("promote_noisezone_alerts")["blocking"] == 1


def test_same_source_and_target_host_is_refused(s3_put):
    source = FakeStrapi(url="https://cms.example.fr", token="s").seed([alert("a")])
    target = FakeStrapi(url="https://CMS.example.fr/", token="t").seed([])

    result = run(source, target, raise_on_error=False, dry_run=False)

    assert not result.success
    assert target._writes == []


def test_write_error_stops_the_run(s3_put):
    source, target = make([alert("a"), alert("b"), alert("c")], [], fail_on="b")

    result = run(source, target, raise_on_error=False, dry_run=False)

    assert not result.success
    assert target._writes == [("create", "a", "draft")]  # stopped at "b", "c" untouched
    s3_put.assert_called_once()


def test_backup_failure_prevents_any_write(s3_put):
    s3_put.side_effect = RuntimeError("S3 down")
    source, target = make([alert("a")], [])

    result = run(source, target, raise_on_error=False, dry_run=False)

    assert not result.success
    assert target._writes == []


def test_nothing_to_write_skips_the_backup(s3_put):
    source, target = make([alert("a")], [alert("a", "tgta")])

    result = run(source, target, dry_run=False)

    assert result.success
    s3_put.assert_not_called()


def _engine_with_noisezone_polygons(polygons_per_slug):
    engine = MagicMock()
    conn = engine.connect.return_value.__enter__.return_value
    conn.execute.return_value.all.return_value = list(polygons_per_slug.items())
    return engine


def _report(result):
    output_event = next(e for e in result.all_node_events if e.event_type_value == "STEP_OUTPUT")
    return output_event.event_specific_data.metadata["report"].value


@pytest.mark.parametrize(
    "source_docs, expected_after",
    [
        # publishable → covered after the run
        ([alert("b")], "0 polygones (0 slugs) après ce run"),
        # blocked → nothing written
        ([alert("b", label="NOPE")], "3 polygones (1 slugs) après ce run"),
    ],
)
def test_coverage_after_run_ignores_blocked_writes(s3_put, source_docs, expected_after):
    source, target = make(source_docs, [], target_published=[])
    engine = _engine_with_noisezone_polygons({"b": 3})

    with patch.object(job_module, "create_engine", return_value=engine):
        result = run(source, target, publish=True)  # dry-run: report only

    report = _report(result)
    assert "3 polygones (1 slugs) aujourd'hui" in report
    assert expected_after in report


def test_coverage_counts_polygons_per_missing_slug(s3_put):
    source, target = make([], [], target_published=[alert("a", "tgta")])
    engine = _engine_with_noisezone_polygons({"a": 2, "b": 3, "c": 1, None: 4})

    with patch.object(job_module, "create_engine", return_value=engine):
        result = run(source, target)

    report = _report(result)
    assert "10 polygones (3 slugs) dans la base" in report
    assert "4 polygones (2 slugs) aujourd'hui, 4 polygones (2 slugs) après ce run" in report
    assert "4 polygones sans `alert_slug`" in report
    assert "- `b` : 3 polygones" in report
    assert "- `c` : 1 polygones" in report
    assert "`a`" not in report.split("### Couverture")[1]
