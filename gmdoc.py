#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "cyclopts>=4.10.0",
# ]
# ///
"""gmdoc: pull/push Google Docs as Markdown via the Drive API.

Pull and push Google Docs as Markdown, using the Drive API's built-in
`text/markdown` conversion.

## Setup (once)

```sh
brew install --cask gcloud-cli
gcloud auth login --enable-gdrive-access   # browser login, click Allow
uv tool install gmdoc
```

Or skip installing: `gmdoc.py` lists its own dependencies in the comment block at the
top, so `uv run gmdoc.py ...` or `./gmdoc.py ...` works anywhere, even if you copy just
this file.

`gmdoc` borrows gcloud's access token, so you don't need a Google Cloud project. It talks
to the Drive REST API with the standard library, so its only dependency is `cyclopts`.

If Drive complains that the API isn't enabled for the project, set
`GMDOC_QUOTA_PROJECT=<your-project-id>` (a project with the Drive API enabled).

## Usage

```sh
gmdoc ls [name]                    # list recent docs
gmdoc pull <doc-url|id> [out.md]   # download (default name: <title>.md)
gmdoc pull notes.md                # re-pull an already-linked file
gmdoc push notes.md                # upload edits (only what changed)
gmdoc new draft.md -t "My Doc"     # create a new doc from markdown
gmdoc status [files...]            # in sync / local / remote / CONFLICT
gmdoc account [email] [--login]    # list/check/switch Google accounts
```

Each pulled file gets front matter linking it to the doc:

```yaml
---
gmdoc_id: 1AbC...
gmdoc_title: My Doc
gmdoc_modified: 2026-01-01T12:00:00.000Z
gmdoc_hash: 3f2a...
gmdoc_account: me@gmail.com
---
```

## Multiple accounts

- `gmdoc account` lists your gcloud accounts, marks the active one with `*`, and checks
  that each can reach Drive.
- `gmdoc account other@gmail.com` switches to that account, logging in first if needed.
  Add `--login` to redo the login (fixes "no Drive access").
- Each file remembers the account it was synced with (`gmdoc_account`), and `pull`,
  `push` and `status` use that account whichever one is active.
- New docs and `ls` use the active account. `--account/-a <email>` overrides it on
  any command.

## Safety checks

- `push` refuses if the doc was edited in Google after your last sync. It detects this by
  exporting the doc and comparing it to `gmdoc_hash`, the hash of the text at last sync.
- `pull` refuses if the local file has unpushed edits.
- `--force` skips both checks.

## How push works

`push` edits the doc in place, changing only the text and formatting you changed in the
markdown. Comments, suggestions, colors, fonts, images and other things markdown can't
express survive on everything you didn't touch.

To work out what you changed, gmdoc has Drive convert both the doc's current markdown and
your edited file into two throwaway docs, which it deletes straight away. It compares them,
then applies the difference to the real doc with the Google Docs API.

Some changes can't be made in place: adding, removing or reshaping a table, or adding
images or other non-text elements. In that case push says so and **replaces the whole doc
body**, as `push --replace` always does. Comments then become detached, and suggestions and
formatting markdown can't express are lost.

## Caveats

- If you change a list item's nesting or list type, that list is rebuilt with Google Docs'
  standard bullets, so its markdown may come back as `*` instead of `-`.
- After a push the file is re-exported, so it matches Google's version of the markdown.
- The `drive` scope is used so it can edit any doc you have access to.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Annotated, NoReturn
from urllib.parse import urlencode

from cyclopts import App, Parameter

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
DOCS = "https://docs.googleapis.com/v1/documents"
MD = "text/markdown"
GDOC = "application/vnd.google-apps.document"
FIELDS = "id,name,mimeType,modifiedTime"

# Name to show in hints: "gmdoc", or e.g. "b gmdoc" when run as a bhtool subcommand.
_argv0 = Path(sys.argv[0]).name
PROG = f"{_argv0} gmdoc" if _argv0 in ("b", "bhtool") else "gmdoc"
LOGIN_HINT = PROG + " account {} --login"

FM_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


# ---------------------------------------------------------------- auth / api


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"Google API error {status}: {message}")
        self.status = status


@dataclass
class Drive:
    token: str
    account: str

    def call(
        self,
        method: str,
        url: str,
        params: dict | None = None,
        data: bytes | None = None,
        content_type: str | None = None,
        raise_errors: bool = False,
    ) -> bytes:
        """Make a Drive REST call. On HTTP errors, exit (or raise HttpError if asked)."""
        headers = {"Authorization": f"Bearer {self.token}"}
        if quota := os.environ.get("GMDOC_QUOTA_PROJECT"):
            headers["x-goog-user-project"] = quota
        if content_type:
            headers["Content-Type"] = content_type
        if params:
            url += "?" + urlencode(params)
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                message = json.loads(raw)["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = raw.strip() or str(e.reason)
            err = HttpError(e.code, message)
            if raise_errors:
                raise err from None
            die(str(err))
        except urllib.error.URLError as e:
            die(f"can't reach Google: {e.reason}")

    def call_json(self, method: str, url: str, **kw) -> dict:
        return json.loads(self.call(method, url, **kw))

    def meta(self, doc_id: str) -> dict:
        try:
            info = self.call_json(
                "GET",
                f"{API}/files/{doc_id}",
                params={"fields": FIELDS, "supportsAllDrives": "true"},
                raise_errors=True,
            )
        except HttpError as e:
            if e.status == 404:
                die(
                    f"doc {doc_id} not found, or not shared with {self.account}.",
                    "Try another account with --account <email>. To list your accounts:",
                    f"  {PROG} account",
                )
            die(str(e))
        if info["mimeType"] != GDOC:
            die(f"{info['name']} is not a Google Doc ({info['mimeType']})")
        return info

    def export(self, doc_id: str) -> str:
        data = self.call("GET", f"{API}/files/{doc_id}/export", params={"mimeType": MD})
        return data.decode("utf-8")

    def update(self, doc_id: str, text: str) -> dict:
        """Replace the doc body with markdown (Drive converts it)."""
        return self.call_json(
            "PATCH",
            f"{UPLOAD}/files/{doc_id}",
            params={"uploadType": "media", "fields": FIELDS, "supportsAllDrives": "true"},
            data=text.encode("utf-8"),
            content_type=MD,
        )

    def create(self, meta: dict, text: str) -> dict:
        """Create a file from metadata + markdown content (multipart upload)."""
        boundary = "gmdoc-" + secrets.token_hex(16)
        data = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(meta)}\r\n"
            f"--{boundary}\r\nContent-Type: {MD}; charset=UTF-8\r\n\r\n"
            f"{text}\r\n--{boundary}--\r\n"
        ).encode("utf-8")
        return self.call_json(
            "POST",
            f"{UPLOAD}/files",
            params={"uploadType": "multipart", "fields": FIELDS, "supportsAllDrives": "true"},
            data=data,
            content_type=f"multipart/related; boundary={boundary}",
        )

    def document(self, doc_id: str) -> dict:
        """The doc's structure (Docs API)."""
        return self.call_json("GET", f"{DOCS}/{doc_id}")

    def batch(self, doc_id: str, requests: list[dict]) -> None:
        """Apply Docs API edits atomically; raises HttpError if any is rejected."""
        body = json.dumps({"requests": requests}).encode("utf-8")
        self.call(
            "POST", f"{DOCS}/{doc_id}:batchUpdate", data=body,
            content_type="application/json", raise_errors=True,
        )

    def pageless(self, doc_id: str, on: bool = True) -> None:
        """Set the doc's page mode: PAGELESS, or PAGES when on=False."""
        self.batch(doc_id, [{"updateDocumentStyle": {
            "documentStyle": {"documentFormat": {
                "documentMode": "PAGELESS" if on else "PAGES"}},
            "fields": "documentFormat.documentMode"}}])

    def scratch(self, text: str) -> dict:
        """Structure of the doc Drive would make from `text` (via a throwaway doc)."""
        info = self.create({"name": "gmdoc scratch (safe to delete)", "mimeType": GDOC}, text)
        try:
            return self.document(info["id"])
        finally:
            self.call("DELETE", f"{API}/files/{info['id']}", params={"supportsAllDrives": "true"})

    def files(self, **params) -> list[dict]:
        return self.call_json("GET", f"{API}/files", params=params).get("files", [])


def connect(account: str | None = None) -> Drive:
    """Drive client for `account` (default: gcloud's active account)."""
    account = account or active_account()
    return Drive(gcloud_token(account), account)


class Connections(dict):
    """One Drive client per account, created on demand."""

    def __missing__(self, account: str | None) -> Drive:  # None = active account
        self[account] = connect(account)
        return self[account]


GCLOUD_LOCATIONS = [  # common installs that may not be on PATH
    "/opt/homebrew/share/google-cloud-sdk/bin/gcloud",
    "/usr/local/share/google-cloud-sdk/bin/gcloud",
    "~/google-cloud-sdk/bin/gcloud",
    "/usr/lib/google-cloud-sdk/bin/gcloud",
]


@functools.cache
def gcloud_bin() -> str:
    """Path to gcloud, or exit with install instructions."""
    found = shutil.which("gcloud")
    if found:
        return found
    for loc in GCLOUD_LOCATIONS:
        p = Path(loc).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    die(
        "gcloud is not installed. gmdoc uses it to log in to Google.",
        "Install it:",
        "  brew install --cask gcloud-cli",
        "  (other systems: https://cloud.google.com/sdk/docs/install)",
        "Then log in:",
        "  gcloud auth login --enable-gdrive-access",
    )


def gcloud(*args: str, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run([gcloud_bin(), *args], capture_output=capture, text=True)


def gcloud_accounts() -> list[dict]:
    r = gcloud("auth", "list", "--format=json")
    return json.loads(r.stdout or "[]") if r.returncode == 0 else []


def active_account() -> str:
    for a in gcloud_accounts():
        if a.get("status") == "ACTIVE":
            return a["account"]
    die("no active gcloud account.", "Log in / pick one:", f"  {PROG} account <email>")


def gcloud_token(account: str) -> str:
    """Borrow an access token from `gcloud auth login --enable-gdrive-access`."""
    r = gcloud("auth", "print-access-token", account)
    if r.returncode != 0:
        die(
            f"{account} is not logged in to gcloud.",
            "Log in:",
            f"  {LOGIN_HINT.format(account)}",
        )
    return r.stdout.strip()


# ------------------------------------------------------------ front matter


def read(path: Path) -> tuple[dict, str]:
    if not path.is_file():
        die(f"no such file: {path}")
    return parse(path.read_text(encoding="utf-8"))


def parse(text: str) -> tuple[dict, str]:
    m = FM_RE.match(text)
    if not m:
        return {}, text
    fm = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()
    if "gmdoc_id" not in fm:  # someone else's front matter; leave it in the body
        return {}, text
    return fm, text[m.end():]


def render(fm: dict, body: str) -> str:
    head = "\n".join(f"{k}: {v}" for k, v in fm.items())
    return f"---\n{head}\n---\n\n{body.strip(chr(10))}\n"


def digest(body: str) -> str:
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()[:16]


def write_synced(path: Path, drive: Drive, info: dict, body: str) -> None:
    fm = {
        "gmdoc_id": info["id"],
        "gmdoc_title": info["name"],
        "gmdoc_modified": info["modifiedTime"],
        "gmdoc_hash": digest(body),
    }
    if drive.account:
        fm["gmdoc_account"] = drive.account
    path.write_text(render(fm, body), encoding="utf-8")


# -------------------------------------------------------------- smart push
#
# A push edits the doc in place instead of replacing its body, so comments,
# suggestions and formatting that markdown can't express survive on text you
# didn't touch. It is a 3-way diff:
#
#   L  the live doc
#   B  the doc Drive would build from the doc's current markdown export
#   N  the doc Drive would build from your edited markdown
#
# B and N come from the same converter, so B->N is exactly what you changed.
# Those changes are mapped onto L (which B matches except where markdown is
# lossy) and sent as Docs API edits: text first, then styles and bullets.

FILLER = "\ue0ff"  # 2nd UTF-16 unit of an astral char (Docs indexes UTF-16)
INLINE = "\ue000"  # a non-text inline element: image, chip, rule, footnote ref
TABLE = "\ue001"  # table structure (the indexes of the table, its rows and cells)
BLOCK = 0xF0000  # tables of contents etc. become a run of one char from here, keyed by content
LINE_RE = re.compile(r"[^\n]*\n|[^\n]+")
TOKEN_RE = re.compile(r"\n|[^\S\n]+|\w+|.\ue0ff|.", re.S)
PARA_FIELDS = ("namedStyleType", "alignment", "indentStart", "indentFirstLine", "indentEnd")
ORDERED = {"DECIMAL", "ZERO_DECIMAL", "UPPER_ALPHA", "ALPHA", "UPPER_ROMAN", "ROMAN"}
PRESETS = {
    "ordered": "NUMBERED_DECIMAL_ALPHA_ROMAN",
    "bullet": "BULLET_DISC_CIRCLE_SQUARE",
    "checkbox": "BULLET_CHECKBOX",
}


class Unsupported(Exception):
    """The change can't be made in place; replace the whole body instead."""


@dataclass
class Para:
    start: int  # offsets into Flat.text (doc index - 1)
    end: int
    style: dict
    bullet: dict | None


@dataclass
class Flat:
    """A doc body as a string with one char per doc index, plus styles."""

    text: str
    styles: list  # textStyle per char, None for non-text
    paras: dict[int, Para]  # keyed by the offset of the paragraph's newline
    lists: dict

    def bullet(self, p: Para) -> tuple | None:
        """(kind, nesting level) of a list paragraph, else None."""
        if not p.bullet:
            return None
        level = p.bullet.get("nestingLevel", 0)
        try:
            glyph = self.lists[p.bullet["listId"]]["listProperties"]["nestingLevels"][level]
        except (KeyError, IndexError):
            glyph = {}
        if glyph.get("glyphType") in ORDERED:
            return "ordered", level
        return ("bullet" if "glyphSymbol" in glyph else "checkbox"), level


def texts(obj) -> list[str]:
    """All run text inside a structural element (to key it by content)."""
    if isinstance(obj, dict):
        if "textRun" in obj:
            return [obj["textRun"]["content"]]
        return [t for v in obj.values() for t in texts(v)]
    if isinstance(obj, list):
        return [t for v in obj for t in texts(v)]
    return []


def flatten(doc: dict) -> Flat:
    chars: list[str] = []
    styles: list = []
    paras: dict[int, Para] = {}

    def fill(upto: int, ch: str) -> None:
        """Pad with `ch` up to doc index `upto` (structure with no text)."""
        n = upto - 1 - len(chars)
        if n < 0:
            raise Unsupported("unexpected document layout")
        chars.extend(ch * n)
        styles.extend([None] * n)

    def walk(content: list[dict]) -> None:
        for el in content:
            start, end = el.get("startIndex", 0), el["endIndex"]
            if start == 0:  # the leading section break
                continue
            if len(chars) != start - 1:
                raise Unsupported("unexpected document layout")
            if "table" in el:  # cell text is diffed; table structure is TABLE chars
                for row in el["table"]["tableRows"]:
                    for cell in row["tableCells"]:
                        fill(cell["content"][0]["startIndex"], TABLE)
                        walk(cell["content"])
                fill(end, TABLE)
            elif "paragraph" in el:
                p = el["paragraph"]
                for pe in p["elements"]:
                    n = pe["endIndex"] - pe["startIndex"]
                    if run := pe.get("textRun"):
                        units = [u for c in run["content"] for u in ((c, FILLER) if ord(c) > 0xFFFF else (c,))]
                        if len(units) != n:
                            raise Unsupported("unexpected text run length")
                        chars.extend(units)
                        styles.extend([run.get("textStyle", {})] * n)
                    else:
                        fill(pe["endIndex"], INLINE)
                paras[end - 2] = Para(start - 1, end - 1, p.get("paragraphStyle", {}), p.get("bullet"))
            else:  # table of contents, section break: opaque, keyed by content
                key = hashlib.sha256("\0".join(texts(el)).encode()).digest()
                fill(end, chr(BLOCK + int.from_bytes(key[:4]) % 0xFFFD))

    walk(doc["body"]["content"])
    text = "".join(chars)
    if not text.endswith("\n"):
        raise Unsupported("unexpected document layout")
    return Flat(text, styles, paras, doc.get("lists", {}))


def _ops(a: list[str], b: list[str]) -> list[tuple]:
    """SequenceMatcher opcodes over tokens, converted to char offsets."""
    ca, cb = [0], [0]
    for t in a:
        ca.append(ca[-1] + len(t))
    for t in b:
        cb.append(cb[-1] + len(t))
    sm = SequenceMatcher(None, a, b, autojunk=False)
    return [(t, ca[i1], ca[i2], cb[j1], cb[j2]) for t, i1, i2, j1, j2 in sm.get_opcodes()]


def diff(a: str, b: str) -> list[tuple]:
    """Char-offset opcodes a->b: by line, then by word inside changed lines.

    Both end in the doc's final newline, which can't be deleted, so it is
    always kept as equal.
    """
    out = []
    for t, i1, i2, j1, j2 in _ops(LINE_RE.findall(a[:-1]), LINE_RE.findall(b[:-1])):
        if t == "equal" or i1 == i2 or j1 == j2:
            out.append((t, i1, i2, j1, j2))
            continue
        for t2, k1, k2, l1, l2 in _ops(TOKEN_RE.findall(a[i1:i2]), TOKEN_RE.findall(b[j1:j2])):
            out.append((t2, i1 + k1, i1 + k2, j1 + l1, j1 + l2))
    out.append(("equal", len(a) - 1, len(a), len(b) - 1, len(b)))
    return out


def mapper(ops: list[tuple], flip: bool = False):
    """Map offsets a->b (b->a if flip) through the equal runs of `ops`.

    at(p) maps a char; at(p, edge=True) maps the gap before char p, which also
    works at the end of a run and at the ends of the text.
    """
    runs = [(j1, j2, i1) if flip else (i1, i2, j1) for t, i1, i2, j1, j2 in ops if t == "equal"]
    starts = [r[0] for r in runs]
    ends = (ops[-1][2], ops[-1][4])[::-1 if flip else 1]

    def at(p: int, edge: bool = False) -> int | None:
        k = bisect_right(starts, p) - 1
        if k >= 0:
            a1, a2, b1 = runs[k]
            if p < a2 or (edge and p == a2):
                return b1 + p - a1
        if edge and p == 0:
            return 0
        if edge and p == ends[0]:
            return ends[1]
        return None

    return at


def text_requests(L: Flat, B: Flat, N: Flat, bn: list[tuple]) -> list[dict]:
    """Insert/delete requests that turn L's text into N's."""
    b2l = mapper(diff(B.text, L.text))
    raw = [op[1:] for op in bn if op[0] != "equal"]
    edits: list[tuple] = []
    k = 0
    while k < len(raw):
        i1, i2, j1, j2 = raw[k]
        k += 1
        # An edit boundary inside text that differs between B and L (lossy
        # markdown) has no place in L: widen the edit until it does.
        while b2l(i1, True) is None:
            if edits and i1 <= edits[-1][1]:
                i1, _, j1, _ = edits.pop()
            else:
                i1, j1 = i1 - 1, j1 - 1
        while b2l(i2, True) is None:
            if k < len(raw) and i2 >= raw[k][0]:
                _, i2, _, j2 = raw[k]
                k += 1
            else:
                i2, j2 = i2 + 1, j2 + 1
        if edits and i1 <= edits[-1][1]:
            i1, _, j1, _ = edits.pop()
        edits.append((i1, i2, j1, j2))

    requests = []
    for i1, i2, j1, j2 in reversed(edits):  # back to front keeps indexes valid
        o1, o2 = b2l(i1, True), b2l(i2, True)
        if o1 is None or o2 is None:  # can't happen: edits were widened to mappable gaps
            raise Unsupported("internal diff error")
        old, new = L.text[o1:o2], N.text[j1:j2]
        if TABLE in old or max(old, default="") >= chr(BLOCK):
            raise Unsupported("a table was removed or reshaped")
        if INLINE in new or TABLE in new or max(new, default="") >= chr(BLOCK):
            raise Unsupported("a table, image or other non-text element was added")
        if o2 > o1:
            requests.append({"deleteContentRange": {"range": {"startIndex": o1 + 1, "endIndex": o2 + 1}}})
        if new:
            requests.append({"insertText": {"location": {"index": o1 + 1}, "text": new.replace(FILLER, "")}})
    return requests


def text_style(style: dict) -> dict:
    link = style.get("link")
    if link and "url" not in link:  # links to headings/bookmarks of the scratch doc
        style = {k: v for k, v in style.items() if k != "link"}
    return style


def para_style(style: dict, bullet: bool) -> dict:
    """The paragraph properties markdown controls, minus explicit defaults."""
    out = {}
    for k in PARA_FIELDS[:2] if bullet else PARA_FIELDS:  # lists set their own indents
        v = style.get(k)
        if v is None or v == "START" or (isinstance(v, dict) and not v.get("magnitude")):
            continue
        out[k] = v
    return out


def style_requests(L: Flat, B: Flat, N: Flat, bn: list[tuple]) -> list[dict]:
    """Style/bullet requests that make L look like N where B != N.

    L's text already matches N's. Formatting you didn't change in the markdown
    is left alone, so colors, fonts etc. that markdown can't express survive.
    """
    n2l, n2b = mapper(diff(N.text, L.text)), mapper(bn, flip=True)
    styles, paras, unbullet, relist = [], [], [], set()

    run: list = []  # [start, end, style] of L offsets
    for q, ch in enumerate(N.text):
        o, want = n2l(q), N.styles[q]
        if o is None or want is None or L.styles[o] is None or ch == "\n":
            continue
        want, b = text_style(want), n2b(q)
        if b is not None and B.styles[b] is not None and text_style(B.styles[b]) == want:
            continue
        if text_style(L.styles[o]) == want:
            continue
        if run and run[1] == o and run[2] == want:
            run[1] = o + 1
        else:
            run = [o, o + 1, want]
            styles.append(run)

    for q, np in N.paras.items():
        o, b = n2l(q), n2b(q)
        op = L.paras.get(o) if o is not None else None
        bp = B.paras.get(b) if b is not None else None
        if op is None:
            continue
        rng = {"startIndex": op.start + 1, "endIndex": op.end + 1}
        want = para_style(np.style, bool(np.bullet))
        if (bp is None or para_style(bp.style, bool(np.bullet)) != want) and (
            para_style(op.style, bool(np.bullet)) != want
        ):
            fields = PARA_FIELDS[:2] if np.bullet else PARA_FIELDS
            paras.append({"updateParagraphStyle": {
                "range": rng, "paragraphStyle": want, "fields": ",".join(fields)}})
        kind = N.bullet(np)
        if (bp is None or B.bullet(bp) != kind) and L.bullet(op) != kind:
            if kind is None or not np.bullet:
                unbullet.append({"deleteParagraphBullets": {"range": rng}})
            else:
                relist.add(np.bullet["listId"])

    # Rebuild changed lists whole, so numbering stays continuous: clear their
    # bullets, put one tab per nesting level in front of each item, then
    # createParagraphBullets turns the tabs back into levels.
    groups: list[list[Para]] = []
    prev = None
    for np in N.paras.values():
        lid = np.bullet and np.bullet["listId"]
        if lid in relist:
            if lid != prev:
                groups.append([])
            groups[-1].append(np)
        prev = lid
    relists = []
    for group in reversed(groups):
        found = [L.paras.get(o) if (o := n2l(np.end - 1)) is not None else None for np in group]
        ops = [op for op in found if op]
        if len(ops) != len(group) or any(a.end != b.start for a, b in zip(ops, ops[1:])):
            raise Unsupported("a list changed shape")
        kinds = [N.bullet(np) or ("bullet", 0) for np in group]
        rng = {"startIndex": ops[0].start + 1, "endIndex": ops[-1].end + 1}
        relists.append({"deleteParagraphBullets": {"range": rng}})
        tabs = 0
        for (_, level), op in reversed(list(zip(kinds, ops))):
            if level:
                relists.append({"insertText": {"location": {"index": op.start + 1}, "text": "\t" * level}})
                tabs += level
        rng = {**rng, "endIndex": rng["endIndex"] + tabs}
        preset = PRESETS[kinds[0][0]]
        relists.append({"createParagraphBullets": {"range": rng, "bulletPreset": preset}})

    text = [
        {"updateTextStyle": {
            "range": {"startIndex": a + 1, "endIndex": b + 1}, "textStyle": s, "fields": "*"}}
        for a, b, s in styles
    ]
    return unbullet + paras + text + relists


def smart_push(drive: Drive, doc_id: str, base: str, body: str) -> None:
    """Edit the doc in place from markdown `base` (its current export) to `body`.

    Raises Unsupported (or HttpError) if it can't; each batch is atomic, and a
    body replace afterwards brings the doc to the same end state either way.
    """
    with ThreadPoolExecutor() as pool:  # each scratch doc takes a few seconds
        jobs = [pool.submit(drive.document, doc_id), pool.submit(drive.scratch, base), pool.submit(drive.scratch, body)]
        L, B, N = (flatten(j.result()) for j in jobs)
    bn = diff(B.text, N.text)
    if requests := text_requests(L, B, N, bn):
        drive.batch(doc_id, requests)
        L = flatten(drive.document(doc_id))
    if requests := style_requests(L, B, N, bn):
        drive.batch(doc_id, requests)


# ------------------------------------------------------------------ helpers


def die(msg: str, *hints: str) -> NoReturn:
    """Print an error and exit. Each hint goes on its own indented line after a blank line."""
    text = f"{PROG}: {msg}"
    if hints:
        text += "\n\n" + "\n".join(f"  {h}" if h else "" for h in hints)
    print(text, file=sys.stderr)
    sys.exit(1)


ID_RE = re.compile(r"[A-Za-z0-9_-]{20,}")


def doc_id_from(s: str) -> str:
    """Extract a Drive file id from an id or any Docs/Drive URL.

    Handles .../d/<id>/edit?tab=t.0#heading=..., /u/1/d/<id>, /view, /copy,
    open?id=<id>, uc?id=<id>&export=..., and ids with stray ?/#/quotes.
    """
    from urllib.parse import parse_qs, urlsplit

    s = s.strip().strip("'\"<>")
    url = urlsplit(s)
    parts = [p for p in url.path.split("/") if p]
    if "d" in parts[:-1]:  # .../d/<id>/...
        cand = parts[parts.index("d") + 1]
    else:
        query = parse_qs(url.query) or parse_qs(url.fragment.lstrip("?"))
        # ?id=<id>, else the last path segment (folders/<id>, or a bare id)
        cand = (query.get("id") or [""])[0] or (parts[-1] if parts else "")
    m = ID_RE.search(cand)
    if not m:
        die(f"can't find a doc id in {s!r}")
    return m.group(0)


def slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower() or "untitled"


def looks_like_file(s: str) -> bool:
    return s.endswith(".md") or Path(s).exists()


def drive_ok(drive: Drive) -> str:
    """Return '' if the account can use Drive, else a short reason."""
    try:
        drive.call("GET", f"{API}/files", params={"pageSize": 1, "fields": "files(id)"}, raise_errors=True)
        return ""
    except HttpError as e:
        return "no Drive access" if e.status in (401, 403) else f"error {e.status}"


# -------------------------------------------------------------------- style

# Look follows GitHub's markdown CSS (1 px = 0.75 pt, 1 em = 12 pt).
GRID = {"red": 0.820, "green": 0.851, "blue": 0.878}  # #d1d9e0
STRIPE = {"red": 0.965, "green": 0.973, "blue": 0.980}  # #f6f8fa
WHITE = {"red": 1.0, "green": 1.0, "blue": 1.0}
CELL_V, CELL_H = 4.5, 9.75  # pt (6 px, 13 px)
THIN = 0.75  # pt (1 px)


def _pt(n: float) -> dict:
    return {"magnitude": n, "unit": "PT"}


def _border(width: float) -> dict:
    return {
        "width": _pt(width),
        "dashStyle": "SOLID",
        "color": {"color": {"rgbColor": GRID}},
    }


def _para(start: int, end: int, style: dict) -> dict:
    return {"updateParagraphStyle": {
        "range": {"startIndex": start, "endIndex": end},
        "paragraphStyle": style,
        "fields": ",".join(style),
    }}


def _spacing(above: float | None, below: float, line: int | None = None) -> dict:
    style: dict = {"spaceBelow": _pt(below)}
    if above is not None:
        style["spaceAbove"] = _pt(above)
    if line is not None:
        style["lineSpacing"] = line
    return style


def _rule(padding: float) -> dict:
    """Underline under H1 and H2, like GitHub."""
    return {"borderBottom": {**_border(THIN), "padding": _pt(padding)}}


HEADING_SPACE = {
    "HEADING_1": {**_spacing(18, 12, 125), **_rule(7)},
    "HEADING_2": {**_spacing(18, 12, 125), **_rule(5.4)},
    **{f"HEADING_{n}": _spacing(18, 12, 125) for n in (3, 4, 5, 6)},
}


def spacing_requests(doc: dict) -> list[dict]:
    content = doc.get("body", {}).get("content", [])
    reqs = [_para(1, content[-1]["endIndex"] - 1, _spacing(None, 12, 150))]

    def paragraph(el: dict, in_table: bool, last_item: bool = False) -> None:
        p = el["paragraph"]
        span = (el["startIndex"], el["endIndex"])
        name = p.get("paragraphStyle", {}).get("namedStyleType", "")
        if in_table:
            reqs.append(_para(*span, _spacing(None, 0, 150)))
        elif name in HEADING_SPACE:
            reqs.append(_para(*span, HEADING_SPACE[name]))
        elif "bullet" in p:
            # items sit 3 pt apart (li + li: 0.25 em); the list ends with a full gap
            reqs.append(_para(*span, _spacing(None, 12 if last_item else 3)))

    for i, el in enumerate(content):
        if "paragraph" in el:
            nxt = content[i + 1] if i + 1 < len(content) else {}
            last = "bullet" not in nxt.get("paragraph", {})
            paragraph(el, False, last)
        elif "table" in el:
            for row in el["table"]["tableRows"]:
                for cell in row["tableCells"]:
                    for sub in cell["content"]:
                        if "paragraph" in sub:
                            paragraph(sub, True)
    return reqs


def table_requests(table_el: dict) -> list[dict]:
    table = table_el["table"]
    at = {"index": table_el["startIndex"]}
    rows = table["tableRows"]
    ncols = table["columns"]
    reqs = []
    for r, row in enumerate(rows):
        style = {
            "paddingTop": _pt(CELL_V), "paddingBottom": _pt(CELL_V),
            "paddingLeft": _pt(CELL_H), "paddingRight": _pt(CELL_H),
            "borderTop": _border(THIN), "borderBottom": _border(THIN),
            "borderLeft": _border(THIN), "borderRight": _border(THIN),
            "backgroundColor": {"color": {"rgbColor": STRIPE if r and r % 2 == 0 else WHITE}},
            "contentAlignment": "TOP",
        }
        reqs.append({"updateTableCellStyle": {
            "tableRange": {
                "tableCellLocation": {
                    "tableStartLocation": at, "rowIndex": r, "columnIndex": 0},
                "rowSpan": 1, "columnSpan": ncols,
            },
            "tableCellStyle": style,
            "fields": ",".join(style),
        }})
        if r == 0:  # header: bold
            for cell in row["tableCells"]:
                start, end = cell["content"][0]["startIndex"], cell["content"][-1]["endIndex"]
                if end - start > 1:
                    reqs.append({"updateTextStyle": {
                        "range": {"startIndex": start, "endIndex": end - 1},
                        "textStyle": {"bold": True},
                        "fields": "bold",
                    }})
    return reqs


def doc_style_requests(doc: dict, tables: bool = True, spacing: bool = True) -> list[dict]:
    """Docs API requests that style `doc`. Pure; never moves text."""
    content = doc.get("body", {}).get("content", [])
    if not content or content[-1]["endIndex"] <= 2:
        return []
    reqs = spacing_requests(doc) if spacing else []
    if tables:
        for el in content:
            if "table" in el:
                reqs += table_requests(el)
    return reqs


def apply_style(drive: Drive, doc_id: str, tables: bool = True, spacing: bool = True) -> int:
    """Style a doc; returns the number of requests sent."""
    reqs = doc_style_requests(drive.document(doc_id), tables, spacing)
    for i in range(0, len(reqs), 500):
        drive.batch(doc_id, reqs[i : i + 500])
    return len(reqs)


# ----------------------------------------------------------------- commands

Force = Annotated[bool, Parameter(name=["--force", "-f"], negative="")]
Style = Annotated[bool, Parameter(name="--style", negative="--no-style")]
Account = Annotated[str | None, Parameter(name=["--account", "-a"])]
Pages = Annotated[bool, Parameter(name="--pages", negative="")]

app = App(name="gmdoc", help="Pull/push Google Docs as Markdown.", version_flags=[])


@app.command
def pull(
    target: str, out: Path | None = None, *, account: Account = None, force: Force = False
) -> None:
    """Download a doc as markdown.

    Parameters
    ----------
    target
        Doc id, doc URL, or an already-linked .md file.
    out
        Output file (default: the doc title, slugified, + .md).
    account
        Google account (default: the file's gmdoc_account, else gcloud's active account).
    force
        Overwrite local changes.
    """
    path = None
    if looks_like_file(target):
        fm, _ = read(Path(target))
        if "gmdoc_id" not in fm:
            die(f"{target} has no gmdoc_id front matter.", "Pass a doc id or URL instead.")
        doc_id = fm["gmdoc_id"]
        account = account or fm.get("gmdoc_account")
        path = out or Path(target)
    else:
        doc_id = doc_id_from(target)

    drive = connect(account)
    info = drive.meta(doc_id)
    path = path or out or Path(f"{slug(info['name'])}.md")

    if path.exists() and not force:
        fm, body = read(path)
        if fm.get("gmdoc_id") and fm["gmdoc_id"] != doc_id:
            die(
                f"{path} is linked to a different doc ({fm['gmdoc_id']}).",
                "Use --force to overwrite it.",
            )
        if not fm or fm.get("gmdoc_hash") != digest(body):
            die(
                f"{path} has local changes that would be overwritten.",
                "Push them first, or use --force to discard them.",
            )

    write_synced(path, drive, info, drive.export(doc_id))
    print(f"pulled '{info['name']}' -> {path}")


@app.command
def push(
    file: Path,
    doc: str | None = None,
    *,
    account: Account = None,
    force: Force = False,
    replace: Annotated[bool, Parameter(negative="")] = False,
    pages: Pages = False,
    style: Style = True,
) -> None:
    """Upload a markdown file's edits to its doc.

    Only the parts you changed are edited, so comments and formatting elsewhere
    survive. If that isn't possible (e.g. a table changed), the whole body is
    replaced.

    Parameters
    ----------
    file
        Linked .md file.
    doc
        Doc id/URL (default: from front matter).
    account
        Google account (default: the file's gmdoc_account, else gcloud's active account).
    force
        Overwrite remote changes.
    replace
        Replace the whole doc body instead of editing in place.
    pages
        Keep the doc paged instead of setting it to pageless.
    style
        Apply the table and spacing styles (use --no-style to skip).
    """
    fm, body = read(file)
    doc_id = doc_id_from(doc) if doc else fm.get("gmdoc_id")
    if not doc_id:
        die(
            f"{file} has no gmdoc_id front matter.",
            "Pass a doc id or URL, or create a new doc:",
            f"  {PROG} new {file}",
        )

    drive = connect(account or fm.get("gmdoc_account"))
    info = drive.meta(doc_id)
    remote = drive.export(doc_id)
    if not force:
        if fm.get("gmdoc_id") != doc_id:
            die(
                f"{file} was not pulled from this doc.",
                "Pushing overwrites the doc's content. Use --force to do it anyway.",
            )
        if fm.get("gmdoc_hash") == digest(body):
            drive.pageless(doc_id, not pages)
            if style:
                apply_style(drive, doc_id)
            print("no local changes; nothing to push")
            return
        if digest(remote) != fm.get("gmdoc_hash"):
            die(
                f"'{info['name']}' was edited in Google Docs since your last sync.",
                "Save your edits elsewhere and pull, or use --force to overwrite.",
            )

    how = "replaced body of"
    if not replace:
        try:
            smart_push(drive, doc_id, remote, body)
            how = "edited"
        except (Unsupported, HttpError) as e:
            print(f"can't edit in place ({e}); replacing the whole body", file=sys.stderr)
    if how != "edited":
        drive.update(doc_id, body)
    drive.pageless(doc_id, not pages)
    if style:
        apply_style(drive, doc_id)
    elif how != "edited":
        print(f"hint: run `{PROG} style` to restyle", file=sys.stderr)
    info = drive.meta(doc_id)
    # Re-export so the local file matches Google's normalized markdown.
    write_synced(file, drive, info, drive.export(doc_id))
    print(f"pushed {file} -> {how} '{info['name']}'")


@app.command
def new(
    file: Path,
    *,
    title: Annotated[str | None, Parameter(name=["--title", "-t"])] = None,
    folder: str | None = None,
    account: Account = None,
    force: Force = False,
    style: Style = True,
) -> None:
    """Create a new doc from a markdown file.

    Parameters
    ----------
    file
        Markdown file to upload.
    title
        Doc title (default: file name).
    folder
        Drive folder id/URL.
    account
        Google account that will own the doc (default: gcloud's active account).
    force
        Create even if the file is already linked to a doc.
    style
        Apply the table and spacing styles (use --no-style to skip).
    """
    fm, body = read(file)
    if fm.get("gmdoc_id") and not force:
        die(
            f"{file} is already linked to {fm['gmdoc_id']}.",
            f"Use `{PROG} push`, or --force to create another doc.",
        )
    body_meta: dict[str, object] = {"name": title or file.stem, "mimeType": GDOC}
    if folder:
        body_meta["parents"] = [doc_id_from(folder)]
    drive = connect(account)
    info = drive.create(body_meta, body)
    drive.pageless(info["id"])
    if style:
        apply_style(drive, info["id"])
    write_synced(file, drive, info, drive.export(info["id"]))
    print(f"created '{info['name']}' https://docs.google.com/document/d/{info['id']}/edit")


@app.command
def pageless(target: str, *, account: Account = None, pages: Pages = False) -> None:
    """Set a doc to pageless, or back to paged with --pages.

    Parameters
    ----------
    target
        Doc id, doc URL, or an already-linked .md file.
    pages
        Set the doc back to paged mode.
    account
        Google account (default: the file's gmdoc_account, else gcloud's active account).
    """
    if looks_like_file(target):
        fm, _ = read(Path(target))
        if "gmdoc_id" not in fm:
            die(f"{target} has no gmdoc_id front matter.", "Pass a doc id or URL instead.")
        doc_id = fm["gmdoc_id"]
        account = account or fm.get("gmdoc_account")
    else:
        doc_id = doc_id_from(target)
    drive = connect(account)
    drive.pageless(doc_id, not pages)
    print(f"{'paged' if pages else 'pageless'} {doc_id}")


@app.command
def style(
    target: str,
    *,
    tables: bool = True,
    spacing: bool = True,
    account: Account = None,
) -> None:
    """Apply clean table and spacing styles to a doc.

    Tables follow the GitHub markdown look. Safe to run again.

    Parameters
    ----------
    target
        Doc id, doc URL, or an already-linked .md file.
    tables
        Style tables (use --no-tables to skip).
    spacing
        Style paragraph spacing (use --no-spacing to skip).
    account
        Google account (default: the file's gmdoc_account, else gcloud's active account).
    """
    if looks_like_file(target):
        fm, _ = read(Path(target))
        if "gmdoc_id" not in fm:
            die(f"{target} has no gmdoc_id front matter.", "Pass a doc id or URL instead.")
        doc_id = fm["gmdoc_id"]
        account = account or fm.get("gmdoc_account")
    else:
        doc_id = doc_id_from(target)
    n = apply_style(connect(account), doc_id, tables, spacing)
    print(f"styled {doc_id} ({n} requests)" if n else f"nothing to style in {doc_id}")


@app.command
def status(*files: Path) -> None:
    """Show sync state (and account) of linked .md files.

    Parameters
    ----------
    files
        Files to check (default: *.md in the current directory).
    """
    drives = Connections()
    for path in files or sorted(Path(".").glob("*.md")):
        fm, body = read(path)
        if "gmdoc_id" not in fm:
            continue
        drive = drives[fm.get("gmdoc_account")]
        local = fm.get("gmdoc_hash") != digest(body)
        remote = fm.get("gmdoc_hash") != digest(drive.export(fm["gmdoc_id"]))
        state = {
            (False, False): "in sync",
            (True, False): "local changes (push)",
            (False, True): "remote changes (pull)",
            (True, True): "CONFLICT (both changed)",
        }[(local, remote)]
        who = f"  [{drive.account}]" if drive.account else ""
        print(f"{path}: {state}{who}")


@app.command
def ls(
    query: str | None = None,
    *,
    limit: Annotated[int, Parameter(name=["--limit", "-n"])] = 20,
    account: Account = None,
) -> None:
    """List recent Google Docs.

    Parameters
    ----------
    query
        Filter by name.
    limit
        Max docs to show.
    account
        Google account (default: gcloud's active account).
    """
    q = f"mimeType='{GDOC}' and trashed=false"
    if query:
        q += " and name contains '{}'".format(query.replace("'", "\\'"))
    files = connect(account).files(
        q=q,
        orderBy="modifiedTime desc",
        pageSize=limit,
        fields="files(id,name,modifiedTime)",
        includeItemsFromAllDrives="true",
        supportsAllDrives="true",
    )
    for f in files:
        print(f"{f['id']}  {f['modifiedTime'][:10]}  {f['name']}")


@app.command
def account(
    email: str | None = None,
    *,
    login: Annotated[bool, Parameter(negative="")] = False,
) -> None:
    """List Google accounts and their Drive access, or switch the active one.

    With EMAIL: switch gcloud's active account to it, logging in first
    (with Drive access) if it isn't logged in yet.

    Parameters
    ----------
    email
        Account to switch to.
    login
        Force a fresh browser login with Drive access (fixes "no Drive access").
    """
    if email:
        known = {a["account"] for a in gcloud_accounts()}
        if login or email not in known:
            # Interactive: opens a browser, so don't capture output.
            r = gcloud("auth", "login", email, "--enable-gdrive-access", capture=False)
            if r.returncode != 0:
                die(f"login failed for {email}.")
        r = gcloud("config", "set", "account", email)
        if r.returncode != 0:
            die(r.stderr.strip())
        print(f"switched to {email}")
    elif login:
        die("--login needs an EMAIL")

    accounts = gcloud_accounts()
    if not accounts:
        die("no gcloud accounts.", "Log in:", f"  {PROG} account <email>")
    width = max(len(a["account"]) for a in accounts)
    broken = []
    for a in accounts:
        mark = "*" if a.get("status") == "ACTIVE" else " "
        problem = drive_ok(connect(a["account"]))
        if problem:
            broken.append(a["account"])
        print(f"{mark} {a['account']:<{width}}  {problem or 'Drive ok'}")
    if broken:
        print("\nTo fix, log in again:")
        for acct in broken:
            print(f"  {LOGIN_HINT.format(acct)}")


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
