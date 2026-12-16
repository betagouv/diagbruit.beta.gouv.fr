"""StrapiResource: request shape, pagination and error handling, without network."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from dagster_project.defs.resources.strapi import StrapiError, StrapiResource

TOKEN = "secret-token"


def _response(status=200, body=None, text=""):
    response = MagicMock(spec=requests.Response)
    response.status_code = status
    response.ok = status < 400
    response.text = text
    if body is None:
        response.json.side_effect = ValueError("no json")
    else:
        response.json.return_value = body
    return response


def _page(data, page, page_count):
    return {"data": data, "meta": {"pagination": {"page": page, "pageCount": page_count}}}


@pytest.fixture
def strapi():
    return StrapiResource(url="https://cms.example.fr/", token=TOKEN)


@pytest.fixture
def request_mock():
    with patch.object(requests.Session, "request") as mock:
        yield mock


def test_list_documents_reads_every_page(strapi, request_mock):
    request_mock.side_effect = [
        _response(body=_page([{"documentId": "a"}], 1, 2)),
        _response(body=_page([{"documentId": "b"}], 2, 2)),
    ]

    docs = strapi.list_documents("noisezone-alerts", status="published", fields=["alert_slug"])

    assert [d["documentId"] for d in docs] == ["a", "b"]
    first_call = request_mock.call_args_list[0]
    assert first_call.args == ("GET", "https://cms.example.fr/api/noisezone-alerts")
    params = first_call.kwargs["params"]
    assert params["status"] == "published"
    assert params["fields[0]"] == "alert_slug"
    assert params["pagination[pageSize]"] == 100
    assert [c.kwargs["params"]["pagination[page]"] for c in request_mock.call_args_list] == [1, 2]
    # Every page uses the same stable sort, or documents may be skipped/duplicated.
    assert [c.kwargs["params"]["sort"] for c in request_mock.call_args_list] == [
        "documentId:asc",
        "documentId:asc",
    ]


def test_page_size_is_capped_to_strapi_max_limit(request_mock):
    request_mock.return_value = _response(body=_page([], 1, 1))
    StrapiResource(url="https://cms.example.fr", token=TOKEN, page_size=500).list_documents(
        "noisezone-alerts"
    )
    assert request_mock.call_args.kwargs["params"]["pagination[pageSize]"] == 100


def test_token_is_sent_as_bearer(strapi, request_mock):
    request_mock.return_value = _response(body=_page([], 1, 1))
    strapi.list_documents("noisezone-alerts")
    assert strapi._get_session().headers["Authorization"] == f"Bearer {TOKEN}"


def test_find_one_by_filters_on_draft_by_default(strapi, request_mock):
    request_mock.return_value = _response(body=_page([{"documentId": "abc"}], 1, 1))

    doc = strapi.find_one_by("noisezone-alerts", "alert_slug", "zone-calme")

    assert doc == {"documentId": "abc"}
    params = request_mock.call_args.kwargs["params"]
    assert params["filters[alert_slug][$eq]"] == "zone-calme"
    assert params["status"] == "draft"


def test_find_one_by_returns_none_when_absent(strapi, request_mock):
    request_mock.return_value = _response(body=_page([], 1, 1))
    assert strapi.find_one_by("noisezone-alerts", "alert_slug", "missing") is None


def test_find_one_by_rejects_duplicates(strapi, request_mock):
    request_mock.return_value = _response(body=_page([{}, {}], 1, 1))
    with pytest.raises(StrapiError, match="expected at most 1"):
        strapi.find_one_by("noisezone-alerts", "alert_slug", "dup")


@pytest.mark.parametrize("status", ["draft", "published"])
def test_create_document_sends_explicit_status(strapi, request_mock, status):
    request_mock.return_value = _response(body={"data": {"documentId": "new"}})

    created = strapi.create_document("noisezone-alerts", {"title": "T"}, status=status)

    assert created == {"documentId": "new"}
    call = request_mock.call_args
    assert call.args == ("POST", "https://cms.example.fr/api/noisezone-alerts")
    assert call.kwargs["params"] == {"status": status}
    assert call.kwargs["json"] == {"data": {"title": "T"}}


def test_update_document_targets_document_id(strapi, request_mock):
    request_mock.return_value = _response(body={"data": {"documentId": "abc123"}})

    strapi.update_document("noisezone-alerts", "abc123", {"title": "T"}, status="draft")

    call = request_mock.call_args
    assert call.args == ("PUT", "https://cms.example.fr/api/noisezone-alerts/abc123")
    assert call.kwargs["params"] == {"status": "draft"}


@pytest.mark.parametrize("collection", ["../admin", "noisezone_alerts", "Alerts", ""])
def test_invalid_collection_is_rejected_before_any_request(strapi, request_mock, collection):
    with pytest.raises(StrapiError, match="Invalid Strapi collection"):
        strapi.list_documents(collection)
    request_mock.assert_not_called()


def test_invalid_document_id_is_rejected(strapi, request_mock):
    with pytest.raises(StrapiError, match="Invalid Strapi documentId"):
        strapi.update_document("noisezone-alerts", "../x", {}, status="draft")
    request_mock.assert_not_called()


def test_http_error_reports_strapi_message_without_token(strapi, request_mock):
    request_mock.return_value = _response(
        status=403, body={"error": {"name": "ForbiddenError", "message": "Forbidden"}}
    )
    with pytest.raises(StrapiError) as exc:
        strapi.list_documents("noisezone-alerts")
    assert "HTTP 403" in str(exc.value)
    assert "ForbiddenError: Forbidden" in str(exc.value)
    assert TOKEN not in str(exc.value)


def test_network_error_is_wrapped(strapi, request_mock):
    request_mock.side_effect = requests.ConnectionError("boom")
    with pytest.raises(StrapiError, match="ConnectionError"):
        strapi.list_documents("noisezone-alerts")


def test_non_json_body_is_an_error(strapi, request_mock):
    request_mock.return_value = _response(body=None, text="<html>")
    with pytest.raises(StrapiError, match="non-JSON"):
        strapi.list_documents("noisezone-alerts")
