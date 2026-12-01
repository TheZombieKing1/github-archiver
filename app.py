"""GitHub Archiver - watches GitHub repos and archives ZIP snapshots.

Single process: a Flask web UI plus one background worker thread.
Archives go to DATA_DIR (can be NFS), the SQLite database to CONFIG_DIR
(keep that on local disk: SQLite locking is unreliable on NFS).

Without GITHUB_TOKEN it does not use the GitHub API at all: it reads the git
ref list, the releases feed and the normal download URLs on github.com.
With GITHUB_TOKEN it uses the REST API (needed for private repositories).
"""
import html
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urljoin

import requests
from flask import Flask, abort, redirect, render_template_string, request, send_file, url_for
from werkzeug.utils import safe_join

DATA = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG = Path(os.environ.get("CONFIG_DIR", "/config"))
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")  # override for GitHub Enterprise
WEB = os.environ.get("GITHUB_URL", "https://github.com").rstrip("/")
DB = CONFIG / "archiver.db"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("archiver")
app = Flask(__name__)
wake = threading.Event()

# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos(
  id INTEGER PRIMARY KEY, owner TEXT, name TEXT,
  mode TEXT DEFAULT 'both',            -- repo | releases | both
  branch TEXT DEFAULT '',              -- '' = default branch
  interval_min INTEGER DEFAULT 60,
  keep_days INTEGER DEFAULT 30,        -- 0 = keep forever
  last_sha TEXT DEFAULT '', last_check INTEGER DEFAULT 0,
  status TEXT DEFAULT 'new', message TEXT DEFAULT '',
  added_at INTEGER, UNIQUE(owner, name));
CREATE TABLE IF NOT EXISTS archives(
  id INTEGER PRIMARY KEY, repo_id INTEGER, kind TEXT,   -- commit | release
  ref TEXT, title TEXT, path TEXT, size INTEGER,
  created_at INTEGER, pinned INTEGER DEFAULT 0, deleted_at INTEGER);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, ts INTEGER, repo TEXT, msg TEXT);
"""


def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def q(sql, *a):
    with closing(db()) as c:
        return c.execute(sql, a).fetchall()


def x(sql, *a):
    with closing(db()) as c, c:
        return c.execute(sql, a).lastrowid


def event(repo, msg):
    log.info("%s: %s", repo, msg)
    x("INSERT INTO events(ts, repo, msg) VALUES(?,?,?)", int(time.time()), repo, msg)
    x("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - 2000")


# ------------------------------------------------------------------ github

S = requests.Session()
S.headers.update({"Accept": "application/vnd.github+json",
                  "User-Agent": "github-archiver",
                  "X-GitHub-Api-Version": "2022-11-28"})
if TOKEN:
    S.headers["Authorization"] = f"Bearer {TOKEN}"


class Gone(Exception):
    """The repository no longer exists upstream (404 / DMCA 451)."""


def api(path, gone=False, **params):
    r = S.get(API + path, params=params, timeout=30)
    if gone and r.status_code in (404, 451):
        raise Gone(f"HTTP {r.status_code}")
    if r.status_code in (403, 429) and r.headers.get("X-RateLimit-Remaining") == "0":
        reset = datetime.fromtimestamp(int(r.headers.get("X-RateLimit-Reset", "0")))
        raise RuntimeError(f"GitHub rate limit hit, resets {reset:%H:%M}")
    r.raise_for_status()
    return r.json()


def download(url, dest, accept=None):
    """Stream to a .part file, then rename, so a half download never looks complete."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    with S.get(url, headers={"Accept": accept} if accept else None, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    tmp.replace(dest)
    return dest.stat().st_size


def safe(s):
    return re.sub(r"[^\w.\-]+", "_", s).lstrip(".") or "_"


def add_archive(repo, kind, ref, title, path, size):
    x("INSERT INTO archives(repo_id, kind, ref, title, path, size, created_at) VALUES(?,?,?,?,?,?,?)",
      repo["id"], kind, ref, title, str(path.relative_to(DATA)), size, int(time.time()))


def iso(t):
    return datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()


# Two interchangeable sources. Each has:
#   probe(full)              -> ctx, raises Gone if the repo no longer exists
#   head(full, branch, ctx)  -> (branch, sha, title, zip_url)
#   releases(full)           -> newest first: dict(tag, name, published, zip_url, assets=callable)
#                               where assets() -> [(file_name, url, accept_header)]

def api_probe(full):
    return api(f"/repos/{full}", gone=True)["default_branch"]


def api_head(full, branch, default_branch):
    branch = branch or default_branch
    c = api(f"/repos/{full}/commits/{branch}")
    title = (c["commit"]["message"] or "").splitlines()[0][:120]
    return branch, c["sha"], title, f"{API}/repos/{full}/zipball/{c['sha']}"


def api_releases(full):
    return [dict(tag=r["tag_name"], name=r["name"] or r["tag_name"],
                 published=iso(r["published_at"] or r["created_at"]), zip_url=r["zipball_url"],
                 assets=lambda r=r: [(a["name"], a["url"], "application/octet-stream") for a in r["assets"]])
            for r in api(f"/repos/{full}/releases", per_page=30) if not r["draft"]]


def web(url, gone=False, missing_ok=False):
    r = S.get(url, headers={"Accept": "*/*"}, timeout=30)
    if gone and r.status_code in (401, 403, 404, 451):  # 401 = deleted or made private
        raise Gone(f"HTTP {r.status_code}")
    if missing_ok and r.status_code == 404:
        return None
    if r.status_code == 429:
        raise RuntimeError("GitHub is rate limiting this IP, will retry on the next check")
    r.raise_for_status()
    return r


def web_probe(full):
    """Ask the git endpoint for the ref list - the same request `git ls-remote` makes."""
    return web(f"{WEB}/{full}.git/info/refs?service=git-upload-pack", gone=True).content.decode(errors="replace")


def web_head(full, branch, refs):
    if not branch:
        m = re.search(r"symref=HEAD:refs/heads/([^\s\0]+)", refs)
        if not m:
            raise RuntimeError("repository is empty")
        branch = m[1]
    m = re.search(r"([0-9a-f]{40}) refs/heads/" + re.escape(branch) + r"\n", refs)
    if not m:
        raise RuntimeError(f"branch '{branch}' not found")
    return branch, m[1], "", f"{WEB}/{full}/archive/{m[1]}.zip"


def web_assets(full, tag):
    r = web(f"{WEB}/{full}/releases/expanded_assets/{quote(tag, safe='')}", missing_ok=True)
    hrefs = re.findall(r'href="([^"]*/releases/download/[^"]+)"', r.text) if r else []
    return [(unquote(h.rsplit("/", 1)[1]), urljoin(WEB, html.unescape(h)), None) for h in dict.fromkeys(hrefs)]


def web_releases(full):
    r = web(f"{WEB}/{full}/releases.atom", missing_ok=True)
    out, ns = [], {"a": "http://www.w3.org/2005/Atom"}
    for e in ET.fromstring(r.content).findall("a:entry", ns) if r else []:
        href = e.find("a:link", ns).get("href")
        if "/releases/tag/" not in href:
            continue
        tag = unquote(href.split("/releases/tag/", 1)[1])
        out.append(dict(tag=tag, name=e.findtext("a:title", tag, ns), published=iso(e.findtext("a:updated", "", ns)),
                        zip_url=f"{WEB}/{full}/archive/refs/tags/{quote(tag)}.zip",
                        assets=lambda tag=tag: web_assets(full, tag)))
    return out


SOURCE = (api_probe, api_head, api_releases) if TOKEN else (web_probe, web_head, web_releases)


def check_commits(repo, full, base, head, ctx):
    branch, sha, title, zip_url = head(full, repo["branch"], ctx)
    if sha == repo["last_sha"]:
        return
    dest = base / "commits" / f"{datetime.now():%Y%m%d-%H%M%S}_{sha[:7]}.zip"
    size = download(zip_url, dest)
    add_archive(repo, "commit", sha, f"{branch}: {title}" if title else branch, dest, size)
    x("UPDATE repos SET last_sha=? WHERE id=?", sha, repo["id"])
    event(full, f"archived commit {sha[:7]} on {branch}")


def check_releases(repo, full, base, releases):
    known = {r["ref"] for r in q("SELECT ref FROM archives WHERE repo_id=? AND kind='release'", repo["id"])}
    for i, rel in enumerate(releases(full)):
        # Releases from before the repo was added are skipped, except the newest one.
        if rel["tag"] in known or (i > 0 and rel["published"] < repo["added_at"]):
            continue
        d = base / "releases" / safe(rel["tag"])
        size = download(rel["zip_url"], d / "source.zip")
        assets = rel["assets"]()
        for name, url, accept in assets:
            size += download(url, d / safe(name), accept=accept)
        add_archive(repo, "release", rel["tag"], rel["name"], d, size)
        event(full, f"archived release {rel['tag']} ({len(assets)} assets)")


def check_repo(repo):
    full = f"{repo['owner']}/{repo['name']}"
    base = DATA / safe(repo["owner"]) / safe(repo["name"])
    probe, head, releases = SOURCE
    status, msg = "ok", ""
    try:
        ctx = probe(full)
        if repo["mode"] in ("repo", "both"):
            check_commits(repo, full, base, head, ctx)
        if repo["mode"] in ("releases", "both"):
            check_releases(repo, full, base, releases)
    except Gone as e:
        status, msg = "gone", f"Repository not found upstream ({e}). Archives are kept."
    except Exception as e:  # network, rate limit, disk full, ...
        status, msg = "error", str(e)[:300]
    if status != repo["status"] and status != "ok":
        event(full, f"{status}: {msg}")
    x("UPDATE repos SET status=?, message=?, last_check=? WHERE id=?",
      status, msg, int(time.time()), repo["id"])


# --------------------------------------------------------------- retention

def remove_files(rel_path):
    p = DATA / rel_path
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
    else:
        p.unlink(missing_ok=True)


def newest_ids():
    """Newest archive per repo and kind: never auto-removed."""
    return {r[0] for r in q("SELECT MAX(id) FROM archives WHERE deleted_at IS NULL GROUP BY repo_id, kind")}


def prune():
    now = int(time.time())
    newest = newest_ids()
    rows = q("""SELECT a.id, a.path, a.ref, r.owner, r.name FROM archives a JOIN repos r ON r.id = a.repo_id
                WHERE a.deleted_at IS NULL AND a.pinned = 0 AND r.keep_days > 0
                  AND r.status != 'gone' AND a.created_at < ? - r.keep_days * 86400""", now)
    for a in rows:
        if a["id"] in newest:
            continue
        remove_files(a["path"])
        x("UPDATE archives SET deleted_at=? WHERE id=?", now, a["id"])
        event(f"{a['owner']}/{a['name']}", f"removed expired archive {a['ref'][:12]}")


def worker():
    while True:
        try:
            for repo in q("SELECT * FROM repos WHERE last_check + interval_min * 60 <= ?", int(time.time())):
                check_repo(repo)
            prune()
        except Exception:
            log.exception("worker loop failed")
        wake.wait(30)
        wake.clear()


# ------------------------------------------------------------------ web UI

@app.template_filter("ts")
def fmt_ts(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"


@app.template_filter("size")
def fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


HEAD = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>GitHub Archiver</title><style>
body{font:15px system-ui,sans-serif;background:#14171c;color:#d7dce2;max-width:1100px;margin:24px auto;padding:0 16px}
a{color:#6cb6ff;text-decoration:none}a:hover{text-decoration:underline}h1{font-size:22px}h2{font-size:17px;margin-top:28px}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #2a3038;vertical-align:top}
th{color:#8b949e;font-weight:500;font-size:13px}form{display:inline}.box{background:#1b2027;border:1px solid #2a3038;border-radius:8px;padding:14px;margin:12px 0}
input,select,button{font:inherit;background:#0f1216;color:inherit;border:1px solid #39414b;border-radius:6px;padding:5px 9px}
button{cursor:pointer;background:#252c35}button:hover{background:#303945}button.danger{color:#ff8182}
input[type=number]{width:80px}label{margin-right:14px;white-space:nowrap}.muted{color:#8b949e;font-size:13px}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:#2a3038}
.ok{background:#1f4a2d}.gone{background:#6e3a12}.error{background:#6b2226}.pin{background:#3b3470}
</style><h1><a href="/">GitHub Archiver</a></h1>"""

INDEX = HEAD + """
<div class=box><form method=post action="/add">
<label>Repository <input name=repo placeholder="owner/name or GitHub URL" size=34 required></label>
<label>Watch <select name=mode><option value=both>Commits + releases<option value=repo>Whole repo (commits)<option value=releases>Releases only</select></label>
<label>Check every <input type=number name=interval_min value=60 min=5> min</label>
<label>Keep <input type=number name=keep_days value=30 min=0> days</label>
<button>Add</button></form>
<div class=muted style="margin-top:8px">Keep 0 days = keep forever. Saving to {{ data }} &mdash; {{ free|size }} free of {{ total|size }}.
Source: {{ 'GitHub API with token' if token else 'github.com directly, no API' }}.</div></div>
<table><tr><th>Repository<th>Watching<th>Status<th>Archives<th>Size<th>Keep<th>Last check</tr>
{% for r in repos %}<tr><td><a href="/repo/{{ r.id }}">{{ r.owner }}/{{ r.name }}</a>
<td>{{ {'both':'commits + releases','repo':'commits','releases':'releases'}[r.mode] }}
<td><span class="tag {{ r.status }}">{{ r.status }}</span> <span class=muted>{{ r.message }}</span>
<td>{{ r.n }}<td>{{ r.bytes|size }}<td>{{ r.keep_days ~ ' days' if r.keep_days else 'forever' }}<td>{{ r.last_check|ts }}</tr>
{% else %}<tr><td colspan=7 class=muted>No repositories yet.</tr>{% endfor %}</table>
<h2>Log</h2><table>{% for e in events %}<tr><td class=muted style="white-space:nowrap">{{ e.ts|ts }}<td>{{ e.repo }}<td>{{ e.msg }}</tr>{% endfor %}</table>"""

REPO = HEAD + """
<h2><a href="https://github.com/{{ r.owner }}/{{ r.name }}">{{ r.owner }}/{{ r.name }}</a>
<span class="tag {{ r.status }}">{{ r.status }}</span></h2>
{% if r.message %}<p>{{ r.message }}</p>{% endif %}
<div class=box><form method=post action="/repo/{{ r.id }}/settings">
<label>Watch <select name=mode>{% for v, t in [('both','Commits + releases'),('repo','Whole repo (commits)'),('releases','Releases only')] %}
<option value={{ v }} {{ 'selected' if r.mode == v }}>{{ t }}{% endfor %}</select></label>
<label>Branch <input name=branch value="{{ r.branch }}" placeholder="default" size=12></label>
<label>Check every <input type=number name=interval_min value={{ r.interval_min }} min=5> min</label>
<label>Keep <input type=number name=keep_days value={{ r.keep_days }} min=0> days</label>
<button>Save</button></form>
<form method=post action="/repo/{{ r.id }}/check"><button>Check now</button></form>
<div class=muted style="margin-top:8px">Last check {{ r.last_check|ts }}. The newest commit snapshot and newest release are never auto-removed.</div></div>
<table><tr><th>Type<th>Ref<th>Title<th>Archived<th>Size<th>Expires<th>Files<th></tr>
{% for a in archives %}<tr><td>{{ a.kind }}<td><code>{{ a.ref[:12] }}</code><td>{{ a.title }}<td>{{ a.created_at|ts }}<td>{{ a.size|size }}
<td>{% if a.deleted_at %}<span class=muted>removed {{ a.deleted_at|ts }}</span>
{% elif a.pinned %}<span class="tag pin">saved</span>
{% elif not r.keep_days %}never{% elif r.status == 'gone' %}never (upstream gone)
{% elif a.id in newest %}never (newest){% else %}{{ (a.created_at + r.keep_days * 86400)|ts }}{% endif %}
<td>{% for f in a.files %}<a href="/archive/{{ a.id }}/file/{{ f }}">{{ f }}</a><br>{% endfor %}
<td style="white-space:nowrap">{% if not a.deleted_at %}
<form method=post action="/archive/{{ a.id }}/pin"><button>{{ 'Unsave' if a.pinned else 'Save' }}</button></form>
<form method=post action="/archive/{{ a.id }}/delete" onsubmit="return confirm('Delete this archive from disk?')"><button class=danger>Delete</button></form>{% endif %}</tr>
{% else %}<tr><td colspan=8 class=muted>Nothing archived yet.</tr>{% endfor %}</table>
<h2>Stop watching</h2><form method=post action="/repo/{{ r.id }}/delete" onsubmit="return confirm('Remove this repository?')">
<label><input type=checkbox name=files value=1> also delete its archived files from disk</label> <button class=danger>Remove repository</button></form>"""


def get_repo(rid):
    rows = q("SELECT * FROM repos WHERE id=?", rid)
    return rows[0] if rows else abort(404)


def get_archive(aid):
    rows = q("SELECT * FROM archives WHERE id=?", aid)
    return rows[0] if rows else abort(404)


def files_of(a):
    if a["deleted_at"]:
        return []
    p = DATA / a["path"]
    if p.is_dir():
        return sorted(f.name for f in p.iterdir() if f.is_file() and not f.name.endswith(".part"))
    return [p.name] if p.exists() else []


def form_int(name, default, low):
    try:
        return max(low, int(request.form.get(name, default)))
    except ValueError:
        return default


def form_mode():
    m = request.form.get("mode", "both")
    return m if m in ("repo", "releases", "both") else "both"


@app.get("/")
def index():
    repos = q("""SELECT r.*, COUNT(a.id) n, COALESCE(SUM(a.size), 0) bytes FROM repos r
                 LEFT JOIN archives a ON a.repo_id = r.id AND a.deleted_at IS NULL
                 GROUP BY r.id ORDER BY r.owner, r.name""")
    du = shutil.disk_usage(DATA)
    return render_template_string(INDEX, repos=repos, data=DATA, free=du.free, total=du.total, token=TOKEN,
                                  events=q("SELECT * FROM events ORDER BY id DESC LIMIT 50"))


@app.post("/add")
def add():
    m = re.search(r"(?:github\.com[/:])?([\w.\-]+)/([\w.\-]+?)(?:\.git)?/?$", request.form.get("repo", "").strip())
    if not m:
        abort(400, "Use owner/name or a GitHub URL")
    try:
        rid = x("INSERT INTO repos(owner, name, mode, interval_min, keep_days, added_at) VALUES(?,?,?,?,?,?)",
                m[1], m[2], form_mode(), form_int("interval_min", 60, 5), form_int("keep_days", 30, 0),
                int(time.time()))
    except sqlite3.IntegrityError:
        abort(400, "Repository is already being watched")
    event(f"{m[1]}/{m[2]}", "added to watch list")
    wake.set()
    return redirect(url_for("repo_page", rid=rid))


@app.get("/repo/<int:rid>")
def repo_page(rid):
    r = get_repo(rid)
    archives = [dict(a, files=files_of(a)) for a in
                q("SELECT * FROM archives WHERE repo_id=? ORDER BY id DESC LIMIT 500", rid)]
    return render_template_string(REPO, r=r, archives=archives, newest=newest_ids())


@app.post("/repo/<int:rid>/settings")
def repo_settings(rid):
    r = get_repo(rid)
    branch = request.form.get("branch", "").strip()
    last_sha = r["last_sha"] if branch == r["branch"] else ""  # new branch: take a fresh snapshot
    x("UPDATE repos SET mode=?, branch=?, interval_min=?, keep_days=?, last_sha=? WHERE id=?",
      form_mode(), branch, form_int("interval_min", 60, 5), form_int("keep_days", 30, 0), last_sha, rid)
    return redirect(url_for("repo_page", rid=rid))


@app.post("/repo/<int:rid>/check")
def repo_check(rid):
    x("UPDATE repos SET last_check=0 WHERE id=?", rid)
    wake.set()
    time.sleep(1.5)
    return redirect(url_for("repo_page", rid=rid))


@app.post("/repo/<int:rid>/delete")
def repo_delete(rid):
    r = get_repo(rid)
    if request.form.get("files"):
        shutil.rmtree(DATA / safe(r["owner"]) / safe(r["name"]), ignore_errors=True)
    x("DELETE FROM archives WHERE repo_id=?", rid)
    x("DELETE FROM repos WHERE id=?", rid)
    event(f"{r['owner']}/{r['name']}", "removed from watch list" +
          (" (files deleted)" if request.form.get("files") else " (files left on disk)"))
    return redirect("/")


@app.post("/archive/<int:aid>/pin")
def archive_pin(aid):
    a = get_archive(aid)
    x("UPDATE archives SET pinned = 1 - pinned WHERE id=?", aid)
    return redirect(url_for("repo_page", rid=a["repo_id"]))


@app.post("/archive/<int:aid>/delete")
def archive_delete(aid):
    a = get_archive(aid)
    remove_files(a["path"])
    x("UPDATE archives SET deleted_at=?, pinned=0 WHERE id=?", int(time.time()), aid)
    return redirect(url_for("repo_page", rid=a["repo_id"]))


@app.get("/archive/<int:aid>/file/<name>")
def archive_file(aid, name):
    a = get_archive(aid)
    p = DATA / a["path"]
    target = safe_join(str(p), name) if p.is_dir() else (str(p) if p.name == name else None)
    if not target or not os.path.isfile(target):
        abort(404)
    return send_file(target, as_attachment=True)


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    CONFIG.mkdir(parents=True, exist_ok=True)
    with closing(db()) as c, c:
        c.executescript(SCHEMA)
    threading.Thread(target=worker, daemon=True).start()
    from waitress import serve
    log.info("listening on :%s, data=%s, config=%s", PORT, DATA, CONFIG)
    serve(app, host="0.0.0.0", port=PORT, threads=4)


if __name__ == "__main__":
    main()
