"""Content Studio HTTP route tests (content/routes.py) against in-memory
DynamoDB + SSM fakes (tests/fake_content.py)."""
import json
import logging
import uuid
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from content import access, models, routes, secrets, storage
from tests.fake_content import FakeContentTable, FakeSSM

ALICE = "11111111-aaaa-4aaa-8aaa-111111111111"
BOB = "22222222-bbbb-4bbb-8bbb-222222222222"
ADMIN = "33333333-cccc-4ccc-8ccc-333333333333"
OUTSIDER = "44444444-dddd-4ddd-8ddd-444444444444"
TOKEN = "EAAGsupersecretTOKENvalue1234567890"


class FakeMainTable:
    """Low-level client stand-in for the main table membership GetItem."""

    def __init__(self, members):
        self.members = set(members)
        self.calls = []
        self.error = None

    def get_item(self, TableName, Key):
        self.calls.append({"TableName": TableName, "Key": Key})
        if self.error:
            raise self.error
        sub = Key["PK"]["S"][len("USER#"):]
        if Key["SK"]["S"] == "MEMBERSHIP#Content" and sub in self.members:
            return {"Item": {"PK": Key["PK"], "SK": Key["SK"], "groupName": {"S": "Content"}}}
        return {}


@pytest.fixture
def env(monkeypatch):
    table = FakeContentTable()
    ssm = FakeSSM()
    main = FakeMainTable({ALICE, BOB})
    monkeypatch.setattr(storage, "_tbl", lambda: table)
    monkeypatch.setattr(secrets, "_client", lambda: ssm)
    monkeypatch.setattr(access, "_client", lambda: main)
    monkeypatch.setattr(access, "MAIN_TABLE", "fus-main")
    return type("Env", (), {"table": table, "ssm": ssm, "main": main})


def _event(method, path, sub=ALICE, groups=None, body=None, qs=None, pathParams=None):
    claims = {}
    if sub:
        claims["sub"] = sub
    if groups is not None:
        claims["cognito:groups"] = groups
    return {
        "rawPath": path,
        "requestContext": {"http": {"method": method, "path": path}, "authorizer": {"jwt": {"claims": claims}}},
        "body": json.dumps(body) if body is not None else None,
        "queryStringParameters": qs,
        "pathParameters": pathParams,
    }


def call(method, path, **kw):
    resp = routes.handler(_event(method, path, **kw), None)
    return resp["statusCode"], json.loads(resp["body"]), resp


def asAdmin(method, path, **kw):
    return call(method, path, sub=ADMIN, groups="[admin]", **kw)


def _create(sub=ALICE, handle="alice.ig", **extra):
    status, body, _ = call("POST", "/content/accounts", sub=sub, body={"handle": handle, **extra})
    assert status == 201, body
    return body["account"]


def _seedChild(env, owner, kind, accountId, status, childId=None):
    childId = childId or str(uuid.uuid4())
    prefix = {"IDEA": "IDEA#", "DRAFT": "DRAFT#"}[kind]
    item = {
        "PK": f"OWNER#{owner}", "SK": f"{prefix}{childId}", "entityType": kind,
        "ownerSub": owner, "accountId": accountId, "status": status,
        "createdAt": "2026-12-01T00:00:00Z",
        ("ideaId" if kind == "IDEA" else "draftId"): childId,
    }
    env.table.items[(item["PK"], item["SK"])] = item
    return childId


ALL_ROUTES = [
    ("GET", "/content/accounts"),
    ("POST", "/content/accounts"),
    ("GET", f"/content/accounts/{uuid.uuid4()}"),
    ("PUT", f"/content/accounts/{uuid.uuid4()}"),
    ("DELETE", f"/content/accounts/{uuid.uuid4()}"),
    ("PUT", f"/content/accounts/{uuid.uuid4()}/token"),
    ("POST", "/content/admin/import-social"),
    ("GET", "/content/ideas"),
    ("GET", f"/content/ideas/{uuid.uuid4()}"),
    ("GET", "/content/drafts"),
    ("GET", f"/content/drafts/{uuid.uuid4()}"),
]


# --- access gate -----------------------------------------------------------------


@pytest.mark.parametrize("method,path", ALL_ROUTES)
def test_non_member_gets_403_everywhere(env, method, path):
    status, body, _ = call(method, path, sub=OUTSIDER, body={"handle": "x", "accessToken": TOKEN})
    assert status == 403
    assert env.table.writes == [] and env.ssm.calls == []


@pytest.mark.parametrize("method,path", ALL_ROUTES)
def test_membership_lookup_error_fails_closed(env, method, path):
    env.main.error = RuntimeError("throttled")
    status, _, _ = call(method, path, sub=ALICE, body={"handle": "x"})
    assert status == 403


def test_membership_is_single_getitem_on_main_table(env):
    call("GET", "/content/accounts", sub=ALICE)
    assert env.main.calls == [{
        "TableName": "fus-main",
        "Key": {"PK": {"S": f"USER#{ALICE}"}, "SK": {"S": "MEMBERSHIP#Content"}},
    }]


def test_admin_skips_membership_lookup(env):
    status, _, _ = asAdmin("GET", "/content/accounts")
    assert status == 200 and env.main.calls == []


@pytest.mark.parametrize("groups", [["admin"], '["admin"]', "[admin manager]", "admin"])
def test_admin_group_claim_shapes(env, groups):
    status, _, _ = call("GET", "/content/accounts", sub=OUTSIDER, groups=groups)
    assert status == 200


def test_missing_claims_401(env):
    status, _, _ = call("GET", "/content/accounts", sub=None)
    assert status == 401


def test_me(env):
    assert call("GET", "/content/me", sub=OUTSIDER)[:2] == (200, {"canAccess": False, "isAdmin": False})
    assert call("GET", "/content/me", sub=ALICE)[:2] == (200, {"canAccess": True, "isAdmin": False})
    assert asAdmin("GET", "/content/me")[:2] == (200, {"canAccess": True, "isAdmin": True})


def test_import_is_admin_only(env):
    status, _, _ = call("POST", "/content/admin/import-social", sub=ALICE)
    assert status == 403
    assert env.ssm.calls == []


def test_unknown_route_404(env):
    assert call("GET", "/content/nope")[0] == 404


# --- create / read / update ------------------------------------------------------


def test_create_defaults_and_owner_from_jwt(env):
    acc = _create(handle="@Alice.IG", ownerSub=BOB, accountId="forged", source="social-import", hasToken=True)
    assert acc["ownerSub"] == ALICE
    assert acc["handle"] == "alice.ig"
    assert acc["accountId"] != "forged" and uuid.UUID(acc["accountId"]).version == 4
    assert acc["source"] == "manual"
    assert acc["autoPublish"] is False
    assert acc["hasToken"] is False
    assert acc["schedule"] == models.DEFAULT_SCHEDULE
    assert acc["styleProfile"] == {"notes": "", "referencePostUrls": []}
    stored = env.table.items[(f"OWNER#{ALICE}", f"ACCOUNT#{acc['accountId']}")]
    assert stored["entityType"] == "ACCOUNT" and stored["ownerSub"] == ALICE
    assert "PK" not in acc and "SK" not in acc and "entityType" not in acc


def test_create_duplicate_handle_409(env):
    _create(handle="dup")
    status, _, _ = call("POST", "/content/accounts", body={"handle": "@DUP"})
    assert status == 409
    # another owner may use the same handle
    _create(sub=BOB, handle="dup")


@pytest.mark.parametrize("body", [
    {"handle": "bad handle"},
    {},
    {"handle": "ok", "styleProfile": {"referencePostUrls": ["http://insecure.example"]}},
    {"handle": "ok", "schedule": {**models.DEFAULT_SCHEDULE, "timezone": "Not/AZone"}},
    {"handle": "ok", "schedule": {**models.DEFAULT_SCHEDULE, "reels": {"days": ["XYZ"], "windows": []}}},
    {"handle": "ok", "schedule": {**models.DEFAULT_SCHEDULE, "reels": {"days": ["MON"], "windows": ["9-10"]}}},
    {"handle": "ok", "igUserId": "abc"},
])
def test_create_validation_400(env, body):
    status, resp, _ = call("POST", "/content/accounts", body=body)
    assert status == 400 and resp["errors"]
    assert env.table.writes == []


def test_invalid_json_400(env):
    ev = _event("POST", "/content/accounts")
    ev["body"] = "{not json"
    assert routes.handler(ev, None)["statusCode"] == 400


def test_get_and_list_own(env):
    a = _create()
    _create(sub=BOB, handle="bob.ig")
    status, body, _ = call("GET", f"/content/accounts/{a['accountId']}")
    assert status == 200 and body["account"]["accountId"] == a["accountId"]
    status, body, _ = call("GET", "/content/accounts")
    assert [x["handle"] for x in body["accounts"]] == ["alice.ig"]


def test_update_and_clear_optional_fields(env):
    a = _create(displayName="Alice", driveFolderId="abc_123")
    sched = models.defaultSchedule()
    sched["reels"]["days"] = ["MON"]
    status, body, _ = call("PUT", f"/content/accounts/{a['accountId']}", body={
        "displayName": "", "autoPublish": True, "schedule": sched, "ownerSub": BOB, "source": "social-import",
    })
    assert status == 200
    acc = body["account"]
    assert "displayName" not in acc
    assert acc["autoPublish"] is True and acc["schedule"]["reels"]["days"] == ["MON"]
    assert acc["ownerSub"] == ALICE and acc["source"] == "manual"
    assert acc["driveFolderId"] == "abc_123"
    assert (f"OWNER#{BOB}", f"ACCOUNT#{a['accountId']}") not in env.table.items


def test_update_validation_400(env):
    a = _create()
    status, _, _ = call("PUT", f"/content/accounts/{a['accountId']}", body={"schedule": {"timezone": "UTC"}})
    assert status == 400


def test_writes_contain_no_floats(env):
    """Every write went through FakeContentTable's float check (boto3 parity);
    also assert the stored numeric types explicitly."""
    a = _create()
    stored = env.table.items[(f"OWNER#{ALICE}", f"ACCOUNT#{a['accountId']}")]
    assert isinstance(stored["schedule"]["carousels"]["perWeek"], int)
    assert storage.toDynamo({"x": 1.5, "y": [2.25], "b": True}) == {"x": Decimal("1.5"), "y": [Decimal("2.25")], "b": True}
    assert isinstance(storage.toDynamo(1.5), Decimal)


# --- cross-user isolation --------------------------------------------------------


def test_user_cannot_touch_another_users_account(env):
    b = _create(sub=BOB, handle="bob.ig")
    path = f"/content/accounts/{b['accountId']}"
    for qs in (None, {"ownerSub": BOB}, {"all": "true"}, {"ownerSub": BOB, "all": "true", "force": "true"}):
        assert call("GET", path, qs=qs)[0] == 404
        assert call("PUT", path, qs=qs, body={"displayName": "pwned"})[0] == 404
        assert call("DELETE", path, qs=qs)[0] == 404
        assert call("PUT", path + "/token", qs=qs, body={"accessToken": TOKEN})[0] == 404
    stored = env.table.items[(f"OWNER#{BOB}", f"ACCOUNT#{b['accountId']}")]
    assert "displayName" not in stored
    assert not any(c[0] == "put_parameter" for c in env.ssm.calls)


def test_user_lists_ignore_ownerSub_and_all(env):
    a = _create()
    b = _create(sub=BOB, handle="bob.ig")
    _seedChild(env, BOB, "IDEA", b["accountId"], "idea")
    _seedChild(env, BOB, "DRAFT", b["accountId"], "pending_approval")
    for qs in ({"ownerSub": BOB}, {"all": "true"}, {"all": "true", "accountId": b["accountId"]}):
        _, body, _ = call("GET", "/content/accounts", qs=qs)
        assert [x["accountId"] for x in body["accounts"]] == [a["accountId"]]
        assert call("GET", "/content/ideas", qs=qs)[1] == {"ideas": []}
        assert call("GET", "/content/drafts", qs=qs)[1] == {"drafts": []}
    # the GSI is never used for non-admins
    assert all(q["IndexName"] is None for q in env.table.queries)


def test_user_cannot_get_another_users_idea_or_draft(env):
    b = _create(sub=BOB, handle="bob.ig")
    ideaId = _seedChild(env, BOB, "IDEA", b["accountId"], "idea")
    draftId = _seedChild(env, BOB, "DRAFT", b["accountId"], "idea")
    for qs in (None, {"ownerSub": BOB}, {"all": "true"}):
        assert call("GET", f"/content/ideas/{ideaId}", qs=qs)[0] == 404
        assert call("GET", f"/content/drafts/{draftId}", qs=qs)[0] == 404
    assert call("GET", f"/content/ideas/{ideaId}", sub=BOB)[0] == 200
    assert call("GET", f"/content/drafts/{draftId}", sub=BOB)[0] == 200


def test_idea_id_does_not_resolve_as_draft(env):
    a = _create()
    ideaId = _seedChild(env, ALICE, "IDEA", a["accountId"], "idea")
    assert call("GET", f"/content/drafts/{ideaId}")[0] == 404
    assert call("GET", "/content/ideas/not-a-uuid")[0] == 404


# --- admin -----------------------------------------------------------------------


def test_admin_lists_all_via_gsi(env):
    a = _create()
    b = _create(sub=BOB, handle="bob.ig")
    _seedChild(env, BOB, "IDEA", b["accountId"], "idea")
    _seedChild(env, ALICE, "IDEA", a["accountId"], "idea")
    _, body, _ = asAdmin("GET", "/content/accounts", qs={"all": "true"})
    assert {x["accountId"] for x in body["accounts"]} == {a["accountId"], b["accountId"]}
    _, body, _ = asAdmin("GET", "/content/ideas", qs={"all": "true"})
    assert len(body["ideas"]) == 2
    _, body, _ = asAdmin("GET", "/content/ideas", qs={"all": "true", "accountId": b["accountId"]})
    assert [i["accountId"] for i in body["ideas"]] == [b["accountId"]]
    assert any(q["IndexName"] == "byEntity" for q in env.table.queries)
    _, body, _ = asAdmin("GET", "/content/accounts", qs={"ownerSub": BOB})
    assert [x["accountId"] for x in body["accounts"]] == [b["accountId"]]


def test_admin_reads_and_modifies_any_account(env):
    b = _create(sub=BOB, handle="bob.ig")
    path = f"/content/accounts/{b['accountId']}"
    status, body, _ = asAdmin("GET", path)  # byId GSI lookup, no ownerSub needed
    assert status == 200 and body["account"]["ownerSub"] == BOB
    status, body, _ = asAdmin("PUT", path, body={"displayName": "Managed"})
    assert status == 200 and body["account"]["ownerSub"] == BOB
    assert env.table.items[(f"OWNER#{BOB}", f"ACCOUNT#{b['accountId']}")]["displayName"] == "Managed"
    status, body, _ = asAdmin("PUT", path + "/token", qs={"ownerSub": BOB}, body={"accessToken": TOKEN})
    assert status == 200
    assert f"/funkedupshift/content/{BOB}/{b['accountId']}/access-token" in env.ssm.params
    status, _, _ = asAdmin("DELETE", path)
    assert status == 200
    assert (f"OWNER#{BOB}", f"ACCOUNT#{b['accountId']}") not in env.table.items


def test_admin_gets_any_idea(env):
    b = _create(sub=BOB, handle="bob.ig")
    ideaId = _seedChild(env, BOB, "IDEA", b["accountId"], "idea")
    status, body, _ = asAdmin("GET", f"/content/ideas/{ideaId}")
    assert status == 200 and body["idea"]["ownerSub"] == BOB and "PK" not in body["idea"]


# --- tokens ----------------------------------------------------------------------


def test_set_token_writes_securestring_and_never_leaks(env, caplog):
    caplog.set_level(logging.DEBUG)
    a = _create()
    status, body, resp = call("PUT", f"/content/accounts/{a['accountId']}/token", body={"accessToken": TOKEN})
    assert status == 200 and body == {"hasToken": True}
    name = f"/funkedupshift/content/{ALICE}/{a['accountId']}/access-token"
    assert env.ssm.params[name] == {"Type": "SecureString", "Value": TOKEN}
    put = [c for c in env.ssm.calls if c[0] == "put_parameter"][0][1]
    assert put["Type"] == "SecureString" and put["Overwrite"] is True and put["KeyId"] == "alias/aws/ssm"
    assert TOKEN not in resp["body"]

    status, body, resp = call("GET", f"/content/accounts/{a['accountId']}")
    assert body["account"]["hasToken"] is True
    assert TOKEN not in resp["body"] and "ENCRYPTED-BLOB" not in resp["body"]
    assert not any(k.lower().endswith("token") and k != "hasToken" for k in body["account"])
    _, body, resp = call("GET", "/content/accounts")
    assert body["accounts"][0]["hasToken"] is True and TOKEN not in resp["body"]

    # hasToken never decrypts; nothing ever logged the value or stored it in DDB
    assert all(c[1].get("WithDecryption") is False for c in env.ssm.calls if c[0] == "get_parameter")
    assert TOKEN not in caplog.text
    assert TOKEN not in json.dumps([w for w in env.table.writes], default=str)


def test_set_token_failure_logs_no_token(env, caplog):
    caplog.set_level(logging.DEBUG)
    a = _create()
    from botocore.exceptions import ClientError
    env.ssm.failPut = ClientError({"Error": {"Code": "ValidationException", "Message": f"bad value {TOKEN}"}}, "PutParameter")
    status, body, resp = call("PUT", f"/content/accounts/{a['accountId']}/token", body={"accessToken": TOKEN})
    assert status == 502
    assert TOKEN not in caplog.text and TOKEN not in resp["body"]


def test_set_token_validation(env):
    a = _create()
    assert call("PUT", f"/content/accounts/{a['accountId']}/token", body={})[0] == 400
    assert call("PUT", f"/content/accounts/{a['accountId']}/token", body={"accessToken": "a b"})[0] == 400


# --- delete ----------------------------------------------------------------------


@pytest.mark.parametrize("status", sorted(models.NON_TERMINAL_STATUSES))
def test_delete_with_pending_children_409(env, status):
    a = _create()
    _seedChild(env, ALICE, "DRAFT", a["accountId"], status)
    _seedChild(env, ALICE, "IDEA", a["accountId"], "published")
    code, body, _ = call("DELETE", f"/content/accounts/{a['accountId']}")
    assert code == 409 and body["pendingCount"] == 1 and body["pendingDrafts"] == 1
    assert (f"OWNER#{ALICE}", f"ACCOUNT#{a['accountId']}") in env.table.items
    assert not any(c[0] == "delete_parameter" for c in env.ssm.calls)


def test_force_delete_cascades_and_removes_token(env):
    a = _create()
    other = _create(handle="other.ig")
    call("PUT", f"/content/accounts/{a['accountId']}/token", body={"accessToken": TOKEN})
    _seedChild(env, ALICE, "IDEA", a["accountId"], "idea")
    _seedChild(env, ALICE, "DRAFT", a["accountId"], "scheduled")
    keep = _seedChild(env, ALICE, "IDEA", other["accountId"], "idea")
    code, body, _ = call("DELETE", f"/content/accounts/{a['accountId']}", qs={"force": "true"})
    assert code == 200 and body["deletedIdeas"] == 1 and body["deletedDrafts"] == 1
    remaining = {sk for (_, sk) in env.table.items}
    assert remaining == {f"ACCOUNT#{other['accountId']}", f"IDEA#{keep}"}
    assert f"/funkedupshift/content/{ALICE}/{a['accountId']}/access-token" not in env.ssm.params


def test_delete_terminal_only_cascades_without_force(env):
    a = _create()
    for s in ("published", "rejected", "failed"):
        _seedChild(env, ALICE, "DRAFT", a["accountId"], s)
    code, body, _ = call("DELETE", f"/content/accounts/{a['accountId']}")
    assert code == 200 and body["deletedDrafts"] == 3
    assert env.table.items == {}


def test_delete_without_token_ignores_parameter_not_found(env):
    a = _create()
    assert call("DELETE", f"/content/accounts/{a['accountId']}")[0] == 200
    assert ("delete_parameter", {"Name": f"/funkedupshift/content/{ALICE}/{a['accountId']}/access-token"}) in env.ssm.calls


# --- admin import ----------------------------------------------------------------


def _seedSocial(env):
    p = env.ssm.params
    p["/funkedupshift/social/instagram/funkedupshift/ig-user-id"] = {"Type": "String", "Value": "17841400000000001"}
    p["/funkedupshift/social/instagram/funkedupshift/access-token"] = {"Type": "SecureString", "Value": "SOCIALSECRET"}
    p["/funkedupshift/social/instagram/second/ig-user-id"] = {"Type": "String", "Value": "17841400000000002"}
    p["/funkedupshift/social/instagram/second/handle"] = {"Type": "String", "Value": "@Second.Brand"}
    p["/funkedupshift/social/instagram/second/access-token"] = {"Type": "SecureString", "Value": "SOCIALSECRET"}
    p["/funkedupshift/social/instagram/app-id"] = {"Type": "String", "Value": "999"}
    p["/funkedupshift/social/instagram/user-token"] = {"Type": "SecureString", "Value": "SOCIALSECRET"}
    p["/funkedupshift/social/bluesky/x/handle"] = {"Type": "String", "Value": "x.bsky.social"}


def test_import_social_creates_then_is_idempotent(env, caplog):
    caplog.set_level(logging.DEBUG)
    _seedSocial(env)
    status, body, resp = asAdmin("POST", "/content/admin/import-social")
    assert status == 200 and len(body["created"]) == 2 and body["updated"] == [] and body["skipped"] == []
    assert "SOCIALSECRET" not in resp["body"] and "SOCIALSECRET" not in caplog.text

    _, listed, _ = asAdmin("GET", "/content/accounts")
    accs = {a["handle"]: a for a in listed["accounts"]}
    assert set(accs) == {"funkedupshift", "second.brand"}
    for a in accs.values():
        assert a["ownerSub"] == ADMIN and a["source"] == "social-import" and a["autoPublish"] is False
    assert accs["funkedupshift"]["socialAccountRef"] == "/funkedupshift/social/instagram/funkedupshift"
    assert accs["second.brand"]["igUserId"] == "17841400000000002"

    status, body, _ = asAdmin("POST", "/content/admin/import-social")
    assert status == 200 and body["created"] == [] and body["updated"] == []
    assert len([k for k in env.table.items if k[1].startswith("ACCOUNT#")]) == 2

    # changed upstream id -> update, still no duplicate
    env.ssm.params["/funkedupshift/social/instagram/second/ig-user-id"]["Value"] = "17841400000000099"
    _, body, _ = asAdmin("POST", "/content/admin/import-social")
    assert len(body["updated"]) == 1 and body["created"] == []

    # never decrypts, never reads SecureStrings, never copies a token
    for name, kw in env.ssm.calls:
        assert kw.get("WithDecryption") in (None, False)
        if name == "get_parameters_by_path":
            assert kw["Path"] == "/funkedupshift/social/instagram"
            assert kw["ParameterFilters"] == [{"Key": "Type", "Option": "Equals", "Values": ["String"]}]
    assert not any(c[0] == "put_parameter" for c in env.ssm.calls)
    assert "SOCIALSECRET" not in json.dumps(env.table.writes, default=str)


def test_import_skips_secure_strings_even_if_filter_ignored(env, monkeypatch):
    page = {"Parameters": [
        {"Name": "/funkedupshift/social/instagram/acct/handle", "Type": "SecureString", "Value": "leak"},
        {"Name": "/funkedupshift/social/instagram/acct/ig-user-id", "Type": "String", "Value": "123"},
    ]}
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [page]
    monkeypatch.setattr(secrets, "_client", lambda: client)
    assert secrets.listSocialInstagramAccounts() == [{"socialAccountId": "acct", "handle": "", "igUserId": "123"}]


def test_import_skips_invalid_handle(env):
    env.ssm.params["/funkedupshift/social/instagram/Bad Slug!/ig-user-id"] = {"Type": "String", "Value": "1"}
    _, body, _ = asAdmin("POST", "/content/admin/import-social")
    assert body["created"] == [] and len(body["skipped"]) == 1


# --- errors ----------------------------------------------------------------------


def test_internal_error_is_500_without_event_in_log(env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    def boom(*a, **k):
        raise RuntimeError("ddb down")

    monkeypatch.setattr(storage, "queryOwner", boom)
    status, body, _ = call("POST", "/content/accounts", body={"handle": "x", "note": TOKEN})
    assert status == 500 and body == {"error": "internal error"}
    assert TOKEN not in caplog.text
