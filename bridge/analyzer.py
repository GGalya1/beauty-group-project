"""
Word analysis for the bridge (module 3).

For every word of an utterance it decides: is it worth showing, which style, how strong.

    VADER lexicon      ->  how positive / negative a word is, -4..+4   (= strength = bubble size)
    NRC Emotion Lexicon ->  which emotions the word is associated with  (= style)
    custom_words.json   ->  phrases ("shut up", "thank you") and corrections; always wins

Pure functions, no networking: can be tested on its own:
    python analyzer.py "you are so stupid" "thank you that is a really great idea"
"""
from __future__ import annotations

import json
import re
import sys
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
STYLES = ("AGGRESSIVE", "NEGATIVE", "SAD", "NEUTRAL", "FRIENDLY", "POSITIVE")
NRC_URL = "https://saifmohammad.com/WebDocs/Lexicons/NRC-Emotion-Lexicon.zip"
NRC_PAGE = "https://saifmohammad.com/WebPages/NRC-Emotion-Lexicon.htm"

# --- Fixed word lists (same idea as in VADER) ------------------------------------------------
NEGATORS = {"not", "never", "nothing", "nobody", "none", "neither", "nor", "without", "cannot",
            "hardly", "barely", "aint", "dont", "doesnt", "didnt", "isnt", "arent", "wasnt", "werent",
            "cant", "couldnt", "wont", "wouldnt", "shouldnt", "havent", "hasnt", "hadnt"}
INTENSIFIERS = {"absolutely", "completely", "extremely", "really", "so", "totally", "very", "incredibly",
                "super", "too", "such", "utterly", "freaking", "fucking", "truly", "highly", "seriously",
                "especially", "particularly", "awfully", "terribly", "insanely", "damn", "real"}
ADDRESSEE = {"you", "your", "you're", "youre", "yours", "yourself", "yourselves", "ya", "u",
             "you've", "you'll", "you'd"}
FILLER_AFTER_YOU = {"know", "see", "mean"}          # "you know", "you see" are fillers, not addressing
NEGATION_FACTOR = -0.74                             # VADER's own value: "not good" = -0.74 * good

# Words before/after a word that are checked for "you" (aimed at the other person)
ADDR_BEFORE, ADDR_AFTER = 3, 2
NEG_WINDOW = 3


def tokenize(text: str) -> list[str]:
    return [t.strip("'") for t in re.findall(r"[a-z']+", text.lower()) if t.strip("'")]


def is_negator(tok: str) -> bool:
    return tok in NEGATORS or tok.endswith("n't")


def variants(t: str) -> list[str]:
    """Simple base forms, used only when the exact word is not in a lexicon (hated -> hate, worries -> worry)."""
    out = []
    if t.endswith("'s"):
        out.append(t[:-2])
    if len(t) > 4 and t.endswith(("ies", "ied")):
        out.append(t[:-3] + "y")
    if len(t) > 3 and t.endswith("es"):
        out.append(t[:-2])
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        out.append(t[:-1])
    for suf in ("ed", "ing", "er", "est"):
        if len(t) > len(suf) + 2 and t.endswith(suf):
            stem = t[:-len(suf)]
            out += [stem, stem + "e"]
            if len(stem) > 2 and stem[-1] == stem[-2]:
                out.append(stem[:-1])
    if len(t) > 4 and t.endswith("ly"):
        out.append(t[:-2])
        if t.endswith("ily"):
            out.append(t[:-3] + "y")
    return out


# --- Lexicon loading -------------------------------------------------------------------------
def load_vader() -> dict[str, float]:
    try:
        from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
    except ImportError:
        sys.exit("VADER is missing:  pip install vaderSentiment")
    return {w: float(v) for w, v in SentimentIntensityAnalyzer().lexicon.items()}


def find_nrc(folder: Path = HERE / "lexicons") -> Path | None:
    """The word-level NRC file, extracted from a downloaded zip if needed."""
    folder.mkdir(parents=True, exist_ok=True)
    txt = sorted(folder.glob("*Wordlevel*.txt"))
    if txt:
        return txt[0]
    for z in sorted(folder.glob("*.zip")):
        with zipfile.ZipFile(z) as zf:
            names = [n for n in zf.namelist()
                     if "Wordlevel" in Path(n).name and n.endswith(".txt") and "Older" not in n]
            if names:
                target = folder / Path(min(names, key=len)).name
                target.write_bytes(zf.read(min(names, key=len)))
                return target
    return None


def download_nrc(folder: Path = HERE / "lexicons") -> Path:
    """Downloads the NRC zip once. NRC's terms forbid redistributing it, so it is not shipped with the project."""
    import urllib.request

    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / "NRC-Emotion-Lexicon.zip"
    print(f"Downloading the NRC Emotion Lexicon (free for non-commercial research)\n  {NRC_URL}", flush=True)
    try:
        with urllib.request.urlopen(NRC_URL, timeout=60) as r:
            dest.write_bytes(r.read())
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Download failed ({e}).\nDownload it in a browser from {NRC_PAGE}\n"
                 f"and put NRC-Emotion-Lexicon.zip into {folder}")
    found = find_nrc(folder)
    if not found:
        sys.exit(f"The downloaded zip has no word-level file. Put it into {folder} by hand (see {NRC_PAGE}).")
    print(f"  saved {found}", flush=True)
    return found


def load_nrc(path: Path) -> dict[str, set[str]]:
    """Format: word<TAB>category<TAB>0|1   (10 categories per word)."""
    nrc: dict[str, set[str]] = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) != 3 or parts[2].strip() not in ("0", "1"):
                continue  # header or blank line
            word, cat, flag = parts[0].strip().lower(), parts[1].strip().lower(), parts[2].strip()
            s = nrc.setdefault(word, set())
            if flag == "1":
                s.add(cat)
    if len(nrc) < 1000:
        sys.exit(f"{path} does not look like the NRC word-level lexicon ({len(nrc)} words)")
    return nrc


def load_custom(path: Path) -> tuple[dict[tuple, tuple[str, float]], set[str]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    phrases = {}
    for style, entries in data.get("words", {}).items():
        style = style.upper()
        if style not in STYLES:
            raise ValueError(f"{path}: unknown style {style!r}; use one of {', '.join(STYLES)}")
        for phrase, strength in entries.items():
            toks = tuple(tokenize(phrase))
            if toks and not phrase.startswith("_"):
                phrases[toks] = (style, float(strength))
    ignore = {t for w in data.get("ignore", []) for t in tokenize(w)}
    return phrases, ignore


# --- Analysis --------------------------------------------------------------------------------
@dataclass
class Candidate:
    start: int                 # token index in the utterance
    end: int
    word: str                  # what is shown in the bubble
    key: str                   # identity for de-duplication / counting repeats
    style: str
    strength: float            # 0..~5; becomes the bubble size
    valence: float | None      # VADER value (after negation), None for custom NEUTRAL
    emotions: list[str] = field(default_factory=list)
    source: str = "lexicon"    # "lexicon", "custom" or "claude"
    negated: bool = False
    intensified: bool = False
    addressed: bool = False
    explanation: str = ""      # only from Claude: why it chose the word

    def as_dict(self) -> dict:
        return asdict(self)


def style_for(valence: float, emotions: set[str], addressed: bool) -> str:
    """VADER sign + NRC emotions -> one of the six display styles."""
    if valence < 0:
        if emotions & {"anger", "disgust"}:
            # anger aimed at the other person, or very strong anger, is aggression; otherwise just negative
            return "AGGRESSIVE" if addressed or valence <= -3.0 else "NEGATIVE"
        if emotions & {"sadness", "fear"}:
            return "SAD"
        return "NEGATIVE"
    if valence >= 2.5 or ("joy" in emotions and valence >= 1.5):
        return "POSITIVE"
    return "FRIENDLY"


class Analyzer:
    def __init__(self, vader: dict[str, float], nrc: dict[str, set[str]], custom_path: Path,
                 min_strength: float = 1.0):
        self.vader, self.nrc, self.min_strength = vader, nrc, min_strength
        self.custom_path = custom_path
        self.phrases, self.ignore = load_custom(custom_path)
        self.maxphrase = max((len(p) for p in self.phrases), default=1)

    @classmethod
    def load(cls, custom_path: Path = HERE / "custom_words.json", nrc_path: Path | None = None,
             min_strength: float = 1.0) -> "Analyzer":
        nrc_path = nrc_path or find_nrc()
        if not nrc_path:
            sys.exit("NRC lexicon not found. Run:  python bridge.py --download-nrc")
        return cls(load_vader(), load_nrc(nrc_path), custom_path, min_strength)

    def _lookup(self, table: dict, tok: str):
        if tok in table:
            return tok, table[tok]
        for v in variants(tok):
            if v in table:
                return v, table[v]
        return None, None

    def _custom(self, toks: list[str], i: int):
        for L in range(min(self.maxphrase, len(toks) - i), 0, -1):
            hit = self.phrases.get(tuple(toks[i:i + L]))
            if hit:
                return L, hit
        return None

    def _addressed(self, toks: list[str], start: int, end: int) -> bool:
        for k in range(max(0, start - ADDR_BEFORE), min(len(toks), end + ADDR_AFTER)):
            if toks[k] in ADDRESSEE and not (k + 1 < len(toks) and toks[k + 1] in FILLER_AFTER_YOU):
                return True
        return False

    def analyze(self, toks: list[str], complete: bool = True, lookahead: int = ADDR_AFTER) -> list[Candidate]:
        """complete=False: the utterance is still being spoken, so only words with `lookahead` known words
        after them (and room for the longest phrase) are returned; the rest come on a later call."""
        out, i, n = [], 0, len(toks)
        while i < n:
            if not complete and i + max(self.maxphrase, 1 + lookahead) > n:
                break
            cand = self._candidate(toks, i, out[-1].end if out else 0)
            if cand is None:
                i += 1
                continue
            out.append(cand)
            i = cand.end
        return out

    def _candidate(self, toks: list[str], i: int, prev_end: int = 0) -> Candidate | None:
        n = len(toks)
        custom = self._custom(toks, i)
        if custom:
            L, (style, strength) = custom
            end = i + L
            phrase = " ".join(toks[i:end])
            emotions = set()
            sign = 0.0 if style == "NEUTRAL" else (-1.0 if style in ("AGGRESSIVE", "NEGATIVE", "SAD") else 1.0)
            valence = sign * strength if sign else None
            word = key = phrase
            source = "custom"
        else:
            t = toks[i]
            if (len(t) < 2 or t in self.ignore or is_negator(t) or t in INTENSIFIERS or t in ADDRESSEE):
                return None
            base, valence = self._lookup(self.vader, t)
            if valence is None or abs(valence) < self.min_strength:
                return None
            _, emo = self._lookup(self.nrc, t)
            emotions = set(emo or ()) - {"positive", "negative"}
            end, word, key, source = i + 1, t, base, "lexicon"
            style = None
            strength = abs(valence)

        addressed = self._addressed(toks, i, end)
        if style is None:
            style = style_for(valence, emotions, addressed)

        # Negation: "not happy", "don't like" ... (not for custom phrases that contain their own negation)
        negated = False
        # (a negation never reaches past an earlier shown word or a "but": "not stupid, i like ...")
        neg_at = None
        for k in range(i - 1, max(prev_end - 1, i - 1 - NEG_WINDOW), -1):
            if toks[k] == "but":
                break
            if is_negator(toks[k]):
                neg_at = k
                break
        if neg_at is not None and valence is not None:
            imperative = (style == "AGGRESSIVE" and toks[neg_at] in ("don't", "dont")
                          and neg_at + 1 < n and toks[neg_at + 1] in ("be", "you"))   # "don't be stupid"
            if not imperative:
                valence = round(valence * NEGATION_FACTOR, 3)
                emotions = set()          # "not happy" no longer carries the emotions of "happy"
                style = style_for(valence, emotions, addressed)
                strength = abs(valence)
                word = f"{toks[neg_at]} {word}"
                key = f"not {key}"
                negated = True

        prev = toks[i - 1] if i >= 1 else ""
        intensified = prev in INTENSIFIERS and not (prev == "so" and i >= 2 and toks[i - 2] in ("and", "or"))
        return Candidate(i, end, word, key, style, round(strength, 3), valence, sorted(emotions), source,
                         negated, intensified, addressed)


if __name__ == "__main__":
    a = Analyzer.load()
    for sentence in sys.argv[1:] or ["you are so stupid", "thank you that is a really great idea",
                                      "i am not happy with this", "i hate mondays", "i hate you"]:
        print(sentence)
        for c in a.analyze(tokenize(sentence)):
            flags = [f for f in ("negated", "intensified", "addressed") if getattr(c, f)]
            print(f"   {c.word!r:<20} {c.style:<10} strength {c.strength:<5} "
                  f"vader {c.valence}  nrc {c.emotions}  {c.source} {' '.join(flags)}")
