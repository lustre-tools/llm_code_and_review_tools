"""Update a board page in place: send only the parts that changed.

The board's templates mark their blocks -- the key numbers, each section,
each group and its heading, each row -- with comments:

    <!--b:KEY--> <element ...> ... </element> <!--/b:KEY-->

Blocks nest.  parse() turns a rendered page into a tree of blocks.  Each
block has a skeleton (its own HTML with every child block replaced by
<!--ref:KEY-->) and two fingerprints: ``s`` of the skeleton, ``f`` of the
skeleton and all its children (a Merkle hash).  The page carries both in
its markers (annotate()).

After a refresh the browser sends, per block key, the fingerprints it has;
diff() answers with the tree, where a block whose ``f`` the browser has
under that key is just its key (keep it, whole), one whose ``s`` it has is
its key plus its children (keep the element, look inside), and any other is
its skeleton HTML.  Per key, not as a set: the same row can stand in two
sections with the same HTML, and having it in one is not having it in the
other.
Typically a refresh sends a handful of rows.

Ages ("3h", "2d") are drawn by the browser from the change's time
(``data-gd-age``) and are left out of the fingerprints, so a row does not
count as changed just because time passed.
"""

from __future__ import annotations

import hashlib
import re

MARK = re.compile(r"<!--(/?)b:([A-Za-z0-9_.:-]+)-->")
# text the browser redraws from a timestamp: not part of a fingerprint
_VOLATILE = re.compile(r"(<[a-z]+\b[^>]*\bdata-gd-age\b[^>]*>)[^<]*")
_KEY_BAD = re.compile(r"[^A-Za-z0-9_.:-]+")


def block_key(value) -> str:
    """Make a value safe as a block key (inside an HTML comment)."""
    key = _KEY_BAD.sub("-", str(value))
    while "--" in key:
        key = key.replace("--", "-")
    return key.strip("-") or "x"


def _fp(text: str) -> str:
    return hashlib.sha1(_VOLATILE.sub(r"\1", text).encode()).hexdigest()[:12]


class Block:
    __slots__ = ("key", "skeleton", "children", "s", "f", "start", "end", "inner_start")

    def __init__(self, key: str):
        self.key = key
        self.children: list[Block] = []
        self.skeleton = ""
        self.s = self.f = ""
        self.start = self.end = self.inner_start = 0


def parse(html: str) -> list[Block]:
    """The page's top-level blocks, each with its subtree."""
    roots: list[Block] = []
    stack: list[Block] = []
    for m in MARK.finditer(html):
        closing, key = m.group(1) == "/", m.group(2)
        if not closing:
            b = Block(key)
            b.start, b.inner_start = m.start(), m.end()
            stack.append(b)
            continue
        if not stack or stack[-1].key != key:
            raise ValueError(f"unbalanced block marker {key!r}")
        b = stack.pop()
        b.end = m.end()
        # skeleton: own content with each child block replaced by a ref
        parts, pos = [], b.inner_start
        for c in b.children:
            parts.append(html[pos:c.start])
            parts.append(f"<!--ref:{c.key}-->")
            pos = c.end
        parts.append(html[pos:m.start()])
        b.skeleton = "".join(parts)
        b.s = _fp(b.skeleton)
        b.f = _fp(b.s + "".join(c.key + c.f for c in b.children))
        (stack[-1].children if stack else roots).append(b)
    if stack:
        raise ValueError(f"unclosed block marker {stack[-1].key!r}")
    return roots


def annotate(html: str, roots: list[Block]) -> str:
    """The page with each start marker carrying its fingerprints."""
    by_start = {}

    def walk(bs):
        for b in bs:
            by_start[b.start] = b
            walk(b.children)

    walk(roots)
    out, pos = [], 0
    for m in MARK.finditer(html):
        if m.group(1) == "/":
            continue
        b = by_start.get(m.start())
        if b is None:
            continue
        out.append(html[pos:m.start()])
        out.append(f"<!--b:{b.key} s={b.s} f={b.f}-->")
        pos = m.end()
    out.append(html[pos:])
    return "".join(out)


def diff(roots: list[Block], have: dict[str, tuple[str, str]]) -> list[dict]:
    """What the browser needs, given what it has ({key: (s, f)}): per
    block its key and fingerprints; the skeleton only where the browser
    does not have that block's; children only where something below
    changed."""

    def node(b: Block) -> dict:
        s, f = have.get(b.key, ("", ""))
        if b.f == f:
            return {"k": b.key, "f": b.f}
        out = {"k": b.key, "f": b.f, "s": b.s, "c": [node(c) for c in b.children]}
        if b.s != s:
            out["h"] = b.skeleton
        return out

    return [node(b) for b in roots]


def leaf_keys(roots: list[Block]) -> list[str]:
    out = []

    def walk(bs):
        for b in bs:
            if b.children:
                walk(b.children)
            else:
                out.append(b.key)

    walk(roots)
    return out
