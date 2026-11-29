#!/usr/bin/env python3
"""Write approved bulk-site drafts straight to fus-main (LIVE: staging and prod share the table).

Mirrors handler.createSite / createCategory item shapes and the logo upload key pattern
(logos/new/<uuid>.<ext> in the media bucket). Dry run by default.

  AWS_PROFILE=echo9 .venv/bin/python scripts/bulk_sites_write.py docs/bulk-sites/drafts-X.json            # dry run
  AWS_PROFILE=echo9 .venv/bin/python scripts/bulk_sites_write.py docs/bulk-sites/drafts-X.json --apply    # write
  AWS_PROFILE=echo9 .venv/bin/python scripts/bulk_sites_write.py --undo docs/bulk-sites/created-X.json     # remove batch

Drafts: JSON array of {url, title, description, categories[], newCategories[], logoFile|null, exclude?}.
logoFile is resolved by basename against --logos-dir (default: <drafts dir>/logos) if the path is gone.
"""
import argparse, json, os, sys, uuid
from datetime import datetime, timezone

import boto3

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "lambda", "api"))
from site_urls import normalize_site_url  # noqa: E402  same normalizer as _findDuplicateSite

CT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
      "webp": "image/webp", "svg": "image/svg+xml"}


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


def query_entity(ddb, table, etype, attr):
    """All items of one entityType via byEntity, projecting PK + one attribute."""
    out, kw = [], dict(TableName=table, IndexName="byEntity", KeyConditionExpression="entityType = :t",
                       ExpressionAttributeValues={":t": {"S": etype}}, ProjectionExpression="PK, #a",
                       ExpressionAttributeNames={"#a": attr})
    while True:
        r = ddb.query(**kw)
        out += r["Items"]
        if "LastEvaluatedKey" not in r:
            return out
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def undo(args, ddb, s3):
    rows = json.load(open(args.undo))
    for r in rows:
        print("delete", r["id"], r["url"])
        if args.apply:
            ddb.delete_item(TableName=args.table, Key={"PK": {"S": r["id"]}, "SK": {"S": "METADATA"}})
            if r.get("logoKey"):
                s3.delete_object(Bucket=args.bucket, Key=r["logoKey"])
    print("(dry run, add --apply)" if not args.apply else f"removed {len(rows)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("drafts", nargs="?")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo", help="manifest from a previous --apply run")
    ap.add_argument("--table", default="fus-main")
    ap.add_argument("--bucket", default="fus-media")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--logos-dir")
    ap.add_argument("--manifest")
    args = ap.parse_args()

    ddb = boto3.client("dynamodb", region_name=args.region)
    s3 = boto3.client("s3", region_name=args.region)
    if args.undo:
        return undo(args, ddb, s3)

    drafts = [d for d in json.load(open(args.drafts)) if not d.get("exclude")]
    base = os.path.dirname(os.path.abspath(args.drafts))
    logos_dir = args.logos_dir or os.path.join(base, "logos")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    manifest = args.manifest or os.path.join(base, f"created-{stamp}.json")

    cats = {c["name"]["S"]: c["PK"]["S"] for c in query_entity(ddb, args.table, "CATEGORY", "name")}
    existing = {normalize_site_url(i["url"]["S"]) for i in query_entity(ddb, args.table, "SITE", "url") if "url" in i}

    # Validate everything before writing anything.
    wanted = {c for d in drafts for c in d.get("categories", []) + d.get("newCategories", [])}
    missing_cats = sorted(wanted - cats.keys())
    problems, plan = [], []
    for d in drafts:
        if normalize_site_url(d["url"]) in existing:
            print("SKIP duplicate:", d["url"])
            continue
        logo = d.get("logoFile")
        if logo and not os.path.exists(logo):
            logo = os.path.join(logos_dir, os.path.basename(logo))
        if logo and not os.path.exists(logo):
            problems.append(f"logo missing for {d['url']}: {d.get('logoFile')}")
        ext = logo.rsplit(".", 1)[-1].lower() if logo else None
        if logo and ext not in CT:
            problems.append(f"bad logo type {ext} for {d['url']}")
        plan.append((d, logo, ext))
    if problems:
        sys.exit("ABORT:\n  " + "\n  ".join(problems))

    print(f"table={args.table} bucket={args.bucket} sites={len(plan)} new categories={missing_cats}")
    for d, logo, _ in plan:
        print(f"  {d['title'][:40]:40} {d['url']}  cats={d.get('categories', []) + d.get('newCategories', [])}"
              f"  logo={'yes' if logo else 'no'}")
    if not args.apply:
        print("(dry run, add --apply to write)")
        return

    for name in missing_cats:
        cid = f"CATEGORY#{uuid.uuid4()}"
        t = now()
        ddb.put_item(TableName=args.table, Item={
            "PK": {"S": cid}, "SK": {"S": "METADATA"}, "name": {"S": name}, "description": {"S": ""},
            "entityType": {"S": "CATEGORY"}, "entitySk": {"S": cid}, "createdAt": {"S": t}, "updatedAt": {"S": t}})
        cats[name] = cid
        print("created category", name, cid)

    created = []
    for d, logo, ext in plan:
        site_id = f"SITE#{uuid.uuid4()}"
        logo_key = None
        if logo:
            logo_key = f"logos/new/{uuid.uuid4()}.{'jpg' if ext == 'jpeg' else ext}"
            with open(logo, "rb") as f:
                s3.put_object(Bucket=args.bucket, Key=logo_key, Body=f.read(), ContentType=CT[ext])
        t = now()
        names = d.get("categories", []) + d.get("newCategories", [])
        item = {
            "PK": {"S": site_id}, "SK": {"S": "METADATA"}, "url": {"S": d["url"]},
            "title": {"S": d.get("title") or d["url"]}, "description": {"S": d.get("description", "")},
            "tags": {"L": []}, "categoryIds": {"L": [{"S": cats[n]} for n in dict.fromkeys(names)]},
            "createdAt": {"S": t}, "updatedAt": {"S": t}, "entityType": {"S": "SITE"},
            "entitySk": {"S": site_id}, "totalStarsSum": {"N": "0"}, "totalStarsCount": {"N": "0"},
            "descriptionAiGenerated": {"BOOL": True},
        }
        if logo_key:
            item["logoKey"] = {"S": logo_key}
        ddb.put_item(TableName=args.table, Item=item, ConditionExpression="attribute_not_exists(PK)")
        created.append({"id": site_id, "url": d["url"], "title": d.get("title"), "logoKey": logo_key})
        json.dump(created, open(manifest, "w"), indent=2)  # rewrite each time: partial runs stay undoable
        print("created", site_id, d["url"])
    print(f"done: {len(created)} sites; manifest {manifest}")


if __name__ == "__main__":
    main()
