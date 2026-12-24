import sys, urllib.request
import app as A

DEFAULTS = ["https://www.gutenberg.org/ebooks/11.epub.images", "alice", "Alice's Adventures in Wonderland - Lewis Carroll."]
URL, OWNER, CAPTION = [*sys.argv[1:4], *DEFAULTS[len(sys.argv) - 1:]]
EPUB_PATH = A.Path("/tmp/_ingest.epub")

print(f"downloading {URL} …")
urllib.request.urlretrieve(URL, EPUB_PATH)
print(f"  {EPUB_PATH.stat().st_size} bytes")

con = A.connect()
row = con.execute("SELECT id FROM users WHERE username=?", (OWNER,)).fetchone()
if row is None: sys.exit(f"no such user: {OWNER!r} (run seed.py first)")

with A.app.test_request_context(), open(EPUB_PATH, "rb") as f:
    bid = con.execute("INSERT INTO books(owner_id,caption) VALUES(?,?)", (row["id"], CAPTION)).lastrowid
    chapters, _, cover = A.parse_epub(f, bid)
    cover_url = cover and A.save_pic(cover, "covers", 1200, f"b{bid}")
    con.execute("UPDATE books SET cover=? WHERE id=?", (cover_url, bid))
    idx = A.write_chapters(con, bid, chapters)
    con.commit()
print(f"ingested book id={bid}, owner={OWNER}, paragraphs={idx}, cover={cover_url}")
