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


def numbers(value):
    if isinstance(value, (dict, list)):
        return [n for inner in (value.values() if isinstance(value, dict) else value) for n in numbers(inner)]
    return [abs(value)] if isinstance(value, (int, float)) and value else []


def states(quote, value, margin=1):
    """Whether the quoted words hold every number in the value, in any unit from pico to giga or in percent. With a margin
    of 0.9 a number may be up to 10 % below the one written."""
    written = [float(n) for n in re.findall(r"\d+(?:\.\d+)?|\.\d+", quote or "")]
    scales = (0.01, *(1000.0 ** power for power in range(-4, 4)))
    return all(any(margin - 1e-9 <= n / (w * scale) <= 1 + 1e-9 for w in written if w for scale in scales) for n in numbers(value))


def stated(node, path):
    """The value at a dotted path whose keys, such as U1.VDD, can hold dots themselves."""
    if not path or not isinstance(node, dict):
        return node
    key = next((k for k in node if f"{path}.".startswith(f"{k}.")), None)
    return None if key is None else stated(node[key], path[len(key) + 1:])


def silent(spec):
    """Keys of the spec, and chip rules, whose quote is in the document but does not hold their number."""
    return [key for key, claim in spec.get("evidence", {}).items() if isinstance(claim, dict) and claim.get("found")
            and not states(claim.get("quote"), stated(spec, key))] + [
        f"{ref}.{rule['pin']} {rule['need']}" for ref, rules in spec.get("chips", {}).items() for rule in rules or ()
        if rule.get("found") and "need" in rule and not (states(rule.get("quote"), [rule.get("ohms"), rule.get("range")])
                                                         and states(rule.get("quote"), rule.get("least"), 0.9))]


def proven(spec):
    """Keys of the spec whose evidence is the user's word or a quote that was found and holds the number."""
    return {key for key, claim in spec.get("evidence", {}).items()
            if claim == "the user" or isinstance(claim, dict) and claim.get("found")} - set(silent(spec))
