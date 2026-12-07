"""JIN-12 test fakes: FakeContentTable plus update_item (a small
UpdateExpression interpreter covering the forms content/ uses), richer
condition evaluation, an S3 client, SQS, Cognito and Polly.

Kept in its own file (rather than editing fake_content.py) so parallel work
on the foundation fakes merges cleanly."""
import copy
import re
from decimal import Decimal

from boto3.dynamodb.conditions import Size
from botocore.exceptions import ClientError

from tests.fake_content import FakeContentTable, FakeSSM, _assertDynamoSafe, _clientError


def _cmp(a, b):
    if isinstance(a, (int, float, Decimal)) and not isinstance(a, bool) and isinstance(b, (int, float, Decimal)):
        return Decimal(str(a)), Decimal(str(b))
    return a, b


_MISSING = object()


def evalCond(cond, item):
    expr = cond.get_expression()
    op, vals = expr["operator"], expr["values"]
    if op == "AND":
        return evalCond(vals[0], item) and evalCond(vals[1], item)
    if op == "OR":
        return evalCond(vals[0], item) or evalCond(vals[1], item)
    if op == "NOT":
        return not evalCond(vals[0], item)
    if isinstance(vals[0], Size):
        inner = item.get(vals[0].get_expression()["values"][0].name, _MISSING) if item is not None else _MISSING
        v = len(inner) if inner is not _MISSING else _MISSING
    else:
        v = item.get(vals[0].name, _MISSING) if item is not None else _MISSING
    if op == "attribute_exists":
        return v is not _MISSING
    if op == "attribute_not_exists":
        return v is _MISSING
    if v is _MISSING:
        return op == "<>"  # DynamoDB: a missing attribute is "not equal" to anything
    if op == "=":
        a, b = _cmp(v, vals[1])
        return a == b
    if op == "<>":
        a, b = _cmp(v, vals[1])
        return a != b
    if op in ("<", "<=", ">", ">="):
        a, b = _cmp(v, vals[1])
        try:
            return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]
        except TypeError:
            return False
    if op == "IN":
        return v in vals[1]
    if op == "contains":
        return vals[1] in v if isinstance(v, (list, set, str)) else False
    if op == "begins_with":
        return isinstance(v, str) and v.startswith(vals[1])
    raise NotImplementedError(op)


def _splitTop(s, sep=","):
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return [p.strip() for p in out]


class _Expr:
    def __init__(self, item, names, values):
        self.item, self.names, self.values = item, names or {}, values or {}

    def name(self, tok):
        return self.names.get(tok, tok)

    def operand(self, tok):
        tok = tok.strip()
        m = re.fullmatch(r"if_not_exists\((.+)\)", tok)
        if m:
            path, default = _splitTop(m.group(1))
            n = self.name(path)
            return copy.deepcopy(self.item[n]) if n in self.item else self.operand(default)
        m = re.fullmatch(r"list_append\((.+)\)", tok)
        if m:
            a, b = _splitTop(m.group(1))
            return list(self.operand(a)) + list(self.operand(b))
        if tok.startswith(":"):
            return copy.deepcopy(self.values[tok])
        n = self.name(tok)
        if n not in self.item:
            raise _clientError("ValidationException", "UpdateItem")
        return copy.deepcopy(self.item[n])

    def value(self, rhs):
        # a + b / a - b at top level (no parentheses involved at that level)
        depth, idx, opch = 0, None, None
        for i, ch in enumerate(rhs):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch in "+-" and depth == 0 and i > 0 and rhs[i - 1] == " ":
                idx, opch = i, ch
        if idx is None:
            return self.operand(rhs)
        a = self.value(rhs[:idx].strip())
        b = self.operand(rhs[idx + 1:].strip())
        a, b = Decimal(str(a)), Decimal(str(b))
        return a + b if opch == "+" else a - b


def applyUpdate(item, expression, names, values):
    clauses = re.split(r"\b(SET|REMOVE|ADD)\b", expression)
    ex = _Expr(item, names, values)
    kw = None
    for part in clauses:
        part = part.strip()
        if part in ("SET", "REMOVE", "ADD"):
            kw = part
            continue
        if not part:
            continue
        for action in _splitTop(part):
            if kw == "SET":
                lhs, rhs = action.split("=", 1)
                item[ex.name(lhs.strip())] = ex.value(rhs.strip())
            elif kw == "REMOVE":
                item.pop(ex.name(action.strip()), None)
            elif kw == "ADD":
                lhs, rhs = action.split(None, 1)
                n, v = ex.name(lhs.strip()), ex.operand(rhs.strip())
                if isinstance(v, set):
                    item[n] = set(item.get(n, set())) | v
                else:
                    item[n] = Decimal(str(item.get(n, 0))) + Decimal(str(v))


class FakeGenTable(FakeContentTable):
    def __init__(self):
        super().__init__()
        self.updates = []
        self.failUpdate = None
        self.transactions = []
        self.clientRequestTokens = []

    def update_item(self, Key, UpdateExpression, ConditionExpression=None, ExpressionAttributeNames=None,
                    ExpressionAttributeValues=None, ReturnValues=None):
        if ExpressionAttributeValues:
            _assertDynamoSafe(ExpressionAttributeValues, "ExpressionAttributeValues")
        if self.failUpdate:
            raise self.failUpdate
        key = (Key["PK"], Key["SK"])
        current = self.items.get(key)
        if ConditionExpression is not None and not evalCond(ConditionExpression, current or {}):
            raise _clientError("ConditionalCheckFailedException", "UpdateItem")
        item = copy.deepcopy(current) if current else {"PK": Key["PK"], "SK": Key["SK"]}
        applyUpdate(item, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues)
        self.updates.append({"Key": dict(Key), "UpdateExpression": UpdateExpression,
                             "Values": copy.deepcopy(ExpressionAttributeValues)})
        self.items[key] = item
        return {"Attributes": copy.deepcopy(item)} if ReturnValues == "ALL_NEW" else {}

    def transact(self, ops, clientRequestToken=None):
        """storage._txWrite stand-in: high-level ops (see
        storage.lowerTransactItems), all conditions checked before any
        write, TransactionCanceledException with per-op reasons."""
        self.transactions.append(copy.deepcopy(ops))
        self.clientRequestTokens.append(clientRequestToken)
        reasons, failed = [], False
        for op in ops:
            (kind, body), = op.items()
            key = (body["Item"]["PK"], body["Item"]["SK"]) if kind == "Put" else (body["Key"]["PK"], body["Key"]["SK"])
            cond = body.get("ConditionExpression")
            ok = cond is None or evalCond(cond, self.items.get(key) or {})
            reasons.append({"Code": "None" if ok else "ConditionalCheckFailed"})
            failed = failed or not ok
        if failed:
            raise ClientError({"Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
                               "CancellationReasons": reasons}, "TransactWriteItems")
        for op in ops:
            (kind, body), = op.items()
            if kind == "Put":
                _assertDynamoSafe(body["Item"])
                self.items[(body["Item"]["PK"], body["Item"]["SK"])] = copy.deepcopy(body["Item"])
            elif kind == "Delete":
                self.items.pop((body["Key"]["PK"], body["Key"]["SK"]), None)
            else:
                key = (body["Key"]["PK"], body["Key"]["SK"])
                item = copy.deepcopy(self.items.get(key)) or dict(body["Key"])
                applyUpdate(item, body["UpdateExpression"], body.get("ExpressionAttributeNames"),
                            body.get("ExpressionAttributeValues"))
                self.items[key] = item

    def query(self, KeyConditionExpression, IndexName=None, FilterExpression=None,
              ScanIndexForward=True, ExclusiveStartKey=None):
        self.queries.append({"IndexName": IndexName})
        out = [copy.deepcopy(i) for i in self.items.values() if evalCond(KeyConditionExpression, i)]
        if FilterExpression is not None:
            out = [i for i in out if evalCond(FilterExpression, i)]
        sortKey = "createdAt" if IndexName == "byEntity" else "SK"
        out.sort(key=lambda i: i.get(sortKey, ""), reverse=not ScanIndexForward)
        return {"Items": out}


class FakeS3:
    """Objects: key -> {"Body": bytes, "ContentType", "Metadata"}."""

    def __init__(self):
        self.objects = {}
        self.posts = []
        self.deleted = []
        # What HEAD on a missing key returns. Real S3 answers 403 (not 404)
        # when the caller lacks an unconditioned s3:ListBucket.
        self.missingHeadCode = "404"

    def generate_presigned_post(self, Bucket, Key, Fields, Conditions, ExpiresIn):
        self.posts.append({"Bucket": Bucket, "Key": Key, "Fields": Fields, "Conditions": Conditions,
                           "ExpiresIn": ExpiresIn})
        return {"url": f"https://{Bucket or 'bucket'}.s3.amazonaws.com/", "fields": {**Fields, "key": Key}}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        return f"https://signed/{Params['Key']}?op={op}"

    def simulatePost(self, key, body=b"x" * 10):
        post = [p for p in self.posts if p["Key"] == key][-1]
        meta = {k[len("x-amz-meta-"):]: v for k, v in post["Fields"].items() if k.startswith("x-amz-meta-")}
        self.objects[key] = {"Body": body, "ContentType": post["Fields"]["Content-Type"], "Metadata": meta}

    def head_object(self, Bucket, Key):
        o = self.objects.get(Key)
        if not o:
            raise ClientError({"Error": {"Code": self.missingHeadCode, "Message": "x"}}, "HeadObject")
        return {"ContentLength": len(o["Body"]), "ContentType": o["ContentType"], "Metadata": dict(o["Metadata"])}

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)
        self.objects.pop(Key, None)

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        from datetime import datetime, timezone
        contents = [{"Key": k, "Size": len(o["Body"]), "LastModified": datetime(2026, 12, 1, tzinfo=timezone.utc)}
                    for k, o in sorted(self.objects.items()) if k.startswith(Prefix)]
        return {"Contents": contents, "IsTruncated": False}

    def upload_fileobj(self, fileobj, Bucket, Key, ExtraArgs=None):
        data = b""
        while True:
            chunk = fileobj.read(8)
            if not chunk:
                break
            data += chunk
        extra = ExtraArgs or {}
        self.objects[Key] = {"Body": data, "ContentType": extra.get("ContentType", ""),
                             "Metadata": extra.get("Metadata", {})}


class FakeSQS:
    def __init__(self):
        self.sent = []
        self.fail = None

    def send_message(self, QueueUrl, MessageBody):
        if self.fail:
            raise self.fail
        self.sent.append({"QueueUrl": QueueUrl, "MessageBody": MessageBody})
        return {"MessageId": str(len(self.sent))}


class FakeCognito:
    """users: sub -> {"enabled": bool, "groups": [..]}"""

    def __init__(self, users=None):
        self.users = dict(users or {})
        self.calls = []

    def admin_get_user(self, UserPoolId, Username):
        self.calls.append(("admin_get_user", Username))
        u = self.users.get(Username)
        if u is None:
            raise ClientError({"Error": {"Code": "UserNotFoundException", "Message": "x"}}, "AdminGetUser")
        return {"Username": Username, "Enabled": u.get("enabled", True),
                "UserAttributes": [{"Name": "sub", "Value": Username}]}

    def admin_list_groups_for_user(self, UserPoolId, Username):
        self.calls.append(("admin_list_groups_for_user", Username))
        u = self.users.get(Username) or {}
        return {"Groups": [{"GroupName": g} for g in u.get("groups", [])]}


__all__ = ["FakeGenTable", "FakeS3", "FakeSQS", "FakeCognito", "FakeSSM", "evalCond"]
