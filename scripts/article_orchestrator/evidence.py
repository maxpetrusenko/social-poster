"""Deterministic evidence lookup for the prepublish review (no model call).

For every article sentence that carries a figure, a date, a named party or a quoted phrase, the full stored snapshots of the gated
sources, the recorded source quotes, the video transcript (and metadata) and the claim ledger are searched, after one normalisation
(case, thousands commas, `$`, spaces between a number and its unit, billion/B, word numerals up to twelve, "four times"/"4x"/"fourfold",
GB, percent, month-day-year dates). The result is a bounded evidence table, one entry per sentence, each match shown as
`S28:25 [gated_source] "<line text>"`, and a hash-bound record of it for a human to audit.

Provenance class of a match:
- gated_source      a gated research source: its stored snapshot, or its recorded quote in sources.json
- video_transcript  the article's own primary source (transcript.md, metadata.json): a claim found only here counts as supported only
                    when the article attributes it to the video
- ledger_unverified the writer's own claim ledger: notes, never evidence

The table only reads files; nothing here changes a score, a finding or a veto.
"""
import hashlib
import json
import os
import re

try:
    from . import research
except ImportError:  # run as a script from this directory
    import research

GATED, VIDEO, LEDGER = "gated_source", "video_transcript", "ledger_unverified"
SCHEMA = 1
TRANSCRIPT_RELS = ("sources/youtube/transcript.md", "sources/supplied-video/youtube/transcript.md")
METADATA_RELS = ("sources/youtube/metadata.json", "sources/supplied-video/metadata.json")
LEDGER_REL = "claim-ledger.yaml"
TRANSCRIPT_ID = "TRANSCRIPT"  # the pseudo source id a finding may cite for the video transcript

MAX_LINES_PER_SENTENCE = 4
MAX_FACTS_PER_SENTENCE = 12
CHUNK_CHARS = 280  # longest piece of a source line shown (long lines are cut into pieces at word boundaries)
SENTENCE_CHARS = 260
TABLE_CHARS = 34000  # the whole table in the prompt (about 8,500 tokens)
COMMON_FRACTION = 0.12  # a name or bare number found in more than this share of all pieces tells nothing
COMMON_MIN_HITS = 25  # ... and in more than this many (a small corpus has no common names)
RARE_HITS = 20  # a name found in at most this many pieces counts double
MIN_SENTENCE_CHARS = 25
SHORT_LINE = 160  # a matching line shorter than this is shown with its neighbouring lines
NEIGHBOUR_CHARS = 150

NUM_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
             "eleven": 11, "twelve": 12}
_NUMW = "|".join(NUM_WORDS)
_MONTHS = {"january": "jan", "jan": "jan", "february": "feb", "feb": "feb", "march": "mar", "mar": "mar", "april": "apr", "apr": "apr",
           "may": "may", "june": "jun", "jun": "jun", "july": "jul", "jul": "jul", "august": "aug", "aug": "aug", "september": "sep",
           "sept": "sep", "sep": "sep", "october": "oct", "oct": "oct", "november": "nov", "nov": "nov", "december": "dec", "dec": "dec"}
_MON_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_RE = re.compile(r"\b(%s)\.?\s+(?:(\d{1,2})(?:st|nd|rd|th)?(?![\d%%]|[a-z]|\.\d)(?:,?\s+(\d{4})\b)?|(\d{4})\b)" % _MON_RE)
_FULL_DATE_RE = re.compile(r"\b(?:%s) \d{1,2} \d{4}\b" % "|".join(sorted(set(_MONTHS.values()))))
_DATE_CUE = re.compile(r"\b(day|date|dated|effective|truncated|deadline|timeline|timing)\b", re.I)

STOP_INITIAL = {"the", "a", "an", "in", "on", "at", "it", "its", "this", "that", "these", "those", "and", "but", "or", "so", "if", "as",
                "for", "to", "of", "by", "with", "from", "while", "when", "where", "what", "why", "how", "who", "which", "still", "even",
                "worse", "after", "before", "until", "over", "since", "there", "their", "they", "he", "she", "we", "you", "i", "some",
                "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "my", "our", "his",
                "her", "not", "no", "yes", "also", "then", "than", "both", "each", "every", "any", "all", "many", "most", "such",
                "frontier", "regulatory", "treating", "requests", "paired", "earlier", "later", "today", "now", "here"}


# ---------------------------------------------------------------- normalisation

def norm(s):
    """The comparison form: lower case, one spacing, units and figures written one way. Applied to the article sentence and to
    every searched line alike, so `$725 billion` / `$725B`, `128 GB` / `128GB`, `four times` / `4x` / `fourfold`, `September 1, 2026`
    / `sept. 1 2026` compare equal."""
    s = str(s if s is not None else "").lower()
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("\u2013", "-").replace("\u2014", "-").replace("\u00a0", " ")
    s = re.sub(r"(?<=[a-z0-9])-(?=[a-z0-9])", " ", s)  # five-phase = five phase, 10-core = 10 core
    s = _DATE_RE.sub(_date_canon, s)
    while True:
        t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)
        if t == s:
            break
        s = t
    s = re.sub(r"\b(%s)[\s-]?fold\b" % _NUMW, lambda m: "%dx" % NUM_WORDS[m.group(1)], s)
    s = re.sub(r"\b(%s)\b" % _NUMW, lambda m: str(NUM_WORDS[m.group(1)]), s)
    s = re.sub(r"\$\s*(?=\d)", "", s)
    s = re.sub(r"(\d)\s*fold\b", r"\1x", s)
    s = re.sub(r"(\d)\s*(?:billion|bn)\b", r"\1b", s)
    s = re.sub(r"(\d)\s*(?:million|mn)\b", r"\1m", s)
    s = re.sub(r"(\d)\s*(?:trillion|tn)\b", r"\1t", s)
    s = re.sub(r"(\d)\s*(?:gigabytes?|gb)\b", r"\1gb", s)
    s = re.sub(r"(\d)\s*(?:terabytes?|tb)\b", r"\1tb", s)
    s = re.sub(r"(\d)\s*(?:times|x)\b", r"\1x", s)
    s = re.sub(r"(\d)\s*(?:%|percent\b|per cent\b|pct\b)", r"\1pct", s)
    s = re.sub(r"(\d)\s*([bmkt])\b", r"\1\2", s)
    return re.sub(r"\s+", " ", s).strip()


def _date_canon(m):
    mon = _MONTHS[m.group(1)]
    if m.group(4):
        return "%s %s" % (mon, m.group(4))
    return "%s %s%s" % (mon, int(m.group(2)), (" " + m.group(3)) if m.group(3) else "")


def fold(s):
    """Letters and digits only, one spacing: how an article sentence is matched to the article quote of a finding."""
    return re.sub(r"[^a-z0-9]+", " ", norm(s)).strip()


def visible(md_text):
    """The words a reader sees: images dropped, a markdown link reduced to its text."""
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", md_text)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- facts

class Fact:
    """One checkable thing a sentence says: kind figure | date | quote | name | date_any (linked sources only)."""

    def __init__(self, kind, term, pattern, weak=False):
        self.kind, self.term, self.weak = kind, term, weak
        self.w = {"quote": 3, "date": 3, "date_any": 1, "figure": 3, "name": 1, "lex": 2, "contrast": 2}[kind]
        self.rx = re.compile(pattern)

    def hits(self, normed):
        return bool(self.rx.search(normed))


def _fig_pattern(t):
    return r"(?<![\w.])%s(?![\w])" % re.escape(t)


def _name_pattern(t):
    return r"(?<![\w])%s(?![\w])" % re.escape(t)


def _date_pattern(mon, day, year):
    return r"\b%s" % mon + ((" %d" % int(day)) if day else r"(?: \d{1,2})?") + ((" %s\\b" % year) if year else "")


def extract_facts(text, linked=False):
    """Facts of one sentence (visible text, markdown already reduced to words). Priority order: quotes, dates, figures, names."""
    out, seen = [], set()

    def add(f):
        key = (f.kind, f.term)
        if key not in seen:
            seen.add(key)
            out.append(f)

    for m in re.finditer(r"[\"\u201c]([^\"\u201d]{4,200})[\"\u201d]", text):
        t = norm(m.group(1)).strip(" .,;:")
        if len(t) >= 4:
            add(Fact("quote", t, _name_pattern(t)))
    low = norm(text)
    for m in _DATE_RE.finditer(text.lower().replace("\u2019", "'")):
        mon = _MONTHS[m.group(1)]
        day, year = m.group(2), m.group(3) or m.group(4)
        add(Fact("date", " ".join(x for x in (mon, day, year) if x), _date_pattern(mon, day, year)))
    if linked and _DATE_CUE.search(text):
        add(Fact("date_any", "any full date", _FULL_DATE_RE.pattern))
    for m in re.finditer(r"(?<![\w.])\d+(?:\.\d+)?(?:b|m|t|gb|tb|x|pct|k)?(?![\w])", low):
        t = m.group(0)
        digits = re.sub(r"\D", "", t)
        has_unit = not t.replace(".", "").isdigit()
        if not has_unit and re.fullmatch(r"(19|20)\d\d", t):
            continue  # a bare year is only a date part
        if not has_unit and len(digits) < 2 and "." not in t:
            continue  # a bare one-digit count proves nothing
        add(Fact("figure", t, _fig_pattern(t), weak=not has_unit and len(digits) < 3 and "." not in t))
    tok = r"(?:[a-z](?=[A-Z]))?[A-Z][A-Za-z0-9]*(?:[-][A-Z0-9][A-Za-z0-9]*)*"
    for m in re.finditer(r"(?<![A-Za-z0-9])%s(?:[ ]+%s)*" % (tok, tok), text):
        phrase = re.sub(r"(?:'s|\u2019s)$", "", m.group(0))
        words = phrase.split()
        first = m.start() == 0 or not text[:m.start()].strip(" \"'([\u201c")
        if len(words) == 1 and first and (words[0].lower() in STOP_INITIAL or not re.search(r"[A-Z0-9]", words[0][1:])):
            continue
        if len(words) > 1 and first and words[0].lower() in STOP_INITIAL:
            words = words[1:]
            phrase = " ".join(words)
        if words and words[0].lower() in {"the", "a", "an"} and len(words) > 1:
            phrase = " ".join(words[1:])
        t = norm(phrase)
        if len(t) < 3 or t in STOP_INITIAL or _DATE_RE.fullmatch(t):
            continue
        if t.split()[0] in _MONTHS and len(t.split()) <= 2 and t.split()[0] != "may":
            continue
        add(Fact("name", t, _name_pattern(t), weak=True))
    order = {"quote": 0, "date": 1, "date_any": 2, "figure": 3, "lex": 4, "name": 5}
    out.sort(key=lambda f: order[f.kind])
    return out


CLAUSE_SPLIT_FACTS = 6  # a sentence with more facts than this is looked up clause by clause
_CLAUSE_RE = re.compile(r",?\s+(?:while|whereas|but|though|although)\s+|;\s+")
_VIDEO_CUE = re.compile(r"\b(video|youtube|thesis|transcript|presenter|narrator)\b", re.I)
_STOPWORDS = set("""about above after again also another because been before being between both could does done down each even ever from
have having here into just like made make many more most much must only other over same should since some such than that their them then
there these they this those through under until upon very were what when where which while will with without would your""".split())


def _content_words(normed):
    return [w for w in re.findall(r"[a-z0-9']+", normed) if len(w) >= 4 and w not in _STOPWORDS]


def lex_facts(normed_sentence, units):
    """For a sentence that points at the video: word pairs of the sentence that are rare in the video text (transcript, metadata),
    so a claim without a figure or a name ("five-phase", "single biggest risk") still finds its line."""
    video = [u["norm"] for u in units if u["cls"] == VIDEO]
    words = _content_words(normed_sentence)
    out, seen = [], set()
    for a, b in zip(words, words[1:]):
        t = "%s %s" % (a, b)
        if t in seen:
            continue
        seen.add(t)
        n = sum(1 for v in video if t in v)
        if 1 <= n <= 4:
            out.append(Fact("lex", t, _name_pattern(t)))
        if len(out) >= 6:
            break
    return out


# ---------------------------------------------------------------- corpus

class EvidenceInputError(ValueError):
    """A file the lookup must read (transcript, metadata, ledger) is a symlink or resolves outside the package: refused, never read."""


def _read(path, pkg=None):
    """Bytes of a file, None when it does not exist. With `pkg`, the file must be a regular file whose real path (and the real path of
    every directory above it inside the package) stays inside the package: a symlink is refused (EvidenceInputError), like a snapshot."""
    if pkg is not None:
        root = os.path.realpath(pkg)
        rel = os.path.relpath(path, pkg)
        cur = pkg
        for part in rel.split(os.sep):
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                raise EvidenceInputError("%s is a symlink; the evidence lookup does not read it" % rel)
        real = os.path.realpath(path)
        if os.path.exists(path) and not (real == root or real.startswith(root + os.sep)):
            raise EvidenceInputError("%s resolves outside the package; the evidence lookup does not read it" % rel)
        if os.path.exists(path) and not os.path.isfile(path):
            raise EvidenceInputError("%s is not a regular file" % rel)
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _pieces(text):
    """A line cut into sentence-sized pieces, each at most CHUNK_CHARS, so a match is a sentence, not a paragraph."""
    text = text.strip()
    if len(text) <= CHUNK_CHARS:
        return [text] if text else []
    out = []
    for part in re.split(r"(?<=[.!?;])\s+(?=[A-Z0-9\"\u201c(\[])", text):
        while len(part) > CHUNK_CHARS:
            cut = part.rfind(" ", 0, CHUNK_CHARS)
            cut = cut if cut > CHUNK_CHARS // 2 else CHUNK_CHARS
            out.append(part[:cut].strip())
            part = part[cut:].strip()
        if part:
            out.append(part)
    return out


def _neighbours(sid, lines, i):
    """The nearest non-empty line before and after line i (1-based), each bounded and with its own id: a short matching line then
    comes with enough text for a source_quote of 80 characters or 12 words (the validator's rule is not loosened)."""
    out = []
    for step in (-1, 1):
        j = i - 1 + step
        while 0 <= j < len(lines) and j != i - 1 + 3 * step and not lines[j].strip():
            j += step
        if 0 <= j < len(lines) and lines[j].strip():
            out.append({"label": "%s:%d" % (sid, j + 1), "text": lines[j].strip()[:NEIGHBOUR_CHARS]})
    return out


def _ts_strip(line):
    return re.sub(r"^\s*\[\d\d:\d\d:\d\d(?:\.\d+)?\]\s*", "", line)


def transcript_text(pkg):
    """(text, rel) of the video transcript with its timestamps taken off each line (a quote may run over a line break); ('', None) if none."""
    for rel in TRANSCRIPT_RELS:
        raw = _read(os.path.join(pkg, rel), pkg)
        if raw:
            return "\n".join(_ts_strip(l) for l in raw.decode("utf-8", "replace").split("\n")), rel
    return "", None


def _file_hash(pkg, rels):
    for rel in rels:
        try:
            raw = _read(os.path.join(pkg, rel), pkg)
        except EvidenceInputError as ex:  # the stage refuses it with this reason; the input hash only records that it was refused
            return {"file": rel, "sha256": None, "refused": str(ex)}
        if raw is not None:
            return {"file": rel, "sha256": hashlib.sha256(raw).hexdigest()}
    return {"file": None, "sha256": None}


def input_hashes(pkg):
    """The video and ledger files the lookup reads (the sources and snapshots are bound by research.gate_binding)."""
    return {"transcript": _file_hash(pkg, TRANSCRIPT_RELS), "metadata": _file_hash(pkg, METADATA_RELS), "ledger": _file_hash(pkg, (LEDGER_REL,))}


def build_corpus(pkg, sources):
    """-> list of units {label, cls, text, shown, norm, sid}. One unit per piece of a line; `shown` may carry the next line (transcript)."""
    units = []

    def add(label, cls, piece, sid=None, shown=None, ctx=None):
        units.append({"label": label, "cls": cls, "text": piece, "shown": shown if shown is not None else piece,
                      "norm": norm(piece), "sid": sid, "ctx": ctx or []})

    for s in sources:
        sid = s["id"]
        text, bad = research.snapshot_text(s, pkg)
        if bad or not text:
            continue
        slines = text.replace("\r\n", "\n").split("\n")
        for i, line in enumerate(slines, 1):
            for p in _pieces(line):
                add("%s:%d" % (sid, i), GATED, p, sid, ctx=_neighbours(sid, slines, i) if len(p) < SHORT_LINE else None)
        q = s.get("quote")
        if isinstance(q, str) and q.strip() and re.sub(r"\s+", " ", q).strip()[:160] not in re.sub(r"\s+", " ", text):
            for p in _pieces(q):
                add("%s:quote" % sid, GATED, p, sid)
    traw, trel = None, None
    for rel in TRANSCRIPT_RELS:
        raw = _read(os.path.join(pkg, rel), pkg)
        if raw:
            traw, trel = raw.decode("utf-8", "replace"), rel
            break
    if traw:
        lines = traw.split("\n")
        for i, line in enumerate(lines, 1):
            if not line.strip():
                continue
            nxt = _ts_strip(lines[i]) if i < len(lines) else ""
            add("transcript:%d" % i, VIDEO, _ts_strip(line), TRANSCRIPT_ID, shown=(_ts_strip(line) + " " + nxt).strip())
    for rel in METADATA_RELS:
        raw = _read(os.path.join(pkg, rel), pkg)
        if not raw:
            continue
        try:
            meta = json.loads(raw)
        except ValueError:
            break
        if isinstance(meta, dict):
            for k in sorted(meta):
                if isinstance(meta[k], str) and meta[k].strip():
                    for i, line in enumerate(meta[k].replace("\r\n", "\n").split("\n"), 1):
                        for p in _pieces(line):
                            add("metadata.%s:%d" % (k, i), VIDEO, p, TRANSCRIPT_ID)
        break
    raw = _read(os.path.join(pkg, LEDGER_REL), pkg)
    if raw:
        for i, line in enumerate(raw.decode("utf-8", "replace").split("\n"), 1):
            for p in _pieces(line):
                add("ledger:%d" % i, LEDGER, p)
    return units


# ---------------------------------------------------------------- sentences

def _url_key(u):
    return re.sub(r"^https?://(www\.)?", "", str(u or "").strip().split("#")[0]).rstrip("/").lower()


def article_sentences(md):
    """-> [(sentence markdown, visible text, [urls], article line number)] for every body sentence (headings, the image line and blank
    lines are not claims)."""
    out = []
    for lineno, raw in enumerate(md.replace("\r\n", "\n").split("\n"), 1):
        line = raw.strip()
        if not line or line.startswith("#") or re.match(r"^!\[", line) or re.match(r"^\*[^*].*\*$", line):
            continue
        line = re.sub(r"^[-*]\s+|^\d+\.\s+", "", line)
        for sent in re.split(r"(?<=[.!?])\s+(?=[A-Z\"\u201c(\[*])", line):
            vis = visible(sent)
            if len(vis) >= MIN_SENTENCE_CHARS:
                out.append((sent, vis, re.findall(r"\]\((https?://[^)\s]+)\)", sent), lineno))
    return out


# ---------------------------------------------------------------- lookup

CLS_RANK = {GATED: 0, VIDEO: 1, LEDGER: 2}


_UNIT_FIG = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(gb|tb|pct|b|m|t|x)(?![\w])")


def _contrast_fact(facts, hits, units):
    """A line about the same name and the same unit with another number (the sentence says 128GB, a line about the same chip says
    64GB). -> (Fact, [unit index]) or None. Shown as a warning in the table; never counted as support."""
    names = {i for i, f in enumerate(facts) if f.kind == "name"}
    want = {}
    for f in facts:
        m = _UNIT_FIG.fullmatch(f.term) if f.kind == "figure" else None
        if m and m.group(2) in ("gb", "tb", "pct", "b", "m"):
            want.setdefault(m.group(2), set()).add(m.group(1))
    if not want or not names:
        return None
    out = []
    for ui, fis in hits.items():
        if not names & set(fis):
            continue
        for unit, vals in want.items():
            got = {m.group(1) for m in _UNIT_FIG.finditer(units[ui]["norm"]) if m.group(2) == unit}
            if got and not (got & vals):
                out.append(ui)
                break
    if not out:
        return None
    return Fact("contrast", "another %s figure for the same name" % "/".join(sorted(want)), r"(?!)"), out


def _hits_for(facts, units, allowed_gated):
    """-> {unit index: [fact index]} for the units that match at least one fact; date_any only in the linked sources' units."""
    out = {}
    for ui, u in enumerate(units):
        for fi, f in enumerate(facts):
            if f.kind == "date_any" and (u["cls"] != GATED or u["sid"] not in allowed_gated):
                continue
            if f.hits(u["norm"]):
                out.setdefault(ui, []).append(fi)
    return out


def lookup(md, pkg, sources, units=None):
    """The evidence table for the article. -> list of entries (dicts): sentence, facts, lines (label, class, text, facts matched),
    unmatched facts, and `strong` (labels of gated_source pieces that match at least two of the sentence's facts, or all of one)."""
    units = units if units is not None else build_corpus(pkg, sources)
    by_url = {}
    for s in sources:
        for k in (s.get("url"), s.get("requested_url")):
            if k:
                by_url[_url_key(k)] = s["id"]
    entries = []
    # how common is each name / weak number over the whole corpus: a term that is in most lines tells nothing
    common = {}
    claims = []
    for sent, vis, urls, lineno in article_sentences(md):
        cite_free = visible(re.sub(r"\s*\((?:\s*\[[^\]]+\]\([^)]*\)\s*,?)+\s*\)", "", sent))  # "(9to5Mac, Fortune)": a citation, not a claim
        parts = [cite_free]
        if len(extract_facts(cite_free)) > CLAUSE_SPLIT_FACTS:
            cl = [c.strip() for c in _CLAUSE_RE.split(cite_free) if c and len(c.strip()) >= 25]
            if len(cl) >= 2:
                parts = cl
        for part in parts:
            claims.append((vis if part is cite_free else part, part, urls, lineno))
    for vis, cite_free, urls, lineno in claims:
        linked_ids = {by_url[_url_key(u)] for u in urls if _url_key(u) in by_url}
        facts = extract_facts(cite_free, linked=bool(linked_ids))
        keep = []
        for f in facts:
            if f.weak:
                if (f.kind, f.term) not in common:
                    common[(f.kind, f.term)] = sum(1 for u in units if f.hits(u["norm"]))
                if common[(f.kind, f.term)] > max(COMMON_MIN_HITS, COMMON_FRACTION * len(units)):
                    continue
                if f.kind == "name" and common[(f.kind, f.term)] <= RARE_HITS:
                    f.w = 2
            keep.append(f)
        if _VIDEO_CUE.search(vis):
            keep += lex_facts(norm(cite_free), units)
        keep.sort(key=lambda f: {"quote": 0, "date": 1, "date_any": 2, "figure": 3, "lex": 4, "name": 5}[f.kind])
        facts = keep[:MAX_FACTS_PER_SENTENCE]
        if not facts:
            continue
        hits = _hits_for(facts, units, linked_ids)
        n_support = len(facts)
        contrast = _contrast_fact(facts, hits, units)
        if contrast is not None:
            facts = facts + [contrast[0]]
            for ui in contrast[1]:
                hits.setdefault(ui, []).append(n_support)
        sent_words = set(_content_words(norm(vis)))
        scored = []
        for ui, fis in hits.items():
            u = units[ui]
            sc = sum(facts[fi].w for fi in fis) * 10 + min(9, len(sent_words & set(_content_words(u["norm"])))) - CLS_RANK[u["cls"]] * 12
            scored.append((-sc, CLS_RANK[u["cls"]], ui, tuple(fis)))
        scored.sort()
        seen_text, uniq = set(), []
        for t in scored:  # the same words at another line (a page repeated in a snapshot) are shown once
            key = (units[t[2]]["cls"], units[t[2]]["norm"])
            if key not in seen_text:
                seen_text.add(key)
                uniq.append(t)
        # a line that only repeats one common name tells nothing: it needs a figure, date or quote, two facts, or a rare name
        hard_hit = any(facts[fi].kind != "name" for fis in hits.values() for fi in fis)

        def worth(t):
            fis = t[3]
            return len(fis) >= 2 or any(facts[fi].kind != "name" or (facts[fi].w >= 2 and not hard_hit) for fi in fis)
        suppressed = bool(uniq) and not any(worth(t) for t in uniq)
        scored = [t for t in uniq if worth(t)]
        chosen, covered = [], set()
        gated_first = [t for t in scored if units[t[2]]["cls"] == GATED][:1]
        for t in gated_first:
            chosen.append(t)
            covered |= set(t[3])
        def ledger_full(t):  # the writer's own notes are shown once per sentence at most
            return units[t[2]]["cls"] == LEDGER and any(units[c[2]]["cls"] == LEDGER for c in chosen)

        for fi in range(len(facts)):  # the best line of every fact not shown yet
            if len(chosen) >= MAX_LINES_PER_SENTENCE:
                break
            if fi in covered:
                continue
            best = [t for t in scored if fi in t[3] and t not in chosen and not ledger_full(t)][:1]
            for t in best:
                chosen.append(t)
                covered |= set(t[3])
        for t in scored:  # fill the rest by score
            if len(chosen) >= MAX_LINES_PER_SENTENCE:
                break
            if t not in chosen and not ledger_full(t):
                chosen.append(t)
        seen_label, kept = set(), []
        for t in chosen:
            if units[t[2]]["label"] not in seen_label:
                seen_label.add(units[t[2]]["label"])
                kept.append(t)
        chosen = kept
        chosen.sort(key=lambda t: (t[1], t[0], t[2]))
        need = min(2, len(facts))
        strong, matched_any = [], set()
        for ui, fis in hits.items():
            fis = [fi for fi in fis if fi < n_support]  # a line with another figure is a warning, never support
            matched_any |= set(fis)
            if units[ui]["cls"] == GATED and fis and len(fis) >= need:
                strong.append({"label": units[ui]["label"], "facts": [facts[fi].term for fi in fis], "text": units[ui]["shown"][:CHUNK_CHARS + 120]})
        if suppressed and not hits_kept_any(scored):
            continue
        entries.append({
            "line": lineno, "sentence": vis[:SENTENCE_CHARS], "_full": vis, "facts": [{"kind": f.kind, "term": f.term} for f in facts], "_facts": facts,
            "lines": [{"label": units[t[2]]["label"], "class": units[t[2]]["cls"], "text": units[t[2]]["shown"][:CHUNK_CHARS + 120],
                       "context": units[t[2]]["ctx"], "facts": [facts[fi].term for fi in t[3]]} for t in chosen],
            "unmatched": [facts[fi].term for fi in range(n_support) if fi not in matched_any and facts[fi].kind != "date_any"],
            "common_only": suppressed, "strong_gated": strong[:6]})
    return entries


def hits_kept_any(scored):
    return bool(scored)


def public(entries):
    return [{k: v for k, v in e.items() if not k.startswith("_")} for e in entries]


def render(entries, limit=TABLE_CHARS):
    """The evidence table as prompt text, one block per sentence, bounded by `limit` characters. Sets entry["shown"] on every
    entry: an entry that does not fit is dropped whole (never cut) and named at the end by its article line number, so what the
    stored record says was shown is what the reviewer saw."""
    blocks, used = [], 0
    out_of_room = False
    footer = 160 + 6 * 60  # room for the line of dropped entries at the end, so the whole table stays within `limit`
    limit = max(0, limit - footer)
    for i, e in enumerate(entries, 1):
        head = 'E%d | line %d | %s | facts: %s' % (i, e.get("line", 0), research.prompt_safe(e["sentence"], SENTENCE_CHARS),
                                                  ", ".join(research.prompt_safe(f["term"], 40) for f in e["facts"][:8]))
        rows = []
        for l in e["lines"]:
            rows.append('    %s [%s] "%s"' % (l["label"], l["class"], research.prompt_safe(l["text"], CHUNK_CHARS + 120)))
            for c in l.get("context", []):
                rows.append('        %s "%s"' % (c["label"], research.prompt_safe(c["text"], NEIGHBOUR_CHARS)))
        if not e["lines"]:
            rows = ["    only lines that repeat a common name, none shown" if e.get("common_only") else "    NO MATCH in any source, transcript or ledger"]
        elif e["unmatched"]:
            rows.append("    no match for: " + ", ".join(research.prompt_safe(t, 40) for t in e["unmatched"][:6]))
        block = "\n".join([head] + rows)
        if out_of_room or used + len(block) + 1 > limit:
            out_of_room = True
            e["shown"] = False
            continue
        e["shown"] = True
        blocks.append(block)
        used += len(block) + 1
    hidden = [e for e in entries if not e["shown"]]
    if hidden:
        blocks.append("(%d further sentences with checkable facts are not shown, at article lines %s; not shown does not mean unsupported: "
                      "look them up in the excerpts)" % (len(hidden), ", ".join(str(e.get("line", 0)) for e in hidden[:60]) + (", ..." if len(hidden) > 60 else "")))
    return "\n".join(blocks) if blocks else "(the article has no sentence with a figure, date, name or quotation)"


# ---------------------------------------------------------------- contradiction check
# Wording never decides. A finding that is not `supported` on a sentence for which the table shows gated_source lines must name at
# least one of the line ids the table shows for that sentence (in its note or in `evidence_lines`); one that names none is sent back
# once, with the lines, and fails the stage only if it still names none.

def _entries_for(quote, entries):
    q = fold(visible(quote or ""))
    if len(q) < 20:
        return []
    out = []
    for e in entries:
        s = fold(e["_full"])
        if s and (q in s or s in q):
            out.append(e)
    return out


def entry_ids(e):
    """Every line id the table shows for an entry (the lines, their neighbours) plus its strong gated lines."""
    ids = set()
    for l in e["lines"]:
        ids.add(l["label"])
        ids.update(c["label"] for c in l.get("context", []))
    ids.update(st["label"] for st in e.get("strong_gated", []))
    return ids


def references(finding, ids):
    """The ids (of `ids`) that a finding names in its note or its evidence_lines: `S28:25`, or `S28 line 25`."""
    text = " ".join([str(finding.get("note") or "")] + [str(x) for x in (finding.get("evidence_lines") or []) if isinstance(x, str)])
    got = set()
    for i in ids:
        m = re.fullmatch(r"([A-Za-z0-9]+):(\d+)", i)
        pats = [re.escape(i)] + ([r"%s\s*(?:line|l\.?|ln)\s*#?%s" % (re.escape(m.group(1)), m.group(2))] if m else [])
        if any(re.search(r"(?<![\w:])(?:%s)(?!\d)" % p, text, re.I) for p in pats):
            got.add(i)
    return got


def triggered(finding, entries):
    """-> [entries] of the finding's sentence for which the table shows gated lines, when the finding says unsupported or not_checkable.
    A partly_supported finding that cites a source is not a claim of absence."""
    if finding.get("verdict") not in ("unsupported", "not_checkable"):
        return []
    return [e for e in _entries_for(finding.get("article_quote"), entries) if e.get("shown", True) and e.get("strong_gated")]


def conflicts(findings, entries):
    """Findings that are not `supported`, on a sentence with gated_source lines in the table, and that name none of the line ids the
    table shows for it. -> [{finding: 1-based index, sentence, lines: [(label, text)], ids}]."""
    out = []
    for i, f in enumerate(findings, 1):
        es = triggered(f, entries)
        if not es:
            continue
        ids = set().union(*[entry_ids(e) for e in es])
        if references(f, ids):
            continue
        lines, seen = [], set()
        for e in es:
            for st in e["strong_gated"]:
                if st["label"] not in seen:
                    seen.add(st["label"])
                    lines.append((st["label"], st["text"]))
        out.append({"finding": i, "sentence": es[0]["sentence"], "lines": lines[:4], "ids": sorted(ids), "fulls": [e["_full"] for e in es]})
    return out


def audit(findings, entries, flagged_sentences):
    """Per finding, for the stored record: no_conflict | kept_with_reference | conflict_repaired. `flagged_sentences` are the sentences
    (entry["_full"]) a first reply was sent back for."""
    out = []
    for i, f in enumerate(findings, 1):
        es = _entries_for(f.get("article_quote"), entries)
        was_flagged = any(e["_full"] in flagged_sentences for e in es)
        if triggered(f, entries):
            out.append("kept_with_reference")
        elif was_flagged:
            out.append("conflict_repaired")  # sent back, and the finding is no longer a not-supported one on that sentence
        else:
            out.append("no_conflict")
    return out


def conflict_text(c):
    """One plain block for the repair prompt: the finding, its sentence, the gated lines with their ids."""
    rows = "; ".join('%s "%s"' % (l, t[:240]) for l, t in c["lines"])
    return ('finding %d (article sentence "%s") is not supported, and names none of the lines the table shows for that sentence: %s'
            % (c["finding"], c["sentence"][:160], rows))


# ---------------------------------------------------------------- video attribution (a TRANSCRIPT citation)

VIDEO_ATTRIBUTION = re.compile(r"\b(video|youtube|youtuber|transcript|presenter|narrator|vlogger|channel|host|creator|thesis|speaker|clip|talk|"
                               r"episode|interview|podcast|video essay)\b|youtube\.com/|youtu\.be/", re.I)
# He says / she argues / they claim ...: a pronoun attribution counts only when the sentence before it carries a noun attribution
# or a metadata name, which already passes the sentence pair; the form is listed so the rule is explicit and testable.
PRONOUN_SPEECH = re.compile(r"\b(he|she|they|it)\s+(says|said|argues|argued|claims|claimed|asserts|asserted|contends|suggests|notes)\b", re.I)


def video_meta_names(pkg):
    """Channel, uploader, author and title strings of the video (metadata.json), at least 4 characters."""
    out = []
    for rel in METADATA_RELS:
        raw = _read(os.path.join(pkg, rel), pkg)
        if not raw:
            continue
        try:
            meta = json.loads(raw)
        except ValueError:
            break
        if isinstance(meta, dict):
            for k in ("channel", "uploader", "author", "creator", "channel_name", "title"):
                v = meta.get(k)
                if isinstance(v, str) and len(v.strip()) >= 4:
                    out.append(v.strip())
        break
    return out


def attribution_context(md, quote):
    """-> (cited sentences, the sentence directly before them in the same article line or ''): the sentences of the article line whose
    visible words overlap the quote. Attribution often sits one sentence earlier; two sentences back does not count."""
    q = fold(visible(quote or ""))
    if not q:
        return [], ""
    for line in md.replace("\r\n", "\n").split("\n"):
        sents = [x for x in re.split(r"(?<=[.!?])\s+(?=[A-Z\"\u201c(\[*])", line.strip()) if x.strip()]
        if line.lstrip().startswith("#"):
            continue
        hit = [k for k, x in enumerate(sents) if q in fold(visible(x)) or (len(fold(visible(x))) >= 20 and fold(visible(x)) in q)]
        if not hit:
            continue
        return [sents[k] for k in hit], (sents[hit[0] - 1] if hit[0] > 0 else "")
    return [], ""


def video_attributed(context, names):
    """True when the cited sentence or the one directly before it names the video: a word from the fixed list (video, YouTube, thesis,
    speaker, clip, talk, episode, interview, presenter, host...), a link to the video, or the channel, author or title from metadata.json.
    Pronoun speech ("he says") passes only on top of such a noun or name in the previous sentence."""
    cited, prev = context

    def noun(text):
        if not text:
            return False
        if VIDEO_ATTRIBUTION.search(re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)):
            return True
        f = fold(visible(text))
        return any(fold(n) and fold(n) in f for n in names)
    if any(noun(c) for c in cited) or noun(prev):
        return True
    return False
