"""Strapi 5 REST client as a Dagster resource.

Generic (collection-agnostic) read/write access to one Strapi instance. Jobs that
copy content between environments declare two instances (e.g. `strapi_source`
for preprod, `strapi_target` for prod), each with its own URL and API token,
both read from env vars passed to the one-off container.

Every write states its `status` ("draft" or "published") explicitly rather than
relying on Strapi's default, so whether a write goes live is always the
caller's decision.
"""

import re
from typing import Any, Literal

import requests
from dagster import ConfigurableResource
from pydantic import PrivateAttr
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

Status = Literal["draft", "published"]

_COLLECTION_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_DOCUMENT_ID_RE = re.compile(r"^[a-z0-9]+$")

_MAX_PAGE_SIZE = 100


class StrapiError(RuntimeError):
    """A Strapi call failed. The message never contains the API token."""


class StrapiResource(ConfigurableResource):
    """Read and write documents of one Strapi instance through its REST API.

    `token` is a Strapi API token (Settings → API Tokens). Give it the fewest
    permissions the job needs: read-only on a source, find/findOne/create/update
    (no delete) on a target.
    """

    url: str
    token: str
    timeout_seconds: float = 30.0
    page_size: int = _MAX_PAGE_SIZE

    _session: requests.Session | None = PrivateAttr(default=None)

    def list_documents(
        self,
        collection: str,
        *,
        status: Status = "published",
        filters: dict[str, Any] | None = None,
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Every document of `collection` in the given status, all pages.

        `filters` uses Strapi's bracket syntax keys, e.g.
        `{"filters[alert_slug][$eq]": "zone-calme"}`.
        """
        params: dict[str, Any] = {"status": status, **(filters or {})}
        for i, field in enumerate(fields or []):
            params[f"fields[{i}]"] = field

        documents: list[dict[str, Any]] = []
        page = 1
        while True:
            body = self._request(
                "GET",
                self._collection_path(collection),
                params={
                    **params,
                    "pagination[page]": page,
                    "pagination[pageSize]": min(self.page_size, _MAX_PAGE_SIZE),
                },
            )
            documents.extend(body.get("data") or [])
            page_count = (
                (body.get("meta") or {}).get("pagination", {}).get("pageCount", 1)
            )
            if page >= page_count:
                return documents
            page += 1

    def find_one_by(
        self,
        collection: str,
        field: str,
        value: str,
        *,
        status: Status = "draft",
    ) -> dict[str, Any] | None:
        """The document whose `field` equals `value`, or None.

        Defaults to the draft version: in Strapi 5 every document has one
        (published or not), so this finds documents that were never published.
        Raises if several match, which a uid field should never allow.
        """
        matches = self.list_documents(
            collection,
            status=status,
            filters={f"filters[{field}][$eq]": value},
        )
        if len(matches) > 1:
            raise StrapiError(
                f"{len(matches)} {collection} documents have {field}={value!r}, expected at most 1"
            )
        return matches[0] if matches else None

    # ----------------------------------------------------------------- writes

    def create_document(
        self, collection: str, data: dict[str, Any], *, status: Status
    ) -> dict[str, Any]:
        """Create a document; `status="published"` makes it live immediately."""
        body = self._request(
            "POST",
            self._collection_path(collection),
            params={"status": status},
            json={"data": data},
        )
        return body.get("data") or {}

    def update_document(
        self,
        collection: str,
        document_id: str,
        data: dict[str, Any],
        *,
        status: Status,
    ) -> dict[str, Any]:
        """Update a document by documentId; `status="published"` publishes it."""
        if not _DOCUMENT_ID_RE.match(document_id):
            raise StrapiError(f"Invalid Strapi documentId: {document_id!r}")
        body = self._request(
            "PUT",
            f"{self._collection_path(collection)}/{document_id}",
            params={"status": status},
            json={"data": data},
        )
        return body.get("data") or {}

    def _collection_path(self, collection: str) -> str:
        if not _COLLECTION_RE.match(collection):
            raise StrapiError(f"Invalid Strapi collection name: {collection!r}")
        return f"/api/{collection}"

    def _get_session(self) -> requests.Session:
        if self._session is None:
            session = requests.Session()
            session.headers.update(
                {
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/json",
                }
            )
            retry = Retry(
                total=3,
                backoff_factor=1,
                status_forcelist=(502, 503, 504),
                allowed_methods=frozenset({"GET"}),
            )
            session.mount("https://", HTTPAdapter(max_retries=retry))
            session.mount("http://", HTTPAdapter(max_retries=retry))
            self._session = session
        return self._session

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        url = f"{self.url.rstrip('/')}{path}"
        try:
            response = self._get_session().request(
                method, url, timeout=self.timeout_seconds, **kwargs
            )
        except requests.RequestException as err:
            raise StrapiError(f"{method} {url} failed: {err.__class__.__name__}") from err

        if not response.ok:
            raise StrapiError(
                f"{method} {url} -> HTTP {response.status_code}: {_error_message(response)}"
            )
        try:
            return response.json()
        except ValueError as err:
            raise StrapiError(f"{method} {url} returned a non-JSON body") from err


def _error_message(response: requests.Response) -> str:
    """Strapi's `{"error": {"name", "message"}}`, else the start of the body."""
    try:
        error = response.json().get("error") or {}
        if error:
            return f"{error.get('name', 'Error')}: {error.get('message', '')}"
    except ValueError:
        pass
    return response.text[:200]
