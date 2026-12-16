"""Planning of the noisezone-alert copy between two Strapi instances."""

import pytest

from dagster_project.sync.noisezone_alerts import (
    is_selected,
    select_slugs,
    selector_matches,
    SyncPlanError,
    build_plan,
    changed_fields,
    normalize,
    render_report,
    polygons_without_alert,
    slugs_without_alert,
    validate_alert,
)


def alert(slug, document_id=None, **overrides):
    doc = {
        "id": 1,
        "documentId": document_id or f"doc{slug.replace('-', '')}",
        "alert_slug": slug,
        "title": "",
        "content": "<p>Zone <strong>inconstructible</strong>.</p>",
        "source": "Plan Local d'Urbanisme (PLU)",
        "reference": "PLUi - Règlement, zone UE4",
        "label": "ZONE SOUMISE AU BRUIT",
        "createdAt": "2026-01-01T00:00:00Z",
    }
    doc.update(overrides)
    return doc


# --------------------------------------------------------------- normalize


def test_normalize_ignores_html_formatting_whitespace():
    assert normalize("<p>\n  Zone   calme\n</p>\n<ul>\n <li>a</li></ul>") == (
        "<p>Zone calme</p><ul><li>a</li></ul>"
    )


def test_normalize_keeps_whitespace_between_inline_tags():
    assert normalize("<strong>Zone</strong>\n  <em>calme</em>") == (
        "<strong>Zone</strong> <em>calme</em>"
    )
    assert normalize("<strong>Zone</strong> <em>calme</em>") != normalize(
        "<strong>Zone</strong><em>calme</em>"
    )


def test_changed_fields_sees_a_space_added_between_inline_tags():
    source = {"content": "<p><strong>Zone</strong> <em>calme</em></p>"}
    target = {"content": "<p>\n  <strong>Zone</strong><em>calme</em>\n</p>"}
    assert changed_fields(source, target) == ("content",)


def test_normalize_treats_none_as_empty():
    assert normalize(None) == ""


def test_changed_fields_only_compares_copied_fields():
    source = alert("a", createdAt="x", id=1)
    target = alert("a", createdAt="y", id=99, reference="Autre")
    assert changed_fields(source, target) == ("reference",)


# ---------------------------------------------------------------- validate


def test_valid_alert_has_no_problem():
    assert validate_alert(alert("a")) == []


def test_empty_title_is_allowed():
    # The CMS seed has alerts without title.
    assert validate_alert(alert("a", title="")) == []


@pytest.mark.parametrize("field", ["source", "reference", "label"])
def test_required_fields(field):
    assert f"`{field}` vide" in validate_alert(alert("a", **{field: "  "}))


def test_unknown_label():
    problems = validate_alert(alert("a", label="ZONE BRUYANTE"))
    assert any("label` inconnu" in p for p in problems)


def test_content_without_text_is_rejected():
    problems = validate_alert(alert("a", content="<p>&nbsp;</p>"))
    assert any("content` vide" in p for p in problems)


def test_urls_to_source_cms_or_preprod_are_rejected():
    doc = alert(
        "a",
        content='<p>Voir <img src="https://cms-source.example.fr/uploads/x.png"></p>',
        reference="[Règlement](https://preprod.diagbruit.example.fr/doc.pdf)",
        source="http://localhost:1337/uploads/y.pdf",
    )
    problems = validate_alert(doc, forbidden_hosts=["cms-source.example.fr"])
    assert len(problems) == 3
    assert any("content` pointe vers cms-source.example.fr" in p for p in problems)
    assert any("reference` pointe vers preprod.diagbruit.example.fr" in p for p in problems)
    assert any("source` pointe vers localhost" in p for p in problems)


@pytest.mark.parametrize(
    ("field", "value", "address"),
    [
        ("content", '<p>Plan <img src="/uploads/x.png"></p>', "/uploads/x.png"),
        ("content", "<p>Plan <img src='//cms.example.fr/x.png'></p>", "//cms.example.fr/x.png"),
        ("content", '<a href="uploads/doc.pdf">doc</a>', "uploads/doc.pdf"),
        ("content", '<p>Plan <img srcset="/a.png 1x, https://ok.fr/b.png 2x"></p>', "/a.png"),
        ("reference", "[Règlement](/uploads/doc.pdf)", "/uploads/doc.pdf"),
        ("reference", "[Arrêté](/uploads/doc_(v2).pdf)", "/uploads/doc_(v2).pdf"),
        ("source", "Plan Local d'Urbanisme [Format Lien](url)", "url"),
    ],
)
def test_relative_addresses_are_rejected(field, value, address):
    problems = validate_alert(alert("a", **{field: value}))
    assert problems == [
        f"`{field}` contient une adresse non absolue (cassée une fois copiée)"
        f" : {address}"
    ]


def test_portable_addresses_are_fine():
    doc = alert(
        "a",
        content=(
            '<p><a href="https://www.lille.fr/plu.pdf">PLU</a>'
            ' <a href="mailto:urba@lille.fr">mail</a> <a href="#haut">haut</a>'
            ' <img srcset="https://ok.fr/a.png 1x, https://ok.fr/b.png 2x"></p>'
        ),
        reference="[PLU](https://www.lille.fr/plu.pdf)",
    )
    assert validate_alert(doc) == []


def test_external_links_are_fine():
    doc = alert("a", reference="[PLU](https://www.lille.fr/plu.pdf)")
    assert validate_alert(doc, forbidden_hosts=["cms-source.example.fr"]) == []


# -------------------------------------------------------------- build_plan


def test_create_update_unchanged_and_target_only():
    source = [alert("new"), alert("changed", reference="v2"), alert("same")]
    target = [alert("changed", "tgtchanged", reference="v1"), alert("same", "tgtsame"), alert("old", "tgtold")]

    plan = build_plan(source, target)

    assert [w.slug for w in plan.create] == ["new"]
    assert plan.create[0].data["alert_slug"] == "new"
    assert [(w.slug, w.document_id, w.changed_fields) for w in plan.update] == [
        ("changed", "tgtchanged", ("reference",))
    ]
    assert plan.unchanged == ["same"]
    assert plan.target_only == ["old"]
    assert not plan.is_blocked


def test_written_data_holds_only_copied_fields():
    plan = build_plan([alert("new")], [])
    assert set(plan.create[0].data) == {"alert_slug", "title", "content", "source", "reference", "label"}

    plan = build_plan([alert("a", reference="v2")], [alert("a", "tgt", reference="v1")])
    assert "alert_slug" not in plan.update[0].data
    assert "documentId" not in plan.update[0].data


def test_formatting_only_difference_is_unchanged():
    source = [alert("a", content="<p>Zone</p>\n<p>calme</p>")]
    target = [alert("a", "tgt", content="<p>Zone</p><p>calme</p>")]
    assert build_plan(source, target).unchanged == ["a"]


def test_publish_unpublished_identical_draft_only_when_asked():
    source, target = [alert("a")], [alert("a", "tgt")]

    assert build_plan(source, target, publish=False).unchanged == ["a"]

    plan = build_plan(source, target, publish=True, target_published_documents=[])
    assert [(w.slug, w.action, w.document_id) for w in plan.publish] == [("a", "publish", "tgt")]

    plan = build_plan(
        source, target, publish=True, target_published_documents=[alert("a", "tgt")]
    )
    assert plan.unchanged == ["a"] and plan.publish == []


def test_publish_refreshes_a_stale_live_version():
    # A first run wrote the new content as a draft; the live version is older.
    source = [alert("a", reference="v2")]
    draft = [alert("a", "tgt", reference="v2")]
    live = [alert("a", "tgt", reference="v1")]

    assert build_plan(source, draft, target_published_documents=live).unchanged == ["a"]

    plan = build_plan(source, draft, publish=True, target_published_documents=live)
    assert [(w.slug, w.action, w.changed_fields) for w in plan.publish] == [
        ("a", "publish", ("reference",))
    ]


# ------------------------------------------------------- create / modify


def test_create_false_leaves_missing_alerts_out():
    source = [alert("new"), alert("a", reference="v2")]
    target = [alert("a", "tgta")]

    plan = build_plan(source, target, create=False)

    assert plan.create == []
    assert [w.slug for w in plan.update] == ["a"]
    assert plan.skipped_create == ["new"]
    assert plan.skipped_modify == []


def test_modify_false_leaves_updates_and_publications_out():
    source = [alert("new"), alert("a", reference="v2"), alert("b")]
    target = [alert("a", "tgta"), alert("b", "tgtb")]  # b: identical draft, not live

    plan = build_plan(source, target, publish=True, modify=False)

    assert [w.slug for w in plan.create] == ["new"]
    assert plan.update == [] and plan.publish == []
    assert plan.skipped_modify == ["a", "b"]


def test_skipped_alerts_are_not_validated():
    plan = build_plan([alert("bad", label="NOPE")], [], create=False)

    assert not plan.is_blocked
    assert plan.skipped_create == ["bad"]


def test_identical_alert_stays_unchanged_with_modify_false():
    plan = build_plan([alert("a")], [alert("a", "tgta")], modify=False)

    assert plan.unchanged == ["a"]
    assert plan.skipped_modify == []


def test_report_shows_mode_and_skipped_alerts():
    plan = build_plan([alert("new"), alert("a", reference="v2")], [alert("a", "tgta")], create=False)

    report = render_report(plan, dry_run=True, publish=False, create=False)

    assert "modification uniquement" in report
    assert "### Non créées (`create=false`)\n- `new`" in report


def test_published_document_without_slug_cannot_be_planned():
    with pytest.raises(SyncPlanError, match=r"target \(published\)"):
        build_plan([], [], target_published_documents=[{"documentId": "x"}])


def test_slugs_restricts_the_plan():
    source = [alert("a"), alert("b"), alert("c")]
    target = [alert("x", "tgtx")]

    plan = build_plan(source, target, slugs=["b", "missing"])

    assert [w.slug for w in plan.create] == ["b"]
    assert plan.missing_in_source == ["missing"]
    assert plan.target_only == []  # "x" was not requested
    assert plan.is_blocked


def test_invalid_alert_blocks_the_plan_but_unchanged_ones_are_not_checked():
    source = [alert("bad", label="NOPE"), alert("same", content="")]
    target = [alert("same", "tgt", content="")]

    plan = build_plan(source, target)

    assert list(plan.invalid) == ["bad"]
    assert plan.is_blocked


def test_forbidden_hosts_are_checked_on_writes():
    source = [alert("a", content='<a href="https://cms-source.example.fr/x">x</a>')]
    plan = build_plan(source, [], forbidden_hosts=["cms-source.example.fr"])
    assert "a" in plan.invalid


@pytest.mark.parametrize("side", ["source", "target"])
def test_duplicated_slugs_cannot_be_planned(side):
    dup = [alert("a"), alert("a", "other")]
    args = (dup, []) if side == "source" else ([], dup)
    with pytest.raises(SyncPlanError, match="en double"):
        build_plan(*args)


def test_document_without_slug_cannot_be_planned():
    with pytest.raises(SyncPlanError, match="sans `alert_slug`"):
        build_plan([alert("a", alert_slug=None)], [])


# ------------------------------------------------------------- the rest


def test_slugs_without_alert():
    assert slugs_without_alert(["a", "b", None, "c", "b"], ["a", "c"]) == ["b"]


def test_polygons_without_alert_counts_per_missing_slug():
    polygons = {"c": 1, "a": 2, "b": 5, None: 7}
    assert polygons_without_alert(polygons, ["a"]) == {"b": 5, "c": 1}


def test_report_lists_blocking_problems_and_writes():
    plan = build_plan(
        [alert("new"), alert("bad", label="NOPE")],
        [alert("old", "tgtold")],
        slugs=None,
    )
    report = render_report(plan, dry_run=True, publish=False)

    assert "DRY-RUN" in report
    assert "⛔ Bloquant" in report
    assert "`bad` : `label` inconnu" in report
    assert "| `new` | create |" in report
    assert "- `old`" in report


def test_report_mode_labels():
    plan = build_plan([], [])
    assert "brouillon" in render_report(plan, dry_run=False, publish=False)
    assert "publication" in render_report(plan, dry_run=False, publish=True)


# ------------------------------------------------------------- selectors


@pytest.mark.parametrize(
    "selector, slug, expected",
    [
        ("alert-RennesMetropole*", "alert-RennesMetropole-zone-calme", True),
        ("alert-RennesMetropole*", "alert-RennesMetropole", True),
        ("alert-RennesMetropole*", "alert-BordeauxMetropole-lgv", False),
        ("alert-RennesMetropole*", "alert-rennesmetropole-x", False),  # case-sensitive
        ("*-lgv", "alert-BordeauxMetropole-lgv", True),
        ("alert-*-lgv", "alert-BordeauxMetropole-lgv", True),
        ("alert-01", "alert-01", True),
        ("alert-01", "alert-010", False),  # no * = exact
        ("alert-0?", "alert-01", False),  # only * is special
        ("alert-[01]", "alert-[01]", True),
    ],
)
def test_selector_matches(selector, slug, expected):
    assert selector_matches(selector, slug) is expected


def test_select_slugs_returns_matches_and_unmatched_selectors():
    available = ["alert-RennesMetropole-a", "alert-RennesMetropole-b", "alert-Lille-a"]
    selected, unmatched = select_slugs(
        available, ["alert-RennesMetropole*", "alert-Lille-a", "alert-Nantes*", "nope"]
    )
    assert selected == ["alert-Lille-a", "alert-RennesMetropole-a", "alert-RennesMetropole-b"]
    assert unmatched == ["alert-Nantes*", "nope"]


def test_pattern_selects_alerts_and_target_only():
    source = [alert("alert-Rennes-a"), alert("alert-Rennes-b"), alert("alert-Lille-a")]
    target = [alert("alert-Rennes-old", "tgtold"), alert("alert-Lille-old", "tgtlille")]

    plan = build_plan(source, target, slugs=["alert-Rennes*"])

    assert [w.slug for w in plan.create] == ["alert-Rennes-a", "alert-Rennes-b"]
    assert plan.target_only == ["alert-Rennes-old"]  # Lille not selected
    assert not plan.is_blocked


def test_pattern_matching_nothing_blocks_with_its_own_reason():
    plan = build_plan([alert("alert-Lille-a")], [], slugs=["alert-Rennes*"])

    assert plan.missing_in_source == ["alert-Rennes*"]
    assert plan.is_blocked
    report = render_report(plan, dry_run=True, publish=False)
    assert "`alert-Rennes*` : aucune alerte publiée dans la source ne correspond" in report


# ------------------------------------------------------------- exclusions


@pytest.mark.parametrize(
    "selectors, slug, expected",
    [
        (["alert-Rennes*", "!alert-Rennes-test*"], "alert-Rennes-a", True),
        (["alert-Rennes*", "!alert-Rennes-test*"], "alert-Rennes-test-1", False),
        (["!alert-Rennes-test*", "alert-Rennes*"], "alert-Rennes-test-1", False),  # order-free
        (["alert-Rennes*", "!alert-Rennes-test*"], "alert-Lille-a", False),
        (["!alert-Rennes-test*"], "alert-Lille-a", True),  # only exclusions = all but
        (["!alert-Rennes-test*"], "alert-Rennes-test-1", False),
        (["alert-01", "!alert-01"], "alert-01", False),  # exclusion wins
        (["!*"], "alert-01", False),
    ],
)
def test_is_selected(selectors, slug, expected):
    assert is_selected(selectors, slug) is expected


def test_select_slugs_with_exclusions_reports_unmatched_exclusions():
    available = ["alert-Rennes-a", "alert-Rennes-test-1", "alert-Lille-a"]

    selected, unmatched = select_slugs(
        available, ["alert-Rennes*", "!alert-Rennes-test*", "!alert-Nantes*"]
    )

    assert selected == ["alert-Rennes-a"]
    assert unmatched == ["!alert-Nantes*"]


def test_only_exclusions_select_everything_else_including_target_only():
    source = [alert("alert-Rennes-a"), alert("alert-Rennes-test-1"), alert("alert-Lille-a")]
    target = [alert("alert-Rennes-test-old", "t1"), alert("alert-Lille-old", "t2")]

    plan = build_plan(source, target, slugs=["!alert-Rennes-test*"])

    assert [w.slug for w in plan.create] == ["alert-Lille-a", "alert-Rennes-a"]
    assert plan.target_only == ["alert-Lille-old"]
    assert not plan.is_blocked


def test_exclusion_matching_nothing_blocks_with_its_own_reason():
    plan = build_plan([alert("alert-Lille-a")], [], slugs=["!alert-Lile*"])

    assert plan.missing_in_source == ["!alert-Lile*"]
    assert plan.is_blocked
    report = render_report(plan, dry_run=True, publish=False)
    assert "`!alert-Lile*` : exclusion qui ne correspond à aucune alerte publiée" in report
