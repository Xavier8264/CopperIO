"""Looks up quoted words in the datasheet they are said to come from."""
import re
import urllib.request
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader


def squeeze(text):
    return re.sub(r"[\s\u00ad-]+", "", text).lower()


@lru_cache(maxsize=16)
def pages(folder, source):
    """The text of each page of a PDF, web page or text file, as functions so that only the pages needed are read."""
    if source.startswith("https://"):
        request = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0 copperio"})
        with urllib.request.urlopen(request, timeout=60) as reply:
            data = reply.read()
    else:
        data = (Path(folder) / source).read_bytes()
    if data.startswith(b"%PDF"):
        return [lru_cache(page.extract_text) for page in PdfReader(BytesIO(data)).pages]
    text = re.sub(r"<[^>]+>", " ", data.decode("utf-8", "replace"))
    return [lambda: text]


def words(home, source, page=None):
    """The document's text without spaces; with a page, that one and its neighbours, as printed numbers can be one off."""
    found = pages(str(home.dir), source)
    chosen = found[max(0, int(page) - 2):int(page) + 1] if page and len(found) > 1 else found
    return squeeze(" ".join(read() for read in chosen))


def quoted(home, source, page, quote):
    """Whether a datasheet really has these words, on this page when one is given."""
    wanted = squeeze(quote or "")
    if len(wanted) < 12 or not source:
        return False
    try:
        return wanted in words(home, source, page)
    except Exception:
        return False


def proven(spec):
    """Keys of the spec whose evidence is the user's word or a quote that was found."""
    return {key for key, claim in spec.get("evidence", {}).items()
            if claim == "the user" or isinstance(claim, dict) and claim.get("found")}
