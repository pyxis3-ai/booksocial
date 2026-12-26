import base64, io, os, re, secrets, sqlite3, tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote

from bs4 import BeautifulSoup
from PIL import Image
from ebooklib import epub, ITEM_DOCUMENT, ITEM_IMAGE, ITEM_COVER
from flask import Flask, abort, g, redirect, render_template, request, send_from_directory, url_for
from markupsafe import Markup, escape
from htmlproc import html_paragraphs, markdown_soup, split_soup

BASE = Path(__file__).parent.resolve()
DB = Path(os.environ.get("DB_PATH") or (BASE / "books.db"))
UPROOT = Path(os.environ.get("UPLOADS_DIR") or (BASE / "uploads"))
UP = {kind: UPROOT / kind for kind in ("covers", "images")}
DEV = os.environ.get("DEV_MODE", "1") == "1"
PALETTE = [("#1e293b","#475569"),("#3f3f46","#6b7280"),("#44403c","#78716c"),("#365314","#4d7c0f"),
           ("#7c2d12","#9a3412"),("#581c87","#7e22ce"),("#0c4a6e","#0369a1"),("#831843","#be185d"),
           ("#713f12","#a16207"),("#134e4a","#0f766e")]
SSO = {"sso_login": os.environ.get("SSO_LOGIN_URL", "https://login.pyxis3.ai/login"),
       "sso_register": os.environ.get("SSO_REGISTER_URL", "https://login.pyxis3.ai/register"),
       "sso_logout": os.environ.get("SSO_LOGOUT_URL", "https://login.pyxis3.ai/api/logout")}
PRAGMAS = ("foreign_keys=ON", "journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=5000",
           "cache_size=-16384", "mmap_size=268435456", "temp_store=MEMORY")

BOOK_COLS = "b.*, u.username AS owner_username, u.display_name AS owner_display, u.avatar AS owner_avatar, (SELECT COUNT(*) FROM paragraphs WHERE book_id=b.id) AS para_count"
BOOKS = "FROM books b JOIN users u ON u.id=b.owner_id"
PUBLIC = "b.status='published' AND b.visibility='public'"
CLUBS = "SELECT c.*, b.cover, b.caption AS book_caption, b.owner_id AS book_owner, b.status, b.visibility, (SELECT COUNT(*) FROM club_members WHERE club_id=c.id) AS members FROM clubs c JOIN books b ON b.id=c.book_id"
MY_CLUB = "(EXISTS (SELECT 1 FROM club_members WHERE club_id=c.id AND user_id=?1) OR c.owner_id=?1)"
COMMENTS = "SELECT c.*, u.username FROM comments c JOIN users u ON u.id=c.user_id"

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024

def connect():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    for p in PRAGMAS: c.execute(f"PRAGMA {p}")
    return c

def db():
    if "db" not in g: g.db = connect()
    return g.db

def one(sql, *args): return db().execute(sql, args).fetchone()

def fetch(sql, *args): return db().execute(sql, args).fetchall()

def run(sql, *args):
    cur = db().execute(sql, args); db().commit()
    return cur

@app.teardown_appcontext
def _close(_):
    if c := g.pop("db", None): c.close()

def init_db():
    for p in UP.values(): p.mkdir(parents=True, exist_ok=True)
    c = connect(); c.executescript((BASE / "schema.sql").read_text()); c.close()

init_db()

def user_named(name): return one("SELECT * FROM users WHERE username=?", name)

def user_or_404(name): return user_named(name) or abort(404)

@app.before_request
def _load_user():
    h = request.headers
    name = h.get("Remote-User")
    if not name and DEV:
        name = request.args.get("as") or request.cookies.get("dev_as") or "demo"
    g.user = user_named(name) if name else None
    if name and not g.user:
        run("INSERT INTO users(username,email,display_name) VALUES(?,?,?)",
            name, h.get("Remote-Email") or f"{name}@example.com", h.get("Remote-Name") or name)
        g.user = user_named(name)

@app.after_request
def _persist_dev(resp):
    if DEV and (q := request.args.get("as")):
        resp.set_cookie("dev_as", q, max_age=86400, samesite="Lax")
    return resp

def need(): return g.user or abort(401)

@app.template_global()
def cover_gradient(book_id): return "linear-gradient(155deg,{},{})".format(*PALETTE[book_id % len(PALETTE)])

@app.template_global()
def read_time(para_count): return f"{max(1, round(para_count * 40 / 200))} min"

def split_caption(caption):
    title, _, author = (caption or "").strip().rstrip(".").partition(" - ")
    return title.strip(), author.strip()

@app.template_filter("title_part")
def title_part(caption): return split_caption(caption)[0]

@app.template_filter("author_part")
def author_part(caption): return split_caption(caption)[1]

@app.template_filter("ago")
def ago_filter(ts):
    s = int((datetime.now(timezone.utc) - datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)).total_seconds())
    if s < 60: return "now"
    for limit, size, unit in ((3600, 60, "m"), (86400, 3600, "h"), (604800, 86400, "d"), (2592000, 604800, "w")):
        if s < limit: return f"{s//size}{unit}"
    return f"{s//2592000}mo"

@app.template_filter("mentions")
def mentions_filter(text):
    def link(word):
        return Markup('<a href="{}">{}</a>').format(f"/u/{word[1:]}" if word[0] == "@" else f"/tag/{word[1:].lower()}", word)
    return Markup().join(link(s) if i % 2 else s for i, s in enumerate(re.split(r"([@#][a-zA-Z0-9_]+)", text)))

@app.template_filter("hlsnippet")
def hlsnippet_filter(s):
    return Markup(str(escape(s)).replace("&lt;mark&gt;", "<mark>").replace("&lt;/mark&gt;", "</mark>"))

@app.delete("/comments/<int:cid>")
def delete_comment(cid):
    if not run("DELETE FROM comments WHERE id=? AND user_id=?", cid, need()["id"]).rowcount: abort(403)
    return "", 200

def unread_notifications(uid):
    return one("SELECT COUNT(*) FROM notifications WHERE user_id=? AND read_at IS NULL", uid)[0]

def unread_messages(uid):
    return one("SELECT COUNT(*) FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE (c.user_a=?1 OR c.user_b=?1) AND m.sender_id!=?1 AND m.read_at IS NULL", uid)[0]

@app.context_processor
def _ctx():
    here = f"https://{request.headers.get('X-Forwarded-Host') or request.host}{request.full_path.rstrip('?')}"
    uid = g.user and g.user["id"]
    return {**{name: f"{url}?rd={quote(here, safe='')}" for name, url in SSO.items()},
            "unread_count": uid and unread_notifications(uid), "unread_dm": uid and unread_messages(uid),
            "layout": "_blank.html" if request.headers.get("HX-Request") else "base.html"}

def parse_epub(fs, bid):
    with tempfile.NamedTemporaryFile(suffix=".epub") as t:
        t.write(fs.read()); t.flush(); book = epub.read_epub(t.name)
    title, author = ((book.get_metadata("DC", k) or [("",)])[0][0] or "" for k in ("title", "creator"))
    caption = title.strip() + (f" - {author.strip()}" if author.strip() else "") if title else ""
    pictures = list(book.get_items_of_type(ITEM_IMAGE))
    meta = book.get_metadata("OPF", "cover")
    covers = [*book.get_items_of_type(ITEM_COVER), meta and book.get_item_with_id(meta[0][1].get("content")),
              *(it for it in pictures if "cover" in it.file_name.lower())]
    cover = next((data for it in covers if it and (data := it.get_content())), None)
    images = {}
    for it in pictures:
        if url := save_pic(it.get_content(), "images", 1600, f"b{bid}"):
            full, name = it.file_name, Path(it.file_name).name
            images.update(dict.fromkeys((full, name, unquote(full), unquote(name), full.lower(), name.lower()), url))
    chapters = []
    for it in book.get_items_of_type(ITEM_DOCUMENT):
        if "nav" in (getattr(it, "properties", []) or []): continue
        if it.file_name.lower().endswith(("nav.xhtml","toc.xhtml")): continue
        try: content = it.get_content().decode("utf-8", errors="ignore")
        except Exception: continue
        soup = BeautifulSoup(content, "html.parser")
        for img in soup.find_all("img"):
            src = str(img.get("src", ""))
            names = [src, unquote(src), Path(src).name, unquote(Path(src).name)]
            url = next((images[k] for n in names for k in (n, n.lower()) if k in images), None)
            if url: img["src"] = url
            else: img.decompose()
        for link in soup.find_all("a", href=True):
            if not re.match(r"(https?|mailto):", link["href"], re.I): link.unwrap()
        h = soup.find(["h1","h2","h3"])
        heading = (h.get_text(" ", strip=True)[:200] or None) if h else None
        if h: h.decompose()
        paras = html_paragraphs(str(soup))
        if paras or heading: chapters.append((heading, paras))
    return chapters or [(None, [])], caption, cover

def save_pic(src, kind, max_w, prefix):
    try:
        img = Image.open(io.BytesIO(src) if isinstance(src, bytes) else src).convert("RGB")
        if img.width > max_w: img = img.resize((max_w, int(img.height * max_w / img.width)))
        name = f"{prefix}_{secrets.token_hex(6)}.webp"
        img.save(UP[kind] / name, "WEBP", quality=85)
        return url_for("uploaded", kind=kind, name=name)
    except Exception: return None

def write_chapters(c, bid, chapters):
    c.execute("DELETE FROM chapters WHERE book_id=?", (bid,))
    c.execute("DELETE FROM paragraphs WHERE book_id=?", (bid,))
    idx = 0
    for ci, (title, paras) in enumerate(chapters):
        cid = c.execute("INSERT INTO chapters(book_id,idx,title) VALUES(?,?,?)",
                        (bid, ci, title)).lastrowid if (title or len(chapters) > 1) else None
        for p in paras:
            c.execute("INSERT INTO paragraphs(book_id,chapter_id,idx,html,plain) VALUES(?,?,?,?,?)",
                      (bid, cid, idx, p["html"], p["plain"])); idx += 1
    return idx

def save_book(bid, chapters, **fields):
    c = db()
    for name, value in fields.items():
        if value is not None: c.execute(f"UPDATE books SET {name}=? WHERE id=?", (value, bid))
    write_chapters(c, bid, chapters)
    c.execute("DELETE FROM tags WHERE book_id=?", (bid,))
    caption = one("SELECT caption FROM books WHERE id=?", bid)["caption"] or ""
    for t in {m.lower() for m in re.findall(r"#([a-zA-Z0-9_]+)", caption)}:
        c.execute("INSERT INTO tags(book_id, tag) VALUES(?,?)", (bid, t))
    c.execute("UPDATE books SET updated_at=datetime('now') WHERE id=?", (bid,)); c.commit()

def save_markdown(bid, soup, body_md, cover=None):
    h = soup.find(["h1","h2"])
    save_book(bid, split_soup(soup), caption=h.get_text(" ", strip=True)[:200] if h else None, source_md=body_md, cover=cover)

def _vis_ctx(user, owner_ids):
    uid = user["id"] if user else None
    ids = lambda sql, *args: {r[0] for r in fetch(sql, *args)}
    return {"uid": uid,
            "private": ids(f"SELECT id FROM users WHERE private=1 AND id IN ({marks(owner_ids)})", *owner_ids),
            "following": ids("SELECT followee_id FROM follows WHERE follower_id=?", uid),
            "blocked": ids("SELECT blocked_id FROM blocks WHERE blocker_id=?1 UNION SELECT blocker_id FROM blocks WHERE blocked_id=?1", uid)}

def marks(values): return ",".join("?" * len(values))

def _open_owner(owner, ctx):
    return owner not in ctx["blocked"] and (owner not in ctx["private"] or owner in ctx["following"])

def _visible(b, ctx, owner="owner_id"):
    if not b: return False
    if b[owner] == ctx["uid"]: return True
    return b["status"] == "published" and b["visibility"] == "public" and _open_owner(b[owner], ctx)

def can_view(user, b): return b and _visible(b, _vis_ctx(user, {b["owner_id"]}))

def social_state(ids, viewer):
    ph = marks(ids); uid = viewer["id"] if viewer else None
    count = lambda table: dict(map(tuple, fetch(f"SELECT book_id, COUNT(*) FROM {table} WHERE book_id IN ({ph}) GROUP BY book_id", *ids)))
    mine = lambda table: {r[0] for r in fetch(f"SELECT book_id FROM {table} WHERE user_id=? AND book_id IN ({ph})", uid, *ids)}
    likes, comments, liked, saved = count("likes"), count("comments"), mine("likes"), mine("saves")
    return {b: {"liked": b in liked, "saved": b in saved, "like_count": likes.get(b, 0), "comment_count": comments.get(b, 0)} for b in ids}

def post_state(bid): return social_state([bid], g.user)[bid]

def hydrate(rows):
    src_ids = {r["repost_of"] for r in rows if r["repost_of"]}
    originals = {o["id"]: o for o in fetch(f"SELECT * FROM books WHERE id IN ({marks(src_ids)})", *src_ids)}
    ctx = _vis_ctx(g.user, {r["owner_id"] for r in [*rows, *originals.values()]})
    visible = [r for r in rows if _visible(r, ctx) and (not r["repost_of"] or _visible(originals.get(r["repost_of"]), ctx))]
    ids = [r["id"] for r in visible]
    st = social_state(ids, g.user)
    progress = dict(map(tuple, fetch(f"SELECT book_id, paragraph_idx FROM reading_progress WHERE user_id=? AND book_id IN ({marks(ids)})", ctx["uid"], *ids)))
    shown = {r["repost_of"] or r["id"] for r in visible}
    reposted = {r[0] for r in fetch(f"SELECT repost_of FROM books WHERE owner_id=? AND repost_of IN ({marks(shown)})", ctx["uid"], *shown)}
    return [{**dict(r), **st[r["id"]], "progress_idx": progress.get(r["id"], 0), "reposted": (r["repost_of"] or r["id"]) in reposted} for r in visible]

def posts(rest, *args): return hydrate(fetch(f"SELECT {BOOK_COLS} {BOOKS} {rest}", *args))

def htmx(): return request.headers.get("HX-Request") == "true"

def feed(title, empty, books, **extra):
    return render_template("feed.html", title=title, empty=empty, books=books, **extra)

def field(name): return (request.form.get(name) or "").strip()

@app.route("/")
def home():
    if not g.user: return redirect(url_for("explore"))
    uid = g.user["id"]
    return feed("Home", "Follow someone to fill your feed.",
        posts(f"WHERE {PUBLIC} AND (b.owner_id=?1 OR b.owner_id IN (SELECT followee_id FROM follows WHERE follower_id=?1)) ORDER BY b.updated_at DESC LIMIT 50", uid),
        continuing=posts("JOIN reading_progress rp ON rp.book_id=b.id WHERE rp.user_id=? AND rp.paragraph_idx > 0 ORDER BY b.updated_at DESC LIMIT 6", uid))

@app.route("/explore")
def explore():
    return feed("Explore", "No public posts yet.", posts(f"WHERE {PUBLIC} ORDER BY b.updated_at DESC LIMIT 50"))

@app.route("/reels")
def reels():
    rows = fetch(f"SELECT p.book_id, p.idx, p.plain, b.caption, b.cover, b.owner_id, u.username AS owner_username FROM paragraphs p JOIN books b ON b.id=p.book_id JOIN users u ON u.id=b.owner_id WHERE {PUBLIC} AND b.repost_of IS NULL AND length(p.plain) BETWEEN 180 AND 700 ORDER BY RANDOM() LIMIT 120")
    ctx = _vis_ctx(g.user, {r["owner_id"] for r in rows})
    items = {}
    for r in rows:
        if _open_owner(r["owner_id"], ctx): items.setdefault(r["book_id"], r)
    picked = list(items.values())[:24]
    return render_template("reels.html", reels=picked, states=social_state([r["book_id"] for r in picked], g.user))

@app.route("/saved")
def saved():
    return feed("Saved", "Nothing saved.",
        posts("JOIN saves s ON s.book_id=b.id WHERE s.user_id=? ORDER BY s.book_id DESC", need()["id"]))

@app.route("/settings", methods=["GET","POST"])
def settings():
    u = need()
    if request.method == "GET": return render_template("settings.html")
    run("UPDATE users SET display_name=?, bio=?, private=? WHERE id=?",
        field("display_name") or None, field("bio") or None, 1 if request.form.get("private") else 0, u["id"])
    av = request.files.get("avatar")
    if av and av.filename and (url := save_pic(av.stream, "covers", 400, f"a{u['id']}")):
        run("UPDATE users SET avatar=? WHERE id=?", url, u["id"])
    return redirect(url_for("profile", username=u["username"]))

@app.route("/u/<username>")
def profile(username):
    target = user_or_404(username)
    tid, uid = target["id"], g.user and g.user["id"]
    own = uid == tid
    books = posts(f"WHERE b.owner_id=? AND b.repost_of IS NULL{'' if own else " AND b.status='published'"} ORDER BY b.updated_at DESC", tid)
    days = [r[0] for r in fetch("SELECT date(updated_at) FROM books WHERE owner_id=?1 UNION SELECT date(updated_at) FROM books WHERE id IN (SELECT book_id FROM reading_progress WHERE user_id=?1) ORDER BY 1 DESC LIMIT 60", tid)]
    streak = 0
    while streak < len(days) and days[streak] == str(date.today() - timedelta(streak)): streak += 1
    n = lambda sql: one(sql, tid)[0]
    stats = {"books": len(books), "streak": streak,
             "followers": n("SELECT COUNT(*) FROM follows WHERE followee_id=?"),
             "following": n("SELECT COUNT(*) FROM follows WHERE follower_id=?"),
             "paras_read": n("SELECT COALESCE(SUM(paragraph_idx),0) FROM reading_progress WHERE user_id=?")}
    return render_template("profile.html", target=target, books=books, stats=stats, own=own,
        is_following=one("SELECT 1 FROM follows WHERE follower_id=? AND followee_id=?", uid, tid),
        is_blocked=one("SELECT 1 FROM blocks WHERE blocker_id=? AND blocked_id=?", uid, tid))

def toggle(table, **key):
    values = tuple(key.values())
    removed = db().execute(f"DELETE FROM {table} WHERE {' AND '.join(f'{k}=?' for k in key)}", values).rowcount
    if not removed: db().execute(f"INSERT INTO {table}({','.join(key)}) VALUES({marks(key)})", values)
    db().commit()
    return not removed

@app.post("/follow/<int:uid>")
def follow(uid):
    u = need()
    if uid == u["id"]: abort(400)
    on = toggle("follows", follower_id=u["id"], followee_id=uid)
    target = one("SELECT * FROM users WHERE id=?", uid)
    if htmx(): return render_template("partials/follow_btn.html", target=target, is_following=on)
    return redirect(url_for("profile", username=target["username"]))

@app.route("/new", methods=["GET","POST"])
def new_book():
    u = need()
    if request.method == "GET": return render_template("new.html")
    body_md = field("body_md")
    upload = request.files.get("file")
    fn = (upload.filename or "").lower() if upload else ""
    if fn.endswith((".md", ".txt")):
        body_md = upload.read().decode("utf-8", errors="ignore").strip()
    is_epub = fn.endswith(".epub")
    if not is_epub and not body_md: abort(400)
    bid = db().execute("INSERT INTO books(owner_id) VALUES(?)", (u["id"],)).lastrowid
    if is_epub:
        try:
            chapters, caption, cover = parse_epub(upload, bid)
            save_book(bid, chapters, caption=(caption or chapters[0][0] or "")[:200] or None,
                      cover=cover and save_pic(cover, "covers", 1080, f"c{bid}"))
        except Exception:
            run("DELETE FROM books WHERE id=?", bid); abort(400)
        return redirect(url_for("home"))
    soup = markdown_soup(body_md)
    img = soup.find("img")
    cover = None
    if img and (src := str(img.get("src", ""))).startswith("data:"):
        try: data = base64.b64decode(src.split(",", 1)[1])
        except Exception: data = None
        if data and (cover := save_pic(data, "covers", 1080, f"c{bid}")): img.decompose()
    save_markdown(bid, soup, body_md, cover)
    return redirect(url_for("home"))

def own_book(bid):
    return one("SELECT * FROM books WHERE id=? AND owner_id=?", bid, need()["id"]) or abort(403)

@app.route("/books/<int:bid>/edit", methods=["GET","POST"])
def book_edit(bid):
    book = own_book(bid)
    if request.method == "GET":
        body = book["source_md"] or "\n\n".join(re.sub(r"<[^>]+>", "", r["html"]) for r in fetch("SELECT html FROM paragraphs WHERE book_id=? ORDER BY idx", bid))
        return render_template("edit_post.html", book=book, body=body)
    body_md = field("body_md") or abort(400)
    save_markdown(bid, markdown_soup(body_md), body_md)
    return redirect(url_for("book_read", bid=bid))

@app.post("/books/<int:bid>/delete")
def book_delete(bid):
    own_book(bid)
    run("DELETE FROM books WHERE ? IN (id, repost_of)", bid)
    return ("", 200) if htmx() else redirect(url_for("home"))

@app.post("/books/<int:bid>/repost")
def book_repost(bid):
    u = need()
    src = _viewable(bid)
    if not run("DELETE FROM books WHERE owner_id=? AND repost_of=?", u["id"], bid).rowcount:
        run("INSERT INTO books(owner_id, caption, cover, repost_of, quote) VALUES(?,?,?,?,?)",
            u["id"], src["caption"], src["cover"], bid, field("quote") or None)
    return redirect(url_for("home"))

@app.get("/u/<username>/<any(followers,following):rel>")
def people(username, rel):
    t = user_or_404(username)
    theirs, other, empty = {"followers": ("followee_id", "follower_id", "No followers yet."),
                            "following": ("follower_id", "followee_id", "Not following anyone yet.")}[rel]
    users = fetch(f"SELECT u.* FROM follows f JOIN users u ON u.id=f.{other} WHERE f.{theirs}=? ORDER BY u.username", t["id"])
    return render_template("user_list.html", users=users, empty=empty)

@app.post("/logout")
def logout():
    resp = redirect(url_for("home"))
    resp.delete_cookie("dev_as")
    return resp

@app.post("/clubs/<int:cid>/leave")
def club_leave(cid):
    run("DELETE FROM club_members WHERE club_id=? AND user_id=?", cid, need()["id"])
    return redirect(url_for("clubs"))

@app.post("/clubs/<int:cid>/delete")
def club_delete(cid):
    if not run("DELETE FROM clubs WHERE id=? AND owner_id=?", cid, need()["id"]).rowcount: abort(403)
    return redirect(url_for("clubs"))

@app.delete("/dms/<username>")
def dm_delete(username):
    run("DELETE FROM conversations WHERE user_a=? AND user_b=?", *sorted((need()["id"], user_or_404(username)["id"])))
    return ("", 200) if htmx() else redirect(url_for("dms"))

@app.get("/tag/<tag>")
def tag_page(tag):
    tag = tag.lower().strip("#")
    return feed(f"#{tag}", f"No posts tagged #{tag}.",
        posts(f"WHERE {PUBLIC} AND b.repost_of IS NULL AND (b.caption LIKE ? OR EXISTS (SELECT 1 FROM tags t WHERE t.book_id=b.id AND t.tag=?)) ORDER BY b.updated_at DESC LIMIT 50", f"%#{tag}%", tag))

@app.post("/block/<int:uid>")
def block(uid):
    u = need()
    if uid == u["id"]: abort(400)
    toggle("blocks", blocker_id=u["id"], blocked_id=uid)
    return redirect(request.referrer or url_for("home"))

@app.route("/clubs", methods=["GET","POST"])
def clubs():
    u = need()
    if request.method == "POST":
        name, bid = field("name"), request.form.get("book_id", type=int)
        if not name or not bid: abort(400)
        _viewable(bid)
        cid = db().execute("INSERT INTO clubs(book_id, name, owner_id) VALUES(?,?,?)", (bid, name, u["id"])).lastrowid
        run("INSERT INTO club_members(club_id, user_id) VALUES(?,?)", cid, u["id"])
        return redirect(url_for("club", cid=cid))
    others = fetch(f"{CLUBS} WHERE NOT {MY_CLUB} ORDER BY c.created_at DESC LIMIT 40", u["id"])
    ctx = _vis_ctx(u, {r["book_owner"] for r in others})
    return render_template("clubs.html", clubs=fetch(f"{CLUBS} WHERE {MY_CLUB} ORDER BY c.created_at DESC", u["id"]),
                           public_clubs=[r for r in others if _visible(r, ctx, "book_owner")][:10])

@app.route("/clubs/<int:cid>", methods=["GET","POST"])
def club(cid):
    u = need()
    info = one("SELECT c.*, b.cover FROM clubs c JOIN books b ON b.id=c.book_id WHERE c.id=?", cid) or abort(404)
    _viewable(info["book_id"])
    is_member = one("SELECT 1 FROM club_members WHERE club_id=? AND user_id=?", cid, u["id"])
    if not is_member and request.args.get("join"):
        run("INSERT OR IGNORE INTO club_members(club_id, user_id) VALUES(?,?)", cid, u["id"])
        is_member = True
    if request.method == "POST" and is_member:
        if body := field("body"):
            run("INSERT INTO club_messages(club_id, user_id, body) VALUES(?,?,?)", cid, u["id"], body)
            if htmx(): return render_template("partials/club_msg.html", m={"user_id": u["id"], "username": u["username"], "body": body}, me_id=u["id"])
        return redirect(url_for("club", cid=cid))
    msgs = fetch("SELECT m.*, u.username FROM club_messages m JOIN users u ON u.id=m.user_id WHERE m.club_id=? ORDER BY m.id DESC LIMIT 200", cid)[::-1]
    members = one("SELECT COUNT(*) FROM club_members WHERE club_id=?", cid)[0]
    return render_template("club.html", info=info, msgs=msgs, members=members, is_member=is_member, cid=cid, me_id=u["id"])

@app.route("/books/<int:bid>")
def book_read(bid):
    book = one("SELECT * FROM books WHERE id=?", bid) or abort(404)
    if book["repost_of"]: return redirect(url_for("book_read", bid=book["repost_of"]))
    if not can_view(g.user, book): abort(403)
    rows = fetch("SELECT p.idx, p.html, c.title, c.idx AS cidx FROM paragraphs p LEFT JOIN chapters c ON c.id=p.chapter_id WHERE p.book_id=? ORDER BY p.idx", bid)
    paragraphs = [{**dict(r), "chapter_title": r["title"] if not prev or r["cidx"] != prev["cidx"] else None} for prev, r in zip([None, *rows], rows)]
    mine = (g.user["id"] if g.user else None, bid)
    progress = one("SELECT paragraph_idx FROM reading_progress WHERE user_id=? AND book_id=?", *mine)
    highlights = {r[0] for r in fetch("SELECT paragraph_idx FROM highlights WHERE user_id=? AND book_id=?", *mine)}
    notes = dict(map(tuple, fetch("SELECT paragraph_idx, body FROM notes WHERE user_id=? AND book_id=?", *mine)))
    return render_template("reader.html", bid=bid, paragraphs=paragraphs, start=request.args.get("p", progress[0] if progress else 0, type=int), highlights=highlights, notes=notes, state=post_state(bid))

@app.post("/books/<int:bid>/progress")
def save_progress(bid):
    run("INSERT INTO reading_progress(user_id,book_id,paragraph_idx) VALUES(?,?,?) ON CONFLICT(user_id,book_id) DO UPDATE SET paragraph_idx=excluded.paragraph_idx",
        need()["id"], bid, request.form.get("idx", type=int) or 0)
    return "", 200

@app.delete("/books/<int:bid>/progress")
def clear_progress(bid):
    run("DELETE FROM reading_progress WHERE user_id=? AND book_id=?", need()["id"], bid)
    return "", 200

@app.post("/books/<int:bid>/highlight/<int:idx>")
def highlight(bid, idx):
    toggle("highlights", user_id=need()["id"], book_id=bid, paragraph_idx=idx)
    return "", 200

@app.route("/books/<int:bid>/note/<int:idx>", methods=["POST","DELETE"])
def note(bid, idx):
    key = (need()["id"], bid, idx)
    body = request.method == "POST" and field("body")
    if body or request.method == "DELETE":
        db().execute("DELETE FROM notes WHERE user_id=? AND book_id=? AND paragraph_idx=?", key)
        if body: db().execute("INSERT INTO notes(user_id,book_id,paragraph_idx,body) VALUES(?,?,?,?)", (*key, body))
        db().commit()
    return "", 200

@app.get("/books/<int:bid>/toc")
def book_toc(bid):
    _viewable(bid)
    chapters = fetch("SELECT c.title, MIN(p.idx) AS first_idx FROM chapters c JOIN paragraphs p ON p.chapter_id=c.id WHERE c.book_id=? GROUP BY c.id ORDER BY c.idx", bid)
    return render_template("toc.html", bid=bid, chapters=chapters)

@app.get("/books/<int:bid>/notes")
def book_notes(bid):
    return render_template("notes.html", notes=fetch("SELECT n.body, p.plain FROM notes n LEFT JOIN paragraphs p ON p.book_id=n.book_id AND p.idx=n.paragraph_idx WHERE n.user_id=? AND n.book_id=? ORDER BY n.paragraph_idx", need()["id"], bid))

def notify(kind, user_id, bid, cid=None):
    if user_id != g.user["id"]:
        run("INSERT INTO notifications(user_id,actor_id,kind,book_id,comment_id) VALUES(?,?,?,?,?)", user_id, g.user["id"], kind, bid, cid)

def _viewable(bid):
    b = one("SELECT * FROM books WHERE id=?", bid)
    return b if can_view(g.user, b) else abort(404)

def _btn(name, bid):
    if htmx(): return render_template(f"partials/{name}_btn.html", bid=bid, state=post_state(bid))
    return redirect(url_for("book_read", bid=bid))

@app.post("/books/<int:bid>/like")
def like(bid):
    book = _viewable(bid)
    if toggle("likes", user_id=need()["id"], book_id=bid): notify("like", book["owner_id"], bid)
    return _btn("like", bid)

@app.post("/books/<int:bid>/save")
def save(bid):
    _viewable(bid)
    toggle("saves", user_id=need()["id"], book_id=bid)
    return _btn("save", bid)

@app.post("/books/<int:bid>/comments")
def add_comment(bid):
    u = need()
    book = _viewable(bid)
    body = field("body") or abort(400)
    parent_id = request.form.get("parent_id", type=int)
    cid = run("INSERT INTO comments(user_id,book_id,parent_id,body) VALUES(?,?,?,?)", u["id"], bid, parent_id, body).lastrowid
    notify("comment", book["owner_id"], bid, cid)
    if parent_id: notify("reply", one("SELECT user_id FROM comments WHERE id=?", parent_id)["user_id"], bid, cid)
    for name in set(re.findall(r"@([a-zA-Z0-9_]+)", body)):
        if m := user_named(name): notify("mention", m["id"], bid, cid)
    if htmx(): return render_template("partials/comment.html", c=one(f"{COMMENTS} WHERE c.id=?", cid))
    return redirect(url_for("book_read", bid=bid))

@app.get("/books/<int:bid>/comments")
def book_comments(bid):
    _viewable(bid)
    return render_template("comments.html", comments=fetch(f"{COMMENTS} WHERE c.book_id=? ORDER BY COALESCE(c.parent_id, c.id), c.created_at", bid), bid=bid)

@app.get("/notifications")
def notifications():
    uid = need()["id"]
    rows = fetch("SELECT n.*, a.username AS actor_name, a.avatar AS actor_avatar, b.caption AS book_caption FROM notifications n JOIN users a ON a.id=n.actor_id LEFT JOIN books b ON b.id=n.book_id WHERE n.user_id=? ORDER BY n.created_at DESC LIMIT 60", uid)
    run("UPDATE notifications SET read_at=datetime('now') WHERE user_id=? AND read_at IS NULL", uid)
    return render_template("notifications.html", items=rows)

@app.get("/dms/new")
def dms_new():
    uid = need()["id"]
    q = (request.args.get("q") or "").strip()
    if q: users = fetch("SELECT * FROM users WHERE id != ? AND (username LIKE ? OR display_name LIKE ?) ORDER BY username LIMIT 20", uid, f"%{q}%", f"%{q}%")
    else: users = fetch("SELECT u.* FROM users u JOIN follows f ON f.followee_id=u.id WHERE f.follower_id=? ORDER BY u.username LIMIT 20", uid)
    return render_template("dms_new.html", q=q, users=users)

@app.get("/dms")
def dms():
    return render_template("dms.html", convs=fetch("""
      SELECT o.username, o.display_name, o.avatar, c.updated_at,
        (SELECT body FROM messages WHERE conversation_id=c.id ORDER BY id DESC LIMIT 1) AS last_body,
        (SELECT COUNT(*) FROM messages WHERE conversation_id=c.id AND sender_id!=?1 AND read_at IS NULL) AS unread
      FROM conversations c JOIN users o ON o.id=CASE WHEN c.user_a=?1 THEN c.user_b ELSE c.user_a END
      WHERE c.user_a=?1 OR c.user_b=?1
      ORDER BY c.updated_at DESC LIMIT 60
    """, need()["id"]))

@app.route("/dms/<username>", methods=["GET","POST"])
def dm(username):
    uid, other = need()["id"], user_or_404(username)
    if other["id"] == uid: abort(404)
    if other["id"] in _vis_ctx(g.user, ())["blocked"]: abort(403)
    pair = tuple(sorted((uid, other["id"])))
    conv = one("SELECT id FROM conversations WHERE user_a=? AND user_b=?", *pair)
    cid = conv["id"] if conv else db().execute("INSERT INTO conversations(user_a,user_b) VALUES(?,?)", pair).lastrowid
    if request.method == "POST":
        if body := field("body"):
            db().execute("INSERT INTO messages(conversation_id,sender_id,body) VALUES(?,?,?)", (cid, uid, body))
            run("UPDATE conversations SET updated_at=datetime('now') WHERE id=?", cid)
            if htmx(): return render_template("partials/message.html", m={"sender_id": uid, "body": body}, me_id=uid)
        return redirect(url_for("dm", username=username))
    msgs = fetch("SELECT * FROM messages WHERE conversation_id=? ORDER BY id", cid)
    run("UPDATE messages SET read_at=datetime('now') WHERE conversation_id=? AND sender_id!=? AND read_at IS NULL", cid, uid)
    return render_template("dm.html", other=other, msgs=msgs, me_id=uid)

@app.get("/search")
def search():
    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        lines = fetch(f"SELECT p.book_id, p.idx, b.owner_id, b.caption, u.username, snippet(paragraphs_fts, 0, '<mark>', '</mark>', '…', 12) AS s FROM paragraphs_fts JOIN paragraphs p ON p.id=paragraphs_fts.paragraph_id JOIN books b ON b.id=p.book_id JOIN users u ON u.id=b.owner_id WHERE paragraphs_fts MATCH ? AND {PUBLIC} ORDER BY rank LIMIT 60",
                      " ".join(f'"{p}"*' for p in re.findall(r"\w+", q)) or '""')
        ctx = _vis_ctx(g.user, {r["owner_id"] for r in lines})
        found = {"books": posts(f"WHERE {PUBLIC} AND b.repost_of IS NULL AND b.caption LIKE ? ORDER BY b.updated_at DESC LIMIT 12", like),
                 "lines": [r for r in lines if _open_owner(r["owner_id"], ctx)][:20],
                 "users": fetch("SELECT * FROM users WHERE username LIKE ? OR display_name LIKE ? ORDER BY username LIMIT 12", like, like)}
    else:
        found = {"books": posts(f"WHERE {PUBLIC} AND b.repost_of IS NULL ORDER BY (SELECT COUNT(*) FROM likes WHERE book_id=b.id) DESC, b.updated_at DESC LIMIT 9"),
                 "tags": fetch("SELECT tag, COUNT(*) AS n FROM tags GROUP BY tag ORDER BY n DESC LIMIT 12"),
                 "users": fetch("SELECT * FROM users ORDER BY id DESC LIMIT 6")}
    tpl = "search_results.html" if request.headers.get("HX-Target") == "sres" else "search.html"
    return render_template(tpl, q=q, **found)

@app.get("/uploads/<kind>/<name>")
def uploaded(kind, name):
    return send_from_directory(UP[kind] if kind in UP else abort(404), name)

ERRORS = {400: "That didn't work. Check the text or file and try again.", 401: "Sign in to continue.", 403: "You don't have access to this.",
          404: "Not found.", 413: "That file is over 64 MB.", 500: "Something went wrong."}

def _err(e): return render_template("error.html", code=e.code, msg=ERRORS[e.code]), e.code

for code in ERRORS: app.register_error_handler(code, _err)

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5050)), debug=DEV)
