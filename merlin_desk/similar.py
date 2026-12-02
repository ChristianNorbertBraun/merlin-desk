"""How alike two task texts are: one small unit that the store (and through it every way in) uses for duplicates,
search and area rules. Nothing else compares task texts."""
from __future__ import annotations

import re
import unicodedata

# Words that carry no task meaning, in a title or in a query ("hab die Brille schon abgeholt").
STOP_WORDS = frozenset(
    "der die das den dem des ein eine einen einem einer und oder ist im in am an auf bei beim mit zu zum zur von vom "
    "fuer bitte noch mal hab habe schon gemacht erledigt".split()
)
DUPLICATE = 0.8  # least similarity of a likely duplicate
MIN_PREFIX = 4  # a word this long matches a longer word it starts ("brille" / "brillen")

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_NOT_WORD = re.compile(r"[^a-z0-9]+")


def normalise(text: str) -> str:
    """Lower case, umlauts spelled out, other accents dropped, punctuation and extra spaces removed."""
    text = text.lower().translate(_UMLAUTS)
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(_NOT_WORD.sub(" ", text).split())


def words(text: str) -> frozenset[str]:
    """The meaningful words of a text; all its words when it has only stop words."""
    every = normalise(text).split()
    meaningful = frozenset(w for w in every if w not in STOP_WORDS)
    return meaningful or frozenset(every)


def _match(a: str, b: str) -> bool:
    short, long = sorted((a, b), key=len)
    return short == long or (len(short) >= MIN_PREFIX and long.startswith(short))


def _matched(a: frozenset[str], b: frozenset[str]) -> int:
    one = sum(1 for w in a if any(_match(w, v) for v in b))
    other = sum(1 for w in b if any(_match(w, v) for v in a))
    return min(one, other)


def _scores(a: str, b: str) -> tuple[float, float, int]:
    """(overlap, coverage, size of the smaller word set)."""
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0, 0.0, 0
    matched = _matched(wa, wb)
    return matched / min(len(wa), len(wb)), matched / max(len(wa), len(wb)), min(len(wa), len(wb))


def similarity(a: str, b: str) -> float:
    """0 (nothing in common) to 1 (the same words); used to rank search results."""
    overlap, coverage, _ = _scores(a, b)
    return (2 * overlap + coverage) / 3


def is_duplicate(a: str, b: str) -> bool:
    """Are two task titles likely the same task?"""
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return False
    if wa == wb:
        return True
    overlap, coverage, smaller = _scores(a, b)
    if smaller == 1:
        return False
    return (2 * overlap + coverage) / 3 >= DUPLICATE and coverage > 0.5


def contains_phrase(phrase: str, text: str) -> bool:
    """Does the text contain the phrase as whole words (after normalising both)?"""
    p = normalise(phrase)
    return bool(p) and f" {p} " in f" {normalise(text)} "
