#!/usr/bin/env python3
"""Write approved bulk-site drafts straight to fus-main (LIVE: staging and prod share the table).

Mirrors handler.createSite / createCategory item shapes and the logo upload key pattern
(logos/new/<uuid>.<ext> in the media bucket). Dry run by default.

  AWS_PROFILE=echo9 .venv/bin/python scripts/bulk_sites_write.py docs/bulk-sites/drafts-X.json            # dry run
  AWS_PROFILE=echo9 .venv/bin/python scripts/bulk_sites_write.py docs/bulk-sites/drafts-X.json --apply    # write
  AWS_PROFILE=echo9 .venv/bin/python scripts/bulk_sites_write.py --undo docs/bulk-sites/created-X.json     # remove batch

Manifest: {"categories": [{id, name}], "sites": [{id, url, title, logoKey}]}. An existing manifest is appended to,
never truncated; each write is atomic and happens BEFORE the matching remote write. --undo also reads the old
plain-list-of-sites format.

Drafts: JSON array of {url, title, description, categories[], newCategories[], logoFile|null, exclude?}.
logoFile is resolved by basename against --logos-dir (default: <drafts dir>/logos) if the path is gone.
"""
import argparse, json, os, re, sys, uuid
from datetime import datetime, timezone

import boto3

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "lambda", "api"))
from site_urls import normalize_site_url  # noqa: E402  same normalizer as _findDuplicateSite
from bulk_sites_common import is_github  # noqa: E402

MIN_LOGO = 100
PIL_EXT = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}
CT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
      "webp": "image/webp", "svg": "image/svg+xml"}


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


def build_site_item(site_id, d, logo_key, category_ids, t):
    """Item shape written by handler.createSite (with descriptionAiGenerated, which the UI sends)."""
    item = {
        "PK": {"S": site_id}, "SK": {"S": "METADATA"}, "url": {"S": d["url"]},
        "title": {"S": d.get("title") or d["url"]}, "description": {"S": d.get("description", "")},
        "tags": {"L": []}, "categoryIds": {"L": [{"S": c} for c in category_ids]},
        "createdAt": {"S": t}, "updatedAt": {"S": t}, "entityType": {"S": "SITE"},
        "entitySk": {"S": site_id}, "totalStarsSum": {"N": "0"}, "totalStarsCount": {"N": "0"},
        "descriptionAiGenerated": {"BOOL": True},
    }
    if logo_key:
        item["logoKey"] = {"S": logo_key}
    return item


def build_category_item(cid, name, t):
    """Item shape written by handler.createCategory."""
    return {"PK": {"S": cid}, "SK": {"S": "METADATA"}, "name": {"S": name}, "description": {"S": ""},
            "entityType": {"S": "CATEGORY"}, "entitySk": {"S": cid}, "createdAt": {"S": t}, "updatedAt": {"S": t}}


def check_logo(path, ext):
    """Return an error string, or None if the logo looks fine."""
    if ext == "svg":
        txt = open(path, encoding="utf-8", errors="replace").read()
        if "<svg" not in txt.lower():
            return "svg has no <svg element"
        if re.search(r"<script|\son\w+\s*=", txt, re.I):
            return "svg contains <script> or on* attribute"
        return None
    try:
        from PIL import Image
        with Image.open(path) as im:
            fmt, (w, h) = im.format, im.size
            im.load()
    except Exception as e:
        return f"unreadable image ({e})"
    if PIL_EXT.get(fmt) != ("jpg" if ext == "jpeg" else ext):
        return f"extension .{ext} but image is {fmt}"
    if w < MIN_LOGO or h < MIN_LOGO:
        return f"too small ({w}x{h}, need {MIN_LOGO}x{MIN_LOGO})"
    return None


def load_manifest(path):
    """Existing manifest (new dict or old list-of-sites format) -> dict; empty if no file."""
    m = {"categories": [], "sites": []}
    if path and os.path.exists(path):
        raw = json.load(open(path))
        if isinstance(raw, list):
            m["sites"] = raw
        else:
            m["categories"], m["sites"] = raw.get("categories", []), raw.get("sites", [])
    return m


def save_manifest(path, m):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(m, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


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


def query_pk(ddb, table, pk):
    """Every item under one PK (METADATA + children), with logoKey projected."""
    out, kw = [], dict(TableName=table, KeyConditionExpression="PK = :pk",
                       ExpressionAttributeValues={":pk": {"S": pk}}, ProjectionExpression="PK, SK, logoKey")
    while True:
        r = ddb.query(**kw)
        out += r.get("Items", [])
        if "LastEvaluatedKey" not in r:
            return out
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def undo(args, ddb, s3):
    m = load_manifest(args.undo)
    removed = 0
    for r in m["sites"]:
        items = query_pk(ddb, args.table, r["id"])
        live_logo = next((i.get("logoKey", {}).get("S") for i in items if i["SK"]["S"] == "METADATA"), None)
        logos = [k for k in dict.fromkeys([live_logo, r.get("logoKey")]) if k]
        if not items:
            print("SKIP (site no longer exists):", r["id"], r.get("url"), "logos:", logos)
        else:
            print("delete", r["id"], r.get("url"), f"({len(items)} items)", "logos:", logos)
            removed += 1
        if args.apply:
            for i in items:
                ddb.delete_item(TableName=args.table, Key={"PK": i["PK"], "SK": i["SK"]})
            for k in logos:
                s3.delete_object(Bucket=args.bucket, Key=k)
    for c in m["categories"]:
        print("delete category", c["id"], c.get("name"))
        if args.apply:
            ddb.delete_item(TableName=args.table, Key={"PK": {"S": c["id"]}, "SK": {"S": "METADATA"}})
    print("(dry run, add --apply)" if not args.apply else f"removed {removed} sites, {len(m['categories'])} categories")


def plan_drafts(drafts, cats, existing, logos_dir):
    """Validate drafts. Returns (plan, new_category_names, problems). Mutates `existing` with planned urls.

    cats: {name: PK} of live categories. Names in `categories` must already exist (case-insensitive, stripped);
    only `newCategories` may be created, reusing a live category when the name matches one.
    """
    lower = {n.strip().lower(): n for n in cats}
    new_names, problems, plan = {}, [], []  # new_names: lowercased -> display name
    for d in drafts:
        norm = normalize_site_url(d["url"])
        if norm in existing:
            print("SKIP duplicate (in batch)" if norm in {p[3] for p in plan} else "SKIP duplicate:", d["url"])
            continue
        existing.add(norm)
        d_cats = list(d.get("categories", []))
        if is_github(d["url"]) and "repo" not in {c.strip().lower() for c in d_cats}:
            d_cats.insert(0, "Repo")
        names = []
        for c in d_cats:
            k = c.strip().lower()
            if k in lower:
                names.append(lower[k])
            else:
                problems.append(f"unknown category {c!r} for {d['url']} (put it in newCategories if intended)")
        for c in d.get("newCategories", []):
            k = c.strip().lower()
            if k in lower:
                names.append(lower[k])
            else:
                new_names.setdefault(k, c.strip())
                names.append(k)  # resolved to display name after creation
        logo = d.get("logoFile")
        if logo and not os.path.exists(logo):
            logo = os.path.join(logos_dir, os.path.basename(logo))
        ext = None
        if logo and not os.path.exists(logo):
            problems.append(f"logo missing for {d['url']}: {d.get('logoFile')}")
        elif logo:
            ext = logo.rsplit(".", 1)[-1].lower()
            err = f"bad logo type {ext}" if ext not in CT else check_logo(logo, ext)
            if err:
                problems.append(f"logo problem for {d['url']}: {err}")
        plan.append((d, logo, ext, norm, names))
    return plan, new_names, problems


def run(args, ddb, s3):
    drafts = [d for d in json.load(open(args.drafts)) if not d.get("exclude")]
    base = os.path.dirname(os.path.abspath(args.drafts))
    logos_dir = args.logos_dir or os.path.join(base, "logos")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    manifest_path = args.manifest or os.path.join(base, f"created-{stamp}.json")

    cats = {c["name"]["S"]: c["PK"]["S"] for c in query_entity(ddb, args.table, "CATEGORY", "name")}
    existing = {normalize_site_url(i["url"]["S"]) for i in query_entity(ddb, args.table, "SITE", "url") if "url" in i}

    plan, new_names, problems = plan_drafts(drafts, cats, existing, logos_dir)
    if problems:
        sys.exit("ABORT:\n  " + "\n  ".join(problems))

    print(f"table={args.table} bucket={args.bucket} sites={len(plan)} new categories={sorted(new_names.values())}")
    for d, logo, _, _, names in plan:
        print(f"  {(d.get('title') or d['url'])[:40]:40} {d['url']}  cats={[new_names.get(n, n) for n in names]}"
              f"  logo={'yes' if logo else 'no'}")
    if not args.apply:
        print("(dry run, add --apply to write)")
        return

    m = load_manifest(manifest_path)
    save_manifest(manifest_path, m)
    for k, name in new_names.items():
        cid = f"CATEGORY#{uuid.uuid4()}"
        m["categories"].append({"id": cid, "name": name})
        save_manifest(manifest_path, m)  # record before the write so it stays undoable
        ddb.put_item(TableName=args.table, Item=build_category_item(cid, name, now()))
        cats[name] = cid
        new_names[k] = name
        print("created category", name, cid)

    created = 0
    for d, logo, ext, _, names in plan:
        site_id = f"SITE#{uuid.uuid4()}"
        logo_key = f"logos/new/{uuid.uuid4()}.{'jpg' if ext == 'jpeg' else ext}" if logo else None
        m["sites"].append({"id": site_id, "url": d["url"], "title": d.get("title") or d["url"], "logoKey": logo_key})
        save_manifest(manifest_path, m)  # pending entry first: orphaned S3 objects stay traceable
        if logo:
            with open(logo, "rb") as f:
                s3.put_object(Bucket=args.bucket, Key=logo_key, Body=f.read(), ContentType=CT[ext])
        ids = [cats[new_names.get(n, n)] for n in dict.fromkeys(names)]
        ddb.put_item(TableName=args.table, Item=build_site_item(site_id, d, logo_key, ids, now()),
                     ConditionExpression="attribute_not_exists(PK)")
        created += 1
        print("created", site_id, d["url"])
    print(f"done: {created} sites; manifest {manifest_path}")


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
    if not args.drafts:
        ap.error("drafts file required")
    return run(args, ddb, s3)


if __name__ == "__main__":
    main()
