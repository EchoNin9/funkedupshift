"""scripts/bulk_sites_write.py: item shapes match handler.createSite, dedupe, manifest, undo, category abort."""
import importlib.util
import json
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src" / "lambda"))


def _load():
    spec = importlib.util.spec_from_file_location("bulk_sites_write", ROOT / "scripts" / "bulk_sites_write.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


W = _load()


def _types(item):
    return {k: next(iter(v)) for k, v in item.items()}


def _fake_ddb(cats=(), sites=()):
    """query() stub: byEntity -> categories/sites, PK query -> items for known site ids."""
    ddb = MagicMock()

    def query(**kw):
        if kw.get("IndexName") == "byEntity":
            et = kw["ExpressionAttributeValues"][":t"]["S"]
            return {"Items": [{"PK": {"S": f"CATEGORY#{n}"}, "name": {"S": n}} for n in cats] if et == "CATEGORY"
                    else [{"PK": {"S": f"SITE#x{i}"}, "url": {"S": u}} for i, u in enumerate(sites)]}
        pk = kw["ExpressionAttributeValues"][":pk"]["S"]
        if pk == "SITE#gone":
            return {"Items": []}
        return {"Items": [{"PK": {"S": pk}, "SK": {"S": "METADATA"}, "logoKey": {"S": "logos/new/live.png"}},
                          {"PK": {"S": pk}, "SK": {"S": "TAG#a"}}]}
    ddb.query.side_effect = query
    return ddb


def _args(tmp_path, drafts, **kw):
    p = tmp_path / "drafts.json"
    p.write_text(json.dumps(drafts))
    return Namespace(drafts=str(p), apply=False, undo=None, table="t", bucket="b", region="r",
                     logos_dir=None, manifest=str(tmp_path / "m.json"), **kw)


def test_site_item_matches_createSite():
    body = {"url": "https://a.example", "title": "A", "description": "d", "tags": [], "categoryIds": ["CATEGORY#1"],
            "logoKey": "logos/new/x.png", "descriptionAiGenerated": True}
    event = {"rawPath": "/sites", "body": json.dumps(body), "requestContext": {"http": {"method": "POST", "path": "/sites"},
             "authorizer": {"jwt": {"claims": {"sub": "u", "email": "a@example.com", "cognito:groups": "manager"}}}}}
    ddb = MagicMock()
    ddb.query.return_value = {"Items": []}
    with patch("api.handler.TABLE_NAME", "t"), patch("boto3.client", return_value=ddb):
        from api.handler import createSite
        assert createSite(event)["statusCode"] == 201
    handler_item = ddb.put_item.call_args.kwargs["Item"]
    mine = W.build_site_item("SITE#1", {"url": "https://a.example", "title": "A", "description": "d"},
                             "logos/new/x.png", ["CATEGORY#1"], "2026-01-01T00:00:00Z")
    assert _types(mine) == _types(handler_item)
    cat = W.build_category_item("CATEGORY#1", "N", "2026-01-01T00:00:00Z")
    assert set(cat) >= {"PK", "SK", "name", "description", "entityType", "entitySk", "createdAt", "updatedAt"}


def test_in_batch_dedupe(tmp_path, capsys):
    d = lambda u: {"url": u, "title": "t", "categories": [], "logoFile": None}
    args = _args(tmp_path, [d("https://dup.example/"), d("http://www.dup.example")])
    W.run(args, _fake_ddb(), MagicMock())
    out = capsys.readouterr().out
    assert "SKIP duplicate (in batch)" in out and "sites=1 " in out


def test_manifest_appends(tmp_path):
    args = _args(tmp_path, [{"url": "https://n.example", "title": "N", "categories": []}])
    args.apply = True
    Path(args.manifest).write_text(json.dumps({"categories": [], "sites": [{"id": "SITE#old", "url": "u"}]}))
    ddb = _fake_ddb()
    W.run(args, ddb, MagicMock())
    m = json.loads(Path(args.manifest).read_text())
    assert [s["id"] for s in m["sites"]][0] == "SITE#old" and len(m["sites"]) == 2
    assert ddb.put_item.call_count == 1


def test_undo_old_list_format(tmp_path):
    p = tmp_path / "old.json"
    p.write_text(json.dumps([{"id": "SITE#a", "url": "u", "logoKey": "logos/new/old.png"},
                             {"id": "SITE#gone", "url": "g"}]))
    ddb, s3 = _fake_ddb(), MagicMock()
    args = Namespace(undo=str(p), apply=True, table="t", bucket="b")
    W.undo(args, ddb, s3)
    assert ddb.delete_item.call_count == 2  # METADATA + TAG child of SITE#a; SITE#gone skipped
    assert {c.kwargs["Key"] for c in s3.delete_object.call_args_list} == {"logos/new/live.png", "logos/new/old.png"}


def test_unknown_category_aborts(tmp_path):
    args = _args(tmp_path, [{"url": "https://n.example", "title": "N", "categories": ["Nope"]}])
    args.apply = True
    ddb = _fake_ddb(cats=["Tools"])
    with pytest.raises(SystemExit) as e:
        W.run(args, ddb, MagicMock())
    assert "Nope" in str(e.value)
    ddb.put_item.assert_not_called()
