"""In-memory fakes for the Content Studio tests: a boto3-resource-style
DynamoDB Table (evaluates real boto3.dynamodb.conditions objects) and an SSM
client that records every call."""
import copy
from decimal import Decimal

from botocore.exceptions import ClientError


def _clientError(code, op):
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


def _assertDynamoSafe(value, path="item"):
    """Mimic boto3's serializer: raw floats are rejected in production."""
    if isinstance(value, float):
        raise TypeError(f"Float types are not supported. Use Decimal types instead. ({path})")
    if isinstance(value, dict):
        for k, v in value.items():
            _assertDynamoSafe(v, f"{path}.{k}")
    if isinstance(value, list):
        for i, v in enumerate(value):
            _assertDynamoSafe(v, f"{path}[{i}]")


def _eval(cond, item):
    expr = cond.get_expression()
    op = expr["operator"]
    vals = expr["values"]
    if op == "AND":
        return _eval(vals[0], item) and _eval(vals[1], item)
    if op == "OR":
        return _eval(vals[0], item) or _eval(vals[1], item)
    if op == "=":
        return item.get(vals[0].name) == vals[1]
    if op == "attribute_not_exists":
        return vals[0].name not in item
    if op == "attribute_exists":
        return vals[0].name in item
    if op == "begins_with":
        v = item.get(vals[0].name)
        return isinstance(v, str) and v.startswith(vals[1])
    raise NotImplementedError(op)


class FakeContentTable:
    def __init__(self):
        self.items = {}
        self.queries = []
        self.writes = []
        self.gets = []

    def put_item(self, Item, ConditionExpression=None):
        _assertDynamoSafe(Item)
        key = (Item["PK"], Item["SK"])
        exists = key in self.items
        if ConditionExpression == "attribute_not_exists(PK)" and exists:
            raise _clientError("ConditionalCheckFailedException", "PutItem")
        if ConditionExpression == "attribute_exists(PK)" and not exists:
            raise _clientError("ConditionalCheckFailedException", "PutItem")
        if ConditionExpression is not None and not isinstance(ConditionExpression, str):
            # boto3 condition object (e.g. Attr("status").eq(...)): evaluated
            # against the stored item; a missing item never matches.
            if not exists or not _eval(ConditionExpression, self.items[key]):
                raise _clientError("ConditionalCheckFailedException", "PutItem")
        self.writes.append(("put", copy.deepcopy(Item)))
        self.items[key] = copy.deepcopy(Item)

    def get_item(self, Key, ConsistentRead=False):
        self.gets.append({"Key": dict(Key), "ConsistentRead": ConsistentRead})
        it = self.items.get((Key["PK"], Key["SK"]))
        return {"Item": copy.deepcopy(it)} if it else {}

    def delete_item(self, Key, ConditionExpression=None):
        key = (Key["PK"], Key["SK"])
        if ConditionExpression is not None and not _eval(ConditionExpression, self.items.get(key) or {}):
            raise _clientError("ConditionalCheckFailedException", "DeleteItem")
        self.writes.append(("delete", dict(Key)))
        self.items.pop(key, None)

    def query(self, KeyConditionExpression, IndexName=None, FilterExpression=None,
              ScanIndexForward=True, ExclusiveStartKey=None):
        self.queries.append({"IndexName": IndexName})
        out = [copy.deepcopy(i) for i in self.items.values() if _eval(KeyConditionExpression, i)]
        if FilterExpression is not None:
            out = [i for i in out if _eval(FilterExpression, i)]
        sortKey = "createdAt" if IndexName == "byEntity" else "SK"
        out.sort(key=lambda i: i.get(sortKey, ""), reverse=not ScanIndexForward)
        return {"Items": out}


class _Paginator:
    def __init__(self, ssm):
        self.ssm = ssm

    def paginate(self, **kwargs):
        self.ssm.calls.append(("get_parameters_by_path", kwargs))
        path = kwargs["Path"].rstrip("/") + "/"
        typeFilter = None
        for f in kwargs.get("ParameterFilters") or []:
            if f["Key"] == "Type":
                typeFilter = set(f["Values"])
        params = []
        for name, p in sorted(self.ssm.params.items()):
            if not name.startswith(path):
                continue
            if typeFilter and p["Type"] not in typeFilter:
                continue
            value = p["Value"] if p["Type"] == "String" or kwargs.get("WithDecryption") else "ENCRYPTED-BLOB"
            params.append({"Name": name, "Type": p["Type"], "Value": value})
        # two pages, to exercise pagination
        mid = len(params) // 2
        return [{"Parameters": params[:mid]}, {"Parameters": params[mid:]}]


class FakeSSM:
    def __init__(self):
        self.params = {}
        self.calls = []
        self.failPut = None
        self.failGet = None

    def put_parameter(self, **kwargs):
        self.calls.append(("put_parameter", {k: v for k, v in kwargs.items() if k != "Value"}))
        if self.failPut:
            raise self.failPut
        if kwargs["Name"] in self.params and not kwargs.get("Overwrite"):
            raise _clientError("ParameterAlreadyExists", "PutParameter")
        self.params[kwargs["Name"]] = {"Type": kwargs["Type"], "Value": kwargs["Value"]}

    def get_parameter(self, Name, WithDecryption=False):
        self.calls.append(("get_parameter", {"Name": Name, "WithDecryption": WithDecryption}))
        p = self.params.get(Name)
        if not p:
            raise _clientError("ParameterNotFound", "GetParameter")
        value = p["Value"] if (p["Type"] == "String" or WithDecryption) else "ENCRYPTED-BLOB"
        return {"Parameter": {"Name": Name, "Type": p["Type"], "Value": value}}

    def get_parameters(self, Names, WithDecryption=False):
        self.calls.append(("get_parameters", {"Names": list(Names), "WithDecryption": WithDecryption}))
        if len(Names) > 10:  # real SSM rejects > 10 names
            raise _clientError("ValidationException", "GetParameters")
        if self.failGet:
            raise self.failGet
        found, invalid = [], []
        for name in Names:
            p = self.params.get(name)
            if not p:
                invalid.append(name)
                continue
            value = p["Value"] if (p["Type"] == "String" or WithDecryption) else "ENCRYPTED-BLOB"
            found.append({"Name": name, "Type": p["Type"], "Value": value})
        return {"Parameters": found, "InvalidParameters": invalid}

    def delete_parameter(self, Name):
        self.calls.append(("delete_parameter", {"Name": Name}))
        if Name not in self.params:
            raise _clientError("ParameterNotFound", "DeleteParameter")
        del self.params[Name]

    def get_paginator(self, name):
        assert name == "get_parameters_by_path"
        return _Paginator(self)


__all__ = ["FakeContentTable", "FakeSSM", "Decimal"]
