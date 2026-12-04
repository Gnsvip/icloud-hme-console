from unittest.mock import Mock

import pytest
from flask import Flask

from services import mail_service


OWNER = {"id": "owner", "name": "owner@example.test", "icloud_email": "owner@icloud.com", "app_password": "synthetic"}
OTHER = {"id": "other", "icloud_email": "other@icloud.com", "app_password": "synthetic"}


@pytest.fixture
def rig(monkeypatch):
    manager = Mock()
    manager.list_accounts.return_value = [OTHER, OWNER]
    manager.get_account.side_effect = lambda key: {"owner": OWNER, "other": OTHER}.get(key)
    manager.check_alias_mail.return_value = []
    monkeypatch.setattr(mail_service, "_account_mgr", manager)
    monkeypatch.setattr(mail_service, "_find_alias_account_id", Mock(return_value="owner"))
    monkeypatch.setattr(mail_service, "_run_imap_with_timeout", lambda fn, **kwargs: fn())
    monkeypatch.setattr(mail_service, "_fetch_missing_bodies", lambda _, rows, **kwargs: rows)
    monkeypatch.setattr(mail_service, "_sync_inventory_from_messages", Mock())
    monkeypatch.setattr(mail_service, "load_forward_configs", lambda **kwargs: [])
    return manager


def search(query=""):
    with Flask(__name__).test_request_context("/api/inbox/search?alias=alias%2Btag@icloud.com" + query):
        result = mail_service.api_search_inboxes()
        return (result[0].get_json(), result[1]) if isinstance(result, tuple) else (result.get_json(), 200)


@pytest.mark.parametrize("query", ["", "&account_id=owner"])
def test_empty_owner_inbox_never_queries_unrelated_accounts(rig, query):
    data, status = search(query)
    assert status == 200 and data["ok"] is True and data["count"] == 0
    assert data["account_id"] == "owner" and data["error"] == ""
    rig.check_alias_mail.assert_called_once_with("owner", "alias@icloud.com", limit=20, days=30, force=True)


def test_owner_imap_failure_is_not_reported_as_empty_mail_or_other_account(rig):
    rig.check_alias_mail.side_effect = RuntimeError("owner IMAP authentication failed")
    data, _ = search("&account_id=owner")
    assert data["ok"] is False and "未完成" in data["error"]
    assert "没有找到" not in data["error"] and "other@icloud.com" not in data["error"]
    assert rig.check_alias_mail.call_count == 1


@pytest.mark.parametrize("account,status", [("other", 409), ("missing", 404)])
def test_mismatched_or_missing_selected_account_never_falls_back(rig, account, status):
    data, code = search("&account_id=" + account)
    assert code == status and data["ok"] is False
    rig.check_alias_mail.assert_not_called()


def test_unknown_alias_still_respects_explicit_selection(rig, monkeypatch):
    monkeypatch.setattr(mail_service, "_find_alias_account_id", Mock(return_value=""))
    data, _ = search("&account_id=owner")
    assert data["ok"] is True
    assert [call.args[0] for call in rig.check_alias_mail.call_args_list] == ["owner"]


def test_messages_keep_selected_owner_and_plus_tag_lookup(rig):
    rig.check_alias_mail.return_value = [{"id": "7", "to": "alias+tag@icloud.com", "subject": "synthetic"}]
    data, _ = search("&account_id=owner")
    assert data["account_id"] == "owner" and data["emails"][0]["account_id"] == "owner"
    assert data["alias"] == "alias+tag@icloud.com" and data["lookup_alias"] == "alias@icloud.com"


def test_alias_resolution_can_disable_single_active_account_guess(monkeypatch):
    import app_core
    monkeypatch.setattr(app_core, "_inventory", Mock(list_items=Mock(return_value=([], {}))))
    monkeypatch.setattr(app_core, "_read_alias_cache", lambda: {"aliases": []})
    monkeypatch.setattr(app_core, "_read_local_email_rows", lambda: [])
    monkeypatch.setattr(app_core, "_account_mgr", Mock(list_accounts=Mock(return_value=[{**OWNER, "status": "active"}])))
    assert app_core._find_alias_account_id("unknown@icloud.com", allow_fallback=False) == ""
    assert app_core._find_alias_account_id("unknown@icloud.com") == "owner"
