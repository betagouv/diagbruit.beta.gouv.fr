"""Plan the copy of Strapi `noisezone-alert` documents from one CMS to another.

Pure logic, no Dagster and no HTTP: takes the documents as returned by the
Strapi REST API (see `StrapiResource`) and decides what to create, update or
publish on the target. The job (`defs/jobs/noisezone_alerts.py`) fetches the
documents, calls `build_plan`, reports it, and only then writes.

Matching is by `alert_slug` (the uid the `public.noisezone` geometries refer
to), never by id: ids and documentIds differ between environments.
Nothing is ever deleted: alerts only present on the target are reported.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal
from urllib.parse import urlparse

COLLECTION = "noisezone-alerts"
SLUG_FIELD = "alert_slug"

COPIED_FIELDS = ("title", "content", "source", "reference", "label")

REQUIRED_FIELDS = ("source", "reference", "label")
ALLOWED_LABELS = frozenset({"ZONE SOUMISE AU BRUIT", "ZONE CALME"})

_URL_RE = re.compile(r"""https?://[^\s"'<>)\]]+""", re.IGNORECASE)

_HTML_URL_ATTR_RE = re.compile(
    r"""\b(?:src|href|srcset)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE
)

_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(((?:[^()\s]|\([^()\s]*\))+)\)")

_PORTABLE_URL_RE = re.compile(r"^(?:https?://[^/]|mailto:|tel:|#)", re.IGNORECASE)

_BLOCK_TAG_WS_RE = re.compile(
    r"\s*(</?(?:p|div|ul|ol|li|h[1-6]|blockquote|figure|figcaption|table|thead"
    r"|tbody|tfoot|tr|td|th|br|hr)\b[^>]*>)\s*",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")


WriteAction = Literal["create", "update", "publish"]


class SyncPlanError(ValueError):
    """The input cannot be planned at all (e.g. duplicated slugs)."""


@dataclass(frozen=True)
class AlertWrite:
    """One document to write on the target."""

    slug: str
    action: WriteAction
    data: dict[str, Any]
    document_id: str | None = None  # target documentId, for update/publish
    changed_fields: tuple[str, ...] = ()


@dataclass
class SyncPlan:
    create: list[AlertWrite] = field(default_factory=list)
    update: list[AlertWrite] = field(default_factory=list)

    publish: list[AlertWrite] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    target_only: list[str] = field(default_factory=list)
    missing_in_source: list[str] = field(default_factory=list)
    invalid: dict[str, list[str]] = field(default_factory=dict)
    skipped_create: list[str] = field(default_factory=list)
    skipped_modify: list[str] = field(default_factory=list)

    @property
    def writes(self) -> list[AlertWrite]:
        return [*self.create, *self.update, *self.publish]

    @property
    def is_blocked(self) -> bool:
        return bool(self.invalid or self.missing_in_source)


def normalize(value: Any) -> str:
    """Comparable form of a field: None → "", HTML whitespace collapsed.

    CKEditor re-serialises HTML (indentation, line breaks), so two contents
    that render the same must not be reported as a change. Only whitespace
    around block-level tags is dropped: between inline tags it is rendered
    (`<strong>Zone</strong> <em>calme</em>` ≠ `…</strong><em>…`), so there it
    is collapsed to one space but kept.
    """
    if value is None:
        return ""
    text = str(value).strip()
    text = _BLOCK_TAG_WS_RE.sub(r"\1", text)
    return _WS_RE.sub(" ", text)


def copied_data(document: dict[str, Any]) -> dict[str, Any]:
    """The fields of `document` to write on the target, as found on the source."""
    return {name: document.get(name) for name in COPIED_FIELDS}


def changed_fields(source: dict[str, Any], target: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        name
        for name in COPIED_FIELDS
        if normalize(source.get(name)) != normalize(target.get(name))
    )


def validate_alert(
    document: dict[str, Any], forbidden_hosts: Iterable[str] = ()
) -> list[str]:
    """Problems that make `document` unfit to be written on the target.

    `forbidden_hosts` are hosts that must not appear in any copied field,
    typically the source CMS (uploads/links that would break once copied) and
    anything containing "preprod" or "localhost".
    """
    problems: list[str] = []

    slug = document.get(SLUG_FIELD)
    if not isinstance(slug, str) or not slug.strip():
        problems.append(f"`{SLUG_FIELD}` manquant")

    for name in REQUIRED_FIELDS:
        if not normalize(document.get(name)):
            problems.append(f"`{name}` vide")

    label = document.get("label")
    if normalize(label) and label not in ALLOWED_LABELS:
        problems.append(f"`label` inconnu : {label!r}")

    if not _html_text(document.get("content")):
        problems.append("`content` vide (la zone s'afficherait sans texte)")

    hosts = {h.lower() for h in forbidden_hosts if h}
    for name in COPIED_FIELDS:
        for url in _URL_RE.findall(str(document.get(name) or "")):
            host = (urlparse(url).hostname or "").lower()
            if host in hosts or "preprod" in host or host in {"localhost", "127.0.0.1"}:
                problems.append(f"`{name}` pointe vers {host} : {url}")
        for url in _linked_addresses(str(document.get(name) or "")):
            if not _PORTABLE_URL_RE.match(url):
                problems.append(
                    f"`{name}` contient une adresse non absolue (cassée une fois"
                    f" copiée) : {url}"
                )

    return problems


def _linked_addresses(text: str) -> list[str]:
    """Addresses in `src`/`href`/`srcset` attributes and Markdown links."""
    addresses: list[str] = []
    for double, single in _HTML_URL_ATTR_RE.findall(text):
        value = (double or single).strip()
        # srcset: "a.png 1x, b.png 2x" → each candidate's URL.
        candidates = value.split(",") if "," in value and " " in value else [value]
        addresses.extend(c.split()[0] for c in candidates if c.strip())
    addresses.extend(_MARKDOWN_LINK_RE.findall(text))
    return addresses


WILDCARD = "*"
EXCLUDE = "!"


def selector_matches(selector: str, slug: str) -> bool:
    """`selector` is an exact slug, or a pattern where `*` stands for any
    characters (`alert-RennesMetropole*`). Only `*` is special: every other
    character, `?` and `[` included, is matched literally, case-sensitively.
    (Exclusions are handled by `is_selected`: pass them without their `!`.)"""
    if WILDCARD not in selector:
        return selector == slug
    pattern = ".*".join(re.escape(part) for part in selector.split(WILDCARD))
    return re.fullmatch(pattern, slug) is not None


def split_selectors(selectors: Iterable[str]) -> tuple[list[str], list[str]]:
    """(inclusions, exclusions without their leading `!`), both sorted."""
    unique = set(selectors)
    includes = sorted(s for s in unique if not s.startswith(EXCLUDE))
    excludes = sorted(s[len(EXCLUDE):] for s in unique if s.startswith(EXCLUDE))
    return includes, excludes


def is_selected(selectors: Iterable[str], slug: str) -> bool:
    """Whether `slug` is kept by `selectors`: it matches an inclusion (or there
    is none: only exclusions = everything else) and no exclusion (`!…`).
    Exclusions always win, whatever the order of the entries."""
    includes, excludes = split_selectors(selectors)
    if includes and not any(selector_matches(sel, slug) for sel in includes):
        return False
    return not any(selector_matches(sel, slug) for sel in excludes)


def select_slugs(
    available: Iterable[str], selectors: Iterable[str]
) -> tuple[list[str], list[str]]:
    """Slugs of `available` kept by `selectors` (see `is_selected`), and the
    entries (`!` kept on exclusions) that match none of `available` (both
    sorted). An exclusion matching nothing is reported too: it is most likely
    a typo that would let through what it was meant to hold back."""
    available = sorted(set(available))
    selectors = sorted(set(selectors))
    includes, excludes = split_selectors(selectors)
    unmatched = [
        sel for sel in includes if not any(selector_matches(sel, s) for s in available)
    ] + [
        EXCLUDE + sel
        for sel in excludes
        if not any(selector_matches(sel, s) for s in available)
    ]
    selected = [slug for slug in available if is_selected(selectors, slug)]
    return selected, sorted(unmatched)


def build_plan(
    source_documents: list[dict[str, Any]],
    target_documents: list[dict[str, Any]],
    *,
    target_published_documents: Iterable[dict[str, Any]] = (),
    publish: bool = False,
    slugs: Iterable[str] | None = None,
    forbidden_hosts: Iterable[str] = (),
    create: bool = True,
    modify: bool = True,
) -> SyncPlan:
    """What to write on the target so its alerts match the source.

    - `source_documents`: the source's **published** alerts (drafts in progress
      on the source are never copied).
    - `target_documents`: the target's **draft** versions (latest content of
      every document, published or not).
    - `target_published_documents`: the target's **published** versions. With
      `publish=True`, an alert whose draft already matches the source is still
      published when its live version is missing or differs from the source
      (e.g. a first run wrote drafts, a second one publishes them).
    - `slugs`: restrict the plan to these alerts (None = all). Each entry is
      an exact slug or a pattern with `*` (`alert-RennesMetropole*` = every
      slug starting with `alert-RennesMetropole`); an entry starting with
      `!` excludes the slugs it matches (`!alert-RennesMetropole-test*`).
      Only exclusions = every alert but those. An entry (exclusions included)
      matching no published source alert blocks the plan.
    - `create`: plan the alerts missing on the target (default True).
    - `modify`: plan the alerts existing on the target, i.e. the updates and
      the publications of an already-written draft (default True).
      A write left out by either flag goes to `skipped_create` /
      `skipped_modify` and is neither validated nor written.
    """
    source_by_slug = _index_by_slug(source_documents, "source")
    target_by_slug = _index_by_slug(target_documents, "target")
    published_by_slug = _index_by_slug(list(target_published_documents), "target (published)")

    selected = sorted(source_by_slug)
    plan = SyncPlan()
    selectors = None if slugs is None else sorted(set(slugs))
    if selectors is not None:
        selected, plan.missing_in_source = select_slugs(source_by_slug, selectors)

    plan.target_only = sorted(
        slug
        for slug in target_by_slug
        if slug not in source_by_slug
        and (selectors is None or is_selected(selectors, slug))
    )

    for slug in selected:
        source = source_by_slug[slug]
        target = target_by_slug.get(slug)
        data = copied_data(source)

        if target is None:
            if not create:
                plan.skipped_create.append(slug)
                continue
            write = AlertWrite(
                slug=slug,
                action="create",
                data={SLUG_FIELD: slug, **data},
                changed_fields=COPIED_FIELDS,
            )
            plan.create.append(write)
        else:
            diff = changed_fields(source, target)
            needs_publish = publish and (
                slug not in published_by_slug
                or bool(changed_fields(source, published_by_slug[slug]))
            )
            if (diff or needs_publish) and not modify:
                plan.skipped_modify.append(slug)
                continue
            if diff:
                write = AlertWrite(
                    slug=slug,
                    action="update",
                    data=data,
                    document_id=target["documentId"],
                    changed_fields=diff,
                )
                plan.update.append(write)
            elif needs_publish:
                live = published_by_slug.get(slug)
                write = AlertWrite(
                    slug=slug,
                    action="publish",
                    data=data,
                    document_id=target["documentId"],
                    changed_fields=changed_fields(source, live) if live else COPIED_FIELDS,
                )
                plan.publish.append(write)
            else:
                plan.unchanged.append(slug)
                continue

        problems = validate_alert(source, forbidden_hosts)
        if problems:
            plan.invalid[slug] = problems

    return plan


def slugs_without_alert(
    noisezone_slugs: Iterable[str], alert_slugs: Iterable[str]
) -> list[str]:
    """Slugs used by `public.noisezone` geometries that have no alert (would
    show a PLU zone without text)."""
    return sorted(set(filter(None, noisezone_slugs)) - set(alert_slugs))


def polygons_without_alert(
    polygons_per_slug: dict[str | None, int], alert_slugs: Iterable[str]
) -> dict[str, int]:
    """Number of `public.noisezone` polygons per slug that has no alert, sorted
    by slug. Polygons without slug (None key) are not counted here."""
    missing = set(slugs_without_alert(polygons_per_slug, alert_slugs))
    return {slug: polygons_per_slug[slug] for slug in sorted(missing)}


def render_report(
    plan: SyncPlan,
    *,
    dry_run: bool,
    publish: bool,
    create: bool = True,
    modify: bool = True,
) -> str:
    """Markdown summary of the plan, for the run metadata and the logs."""
    mode = "DRY-RUN (aucune écriture)" if dry_run else (
        "ÉCRITURE + publication" if publish else "ÉCRITURE en brouillon"
    )
    if not (create and modify):
        allowed = [name for name, on in (("création", create), ("modification", modify)) if on]
        mode += " — " + (" et ".join(allowed) if allowed else "aucune action") + " uniquement"
    lines = [
        f"**Mode :** {mode}",
        "",
        "| À créer | À modifier | À publier | Identiques | Uniquement en cible |",
        "|---|---|---|---|---|",
        f"| {len(plan.create)} | {len(plan.update)} | {len(plan.publish)} "
        f"| {len(plan.unchanged)} | {len(plan.target_only)} |",
    ]

    if plan.is_blocked:
        lines += ["", "### ⛔ Bloquant : aucune écriture tant que ce n'est pas corrigé"]
        for selector in plan.missing_in_source:
            lines.append(f"- `{selector}` : {_missing_reason(selector, french=True)}")
        for slug, problems in sorted(plan.invalid.items()):
            for problem in problems:
                lines.append(f"- `{slug}` : {problem}")

    if plan.writes:
        lines += ["", "### Écritures prévues", "", "| Alerte | Action | Champs |", "|---|---|---|"]
        for write in plan.writes:
            fields = ", ".join(write.changed_fields) or "-"
            lines.append(f"| `{write.slug}` | {write.action} | {fields} |")

    if plan.skipped_create:
        lines += ["", "### Non créées (`create=false`)"]
        lines += [f"- `{slug}`" for slug in plan.skipped_create]

    if plan.skipped_modify:
        lines += ["", "### Non modifiées (`modify=false`)"]
        lines += [f"- `{slug}`" for slug in plan.skipped_modify]

    if plan.target_only:
        lines += ["", "### Uniquement en cible (non supprimées)"]
        lines += [f"- `{slug}`" for slug in plan.target_only]

    return "\n".join(lines)


def _index_by_slug(documents: list[dict[str, Any]], side: str) -> dict[str, dict[str, Any]]:
    by_slug: dict[str, dict[str, Any]] = {}
    for document in documents:
        slug = document.get(SLUG_FIELD)
        if not slug:
            raise SyncPlanError(f"{side}: alerte sans `{SLUG_FIELD}` ({document.get('documentId')})")
        if slug in by_slug:
            raise SyncPlanError(f"{side}: `{SLUG_FIELD}` en double : {slug}")
        by_slug[slug] = document
    return by_slug


def _html_text(value: Any) -> str:
    return normalize(re.sub(r"<[^>]*>", " ", str(value or "")).replace("&nbsp;", " "))


def _missing_reason(selector: str, *, french: bool) -> str:
    if selector.startswith(EXCLUDE):
        return (
            "exclusion qui ne correspond à aucune alerte publiée dans la source"
            if french
            else "exclusion matching no published source alert"
        )
    if WILDCARD in selector:
        return (
            "aucune alerte publiée dans la source ne correspond à ce motif"
            if french
            else "no published source alert matches this pattern"
        )
    return (
        "demandé mais absent (ou non publié) dans la source"
        if french
        else "requested but not published on the source"
    )


def missing_reason(selector: str) -> str:
    """English reason a `slugs` entry matched nothing (for failure messages)."""
    return _missing_reason(selector, french=False)
