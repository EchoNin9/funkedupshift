"""Machine-client API (content/machine.py + content/tokens.py): per-user API
tokens, scope checks, the Content-gate re-check on every call, owner
isolation, and the script-pack / sonovid / media endpoints."""
import json
import logging

import pytest

from content import storage, tokens
from tests.content_gen_env import (  # noqa: F401  (genEnv is a fixture)
    ADMIN, ALICE, BOB, OUTSIDER, genEnv, jwtCall, machineCall, makeAccount, makeIdea, makeToken,
)

MID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def _pack(**over):
    p = {"angle": "a", "story": {"text": "hello"}, "caption": "c", "hashtags": ["#x"]}
    p.update(over)
    return p


# --- token lifecycle --------------------------------------------------------------


def test_token_is_shown_once_and_only_hash_stored(genEnv):
    token, record = makeToken()
    assert token.startswith("fus_ct_") and len(token) == len("fus_ct_") + 43
    stored = json.dumps([v for v in genEnv.table.items.values()], default=str)
    assert token not in stored
    assert tokens.hashToken(token) in stored
    status, body = jwtCall("GET", "/content/tokens")
    assert status == 200
    assert "token" not in json.dumps(body["tokens"][0]).replace('"tokenId"', "")
    assert body["tokens"][0]["scopes"] == ["ideas:read", "scripts:write", "media:write"]
    assert "tokenHash" not in body["tokens"][0]


def test_token_create_validation_and_cap(genEnv):
    assert jwtCall("POST", "/content/tokens", body={"name": "", "scopes": ["ideas:read"]})[0] == 400
    assert jwtCall("POST", "/content/tokens", body={"name": "x", "scopes": ["admin:all"]})[0] == 400
    assert jwtCall("POST", "/content/tokens", body={"name": "x", "scopes": []})[0] == 400
    ids = [makeToken(name=f"t{i}")[1]["tokenId"] for i in range(5)]
    status, body = jwtCall("POST", "/content/tokens", body={"name": "six", "scopes": ["ideas:read"]})
    assert status == 409
    assert jwtCall("DELETE", f"/content/tokens/{ids[0]}")[0] == 200
    makeToken(name="six")  # revoked tokens don't count


def _count(sub=ALICE):
    item = storage.getItem(sub, storage.TOKEN_COUNT_SK) or {}
    return int(item.get("activeTokens", 0))


def test_token_cap_is_atomic_counter_in_the_same_transaction(genEnv):
    makeToken(name="a")
    assert _count() == 1
    tx = genEnv.table.transactions[-1]
    assert [list(op)[0] for op in tx] == ["Update", "Put", "Put"]
    assert tx[0]["Update"]["Key"] == {"PK": storage.ownerPk(ALICE), "SK": storage.TOKEN_COUNT_SK}


def test_parallel_creates_cannot_exceed_the_cap(genEnv, monkeypatch):
    """A stale read (both requests saw 4 active) used to let both through;
    the counter's conditional update refuses the 6th whatever was read."""
    for i in range(4):
        makeToken(name=f"t{i}")
    monkeypatch.setattr(tokens, "listTokens", lambda sub: [])  # a reader that sees nothing
    tokens.create(ALICE, "fifth", ["ideas:read"])
    with pytest.raises(tokens.TokenError) as e:
        tokens.create(ALICE, "sixth", ["ideas:read"])
    assert e.value.status == 409
    active = [t for t in storage.queryOwner(ALICE, "APITOKEN#") if not t.get("revoked")]
    assert len(active) == 5 and _count() == 5
    # the failed create left nothing behind (no orphan lookup items either)
    lookups = [k for k in genEnv.table.items if k[0].startswith("APITOKENHASH#")]
    assert len(lookups) == 5


def test_revoke_decrements_once_even_if_repeated(genEnv):
    _, rec = makeToken(name="a")
    makeToken(name="b")
    assert _count() == 2
    assert tokens.revoke(ALICE, rec["tokenId"]) is True
    assert _count() == 1
    assert tokens.revoke(ALICE, rec["tokenId"]) is True  # already revoked: no second decrement
    assert _count() == 1
    # a revoke racing another revoke (read before the other's write) doesn't double-decrement
    stale = storage.getItem(ALICE, storage.tokenSk(rec["tokenId"]))
    stale["revoked"] = False
    real = storage.getItem
    monkey = lambda sub, sk: stale if sk == storage.tokenSk(rec["tokenId"]) else real(sub, sk)  # noqa: E731
    storage.getItem = monkey
    try:
        assert tokens.revoke(ALICE, rec["tokenId"]) is True
    finally:
        storage.getItem = real
    assert _count() == 1


def _conflict(nOps):
    from botocore.exceptions import ClientError
    reasons = [{"Code": "TransactionConflict"}] + [{"Code": "None"}] * (nOps - 1)
    return ClientError({"Error": {"Code": "TransactionCanceledException", "Message": "conflict"},
                        "CancellationReasons": reasons}, "TransactWriteItems")


def _conflicting(genEnv, monkeypatch, times):
    """Make the next `times` transactions fail with TransactionConflict."""
    left = {"n": times}
    real = genEnv.table.transact

    def tx(ops, clientRequestToken=None):
        if left["n"] > 0:
            left["n"] -= 1
            genEnv.table.clientRequestTokens.append(clientRequestToken)
            raise _conflict(len(ops))
        return real(ops, clientRequestToken=clientRequestToken)
    monkeypatch.setattr(storage, "_txWrite", tx)
    monkeypatch.setattr(tokens.time, "sleep", lambda s: None)


def test_create_retries_a_transaction_conflict_with_one_request_token(genEnv, monkeypatch):
    _conflicting(genEnv, monkeypatch, tokens.TX_ATTEMPTS - 1)
    record, token = tokens.create(ALICE, "a", ["ideas:read"])
    assert token.startswith("fus_ct_") and _count() == 1
    sent = genEnv.table.clientRequestTokens
    assert len(sent) == tokens.TX_ATTEMPTS and sent[0] and len(set(sent)) == 1  # reused across retries
    # the next logical create gets a fresh token
    tokens.create(ALICE, "b", ["ideas:read"])
    assert genEnv.table.clientRequestTokens[-1] != sent[0]


def test_create_conflict_exhausted_is_a_clean_409(genEnv, monkeypatch):
    _conflicting(genEnv, monkeypatch, tokens.TX_ATTEMPTS)
    with pytest.raises(tokens.TokenError) as e:
        tokens.create(ALICE, "a", ["ideas:read"])
    assert e.value.status == 409 and "try again" in str(e.value)
    assert _count() == 0 and storage.queryOwner(ALICE, "APITOKEN#") == []
    # ...and through the route: 409, not 500
    _conflicting(genEnv, monkeypatch, tokens.TX_ATTEMPTS)
    status, body = jwtCall("POST", "/content/tokens", body={"name": "x", "scopes": ["ideas:read"]})
    assert status == 409 and "try again" in body["error"]


def test_revoke_retries_a_transaction_conflict(genEnv, monkeypatch):
    _, rec = makeToken(name="a")
    _conflicting(genEnv, monkeypatch, tokens.TX_ATTEMPTS - 1)
    assert tokens.revoke(ALICE, rec["tokenId"]) is True
    assert _count() == 0 and storage.getItem(ALICE, storage.tokenSk(rec["tokenId"]))["revoked"] is True


def test_revoke_conflict_exhausted_is_a_clean_409(genEnv, monkeypatch):
    _, rec = makeToken(name="a")
    _conflicting(genEnv, monkeypatch, tokens.TX_ATTEMPTS)
    status, body = jwtCall("DELETE", f"/content/tokens/{rec['tokenId']}")
    assert status == 409 and "try again" in body["error"]
    assert _count() == 1 and not storage.getItem(ALICE, storage.tokenSk(rec["tokenId"])).get("revoked")


def test_condition_failure_is_not_retried(genEnv, monkeypatch):
    for i in range(tokens.MAX_ACTIVE_TOKENS):
        makeToken(name=f"t{i}")
    before = len(genEnv.table.transactions)
    with pytest.raises(tokens.TokenError) as e:
        tokens.create(ALICE, "over", ["ideas:read"])
    assert e.value.status == 409 and "active tokens" in str(e.value)
    assert len(genEnv.table.transactions) == before + 1  # one attempt, no retry


def test_is_transaction_conflict():
    from botocore.exceptions import ClientError
    assert storage.isTransactionConflict(_conflict(2))
    mixed = ClientError({"Error": {"Code": "TransactionCanceledException"},
                         "CancellationReasons": [{"Code": "ConditionalCheckFailed"}, {"Code": "TransactionConflict"}]},
                        "TransactWriteItems")
    assert not storage.isTransactionConflict(mixed)  # a failed condition won't pass on retry
    assert not storage.isTransactionConflict(ClientError({"Error": {"Code": "ThrottlingException"}}, "X"))


def test_counter_item_is_invisible_to_listings(genEnv):
    makeToken(name="a")
    assert [t["SK"] for t in storage.queryOwner(ALICE, "APITOKEN#")] != []
    assert all(t["SK"].startswith("APITOKEN#") for t in storage.queryOwner(ALICE, "APITOKEN#"))
    status, body = jwtCall("GET", "/content/tokens")
    assert status == 200 and len(body["tokens"]) == 1


def test_lower_transact_items_builds_per_item_expressions():
    from boto3.dynamodb.conditions import Attr
    out = storage.lowerTransactItems([
        {"Update": {"Key": {"PK": "OWNER#a", "SK": "C"}, "UpdateExpression": "SET n = n + :one",
                    "ConditionExpression": Attr("n").lt(5), "ExpressionAttributeValues": {":one": 1}}},
        {"Put": {"Item": {"PK": "x", "SK": "y", "f": 1.5}, "ConditionExpression": Attr("PK").not_exists()}},
        {"Delete": {"Key": {"PK": "x", "SK": "z"}}},
    ], tableName="fus-content")
    upd, put, dele = out[0]["Update"], out[1]["Put"], out[2]["Delete"]
    assert all(b["TableName"] == "fus-content" for b in (upd, put, dele))
    assert isinstance(upd["ConditionExpression"], str) and isinstance(put["ConditionExpression"], str)
    # every placeholder a condition uses is defined in ITS OWN item
    for b in (upd, put):
        for tok in b["ConditionExpression"].replace("(", " ").replace(")", " ").split():
            if tok.startswith("#"):
                assert tok in b["ExpressionAttributeNames"]
            if tok.startswith(":"):
                assert tok in b["ExpressionAttributeValues"]
    assert upd["ExpressionAttributeValues"][":one"] == 1
    assert type(put["Item"]["f"]).__name__ == "Decimal"  # no raw floats
    assert "ConditionExpression" not in dele and "ExpressionAttributeValues" not in dele


def test_lower_transact_items_rejects_placeholder_collisions():
    from boto3.dynamodb.conditions import Attr
    with pytest.raises(ValueError, match="collide"):
        storage.lowerTransactItems([
            {"Update": {"Key": {"PK": "a", "SK": "b"}, "UpdateExpression": "SET n = :v0",
                        "ConditionExpression": Attr("n").lt(5), "ExpressionAttributeValues": {":v0": 1}}}])
    with pytest.raises(ValueError, match="collide"):
        storage.lowerTransactItems([
            {"Update": {"Key": {"PK": "a", "SK": "b"}, "UpdateExpression": "SET #n0 = :x",
                        "ConditionExpression": Attr("n").lt(5), "ExpressionAttributeNames": {"#n0": "n"},
                        "ExpressionAttributeValues": {":x": 1}}}])


def test_token_routes_need_content_access(genEnv):
    assert jwtCall("POST", "/content/tokens", sub=OUTSIDER, body={"name": "x", "scopes": ["ideas:read"]})[0] == 403
    assert jwtCall("GET", "/content/tokens", sub=OUTSIDER)[0] == 403


def test_revoke_other_owners_token_is_404(genEnv):
    _, rec = makeToken(sub=BOB)
    assert jwtCall("DELETE", f"/content/tokens/{rec['tokenId']}", sub=ALICE)[0] == 404
    assert jwtCall("DELETE", "/content/tokens/not-a-uuid")[0] == 404


# --- authz matrix -----------------------------------------------------------------


@pytest.mark.parametrize("header", [
    None, "", "Bearer", "Basic abc", "Bearer fus_ct_short", "Bearer " + "fus_ct_" + "A" * 43,  # unknown
    "Bearer xyz_ct_" + "A" * 43,
])
def test_bad_or_missing_token_is_401(genEnv, header):
    status, body, resp = machineCall("GET", "/content/machine/ideas", authHeader=header)
    assert status == 401
    assert resp["headers"]["WWW-Authenticate"].startswith("Bearer")


def test_revoked_token_is_401(genEnv):
    token, rec = makeToken()
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 200
    jwtCall("DELETE", f"/content/tokens/{rec['tokenId']}")
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 401


def test_revoked_record_wins_even_if_lookup_lingers(genEnv):
    token, rec = makeToken()
    item = storage.getItem(ALICE, storage.tokenSk(rec["tokenId"]))
    item["revoked"] = True
    storage.putItem(item)  # lookup item still present
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 401


def test_wrong_scope_is_403(genEnv):
    token, _ = makeToken(scopes=["ideas:read"])
    idea = makeIdea()
    status, body, _ = machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token, body=_pack())
    assert status == 403 and "scripts:write" in body["error"]
    status, _, _ = machineCall("POST", f"/content/machine/ideas/{idea['ideaId']}/media/upload-url", token,
                               body={"contentType": "video/mp4", "source": "sonovid"})
    assert status == 403
    token2, _ = makeToken(scopes=["scripts:write"], name="w")
    assert machineCall("GET", "/content/machine/ideas", token2)[0] == 403


def test_owner_removed_from_content_group_is_403(genEnv):
    token, _ = makeToken()
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 200
    del genEnv.main.members[ALICE]
    status, body, _ = machineCall("GET", "/content/machine/ideas", token)
    assert status == 403 and "no longer" in body["error"]


def test_owner_disabled_or_deleted_in_cognito_is_403(genEnv):
    token, _ = makeToken()
    genEnv.cognito.users[ALICE]["enabled"] = False
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 403
    del genEnv.cognito.users[ALICE]
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 403


def test_admin_owner_passes_via_cognito_admin_group(genEnv):
    token, _ = makeToken(sub=ADMIN)  # ADMIN isn't in the Content group table
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 200
    genEnv.cognito.users[ADMIN]["groups"] = []
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 403


def test_gate_fails_closed_without_pool_id(genEnv, monkeypatch):
    token, _ = makeToken()
    monkeypatch.setattr(tokens, "COGNITO_USER_POOL_ID", "")
    assert machineCall("GET", "/content/machine/ideas", token)[0] == 403


def test_machine_routes_ignore_jwt_claims(genEnv):
    """A JWT (if one were forwarded) must not authenticate a machine route."""
    from tests.content_gen_env import _event
    from content import routes
    ev = _event("GET", "/content/machine/ideas", sub=ALICE)
    assert routes.handler(ev, None)["statusCode"] == 401


def test_cross_owner_ids_are_404(genEnv):
    bobIdea = makeIdea(sub=BOB)
    token, _ = makeToken(sub=ALICE)
    iid = bobIdea["ideaId"]
    assert machineCall("GET", f"/content/machine/ideas/{iid}", token)[0] == 404
    assert machineCall("PUT", f"/content/machine/ideas/{iid}/script-pack", token, body=_pack())[0] == 404
    assert machineCall("POST", f"/content/machine/ideas/{iid}/media/upload-url", token,
                       body={"contentType": "video/mp4", "source": "sonovid"})[0] == 404
    assert machineCall("POST", f"/content/machine/ideas/{iid}/media/{MID}/confirm", token)[0] == 404
    # ...and Bob's idea never shows up in Alice's lists
    assert machineCall("GET", "/content/machine/ideas", token)[1]["ideas"] == []


def test_token_never_logged(genEnv, caplog):
    token, _ = makeToken()
    caplog.set_level(logging.DEBUG)
    machineCall("GET", "/content/machine/ideas", token)
    machineCall("GET", "/content/machine/ideas", token[:-1] + ("A" if token[-1] != "A" else "B"))
    assert token not in caplog.text


def test_last_used_is_recorded(genEnv):
    token, rec = makeToken()
    machineCall("GET", "/content/machine/ideas", token)
    assert storage.getItem(ALICE, storage.tokenSk(rec["tokenId"]))["lastUsedAt"]


def test_unknown_machine_route_is_404_before_auth(genEnv):
    assert machineCall("GET", "/content/machine/nope")[0] == 404


# --- endpoints --------------------------------------------------------------------


def test_list_awaiting_script_includes_style_profile_and_media(genEnv):
    acct = makeAccount(styleProfile={"notes": "punchy, lowercase", "referencePostUrls": []})
    idea = makeIdea(accountId=acct["accountId"])
    other = makeIdea(accountId=acct["accountId"], title="has pack")
    token, _ = makeToken()
    machineCall("PUT", f"/content/machine/ideas/{other['ideaId']}/script-pack", token, body=_pack())
    status, body, _ = machineCall("GET", "/content/machine/ideas", token, qs={"accountId": acct["accountId"]})
    assert status == 200
    assert [i["ideaId"] for i in body["ideas"]] == [idea["ideaId"]]
    assert body["ideas"][0]["account"]["styleProfile"]["notes"] == "punchy, lowercase"
    assert body["ideas"][0]["media"] == []


def test_submit_script_pack_queues_generation(genEnv):
    idea = makeIdea()
    token, rec = makeToken()
    status, body, _ = machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token, body=_pack())
    assert status == 200, body
    assert body["generationQueued"] is True and body["status"] == "generating"
    msg = json.loads(genEnv.sqs.sent[-1]["MessageBody"])
    assert msg == {"ownerSub": ALICE, "ideaId": idea["ideaId"], "attempt": 1}
    stored = storage.getItem(ALICE, storage.ideaSk(idea["ideaId"]))
    assert stored["scriptPackSubmittedBy"] == f"token:{rec['tokenId']}"
    # a second submit is refused now that it's generating
    assert machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token, body=_pack())[0] == 409


def test_submit_invalid_pack_is_400_with_errors(genEnv):
    idea = makeIdea()
    token, _ = makeToken()
    status, body, _ = machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token,
                                  body={"angle": "", "bogus": 1})
    assert status == 400 and len(body["errors"]) >= 2
    status, body, _ = machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token, raw="[1,2]")
    assert status == 400
    status, body, _ = machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token,
                                  body=_pack(image={"heading": "x", "mediaId": MID}))
    assert status == 400 and "not attached" in body["errors"][0]
    assert genEnv.sqs.sent == []


def _attach(genEnv, token, ideaId, source, contentType="video/mp4", ai=None):
    body = {"contentType": contentType, "source": source, "filename": "clip.mp4", "description": "a clip"}
    if ai is not None:
        body["isAiGenerated"] = ai
    status, up, _ = machineCall("POST", f"/content/machine/ideas/{ideaId}/media/upload-url", token, body=body)
    assert status == 200, up
    key = up["upload"]["fields"]["key"]
    genEnv.s3.simulatePost(key)
    return machineCall("POST", f"/content/machine/ideas/{ideaId}/media/{up['mediaId']}/confirm", token, body={})


def test_sonovid_flow_waits_then_attach_triggers_generation(genEnv):
    idea = makeIdea()
    token, _ = makeToken()
    status, body, _ = machineCall("PUT", f"/content/machine/ideas/{idea['ideaId']}/script-pack", token,
                                  body=_pack(sonovidPrompt="robot dance"))
    assert body["generationQueued"] is False and body["awaitingSonovid"] is True
    assert genEnv.sqs.sent == []
    reqs = machineCall("GET", "/content/machine/sonovid-requests", token)[1]["requests"]
    assert [r["ideaId"] for r in reqs] == [idea["ideaId"]] and reqs[0]["sonovidPrompt"] == "robot dance"
    # an owner-source attach doesn't trigger; a sonovid one does
    status, body, _ = _attach(genEnv, token, idea["ideaId"], "owner", "image/png")
    assert status == 200 and body["generationQueued"] is False
    status, body, _ = _attach(genEnv, token, idea["ideaId"], "sonovid")
    assert status == 200 and body["generationQueued"] is True
    assert body["media"]["isAiGenerated"] is True  # sonovid is AI by definition
    assert len(genEnv.sqs.sent) == 1
    assert machineCall("GET", "/content/machine/sonovid-requests", token)[1]["requests"] == []


def test_upload_url_pins_key_type_size_and_metadata(genEnv):
    idea = makeIdea()
    token, _ = makeToken()
    status, up, _ = machineCall("POST", f"/content/machine/ideas/{idea['ideaId']}/media/upload-url", token,
                                body={"contentType": "video/mp4", "source": "gemini"})
    assert status == 200
    post = genEnv.s3.posts[-1]
    assert post["Key"] == f"content/{ALICE}/ideas/{idea['ideaId']}/media/{up['mediaId']}"
    assert ["content-length-range", 1, 300 * 1024 * 1024] in post["Conditions"]
    assert {"Content-Type": "video/mp4"} in post["Conditions"]
    assert {"x-amz-meta-source": "gemini"} in post["Conditions"]
    assert {"x-amz-meta-ai": "true"} in post["Conditions"]


@pytest.mark.parametrize("body", [
    {"contentType": "application/pdf", "source": "owner"},
    {"contentType": "audio/mpeg", "source": "owner"},
    {"contentType": "video/mp4", "source": "drive"},
    {"contentType": "image/png", "source": "owner", "size": 26 * 1024 * 1024},
    {"contentType": "image/png", "source": "owner", "isAiGenerated": "yes"},
])
def test_upload_url_validation(genEnv, body):
    idea = makeIdea()
    token, _ = makeToken()
    status, _, _ = machineCall("POST", f"/content/machine/ideas/{idea['ideaId']}/media/upload-url", token, body=body)
    assert status == 400


def test_confirm_rejects_missing_and_oversized_objects(genEnv):
    idea = makeIdea()
    token, _ = makeToken()
    status, up, _ = machineCall("POST", f"/content/machine/ideas/{idea['ideaId']}/media/upload-url", token,
                                body={"contentType": "image/png", "source": "owner"})
    confirm = f"/content/machine/ideas/{idea['ideaId']}/media/{up['mediaId']}/confirm"
    assert machineCall("POST", confirm, token)[0] == 400  # nothing uploaded yet
    key = up["upload"]["fields"]["key"]
    genEnv.s3.simulatePost(key, body=b"x" * (25 * 1024 * 1024 + 1))
    assert machineCall("POST", confirm, token)[0] == 400
    assert key in genEnv.s3.deleted
    genEnv.s3.simulatePost(key, body=b"ok")
    status, body, _ = machineCall("POST", confirm, token)
    assert status == 200 and body["media"]["size"] == 2
    # re-confirming is idempotent (no duplicate entry)
    assert machineCall("POST", confirm, token)[0] == 200
    assert len(storage.getItem(ALICE, storage.ideaSk(idea["ideaId"]))["media"]) == 1


def test_tx_write_request_passes_botocore_param_validation(monkeypatch):
    """The real low-level request (serialized by the resource's client) is
    valid for TransactWriteItems -- catches top-level placeholder leaks
    that a fake table would never notice."""
    import boto3
    from boto3.dynamodb.conditions import Attr
    from botocore.stub import Stubber
    res = boto3.resource("dynamodb", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
    monkeypatch.setattr(storage, "_resource", lambda: res)
    monkeypatch.setattr(storage, "CONTENT_TABLE", "fus-content")
    with Stubber(res.meta.client) as stub:
        stub.add_response("transact_write_items", {})
        storage._txWrite([
            {"Update": {"Key": {"PK": "OWNER#a", "SK": storage.TOKEN_COUNT_SK},
                        "UpdateExpression": "SET activeTokens = if_not_exists(activeTokens, :zero) + :one",
                        "ConditionExpression": Attr("activeTokens").not_exists() | Attr("activeTokens").lt(5),
                        "ExpressionAttributeValues": {":zero": 0, ":one": 1}}},
            {"Put": {"Item": {"PK": "APITOKENHASH#h", "SK": "LOOKUP", "n": 1.5},
                     "ConditionExpression": Attr("PK").not_exists()}},
        ], clientRequestToken="3f1c0f8e-9a52-4c1b-8a4e-6e2a1d1b2c3d")
        stub.assert_no_pending_responses()
