"""wevideo/routes.py end-to-end over an in-memory Table.

tests/fake_ddb.py fakes the low-level *client* API (typed {"S": ..} items) and
ignores put_item conditions; this module uses the resource Table API and
relies on conditional puts, so it gets a small resource-level fake below. It
runs every write through boto3's real TypeSerializer, so a float sneaking into
an item fails here exactly like it would in production (CLAUDE.md gotcha #3).
"""
import copy
import json
import re
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wevideo import client as wc  # noqa: E402
from wevideo import media, routes, secrets, storage, timeline  # noqa: E402

_ser = TypeSerializer()


def _condFail():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")


class FakeResourceTable:
    def __init__(self):
        self.items = {}

    def _k(self, key):
        return (key["PK"], key["SK"])

    def get_item(self, Key):
        it = self.items.get(self._k(Key))
        return {"Item": copy.deepcopy(it)} if it else {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        for v in Item.values():
            _ser.serialize(v)  # raises TypeError on float, like boto3
        existing = self.items.get(self._k(Item))
        if ConditionExpression == "attribute_not_exists(PK)":
            if existing is not None:
                raise _condFail()
        elif ConditionExpression == "attribute_exists(PK)":
            if existing is None:
                raise _condFail()
        elif ConditionExpression == "attribute_not_exists(copyStartedAt) OR copyStartedAt < :stale":
            if existing is not None and "copyStartedAt" in existing and \
                    not existing["copyStartedAt"] < ExpressionAttributeValues[":stale"]:
                raise _condFail()
        elif ConditionExpression is not None:
            raise NotImplementedError(ConditionExpression)
        self.items[self._k(Item)] = copy.deepcopy(Item)

    def delete_item(self, Key):
        self.items.pop(self._k(Key), None)

    def query(self, KeyConditionExpression, ExpressionAttributeValues, ExclusiveStartKey=None):
        assert KeyConditionExpression == "PK = :pk AND begins_with(SK, :sk)"
        pk, pre = ExpressionAttributeValues[":pk"], ExpressionAttributeValues[":sk"]
        return {"Items": [copy.deepcopy(v) for (p, s), v in sorted(self.items.items())
                          if p == pk and s.startswith(pre)]}


@pytest.fixture
def table():
    t = FakeResourceTable()
    with patch.object(storage, "_tbl", return_value=t):
        yield t


@pytest.fixture
def s3():
    """Stub out every S3 touch point in media.py."""
    state = {"objects": {}, "copies": [], "tagged": []}

    def presignPut(key, ct, expiresIn=0):
        return f"https://bucket.s3.amazonaws.com/{key}?put&ct={ct}"

    def presignGet(key, expiresIn=0, downloadName=None):
        return f"https://bucket.s3.amazonaws.com/{key}?sig=1&exp={expiresIn}"

    def head(key):
        return state["objects"].get(key)

    def delete(key):
        state["objects"].pop(key, None)

    def copy_(url, key, ct, maxBytes=0):
        state["copies"].append((url, key, ct))
        state["objects"][key] = {"size": 10, "contentType": ct}
        return key

    with patch.object(media, "presignPut", side_effect=presignPut), \
            patch.object(media, "presignGet", side_effect=presignGet), \
            patch.object(media, "headObject", side_effect=head), \
            patch.object(media, "deleteObject", side_effect=delete), \
            patch.object(media, "copyUrlToS3", side_effect=copy_), \
            patch.object(media, "markComplete", side_effect=lambda key: state["tagged"].append(key)):
        yield state


@pytest.fixture
def creds():
    with patch.object(secrets, "getCredentials", return_value=("sec", None)):
        yield


def _event(method, path, body=None, sub="user-1", email="a@example.com", claims=None, withClaims=True,
           pathParameters=None):
    if claims is None:
        claims = {"sub": sub, "email": email, "email_verified": "true", "cognito:groups": "[user]"}
        if email is None:
            claims.pop("email")
    return {
        "rawPath": path,
        "requestContext": {"http": {"method": method, "path": path},
                           "authorizer": {"jwt": {"claims": claims}} if withClaims else {}},
        "pathParameters": pathParameters or {},
        "body": json.dumps(body) if body is not None else None,
    }


def _call(*a, **kw):
    resp = routes.handler(_event(*a, **kw), None)
    return resp["statusCode"], json.loads(resp["body"])


def _readyMedia(s3, sub="user-1", ct="video/mp4", name="clip.mp4"):
    code, body = _call("POST", "/wevideo/media/upload-url",
                       {"filename": name, "contentType": ct, "size": 1000}, sub=sub)
    assert code == 201, body
    mid = body["mediaId"]
    key = [k for k in [media.uploadKey(sub, mid, name)]][0]
    s3["objects"][key] = {"size": 1000, "contentType": ct}
    code, body = _call("POST", f"/wevideo/media/{mid}/complete", sub=sub)
    assert code == 200 and body["status"] == "ready", body
    return mid


# --- auth -----------------------------------------------------------------------------

ALL_ROUTES = [
    ("GET", "/wevideo/status"), ("GET", "/wevideo/projects"), ("POST", "/wevideo/projects"),
    ("GET", "/wevideo/projects/p1"), ("PUT", "/wevideo/projects/p1"), ("DELETE", "/wevideo/projects/p1"),
    ("POST", "/wevideo/projects/p1/render"), ("GET", "/wevideo/projects/p1/renders/j1"),
    ("GET", "/wevideo/media"), ("POST", "/wevideo/media/upload-url"), ("POST", "/wevideo/media/m1/complete"),
    ("DELETE", "/wevideo/media/m1"), ("POST", "/wevideo/embed/session"),
]


@pytest.mark.parametrize("method,path", ALL_ROUTES)
def test_every_route_rejects_unauthenticated(method, path, table):
    code, body = _call(method, path, withClaims=False)
    assert code == 401
    code, _ = _call(method, path, claims={"email": "x@y.z"})  # claims without sub
    assert code == 401


def test_every_route_has_gateway_route_key():
    tf = (Path(__file__).resolve().parents[3] / "infra" / "wevideo.tf").read_text()
    for method, path in [
        ("GET", "/wevideo/status"), ("GET", "/wevideo/projects"), ("POST", "/wevideo/projects"),
        ("GET", "/wevideo/projects/{id}"), ("PUT", "/wevideo/projects/{id}"), ("DELETE", "/wevideo/projects/{id}"),
        ("POST", "/wevideo/projects/{id}/render"), ("GET", "/wevideo/projects/{id}/renders/{jobId}"),
        ("GET", "/wevideo/media"), ("POST", "/wevideo/media/upload-url"), ("POST", "/wevideo/media/{id}/complete"),
        ("DELETE", "/wevideo/media/{id}"), ("POST", "/wevideo/embed/session"),
    ]:
        assert re.search(r'route_key\s*=\s*"' + re.escape(f"{method} {path}") + '"', tf), (method, path)


@pytest.mark.parametrize("raw,expected", [
    (["admin", "user"], ["admin", "user"]),
    ('["admin","user"]', ["admin", "user"]),
    ("[admin user]", ["admin", "user"]),
    ("", []),
    (None, []),
])
def test_parse_groups_shapes(raw, expected):
    assert routes._parseGroups(raw) == expected


MEMBER_ONLY_ROUTES = [r for r in ALL_ROUTES if r != ("GET", "/wevideo/status")]


@pytest.mark.parametrize("method,path", MEMBER_ONLY_ROUTES)
@pytest.mark.parametrize("groups", [None, "", "[]", ["Squash"], '["Content"]'])
def test_non_members_get_403(table, method, path, groups):
    claims = {"sub": "u9", "email": "g@x.com"}
    if groups is not None:
        claims["cognito:groups"] = groups
    code, body = _call(method, path, claims=claims)
    assert (code, body) == (403, {"error": "WeVideo Studio requires a member account"})


@pytest.mark.parametrize("groups", [["user"], "[manager]", '["admin"]', "[Squash admin]"])
def test_member_groups_allowed_list_or_string(table, groups):
    code, _ = _call("GET", "/wevideo/projects", claims={"sub": "u9", "cognito:groups": groups})
    assert code == 200


def test_status_open_to_non_members(table):
    with patch.object(secrets, "getCredentials", return_value=("s", None)):
        assert _call("GET", "/wevideo/status", claims={"sub": "u9"})[0] == 200


# --- status ---------------------------------------------------------------------------


def test_status_unconfigured(table):
    with patch.object(secrets, "getCredentials", side_effect=secrets.SecretNotFoundError("x")):
        assert _call("GET", "/wevideo/status") == (200, {"configured": False, "authMode": None})


@pytest.mark.parametrize("key,mode", [(None, "simple"), ("k", "hmac")])
def test_status_configured_never_leaks_values(table, key, mode):
    with patch.object(secrets, "getCredentials", return_value=("TOPSECRET", key)):
        code, body = _call("GET", "/wevideo/status")
    assert (code, body) == (200, {"configured": True, "authMode": mode})
    assert "TOPSECRET" not in json.dumps(body)


def test_secrets_missing_key_means_simple_mode():
    secrets.clearCache()
    ssm = MagicMock()

    def gp(Name, WithDecryption):
        if Name == secrets.API_KEY_PARAM:
            raise ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")
        return {"Parameter": {"Value": "s"}}

    ssm.get_parameter.side_effect = gp
    with patch.object(secrets, "_client", return_value=ssm):
        assert secrets.getCredentials() == ("s", None)
    secrets.clearCache()


def test_secrets_blank_secret_is_not_configured():
    secrets.clearCache()
    ssm = MagicMock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": "  "}}
    with patch.object(secrets, "_client", return_value=ssm):
        with pytest.raises(secrets.SecretNotFoundError):
            secrets.getCredentials()
    secrets.clearCache()


# --- media ----------------------------------------------------------------------------


@pytest.mark.parametrize("body,msg", [
    ({"filename": "a.exe", "contentType": "application/octet-stream", "size": 10}, "Only video"),
    ({"filename": "a.svg", "contentType": "image/svg+xml", "size": 10}, "Only video"),
    ({"filename": "a.mp4", "contentType": "", "size": 10}, "contentType"),
    ({"filename": "a.mp4", "contentType": "video/mp4", "size": 0}, "size"),
    ({"filename": "a.mp4", "contentType": "video/mp4", "size": "10"}, "size"),
    ({"filename": "a.mp4", "contentType": "video/mp4", "size": 3 * 1024 ** 3}, "too large"),
    ({"filename": "", "contentType": "video/mp4", "size": 10}, "filename"),
])
def test_upload_url_validation(table, s3, body, msg):
    code, resp = _call("POST", "/wevideo/media/upload-url", body)
    assert code == 400 and msg in resp["error"]


def test_upload_url_key_is_scoped_and_sanitized(table, s3):
    code, body = _call("POST", "/wevideo/media/upload-url",
                       {"filename": "../../etc/pässwd .mp4", "contentType": "Video/MP4; codecs=x", "size": 5})
    assert code == 201
    item = storage.getMedia("user-1", body["mediaId"])
    assert item["s3Key"] == f"media/user-1/{body['mediaId']}/passwd_.mp4"
    assert item["contentType"] == "video/mp4" and item["status"] == "pending"
    assert body["headers"] == {"Content-Type": "video/mp4", "x-amz-tagging": "wevideo-state=pending",
                               "If-None-Match": "*"}


def test_complete_requires_object_and_matching_type(table, s3):
    _, body = _call("POST", "/wevideo/media/upload-url", {"filename": "a.png", "contentType": "image/png", "size": 5})
    mid = body["mediaId"]
    assert _call("POST", f"/wevideo/media/{mid}/complete")[0] == 409
    s3["objects"][f"media/user-1/{mid}/a.png"] = {"size": 5, "contentType": "text/html"}
    code, resp = _call("POST", f"/wevideo/media/{mid}/complete")
    assert code == 400 and "content type" in resp["error"]
    assert storage.getMedia("user-1", mid) is None
    assert f"media/user-1/{mid}/a.png" not in s3["objects"]


def test_media_list_and_delete_scoped_to_owner(table, s3):
    mid = _readyMedia(s3)
    code, body = _call("GET", "/wevideo/media")
    assert [m["mediaId"] for m in body["media"]] == [mid]
    assert body["media"][0]["previewUrl"].startswith("https://")
    assert _call("GET", "/wevideo/media", sub="user-2")[1] == {"media": []}
    assert _call("DELETE", f"/wevideo/media/{mid}", sub="user-2")[0] == 404
    assert _call("POST", f"/wevideo/media/{mid}/complete", sub="user-2")[0] == 404
    assert _call("DELETE", f"/wevideo/media/{mid}")[0] == 200
    assert _call("GET", "/wevideo/media")[1] == {"media": []}


# --- projects -------------------------------------------------------------------------


def test_project_crud_and_ownership(table, s3):
    mid = _readyMedia(s3)
    code, p = _call("POST", "/wevideo/projects",
                    {"title": " Trip ", "clips": [{"mediaId": mid, "durationMs": 2500.7}]})
    assert code == 201, p
    pid = p["projectId"]
    assert p["title"] == "Trip" and p["resolution"] == "480p"
    assert p["clips"] == [{"mediaId": mid, "durationMs": 2500, "kind": "video"}]

    assert _call("GET", f"/wevideo/projects/{pid}")[1]["renders"] == []
    assert [x["projectId"] for x in _call("GET", "/wevideo/projects")[1]["projects"]] == [pid]

    code, up = _call("PUT", f"/wevideo/projects/{pid}", {"title": "Trip 2", "resolution": "1080x1920"})
    assert code == 200 and up["title"] == "Trip 2" and up["resolution"] == "1080x1920"
    assert up["clips"][0]["mediaId"] == mid  # untouched by a partial update

    # Other users can't see, change, render or delete it.
    for method, path in [("GET", f"/wevideo/projects/{pid}"), ("PUT", f"/wevideo/projects/{pid}"),
                         ("DELETE", f"/wevideo/projects/{pid}"), ("POST", f"/wevideo/projects/{pid}/render")]:
        assert _call(method, path, {"title": "x"}, sub="user-2")[0] == 404, (method, path)
    assert _call("GET", "/wevideo/projects", sub="user-2")[1] == {"projects": []}

    assert _call("DELETE", f"/wevideo/projects/{pid}")[0] == 200
    assert _call("GET", f"/wevideo/projects/{pid}")[0] == 404


def test_project_rejects_other_users_media(table, s3):
    otherMid = _readyMedia(s3, sub="user-2")
    code, body = _call("POST", "/wevideo/projects", {"title": "x", "clips": [{"mediaId": otherMid, "durationMs": 1000}]})
    assert code == 400 and "media not found" in body["error"]


@pytest.mark.parametrize("body,msg", [
    ({}, "title"),
    ({"title": "x" * 201}, "title"),
    ({"title": "x", "clips": "nope"}, "clips"),
    ({"title": "x", "clips": [{"mediaId": "m", "durationMs": 1}]}, "media not found"),
    ({"title": "x", "resolution": "999p"}, "resolution"),
    ({"title": "x", "resolution": "201x400"}, "resolution"),
    ({"title": "x", "timelineXml": '<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><timeline/>'}, "DOCTYPE"),
    ({"title": "x", "timelineXml": "<foo/>"}, "<timeline>"),
    ({"title": "x", "timelineXml": "<timeline>" + "a" * 210000 + "</timeline>"}, "exceeds"),
])
def test_project_validation(table, s3, body, msg):
    code, resp = _call("POST", "/wevideo/projects", body)
    assert code == 400 and msg in resp["error"], resp


def test_project_items_never_contain_floats(table, s3):
    mid = _readyMedia(s3)
    _call("POST", "/wevideo/projects", {"title": "x", "clips": [{"mediaId": mid, "durationMs": 1234.5}]})
    for item in table.items.values():
        assert not any(isinstance(v, float) for v in item.values())


def test_decimal_from_dynamo_serializes():
    assert storage._plain({"a": Decimal("2"), "b": [Decimal("1.5")]}) == {"a": 2, "b": [1.5]}
    assert storage._clean({"x": 1.5, "y": None}) == {"x": Decimal("1.5")}


# --- render ---------------------------------------------------------------------------


def _project(s3, clips=None, **extra):
    vid = _readyMedia(s3, ct="video/mp4", name="v.mp4")
    aud = _readyMedia(s3, ct="audio/mpeg", name="a.mp3")
    body = {"title": "p", "clips": clips if clips is not None else [
        {"mediaId": vid, "durationMs": 3000}, {"mediaId": aud, "durationMs": 3000}]}
    body.update(extra)
    code, p = _call("POST", "/wevideo/projects", body)
    assert code == 201, p
    return p["projectId"], vid, aud


def test_render_builds_request_and_stores_job(table, s3, creds):
    pid, vid, aud = _project(s3)
    fake = MagicMock()
    fake.createVideo.return_value = "job_1"
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, body = _call("POST", f"/wevideo/projects/{pid}/render", {"resolution": "720p", "fps": 30})
    assert code == 201, body
    assert body["jobId"] == "job_1" and body["status"] == "PROCESSING"
    payload = fake.createVideo.call_args[0][0]
    assert set(payload) == {"version", "content", "resolution", "fps", "crf"}
    assert payload["version"] == "1" and payload["resolution"] == "720p"
    assert payload["fps"] == "30" and payload["crf"] == "20"
    xml = payload["content"]
    assert xml.startswith('<timeline version="1"><layers><layer><video src="https://bucket.s3.amazonaws.com/media/user-1/')
    assert f'exp={media.RENDER_SRC_EXPIRES_IN}' in xml
    assert '</layer><layer><audio src="' in xml  # audio on its own, lower layer
    assert storage.getRender("user-1", pid, "job_1")["status"] == "PROCESSING"


def test_render_unconfigured_returns_503(table, s3):
    pid, _, _ = _project(s3)
    with patch.object(secrets, "getCredentials", side_effect=secrets.SecretNotFoundError("x")):
        assert _call("POST", f"/wevideo/projects/{pid}/render", {}) == (503, {"error": "WeVideo is not configured"})


def test_render_wevideo_error_maps_to_502(table, s3, creds):
    pid, _, _ = _project(s3)
    fake = MagicMock()
    fake.createVideo.side_effect = wc.WeVideoError(400, "Invalid timeline XML")
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, body = _call("POST", f"/wevideo/projects/{pid}/render", {})
    assert code == 502 and "Invalid timeline XML" in body["error"] and body["wevideoStatus"] == 400


def test_render_needs_clips(table, s3, creds):
    code, p = _call("POST", "/wevideo/projects", {"title": "empty"})
    code, body = _call("POST", f"/wevideo/projects/{p['projectId']}/render", {})
    assert code == 400 and "clip" in body["error"]


def test_render_raw_xml_media_refs_resolved_and_escaped(table, s3, creds):
    mid = _readyMedia(s3)
    _, p = _call("POST", "/wevideo/projects",
                 {"title": "raw", "timelineXml": f'<timeline version="1"><layers><layer><video src="media://{mid}" duration="1000"/></layer></layers></timeline>'})
    fake = MagicMock()
    fake.createVideo.return_value = "j"
    with patch.object(wc, "WeVideoClient", return_value=fake):
        assert _call("POST", f"/wevideo/projects/{p['projectId']}/render", {})[0] == 201
    xml = fake.createVideo.call_args[0][0]["content"]
    assert "media://" not in xml and "?sig=1&amp;exp=" in xml

    _, p2 = _call("POST", "/wevideo/projects",
                  {"title": "raw", "timelineXml": '<timeline><layers><layer><video src="media://nope" duration="1"/></layer></layers></timeline>'})
    code, body = _call("POST", f"/wevideo/projects/{p2['projectId']}/render", {})
    assert code == 400 and "nope" in body["error"]


def _startRender(s3):
    pid, _, _ = _project(s3)
    fake = MagicMock()
    fake.createVideo.return_value = "job_9"
    with patch.object(wc, "WeVideoClient", return_value=fake):
        _call("POST", f"/wevideo/projects/{pid}/render", {})
    return pid


def test_render_status_completed_copies_once(table, s3, creds):
    pid = _startRender(s3)
    fake = MagicMock()
    fake.getVideoStatus.return_value = {"status": "COMPLETED", "url": "https://wevideo-export.s3.amazonaws.com/o.mp4?x",
                                        "thumbnailUrl": "https://wevideo-export.s3.amazonaws.com/t.jpg?x"}
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, body = _call("GET", f"/wevideo/projects/{pid}/renders/job_9")
        assert code == 200 and body["status"] == "COMPLETED"
        assert body["downloadUrl"].startswith(f"https://bucket.s3.amazonaws.com/renders/user-1/{pid}/job_9.mp4")
        assert body["thumbnailUrl"]
        code2, body2 = _call("GET", f"/wevideo/projects/{pid}/renders/job_9")
    assert code2 == 200 and body2["status"] == "COMPLETED"
    assert [c[1] for c in s3["copies"]] == [f"renders/user-1/{pid}/job_9.mp4", f"renders/user-1/{pid}/job_9.jpg"]
    assert fake.getVideoStatus.call_count == 1  # terminal state served from our record
    stored = storage.getRender("user-1", pid, "job_9")
    assert "copyStartedAt" not in stored and stored["outputKey"].endswith(".mp4")


def test_render_copy_skipped_while_another_poll_holds_claim(table, s3, creds):
    pid = _startRender(s3)
    r = storage.getRender("user-1", pid, "job_9")
    storage.putRender("user-1", {**r, "copyStartedAt": storage.nowIso()})
    fake = MagicMock()
    fake.getVideoStatus.return_value = {"status": "COMPLETED", "url": "https://x.s3.amazonaws.com/o.mp4"}
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, body = _call("GET", f"/wevideo/projects/{pid}/renders/job_9")
    assert code == 200 and body["status"] == "PROCESSING"
    assert s3["copies"] == []


def test_render_copy_failure_is_retryable(table, s3, creds):
    pid = _startRender(s3)
    fake = MagicMock()
    fake.getVideoStatus.return_value = {"status": "COMPLETED", "url": "https://x.s3.amazonaws.com/o.mp4"}
    with patch.object(wc, "WeVideoClient", return_value=fake), \
            patch.object(media, "copyUrlToS3", side_effect=ValueError("boom")):
        code, body = _call("GET", f"/wevideo/projects/{pid}/renders/job_9")
    assert code == 200 and body["status"] == "PROCESSING" and "retried" in body["error"]
    assert "copyStartedAt" not in storage.getRender("user-1", pid, "job_9")


@pytest.mark.parametrize("st,expectedStatus,msg", [
    ({"status": "FAILED", "message": "Source media could not be downloaded."}, "FAILED", "could not be downloaded"),
    ({"status": "FAILED", "errors": [{"code": "X"}]}, "FAILED", "X"),
    ({"status": "NOT_FOUND"}, "NOT_FOUND", "no longer knows"),
])
def test_render_failed_and_not_found_stored(table, s3, creds, st, expectedStatus, msg):
    pid = _startRender(s3)
    fake = MagicMock()
    fake.getVideoStatus.return_value = st
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, body = _call("GET", f"/wevideo/projects/{pid}/renders/job_9")
    assert code == 200 and body["status"] == expectedStatus and msg in body["error"]
    assert storage.getRender("user-1", pid, "job_9")["status"] == expectedStatus


def test_render_status_unknown_job_and_other_user_404(table, s3, creds):
    pid = _startRender(s3)
    assert _call("GET", f"/wevideo/projects/{pid}/renders/nope")[0] == 404
    assert _call("GET", f"/wevideo/projects/{pid}/renders/job_9", sub="user-2")[0] == 404
    assert _call("GET", f"/wevideo/projects/{pid}/renders/..%2F")[0] == 404


def test_project_detail_lists_renders(table, s3, creds):
    pid = _startRender(s3)
    _, body = _call("GET", f"/wevideo/projects/{pid}")
    assert [r["jobId"] for r in body["renders"]] == ["job_9"]


# --- embed ----------------------------------------------------------------------------


def test_embed_creates_user_once_then_reuses_mapping(table, creds):
    fake = MagicMock()
    fake.createUser.return_value = "12345"
    fake.createLoginToken.side_effect = ["tok/1", "tok2"]
    claims = {"sub": "u1", "email": "jane.doe@example.com", "given_name": "Jane", "family_name": "Doe",
              "cognito:groups": ["user"]}
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, body = _call("POST", "/wevideo/embed/session", claims=claims)
        assert code == 200, body
        assert body == {"loginUrl": "https://www.wevideo.com/api/5/login-token/login/tok%2F1",
                        "editorUrl": "https://www.wevideo.com/class"}
        code, body = _call("POST", "/wevideo/embed/session", claims=claims)
        assert code == 200 and body["loginUrl"].endswith("/tok2")
    fake.createUser.assert_called_once_with("jane.doe@example.com", "Jane", "Doe", externalUserId="u1")
    assert [c.args[0] for c in fake.createLoginToken.call_args_list] == ["12345", "12345"]
    assert storage.getWeVideoUserId("u1") == "12345"


def test_embed_names_fall_back_to_email(table, creds):
    fake = MagicMock()
    fake.createUser.return_value = "1"
    fake.createLoginToken.return_value = "t"
    with patch.object(wc, "WeVideoClient", return_value=fake):
        _call("POST", "/wevideo/embed/session", claims={"sub": "u1", "email": "j.smith@x.io", "cognito:groups": ["user"]})
    fake.createUser.assert_called_once_with("j.smith@x.io", "j smith", "User", externalUserId="u1")


def test_embed_duplicate_email_adopts_existing_user(table, creds):
    fake = MagicMock()
    fake.createUser.side_effect = wc.WeVideoError(400, "duplicate email")
    fake.findUserIdByEmail.return_value = "777"
    fake.createLoginToken.return_value = "t"
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, _ = _call("POST", "/wevideo/embed/session")
    assert code == 200 and storage.getWeVideoUserId("user-1") == "777"


def _dupFake():
    fake = MagicMock()
    fake.createUser.side_effect = wc.WeVideoError(400, "duplicate email")
    fake.findUserIdByEmail.return_value = "777"
    fake.createLoginToken.return_value = "t"
    return fake


def test_embed_federated_duplicate_email_never_adopts(table, creds):
    fake = _dupFake()
    claims = {"sub": "g1", "email": "victim@example.com", "email_verified": "true",
              "identities": '[{"providerName":"Google","userId":"1"}]', "cognito:groups": ["user"]}
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, body = _call("POST", "/wevideo/embed/session", claims=claims)
    assert (code, body) == (409, {"error": "A WeVideo account with this email already exists; contact an admin"})
    fake.createLoginToken.assert_not_called()
    assert storage.getWeVideoUserId("g1") is None


@pytest.mark.parametrize("verified", [None, "false", False])
def test_embed_native_unverified_duplicate_email_409(table, creds, verified):
    fake = _dupFake()
    claims = {"sub": "n1", "email": "a@example.com", "cognito:groups": ["user"]}
    if verified is not None:
        claims["email_verified"] = verified
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, _ = _call("POST", "/wevideo/embed/session", claims=claims)
    if verified in ("false", False):
        assert code == 403  # rejected before WeVideo is even called
    else:
        assert code == 409
    fake.createLoginToken.assert_not_called()
    assert storage.getWeVideoUserId("n1") is None


def test_embed_race_uses_mapping_stored_first(table, creds):
    fake = MagicMock()

    def createUser(*a, **kw):
        # A concurrent request stores its mapping while we're creating ours.
        storage.putWeVideoUserIdIfAbsent("user-1", "111", "a@example.com")
        return "222"

    fake.createUser.side_effect = createUser
    fake.createLoginToken.return_value = "t"
    with patch.object(wc, "WeVideoClient", return_value=fake):
        assert _call("POST", "/wevideo/embed/session")[0] == 200
    fake.createLoginToken.assert_called_once_with("111")
    assert storage.getWeVideoUserId("user-1") == "111"


def test_embed_missing_email_400(table, creds):
    code, body = _call("POST", "/wevideo/embed/session", email=None)
    assert code == 400 and "email" in body["error"]


def test_embed_unverified_native_email_403(table, creds):
    code, _ = _call("POST", "/wevideo/embed/session",
                    claims={"sub": "u", "email": "a@b.c", "email_verified": "false", "cognito:groups": ["user"]})
    assert code == 403


def test_embed_unconfigured_503(table):
    with patch.object(secrets, "getCredentials", side_effect=secrets.SecretNotFoundError("x")):
        assert _call("POST", "/wevideo/embed/session")[0] == 503


def test_embed_wevideo_failure_502(table, creds):
    fake = MagicMock()
    fake.createUser.side_effect = wc.WeVideoError(403, "not an admin")
    with patch.object(wc, "WeVideoClient", return_value=fake):
        code, body = _call("POST", "/wevideo/embed/session")
    assert code == 502 and storage.getWeVideoUserId("user-1") is None


# --- timeline / media helpers ------------------------------------------------------------


def test_timeline_builder_escapes_src():
    xml = timeline.buildTimelineXml([{"kind": "image", "src": 'https://x/a?b=1&c="2"', "durationMs": 5000}])
    assert xml == '<timeline version="1"><layers><layer><image src="https://x/a?b=1&amp;c=&quot;2&quot;" duration="5000"/></layer></layers></timeline>'


def test_timeline_builder_rejects_non_https():
    with pytest.raises(timeline.TimelineError):
        timeline.buildTimelineXml([{"kind": "video", "src": "http://x", "durationMs": 1}])


@pytest.mark.parametrize("url,ok", [
    ("https://wevideo-export.s3.amazonaws.com/a.mp4", True),
    ("https://cdn.wevideo.com/a.mp4", True),
    ("https://d1.cloudfront.net/a.mp4", True),
    ("http://wevideo-export.s3.amazonaws.com/a.mp4", False),
    ("https://evilwevideo.com/a.mp4", False),
    ("https://169.254.169.254/latest/meta-data", False),
    ("file:///etc/passwd", False),
])
def test_render_url_host_allowlist(url, ok):
    assert media.isAllowedRenderUrl(url) is ok


def test_copy_refuses_unexpected_host_before_connecting():
    with patch.object(media, "_openRemote") as op:
        with pytest.raises(ValueError):
            media.copyUrlToS3("https://example.com/x.mp4", "k", "video/mp4")
    op.assert_not_called()


def test_copy_streams_via_upload_fileobj_with_cap():
    import io

    body = io.BytesIO(b"x" * 50)
    s3c = MagicMock()
    uploaded = {}

    def upload(fileobj, bucket, key, ExtraArgs):
        uploaded["data"] = b"".join(iter(lambda: fileobj.read(8), b""))
        uploaded["key"] = key

    s3c.upload_fileobj.side_effect = upload
    with patch.object(media, "_openRemote", return_value=body), patch.object(media, "_client", return_value=s3c):
        media.copyUrlToS3("https://x.s3.amazonaws.com/o.mp4", "renders/k.mp4", "video/mp4", maxBytes=100)
        assert uploaded == {"data": b"x" * 50, "key": "renders/k.mp4"}
        body2 = io.BytesIO(b"x" * 200)
        with patch.object(media, "_openRemote", return_value=body2):
            with pytest.raises(ValueError):
                media.copyUrlToS3("https://x.s3.amazonaws.com/o.mp4", "k", "video/mp4", maxBytes=100)


@pytest.mark.parametrize("name,expected", [
    ("clip.mp4", "clip.mp4"),
    ("../../x/y\\z.png", "z.png"),
    ("  ", "file"),
    ("a b?c.mov", "a_b_c.mov"),
    ("x" * 300 + ".mp4", "x" * 96 + ".mp4"),
])
def test_sanitize_filename(name, expected):
    assert media.sanitizeFilename(name) == expected


@pytest.mark.parametrize("url", ["http://x.s3.amazonaws.com/a", "file:///etc/passwd", "ftp://x/y"])
def test_netguard_safe_open_is_https_only(url):
    from common.netguard import safe_open
    with pytest.raises(ValueError):
        safe_open(url, timeout=1)


def test_raw_xml_lowercase_doctype_rejected():
    with pytest.raises(timeline.TimelineError):
        timeline.validateRawTimelineXml('<?xml version="1.0"?><!doctype timeline><timeline/>')
    assert timeline.validateRawTimelineXml('<?xml version="1.0"?>\n<timeline version="1"/>').startswith("<?xml")


# --- upload caps / size / tagging ------------------------------------------------


def test_upload_item_cap(table, s3, monkeypatch):
    monkeypatch.setattr(routes, "MAX_MEDIA_ITEMS_PER_USER", 2)
    for _ in range(2):
        assert _call("POST", "/wevideo/media/upload-url", {"filename": "a.mp4", "contentType": "video/mp4", "size": 1})[0] == 201
    code, body = _call("POST", "/wevideo/media/upload-url", {"filename": "a.mp4", "contentType": "video/mp4", "size": 1})
    assert code == 409 and "full" in body["error"]
    # Another user is unaffected.
    assert _call("POST", "/wevideo/media/upload-url", {"filename": "a.mp4", "contentType": "video/mp4", "size": 1},
                 sub="user-2")[0] == 201


def test_upload_byte_cap_counts_pending_declared_size(table, s3, monkeypatch):
    monkeypatch.setattr(routes, "MAX_MEDIA_BYTES_PER_USER", 1000)
    assert _call("POST", "/wevideo/media/upload-url", {"filename": "a.mp4", "contentType": "video/mp4", "size": 600})[0] == 201
    code, body = _call("POST", "/wevideo/media/upload-url", {"filename": "b.mp4", "contentType": "video/mp4", "size": 401})
    assert code == 409 and "quota" in body["error"]
    assert _call("POST", "/wevideo/media/upload-url", {"filename": "b.mp4", "contentType": "video/mp4", "size": 400})[0] == 201


def test_stale_pending_upload_is_pruned_and_frees_quota(table, s3, monkeypatch):
    monkeypatch.setattr(routes, "MAX_MEDIA_ITEMS_PER_USER", 1)
    _, body = _call("POST", "/wevideo/media/upload-url", {"filename": "a.mp4", "contentType": "video/mp4", "size": 1})
    stale = routes.storage.getMedia("user-1", body["mediaId"])
    stale["createdAt"] = "2000-01-01T00:00:00.000Z"
    routes.storage.putMedia("user-1", stale)
    assert _call("POST", "/wevideo/media/upload-url", {"filename": "b.mp4", "contentType": "video/mp4", "size": 1})[0] == 201
    assert routes.storage.getMedia("user-1", body["mediaId"]) is None


def test_upload_url_is_create_only(table, s3):
    code, body = _call("POST", "/wevideo/media/upload-url", {"filename": "a.mp4", "contentType": "video/mp4", "size": 1})
    assert code == 201
    assert body["headers"]["If-None-Match"] == "*"


def test_presign_put_signs_conditional_write_and_tag_headers(monkeypatch):
    # Real botocore signer (offline, dummy creds) -- not the fake used above --
    # so this pins what S3 will actually enforce on the browser's PUT.
    import boto3
    from botocore.config import Config
    from urllib.parse import parse_qs, urlparse
    real = boto3.client("s3", region_name="us-east-1", aws_access_key_id="AKIDEXAMPLE",
                        aws_secret_access_key="secret", config=Config(signature_version="s3v4"))
    monkeypatch.setattr(media, "_client", lambda: real)
    monkeypatch.setattr(media, "WEVIDEO_MEDIA_BUCKET", "fus-wevideo-media-test")
    url = media.presignPut("media/u/x/a.mp4", "video/mp4")
    signed = parse_qs(urlparse(url).query)["X-Amz-SignedHeaders"][0].split(";")
    assert {"content-type", "if-none-match", "x-amz-tagging"} <= set(signed)


def test_default_caps():
    assert routes.MAX_MEDIA_ITEMS_PER_USER == 200
    assert routes.MAX_MEDIA_BYTES_PER_USER == 20 * 1024 ** 3


def test_complete_rejects_object_larger_than_declared(table, s3):
    _, body = _call("POST", "/wevideo/media/upload-url", {"filename": "a.mp4", "contentType": "video/mp4", "size": 100})
    mid = body["mediaId"]
    key = f"media/user-1/{mid}/a.mp4"
    s3["objects"][key] = {"size": 101, "contentType": "video/mp4"}
    code, resp = _call("POST", f"/wevideo/media/{mid}/complete")
    assert code == 400 and "declared size" in resp["error"]
    assert key not in s3["objects"] and storage.getMedia("user-1", mid) is None
    assert s3["tagged"] == []


def test_complete_retags_object(table, s3):
    mid = _readyMedia(s3)
    assert s3["tagged"] == [f"media/user-1/{mid}/clip.mp4"]


def test_presign_put_signs_pending_tag():
    s3c = MagicMock()
    with patch.object(media, "_client", return_value=s3c):
        media.presignPut("k", "video/mp4")
        media.markComplete("k")
    params = s3c.generate_presigned_url.call_args.kwargs["Params"]
    assert params["Tagging"] == "wevideo-state=pending" and params["ContentType"] == "video/mp4"
    assert s3c.put_object_tagging.call_args.kwargs["Tagging"] == {"TagSet": [{"Key": "wevideo-state", "Value": "complete"}]}


def test_infra_expires_pending_uploads_and_grants_tagging():
    tf = (Path(__file__).resolve().parents[3] / "infra" / "wevideo.tf").read_text()
    assert re.search(r'key\s*=\s*"wevideo-state"\s*\n\s*value\s*=\s*"pending"', tf)
    assert "s3:PutObjectTagging" in tf


# --- redirect allow-list ---------------------------------------------------------


def test_safe_open_applies_allow_url_to_redirect_hops():
    import urllib.request
    from common import netguard

    h = netguard._GuardedRedirect(lambda u: u.startswith("https://") and media.isAllowedRenderUrl(u))
    req = urllib.request.Request("https://x.s3.amazonaws.com/o.mp4")
    for bad in ["https://evil.example.com/x", "http://y.s3.amazonaws.com/o.mp4", "https://169.254.169.254/latest"]:
        with pytest.raises(ValueError):
            h.redirect_request(req, None, 302, "Found", {}, bad)
    ok = h.redirect_request(req, None, 302, "Found", {}, "https://y.s3.amazonaws.com/o.mp4")
    assert ok.full_url == "https://y.s3.amazonaws.com/o.mp4"
    # Default (safe_fetch) behaviour unchanged: no extra policy.
    assert netguard._GuardedRedirect().redirect_request(req, None, 302, "Found", {}, "https://anything.example/x")


def test_safe_open_rejects_disallowed_first_url_before_connecting():
    from common import netguard
    with patch.object(netguard, "_opener") as op:
        with pytest.raises(ValueError):
            netguard.safe_open("https://evil.example.com/x", timeout=1, allow_url=media.isAllowedRenderUrl)
    op.assert_not_called()


def test_render_copy_passes_allow_list_to_safe_open():
    from common import netguard
    with patch.object(netguard, "safe_open") as so:
        media._openRemote("https://x.s3.amazonaws.com/o.mp4")
    assert so.call_args.kwargs["allow_url"] is media.isAllowedRenderUrl
