"""Shared JIN-12 fixtures/helpers for the Content Studio generate tests."""
import json

import pytest

from content import access, integrations, media, queue, routes, secrets, storage, tokens
from tests.fake_content_gen import FakeCognito, FakeGenTable, FakeS3, FakeSQS, FakeSSM
from tests.test_content_routes import ADMIN, ALICE, BOB, OUTSIDER, FakeMainTable

__all__ = ["ALICE", "BOB", "ADMIN", "OUTSIDER", "genEnv", "jwtCall", "machineCall", "makeAccount", "makeToken"]

QUEUE_URL = "https://sqs.us-east-1.amazonaws.com/123/fus-content-generate"


@pytest.fixture
def genEnv(monkeypatch, tmp_path):
    # generate.handler's cleanStaleWorkdirs deletes every gen-* dir under
    # the work root: never let a test point that at the machine's real /tmp.
    workRoot = tmp_path / "content-work"
    workRoot.mkdir()
    monkeypatch.setenv("CONTENT_WORK_DIR", str(workRoot))
    table = FakeGenTable()
    ssm = FakeSSM()
    main = FakeMainTable({ALICE, BOB})
    s3 = FakeS3()
    sqs = FakeSQS()
    cognito = FakeCognito({ALICE: {}, BOB: {}, ADMIN: {"groups": ["admin"]}, OUTSIDER: {}})
    monkeypatch.setattr(storage, "_tbl", lambda: table)
    monkeypatch.setattr(storage, "_txWrite", table.transact)
    monkeypatch.setattr(secrets, "_client", lambda: ssm)
    monkeypatch.setattr(integrations, "_client", lambda: ssm)
    monkeypatch.setattr(access, "_client", lambda: main)
    monkeypatch.setattr(access, "MAIN_TABLE", "fus-main")
    monkeypatch.setattr(media, "_client", lambda: s3)
    monkeypatch.setattr(media, "BUCKET", "fus-content-media-test")
    monkeypatch.setattr(queue, "_client", lambda: sqs)
    monkeypatch.setattr(queue, "GENERATE_QUEUE_URL", QUEUE_URL)
    monkeypatch.setattr(tokens, "_cognitoClient", lambda: cognito)
    monkeypatch.setattr(tokens, "COGNITO_USER_POOL_ID", "us-east-1_test")
    return type("GenEnv", (), {"table": table, "ssm": ssm, "main": main, "s3": s3, "sqs": sqs, "cognito": cognito,
                               "workRoot": workRoot})


def _event(method, path, sub=ALICE, groups=None, body=None, qs=None, headers=None, raw=None):
    ctx = {"http": {"method": method, "path": path}}
    if sub is not None:
        claims = {"sub": sub}
        if groups is not None:
            claims["cognito:groups"] = groups
        ctx["authorizer"] = {"jwt": {"claims": claims}}
    return {
        "rawPath": path,
        "requestContext": ctx,
        "headers": headers or {},
        "body": raw if raw is not None else (json.dumps(body) if body is not None else None),
        "queryStringParameters": qs,
        "pathParameters": None,
    }


def jwtCall(method, path, sub=ALICE, **kw):
    resp = routes.handler(_event(method, path, sub=sub, **kw), None)
    return resp["statusCode"], json.loads(resp["body"])


def machineCall(method, path, token=None, body=None, qs=None, raw=None, authHeader=None):
    headers = {}
    if authHeader is not None:
        headers["authorization"] = authHeader
    elif token:
        headers["authorization"] = f"Bearer {token}"
    resp = routes.handler(_event(method, path, sub=None, body=body, qs=qs, headers=headers, raw=raw), None)
    return resp["statusCode"], json.loads(resp["body"]), resp


def makeAccount(sub=ALICE, handle=None, **extra):
    status, body = jwtCall("POST", "/content/accounts", sub=sub,
                           body={"handle": handle or f"acct{sub[:4]}", **extra})
    assert status == 201, body
    return body["account"]


def makeIdea(sub=ALICE, accountId=None, title="An idea"):
    accountId = accountId or makeAccount(sub)["accountId"]
    status, body = jwtCall("POST", "/content/ideas", sub=sub, body={"accountId": accountId, "title": title})
    assert status == 201, body
    return body["idea"]


def makeToken(sub=ALICE, scopes=("ideas:read", "scripts:write", "media:write"), name="routine"):
    groups = "[admin]" if sub == ADMIN else None
    status, body = jwtCall("POST", "/content/tokens", sub=sub, groups=groups, body={"name": name, "scopes": list(scopes)})
    assert status == 201, body
    return body["token"], body["record"]
