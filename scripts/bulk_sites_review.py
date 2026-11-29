"""Bulk-sites review page builder (see .claude/skills/bulk-sites-add/SKILL.md).

  python3 scripts/bulk_sites_review.py <workdir> <out.html>

Reads <workdir>/drafts/batch_*.json, applies <workdir>/drafts/{content,logo,user}_fixes.json
(objects keyed by the ORIGINAL url; a patch may change "url"), forces "Repo" onto github.com
URLs, writes <workdir>/drafts/all.json and a self-contained HTML page (logos inlined as data
URIs, Reviewed/Exclude checkboxes kept in localStorage, "Copy excluded list" button).
"""
import base64, glob, html, json, mimetypes, os, sys
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bulk_sites_common import is_github  # noqa: E402

SP = os.path.abspath(sys.argv[1])
OUT = sys.argv[2]
items = [x for f in sorted(glob.glob(f"{SP}/drafts/batch_*.json")) for x in json.load(open(f))]
fixes = {}
for name in ("content_fixes", "logo_fixes", "user_fixes"):
    p = f"{SP}/drafts/{name}.json"
    for url, patch in (json.load(open(p)) if os.path.exists(p) else {}).items():
        fixes.setdefault(url, {}).update(patch)
for it in items:
    it.update(fixes.get(it["url"], {}))  # may replace url (spooty)
    cats = it.setdefault("categories", [])
    if is_github(it["url"]) and "Repo" not in cats:
        cats.insert(0, "Repo")
json.dump(items, open(f"{SP}/drafts/all.json", "w"), indent=2)

e = html.escape


def safe_url(u):
    return urlparse(u or "").scheme in ("http", "https")


def link(u, text):
    if safe_url(u):
        return f'<a href="{e(u)}" target="_blank" rel="noopener">{e(text)}</a>'
    return e(text)


def logo(it):
    p = it.get("logoFile")
    logos_root = os.path.realpath(os.path.join(SP, "logos"))
    if not p or not os.path.realpath(p).startswith(logos_root + os.sep) or not os.path.isfile(p):
        return '<div class="nologo">no logo</div>'
    mt = mimetypes.guess_type(p)[0] or "image/png"
    return f'<img src="data:{mt};base64,{base64.b64encode(open(p, "rb").read()).decode()}" alt="">'

cards = []
for i, it in enumerate(items):
    cats = "".join(f'<span class="cat">{e(c)}</span>' for c in it.get("categories", []))
    cats += "".join(f'<span class="cat new">+ {e(c)} (new)</span>' for c in it.get("newCategories", []))
    flags = "".join(f'<span class="flag">⚠ {e(f)}</span>' for f in it.get("flags", []))
    excl = bool(it.get("exclude"))
    mark = '<div class="flag">EXCLUDED (won\'t be written)</div>' if excl else ""
    cards.append(f'''<article data-url="{e(it["url"])}"{' class="excluded"' if excl else ""}>
  <div class="logo">{logo(it)}</div>
  <div class="body">
    {mark}
    <h2>{i+1}. {link(it["url"], it.get("title") or it["url"])}</h2>
    <div class="url">{link(it["url"], it["url"])}</div>
    <p>{e(it.get("description",""))}</p>
    <div class="tags">{cats}</div>
    <div class="tags">{flags}</div>
    <div class="note">Logo: {e(it.get("logoNote") or "")} {link(it.get("logoSource"), "source") if safe_url(it.get("logoSource")) else ""}</div>
  </div>
  <div class="ctl">
    <label><input type="checkbox" class="rev"> Reviewed</label>
    <label class="skipl"><input type="checkbox" class="skip"> Exclude</label>
  </div>
</article>''')

n_write = sum(not it.get("exclude") for it in items)
page = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Bulk Sites Review</title>
<style>
:root{{--bg:#fafafa;--card:#fff;--fg:#1a1a1a;--mute:#666;--line:#e3e3e3;--cat:#eef2ff;--catfg:#3730a3;--new:#fef3c7;--flag:#fee2e2;--flagfg:#991b1b}}
@media (prefers-color-scheme:dark){{:root{{--bg:#111;--card:#1b1b1b;--fg:#eee;--mute:#999;--line:#333;--cat:#262a4a;--catfg:#c7d2fe;--new:#4a3b10;--flag:#4a1d1d;--flagfg:#fecaca}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;margin:0;padding:16px;max-width:980px;margin:auto}}
header{{position:sticky;top:0;background:var(--bg);padding:8px 0;border-bottom:1px solid var(--line);display:flex;gap:12px;align-items:center;flex-wrap:wrap;z-index:1}}
h1{{font-size:20px;margin:0;flex:1}}
article{{display:grid;grid-template-columns:96px 1fr auto;gap:16px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:12px 0}}
article.excluded{{opacity:.5;outline:2px solid var(--flagfg)}} article.done{{opacity:.55}} article.skipped{{outline:2px dashed var(--flagfg)}}
.logo img,.nologo{{width:96px;height:96px;object-fit:contain;border-radius:8px;background:#fff;border:1px solid var(--line)}}
.nologo{{display:grid;place-items:center;color:#999;font-size:12px}}
h2{{font-size:17px;margin:0}} a{{color:inherit}} .url{{font-size:12px;color:var(--mute);word-break:break-all}}
p{{margin:8px 0}} .tags{{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0}}
.cat{{background:var(--cat);color:var(--catfg);padding:2px 8px;border-radius:99px;font-size:12px}}
.cat.new{{background:var(--new);color:inherit}} .flag{{background:var(--flag);color:var(--flagfg);padding:2px 8px;border-radius:4px;font-size:12px}}
.note{{font-size:12px;color:var(--mute)}} .ctl{{display:flex;flex-direction:column;gap:8px;white-space:nowrap}}
button{{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}}
@media (max-width:640px){{article{{grid-template-columns:64px 1fr}} .logo img,.nologo{{width:64px;height:64px}} .ctl{{grid-column:1/-1;flex-direction:row}}}}
</style></head><body>
<header><h1>Bulk sites review: {n_write} to write, {len(items) - n_write} excluded</h1><span id="count"></span>
<button id="copy">Copy excluded list</button></header>
{"".join(cards)}
<script>
const K='bulk-sites-review:'+location.pathname;
let st={{}}; try{{st=JSON.parse(localStorage.getItem(K))||{{}}}}catch(e){{}}
const save=()=>{{try{{localStorage.setItem(K,JSON.stringify(st))}}catch(e){{}}}};
const arts=[...document.querySelectorAll('article')];
function paint(){{let r=0,s=0;arts.forEach(a=>{{const v=st[a.dataset.url]||{{}};a.querySelector('.rev').checked=!!v.rev;a.querySelector('.skip').checked=!!v.skip;
a.classList.toggle('done',!!v.rev);a.classList.toggle('skipped',!!v.skip);r+=!!v.rev;s+=!!v.skip}});
document.getElementById('count').textContent=`${{r}}/${{arts.length}} reviewed · ${{s}} excluded`}}
arts.forEach(a=>a.querySelectorAll('input').forEach(i=>i.onchange=()=>{{const v=st[a.dataset.url]||(st[a.dataset.url]={{}});v[i.className]=i.checked;save();paint()}}));
document.getElementById('copy').onclick=()=>{{const t=arts.filter(a=>(st[a.dataset.url]||{{}}).skip).map(a=>a.dataset.url).join('\\n')||'(none excluded)';
navigator.clipboard.writeText(t).then(()=>alert('Copied:\\n'+t),()=>prompt('Copy this:',t))}};
paint();
</script></body></html>'''
open(OUT, "w").write(page)
print(f"{len(items)} items -> {OUT}")
