"""Google Drive poller (content/drive_poller.py) with a fake DriveClient,
plus the HTTP client's JWT assertion and the "not configured" path."""
import base64
import io
import json

import pytest

from content import drive, drive_poller, ideas, integrations, media, storage
from tests.content_gen_env import ALICE, BOB, genEnv, makeAccount  # noqa: F401


class FakeDrive(drive.DriveClient):
    def __init__(self, files):
        self.files = {f["id"]: f for f in files}
        self.opened = []
        self.failOpen = set()

    def listFiles(self, folderId):
        return list(self.files.values())

    def open(self, fileId):
        self.opened.append(fileId)
        if fileId in self.failOpen:
            raise IOError("network")
        return io.BytesIO(self.files[fileId].get("data", b"bytes"))


def _files():
    return [
        {"id": "f1", "name": "photo.jpg", "mimeType": "image/jpeg", "size": 5},
        {"id": "f2", "name": "ai-render.mp4", "mimeType": "video/mp4", "size": 5},
        {"id": "f3", "name": "notes.pdf", "mimeType": "application/pdf", "size": 5},           # wrong type
        {"id": "f4", "name": "huge.png", "mimeType": "image/png", "size": 26 * 1024 * 1024},   # too big
    ]


def test_not_configured_logs_and_exits_zero(genEnv, caplog):
    caplog.set_level("INFO")
    makeAccount(driveFolderId="folder1")
    assert drive_poller.handler({}, None) == {"status": "not_configured"}
    assert "Google Drive: not configured" in caplog.text


def test_misconfigured_json_does_not_crash(genEnv):
    genEnv.ssm.params[integrations.DRIVE_SERVICE_ACCOUNT_PARAM] = {"Type": "SecureString", "Value": "{not json"}
    assert drive_poller.handler({}, None) == {"status": "misconfigured"}


def test_integrations_route_reports_not_configured(genEnv):
    from tests.content_gen_env import jwtCall
    status, body = jwtCall("GET", "/content/integrations")
    assert status == 200
    assert body["googleDrive"]["configured"] is False and body["pexels"]["configured"] is False
    assert body["lipsync"]["enabled"] is False and body["llm"]["provider"] == "none"
    genEnv.ssm.params[integrations.PEXELS_API_KEY_PARAM] = {"Type": "SecureString", "Value": "k"}
    assert jwtCall("GET", "/content/integrations")[1]["pexels"]["configured"] is True
    # existence check only: never a decrypting read from the API Lambda
    assert all(not c[1].get("WithDecryption") for c in genEnv.ssm.calls if c[0].startswith("get_param"))


def test_copies_new_files_into_drive_inbox_idea(genEnv):
    acct = makeAccount(driveFolderId="folder1")
    makeAccount(sub=BOB, handle="bob")  # no folder: ignored
    client = FakeDrive(_files())
    assert drive_poller.pollAccount(client, storage.getItem(ALICE, storage.accountSk(acct["accountId"]))) == 2
    inbox = [i for i in storage.queryOwner(ALICE, "IDEA#") if i.get("origin") == "drive"]
    assert len(inbox) == 1
    m = {x["driveFileId"]: x for x in inbox[0]["media"]}
    assert set(m) == {"f1", "f2"}
    assert m["f1"]["source"] == "drive" and m["f1"]["isAiGenerated"] is False
    assert m["f2"]["isAiGenerated"] is True  # "ai-" filename convention
    assert m["f1"]["key"] == media.ideaMediaKey(ALICE, inbox[0]["ideaId"], m["f1"]["mediaId"])
    assert genEnv.s3.objects[m["f1"]["key"]]["Body"] == b"bytes"


def test_idempotent_on_drive_file_id(genEnv):
    acct = makeAccount(driveFolderId="folder1")
    item = storage.getItem(ALICE, storage.accountSk(acct["accountId"]))
    client = FakeDrive(_files())
    drive_poller.pollAccount(client, item)
    opened = list(client.opened)
    assert drive_poller.pollAccount(client, item) == 0
    assert client.opened == opened  # nothing re-downloaded
    inbox = [i for i in storage.queryOwner(ALICE, "IDEA#") if i.get("origin") == "drive"]
    assert len(inbox) == 1 and len(inbox[0]["media"]) == 2


def test_failed_copy_is_retried_next_run(genEnv):
    acct = makeAccount(driveFolderId="folder1")
    item = storage.getItem(ALICE, storage.accountSk(acct["accountId"]))
    client = FakeDrive(_files()[:1])
    client.failOpen = {"f1"}
    assert drive_poller.pollAccount(client, item) == 0
    assert storage.getItem(ALICE, storage.driveFileSk(acct["accountId"], "f1")) is None  # marker released
    client.failOpen = set()
    assert drive_poller.pollAccount(client, item) == 1


def test_stale_copying_marker_from_a_dead_run_is_retried(genEnv):
    from datetime import datetime, timedelta, timezone
    acct = makeAccount(driveFolderId="folder1")
    item = storage.getItem(ALICE, storage.accountSk(acct["accountId"]))
    marker = storage.driveFileSk(acct["accountId"], "f1")

    def leaveMarker(age):
        ts = (datetime.now(timezone.utc) - age).strftime("%Y-%m-%dT%H:%M:%SZ")
        storage.putItem({"PK": storage.ownerPk(ALICE), "SK": marker, "ownerSub": ALICE,
                         "accountId": acct["accountId"], "driveFileId": "f1", "status": "copying", "createdAt": ts})

    # A run that is (probably) still copying: leave it alone.
    leaveMarker(timedelta(minutes=2))
    client = FakeDrive(_files()[:1])
    assert drive_poller.pollAccount(client, item) == 0 and client.opened == []
    # A run that timed out mid-copy 30 minutes ago: take over and copy.
    leaveMarker(drive_poller.STALE_COPYING + timedelta(minutes=10))
    assert drive_poller.pollAccount(client, item) == 1
    done = storage.getItem(ALICE, marker)
    assert done["status"] == "copied" and done["mediaId"] == drive_poller.mediaIdFor(acct["accountId"], "f1")
    # ...and a copied marker is never retried, however old.
    done["createdAt"] = "2020-01-01T00:00:00Z"
    storage.putItem(done)
    assert drive_poller.pollAccount(client, item) == 0


def test_stale_marker_takeover_is_conditional(genEnv, monkeypatch):
    """Two runs seeing the same stale marker: only one wins."""
    from datetime import datetime, timezone
    acct = makeAccount(driveFolderId="folder1")
    marker = storage.driveFileSk(acct["accountId"], "f1")
    storage.putItem({"PK": storage.ownerPk(ALICE), "SK": marker, "status": "copying",
                     "createdAt": "2026-01-01T00:00:00Z"})
    now = datetime.now(timezone.utc)
    first = storage.getItem(ALICE, marker)
    assert drive_poller._claimFile(ALICE, acct["accountId"], "f1", marker, now=now) is True
    # The second run read the marker before the first one's takeover.
    monkeypatch.setattr(storage, "getItem", lambda owner, sk: first)
    assert drive_poller._claimFile(ALICE, acct["accountId"], "f1", marker, now=now) is False


def _staleMarker(acct, fileId, retries=None):
    marker = storage.driveFileSk(acct["accountId"], fileId)
    item = {"PK": storage.ownerPk(ALICE), "SK": marker, "ownerSub": ALICE, "accountId": acct["accountId"],
            "driveFileId": fileId, "status": "copying", "createdAt": "2026-01-01T00:00:00Z"}
    if retries is not None:
        item["retries"] = retries
    storage.putItem(item)
    return marker


def test_stale_takeover_counts_retries(genEnv):
    acct = makeAccount(driveFolderId="folder1")
    marker = _staleMarker(acct, "f1")
    assert drive_poller._claimFile(ALICE, acct["accountId"], "f1", marker) is True
    assert storage.getItem(ALICE, marker)["retries"] == 1
    marker = _staleMarker(acct, "f1", retries=1)
    assert drive_poller._claimFile(ALICE, acct["accountId"], "f1", marker) is True
    assert storage.getItem(ALICE, marker)["retries"] == 2


def test_marker_at_the_retry_cap_is_marked_failed_and_never_retried(genEnv, caplog):
    caplog.set_level("WARNING")
    acct = makeAccount(driveFolderId="folder1")
    item = storage.getItem(ALICE, storage.accountSk(acct["accountId"]))
    marker = _staleMarker(acct, "f1", retries=drive_poller.MAX_STALE_RETRIES)
    client = FakeDrive(_files()[:1])
    assert drive_poller.pollAccount(client, item) == 0
    assert client.opened == []  # not taken over
    done = storage.getItem(ALICE, marker)
    assert done["status"] == "failed" and "3 attempts" in done["failedReason"] and done["failedAt"]
    assert "giving up" in caplog.text
    # failed is terminal, however old
    done["createdAt"] = "2020-01-01T00:00:00Z"
    storage.putItem(done)
    assert drive_poller.pollAccount(client, item) == 0 and client.opened == []
    assert storage.getItem(ALICE, marker)["status"] == "failed"


def test_give_up_is_conditional(genEnv, monkeypatch):
    """A run holding a stale read of the capped marker can't overwrite
    another run's state change."""
    acct = makeAccount(driveFolderId="folder1")
    marker = _staleMarker(acct, "f1", retries=drive_poller.MAX_STALE_RETRIES)
    first = storage.getItem(ALICE, marker)
    storage.putItem({**first, "status": "copied"})
    monkeypatch.setattr(storage, "getItem", lambda owner, sk: first)
    assert drive_poller._claimFile(ALICE, acct["accountId"], "f1", marker) is False
    assert genEnv.table.items[(storage.ownerPk(ALICE), marker)]["status"] == "copied"


class _Ctx:
    def __init__(self, ms):
        self.ms = ms

    def get_remaining_time_in_millis(self):
        return self.ms


class _SlowStream(io.BytesIO):
    """Each read burns 30 s of the (fake) Lambda's remaining time."""

    def __init__(self, data, ctx):
        super().__init__(data)
        self.ctx = ctx

    def read(self, n=-1):
        self.ctx.ms -= 30_000
        return super().read(min(n, 2) if n and n > 0 else 2)


def test_copy_stops_before_the_lambda_times_out(genEnv, monkeypatch):
    """A slow stream is stopped (upload aborted cleanly), the run ends
    normally, and the marker is left `copying` so the stale takeover
    counts toward the retry cap."""
    acct = makeAccount(driveFolderId="folder1")
    item = storage.getItem(ALICE, storage.accountSk(acct["accountId"]))
    ctx = _Ctx(120_000)
    files = _files()[:1] + [{"id": "g1", "name": "b.jpg", "mimeType": "image/jpeg", "size": 3}]
    client = FakeDrive(files)
    monkeypatch.setattr(client, "open", lambda fid: (client.opened.append(fid), _SlowStream(b"x" * 10, ctx))[1])
    assert drive_poller.pollAccount(client, item, ctx) == 0
    assert client.opened == ["f1"]  # stopped the account run, g1 not started
    marker = storage.getItem(ALICE, storage.driveFileSk(acct["accountId"], "f1"))
    assert marker["status"] == "copying"
    mediaId = drive_poller.mediaIdFor(acct["accountId"], "f1")
    assert not any(mediaId in k for k in genEnv.s3.objects)  # nothing half-written


def test_limited_raises_out_of_time():
    lim = drive_poller._Limited(io.BytesIO(b"x" * 10), 100, _Ctx(drive_poller.STREAM_MIN_REMAINING_MS - 1))
    with pytest.raises(drive_poller.OutOfTime):
        lim.read(4)
    assert drive_poller._Limited(io.BytesIO(b"x"), 100, _Ctx(10 ** 6)).read(4) == b"x"


def test_drive_files_beyond_the_media_cap_start_a_new_inbox(genEnv, monkeypatch):
    monkeypatch.setattr(media, "MAX_MEDIA_PER_IDEA", 2)
    monkeypatch.setattr(drive_poller, "MAX_FILES_PER_ACCOUNT_RUN", 10)
    acct = makeAccount(driveFolderId="folder1")
    item = storage.getItem(ALICE, storage.accountSk(acct["accountId"]))
    files = [{"id": f"g{i}", "name": f"p{i}.jpg", "mimeType": "image/jpeg", "size": 3} for i in range(5)]
    assert drive_poller.pollAccount(FakeDrive(files), item) == 5
    inbox = [i for i in storage.queryOwner(ALICE, "IDEA#") if i.get("origin") == "drive"]
    assert sorted(len(i["media"]) for i in inbox) == [1, 2, 2]


def test_new_inbox_once_previous_has_a_script(genEnv):
    acct = makeAccount(driveFolderId="folder1")
    item = storage.getItem(ALICE, storage.accountSk(acct["accountId"]))
    drive_poller.pollAccount(FakeDrive(_files()[:1]), item)
    first = [i for i in storage.queryOwner(ALICE, "IDEA#")][0]
    first["scriptPack"] = {"angle": "x"}
    storage.putItem(first)
    drive_poller.pollAccount(FakeDrive([{"id": "f9", "name": "b.png", "mimeType": "image/png", "size": 3}]), item)
    inbox = [i for i in storage.queryOwner(ALICE, "IDEA#") if i.get("origin") == "drive"]
    assert len(inbox) == 2


def test_handler_polls_only_accounts_with_folders(genEnv, monkeypatch):
    makeAccount(driveFolderId="folder1")
    makeAccount(sub=BOB, handle="bob")
    client = FakeDrive(_files()[:1])
    monkeypatch.setattr(drive, "loadClient", lambda: client)
    out = drive_poller.handler({}, None)
    assert out == {"status": "ok", "copied": 1, "accountErrors": 0}
    assert storage.queryOwner(BOB, "IDEA#") == []


def test_size_limit_enforced_while_streaming():
    lim = drive_poller._Limited(io.BytesIO(b"x" * 10), 5)
    with pytest.raises(ValueError):
        while lim.read(4):
            pass


def test_jwt_assertion_is_rs256_signed_for_readonly_scope():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    jwt = drive.buildAssertion("svc@proj.iam.gserviceaccount.com", pem, now=1_000_000)
    h, c, s = jwt.split(".")
    pad = lambda x: x + "=" * (-len(x) % 4)  # noqa: E731
    assert json.loads(base64.urlsafe_b64decode(pad(h))) == {"alg": "RS256", "typ": "JWT"}
    claims = json.loads(base64.urlsafe_b64decode(pad(c)))
    assert claims == {"iss": "svc@proj.iam.gserviceaccount.com", "scope": drive.SCOPE, "aud": drive.TOKEN_URL,
                      "iat": 1_000_000, "exp": 1_003_600}
    assert drive.SCOPE.endswith("drive.readonly")
    key.public_key().verify(base64.urlsafe_b64decode(pad(s)), f"{h}.{c}".encode(), padding.PKCS1v15(), hashes.SHA256())


def test_http_client_validates_ids_and_credentials():
    with pytest.raises(drive.DriveNotConfigured):
        drive.HttpDriveClient({"client_email": "x"})
    c = drive.HttpDriveClient({"client_email": "x", "private_key": "y"}, opener=lambda *a, **k: None)
    with pytest.raises(ValueError):
        c.listFiles("bad' or 1=1")
    with pytest.raises(ValueError):
        c.open("../etc")
