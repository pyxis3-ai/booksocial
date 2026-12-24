import re
import markdown as md
import bleach
from bs4 import BeautifulSoup

TAGS = "p br strong em b i u blockquote pre code h1 h2 h3 h4 h5 h6 ul ol li a img hr span".split()
ATTRS = {"a": ["href", "title", "rel"], "img": ["src", "alt", "title", "loading"]}
BLOCKS = ["p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "figure", "img"]

def sanitize(html):
    return re.sub(r"<img ", '<img loading="lazy" ', bleach.clean(html, tags=TAGS, attributes=ATTRS, strip=True))

def _para(el):
    txt = el.get_text(" ", strip=True)
    if not txt and el.name != "img" and not el.find("img"):
        return None
    h = sanitize(str(el))
    return {"html": h if el.name in (*BLOCKS, "ul", "ol") else f"<p>{h}</p>", "plain": txt}

def html_paragraphs(html):
    soup = BeautifulSoup(html, "html.parser")
    return [p for el in (soup.body or soup).find_all(BLOCKS) if not el.find_parent(BLOCKS) and (p := _para(el))]

def split_soup(soup):
    chapters = [(None, [])]
    for el in soup.find_all(recursive=False):
        if el.name in ("h1", "h2"):
            chapters.append((el.get_text(" ", strip=True), []))
        elif (p := _para(el)):
            chapters[-1][1].append(p)
    return [c for c in chapters if any(c)]

def markdown_soup(text):
    return BeautifulSoup(md.markdown(text, extensions=["extra", "sane_lists"]), "html.parser")
