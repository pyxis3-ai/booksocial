import app as A
from htmlproc import markdown_soup, split_soup

for suffix in ("", "-wal", "-shm"): A.Path(f"{A.DB}{suffix}").unlink(missing_ok=True)
A.init_db()
con = A.connect()

def add(table, **row):
    return con.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({A.marks(row)})", tuple(row.values())).lastrowid

demo, alice, bob = (add("users", username=u, email=f"{u}@example.com", display_name=name, bio=bio) for u, name, bio in [
    ("demo", "Demo", "Just exploring."),
    ("alice", "Alice Aurora", "Reading and writing in equal measure."),
    ("bob", "Bob Bay", "Translator of strange texts.")])
for a, b in [(demo, alice), (demo, bob), (alice, bob)]: add("follows", follower_id=a, followee_id=b)

def post(owner, caption, body):
    bid = add("books", owner_id=owner, caption=caption)
    A.write_chapters(con, bid, split_soup(markdown_soup(body)))
    return bid

garden = post(alice, "a small book about leaves and waiting.",
     "# The Quiet Garden\n\nIt was the kind of morning where every leaf held a drop of light.\n\n"
     "The bees worked the lavender. A cat watched her from beneath the rose bush.\n\n"
     "## Threshold\n\nInside, the kettle was already whistling. \"Drink first,\" her grandmother said.\n\nMara drank.\n")
unfindable = post(bob, "fragments and rumors.",
     "# Notes Toward a Map of the Unfindable\n\nEvery city has one door no one notices.\n\n"
     "The door is not locked. The door is not open. It is simply waiting.\n")

for u in (demo, bob): add("likes", user_id=u, book_id=garden)
add("saves", user_id=demo, book_id=unfindable)
for u, msg in [(demo, "lovely opening."), (bob, "such a calm pace.")]: add("comments", user_id=u, book_id=garden, body=msg)
con.commit(); con.close()
print("seeded.")
