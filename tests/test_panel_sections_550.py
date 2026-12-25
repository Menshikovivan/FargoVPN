"""Settings parsing, conditional sections and chat history without a live panel."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from starlette.datastructures import FormData

from services import panel_messages, panel_settings_fields as fields, panel_settings_view as view


def test_both_forms_use_the_same_panel_api_base():
    for required in (True, False):
        assert fields.xui_urls("https://example.test/a/PANEL/", required=required) == (
            "https://example.test/a/PANEL", "https://example.test/a/",
        )
        with pytest.raises(HTTPException) as exc:
            fields.xui_urls("https://name:pw@example.test/a/", required=required)
        assert exc.value.status_code == 400
    assert fields.xui_urls("", required=False) == ("", "")
    with pytest.raises(HTTPException):
        fields.xui_urls("", required=True)


def test_reminders_keep_zero_and_sort_while_admin_ids_are_positive():
    assert fields.reminder_days("0,1 7;3; 7") == [7, 3, 1, 0]
    assert fields.admin_ids("5, 3;5") == [3, 5]
    for parse, value in [(fields.admin_ids, "0"), (fields.reminder_days, "366"),
                         (fields.reminder_days, "0,broken"), (fields.reminder_days, "")]:
        with pytest.raises(HTTPException) as exc:
            parse(value)
        assert exc.value.status_code == 400


def test_managed_inbounds_keep_last_selection_when_source_unavailable():
    current = [4, 2, 4]
    marker = [("xui_inbound_selection_present", "1"), ("xui_inbound_count", "3")]
    assert fields.managed_inbounds(FormData(marker), current) == [2, 4]
    ready = marker + [("xui_inbound_form_loaded", "1")]
    with pytest.raises(HTTPException):
        fields.managed_inbounds(FormData(ready), current)
    selected = FormData(ready + [("xui_inbound_ids", v) for v in ("3", "1", "3")])
    assert fields.managed_inbounds(selected, current) == [1, 3]
    assert current == [4, 2, 4]


def test_hidden_release_fields_keep_saved_defaults_without_showing_token():
    config = SimpleNamespace(GITHUB_REPOSITORY_OWNER="owner", GITHUB_API_TOKEN="hidden-test-token")
    form = {"github_repository_owner": "replacement"}
    assert fields.release_fields(form.get, config, editable=False)["GITHUB_REPOSITORY_OWNER"] == "owner"
    assert fields.release_fields(form.get, config, editable=True)["GITHUB_REPOSITORY_OWNER"] == "replacement"
    for editable in (True, False):
        section = view.updates(
            config, editable=editable, role_label="role", publisher_username="test",
            version="example", url="/prefix/updates",
        )
        assert ('name="github_api_token"' in section) == editable
        assert 'href="/prefix/updates"' in section and config.GITHUB_API_TOKEN not in section


def test_inbound_text_and_password_are_safe_in_the_form():
    config = SimpleNamespace(XUI_PASSWORD="hidden-test-value")
    status = {"ok": True, "items": [{"id": 5, "remark": "<sample>", "protocol": "<x>"}], "selected": [5]}
    markup = view.xui_fields(config, status, public_url="https://example.test/a", save_url="/prefix/settings/xui")
    assert "&lt;sample&gt;" in markup and "&lt;x&gt;" in markup
    assert 'name="xui_inbound_ids" value="5" checked' in markup
    assert '/prefix/settings/xui' in markup
    assert config.XUI_PASSWORD not in markup


def test_chat_navigation_retains_search_and_selected_user():
    links = panel_messages.MessageLinks(13, "out", "service", "a & b?", 50)
    assert parse_qs(urlsplit(links.url(3, direction="in")).query) == {
        "tg_id": ["13"], "direction": ["in"], "message_kind": ["service"],
        "q": ["a & b?"], "page_no": ["3"], "per_page": ["50"],
    }
    assert links.pagination(1, 1) == []
    assert len(links.pagination(2, 3)) == 2
    directions, kinds = links.filters()
    assert len(directions) == 4 and len(kinds) == 3
    assert all("q=a+%26+b%3F" in link for link in directions + kinds)


def test_failed_message_retains_controlled_markup_and_escapes_text():
    event = dict(id=45, text="<body>", delivery_error="<reason>", delivery_status="failed",
                 direction="out", message_kind="message")
    row = panel_messages.event_row(event, user_link_html="<a>demo</a>", timestamp="now", media_html="<img>")
    assert '&lt;body&gt;' in row and '&lt;reason&gt;' in row
    assert 'class="chat-message out message failed"' in row
    assert "<img>" in row and "<a>demo</a>" in row
