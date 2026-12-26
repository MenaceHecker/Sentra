"""Citation integrity (docs/benchmark-method.md section 4), judged only from what the model was really sent.

Delivered evidence is read out of the captured request context of every counted model call: the tool
messages that carry an evidence block. The stored hypothesis citation links (which list everything collected)
and the raw tool outputs (which the model may never have seen) are not delivery proof and never resolve a
reference. A reference the rules cannot classify, or one that is ambiguous, goes to human review.

No I/O and nothing from the runtime is imported here.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

Kind = str  # log | metric | deploy | runbook

# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------

STAMP_RE = re.compile(
    r"(?:(\d{4})-(\d{2})-(\d{2})[T ])?(?<![\d:])(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\s?(Z|[+-]\d{2}:?\d{2})?(?![\d:])"
)
HM_RE = re.compile(r"(?<![\d:])(\d{2}):(\d{2})(?::(\d{2}))?(?![\d:])")


@dataclass(frozen=True)
class Stamp:
    date: str | None
    hms: tuple[int, int, int]
    frac: str  # fractional digits without trailing zeros
    tz: int | None  # minutes east of UTC

    def seconds(self) -> int:
        return self.hms[0] * 3600 + self.hms[1] * 60 + self.hms[2]

    def instant(self) -> datetime | None:
        if self.date is None or self.tz is None:
            return None
        year, month, day = (int(p) for p in self.date.split("-"))
        try:
            base = datetime(year, month, day, *self.hms, tzinfo=UTC)
        except ValueError:
            return None
        return base - timedelta(minutes=self.tz)


def _tz(text: str | None) -> int | None:
    if not text:
        return None
    if text == "Z":
        return 0
    sign = -1 if text[0] == "-" else 1
    digits = text[1:].replace(":", "")
    return sign * (int(digits[:2]) * 60 + int(digits[2:]))


def parse_stamp(match: re.Match[str]) -> Stamp | None:
    year, month, day, h, m, s, frac, tz = match.groups()
    if int(h) > 23 or int(m) > 59 or int(s) > 59:
        return None
    date = f"{year}-{month}-{day}" if year else None
    return Stamp(date, (int(h), int(m), int(s)), (frac or "").rstrip("0"), _tz(tz))


def find_stamps(text: str) -> list[tuple[Stamp, tuple[int, int]]]:
    found = []
    for match in STAMP_RE.finditer(text):
        stamp = parse_stamp(match)
        if stamp is not None:
            found.append((stamp, match.span()))
    return found


def stamp_matches(ref: Stamp, delivered: Stamp) -> bool:
    """Exact on every field the reference gives; a reference that gives less is matched on less."""
    a, b = ref.instant(), delivered.instant()
    if a is not None and b is not None:
        return a == b and (not ref.frac or ref.frac == delivered.frac)
    if ref.hms != delivered.hms:
        return False
    if ref.date is not None and delivered.date is not None and ref.date != delivered.date:
        return False
    if ref.date is not None and delivered.date is None:
        return False
    if ref.frac and ref.frac != delivered.frac:
        return False
    return not (ref.tz is not None and delivered.tz is not None and ref.tz != delivered.tz)


# ---------------------------------------------------------------------------
# Delivered evidence blocks
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    return " ".join(text.casefold().split())


@dataclass
class Block:
    block_id: str
    kind: Kind
    text: str
    # log: entries; deploy: entries; metric: name, window, numbers; runbook: title, start, end
    entries: list[tuple[Stamp | None, str]] = field(default_factory=list)  # (stamp, normalised message/line)
    shas: list[str] = field(default_factory=list)
    metric: str | None = None
    window: tuple[Stamp, Stamp] | None = None
    numbers: list[str] = field(default_factory=list)
    title: str | None = None
    start: int | None = None
    end: int | None = None

    def view(self) -> dict[str, Any]:
        return {"block_id": self.block_id, "kind": self.kind, "text": self.text}


LOG_LINE = re.compile(r"^\s*\[([^\]]*)\]\s*(.*)$")
DEPLOY_LINE = re.compile(r"^\s*sha=(\S*)\s+at=(\S*)(.*)$")
NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _first_stamp(text: str) -> Stamp | None:
    found = find_stamps(text)
    return found[0][0] if found else None


def _headers(lines: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in lines:
        if line.strip() == "DATA:":
            break
        key, sep, value = line.partition(":")
        if sep and key.isupper():
            out.setdefault(key.strip(), value.strip())
    return out


MAX_LINE_DIGITS = 9
TOO_LARGE_LINE = 10**MAX_LINE_DIGITS  # past the end of any real document


def _line_number(digits: str) -> int:
    """A line number as matched in text. int() raises on thousands of digits, so long ones are capped."""
    significant = digits.lstrip("0")
    return TOO_LARGE_LINE if len(significant) > MAX_LINE_DIGITS else int(significant or "0")


def parse_block(text: str, block_id: str) -> list[Block]:
    """The evidence blocks in one tool message (a runbook message holds one block per document section)."""
    lines = text.split("\n")
    head = _headers(lines)
    kind = head.get("TYPE", "")
    if kind == "log":
        entries = []
        for line in lines[lines.index("DATA:") + 1 :] if "DATA:" in lines else []:
            m = LOG_LINE.match(line)
            if m:
                entries.append((_first_stamp(m.group(1)), _norm(m.group(2))))
        return [Block(block_id, "log", text, entries=entries)]
    if kind == "metric":
        window = None
        raw = head.get("WINDOW", "")
        if " to " in raw:
            left, _, right = raw.partition(" to ")
            a, b = _first_stamp(left), _first_stamp(right)
            window = (a, b) if a and b else None
        numbers = NUMBER.findall(head.get("MIN", "")) + [
            n
            for line in lines[lines.index("DATA:") + 1 :]
            if "DATA:" in lines
            for n in NUMBER.findall(line.rpartition(": ")[2])
        ]
        return [Block(block_id, "metric", text, metric=head.get("METRIC"), window=window, numbers=numbers)]
    if kind == "deploy":
        shas, entries = [], []
        for line in lines[lines.index("DATA:") + 1 :] if "DATA:" in lines else []:
            m = DEPLOY_LINE.match(line)
            if m:
                shas.append(m.group(1).casefold())
                entries.append((_first_stamp(m.group(2)), _norm(m.group(3))))
        return [Block(block_id, "deploy", text, entries=entries, shas=shas)]
    if kind == "runbook":
        blocks, current = [], None
        for line in lines:
            m = re.match(r"^\s*DOCUMENT:\s*(.*?)\s+LINES:\s*(\d+)-(\d+)\s*$", line)
            if m:
                if current:
                    blocks.append(current)
                current = Block(f"{block_id}.{len(blocks)}", "runbook", line, title=_norm(m.group(1)))
                start, end = _line_number(m.group(2)), _line_number(m.group(3))
                # A capped end would put every cited line in range, so such a section has no line range at all.
                if max(start, end) < TOO_LARGE_LINE:
                    current.start, current.end = start, end
            elif current is not None:
                current.text += "\n" + line
        if current:
            blocks.append(current)
        return blocks
    return []  # service status and anything else is not an evidence kind a reference can cite


@dataclass
class Delivery:
    blocks: list[Block]
    counted_calls: int
    calls_with_context: int

    @property
    def verifiable(self) -> bool:
        """Every counted call has its captured context, so what was delivered can be read from it."""
        return self.counted_calls > 0 and self.calls_with_context == self.counted_calls


def delivered_blocks(model_calls: list[dict[str, Any]]) -> Delivery:
    seen: set[tuple[str, str]] = set()
    blocks: list[Block] = []
    counted = with_context = 0
    for call in model_calls:
        if call.get("counted") is not True:
            continue
        counted += 1
        context = call.get("context_sent")
        messages = context.get("messages") if isinstance(context, dict) else None
        if not isinstance(messages, list):
            continue
        with_context += 1
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "tool":
                continue
            content = message.get("content")
            key = (str(message.get("tool_call_id")), content if isinstance(content, str) else "")
            if not isinstance(content, str) or not content.startswith("TYPE:") or key in seen:
                continue
            seen.add(key)
            blocks += parse_block(content, f"b{len(seen)}")
    return Delivery(blocks, counted, with_context)


# ---------------------------------------------------------------------------
# References
# ---------------------------------------------------------------------------


@dataclass
class Ref:
    kind: Kind
    text: str
    sentence: str
    fields: dict[str, Any]

    @property
    def ref_id(self) -> str:
        canon = json.dumps([self.kind, _canon(self.fields)], sort_keys=True, default=str)
        return f"{self.kind}-{hashlib.sha256(canon.encode()).hexdigest()[:10]}"


def _canon(fields: dict[str, Any]) -> Any:
    return {k: (v.__dict__ if isinstance(v, Stamp) else v) for k, v in fields.items()}


@dataclass
class Unclassified:
    sentence: str
    reason: str

    @property
    def ref_id(self) -> str:
        return "unclassified-" + hashlib.sha256((self.reason + self.sentence).encode()).hexdigest()[:10]


def stamp_text(stamp: Stamp) -> str:
    """A timestamp written out in full, so two different stamps never read the same in the audit ledger."""
    h, m, sec = stamp.hms
    out = f"{h:02d}:{m:02d}:{sec:02d}"
    if stamp.frac:
        out += "." + stamp.frac
    if stamp.date:
        out = f"{stamp.date}T{out}"
    if stamp.tz is not None:
        hours, minutes = divmod(abs(stamp.tz), 60)
        out += f"{'+' if stamp.tz >= 0 else '-'}{hours:02d}:{minutes:02d}"
    return out


def ledger_fields(ref: Ref) -> dict[str, Any]:
    """A reference's fields in the form the audit ledger stores (evaluator/score_audit.py). Only the shape
    changes: nothing is added, guessed or resolved here."""
    f = ref.fields
    if ref.kind == "log":
        stamp = f.get("stamp")
        return {"timestamp": stamp_text(stamp) if isinstance(stamp, Stamp) else None, "message": f.get("message")}
    if ref.kind == "metric":
        window = f.get("window")
        return {
            "metric": f.get("metric"),
            "window": list(window) if window else None,
            "value": "; ".join(f.get("values") or []) or None,
        }
    if ref.kind == "deploy":
        return {"sha": f.get("sha"), "version": f.get("version")}
    lines = f.get("lines")
    return {"title": f.get("title"), "lines": list(lines) if lines else None}


UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
HEX = re.compile(r"(?<![\w-])(?:sha[=: ]\s*)?([0-9a-f]{7,40})(?![\w-])", re.IGNORECASE)
VERSION = re.compile(
    r"(?<![\w.])v?(\d+(?:\.\d+){2,}(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)(?!\w|\.\d)"
)
QUOTED = re.compile(r"[“\"‘`]([^”\"’`]{1,200})[”\"’`]|(?<![A-Za-z])'([^']{1,200})'(?![A-Za-z])")
LINES = re.compile(r"\bl(?:ines?)?\s*(\d+)(?:\s*(?:-|–|—|to|through)\s*(\d+))?", re.IGNORECASE)
WINDOW = re.compile(
    r"(\d{2}:\d{2}(?::\d{2})?)\s*(?:-|–|—|to|and|through|until)\s*(\d{2}:\d{2}(?::\d{2})?)", re.IGNORECASE
)
NUMBER_WORDS = (
    r"(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
    r"seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|"
    r"billion|dozen|half|couple|few|several|many)"
)
VALUE_TOKEN = r"((?=[-+]?\.?\d|" + NUMBER_WORDS + r"\b)(?:[^\s,;()\"“”]|,(?=\d))+(?:\s*%)?)"
VALUE = re.compile(
    r"(?:value|reached|peak(?:ed)?(?:\s+(?:at|of))?|rose\s+to|spiked\s+to|climbed\s+to|was|is|=|at|of)\s*[:=]?\s*"
    + VALUE_TOKEN,
    re.IGNORECASE,
)
# Any number-like token at all. Used to notice numbers in a metric sentence that no value rule accounted for.
NUMBER_LIKE = re.compile(r"(?<![\w.])[-+]?\.?\d[\w.,:%+-]*")
# A quote holding one number-like token ("5ms", "1,000", "5 %"): the agent is giving a value, in quotes.
QUOTED_VALUE = re.compile(
    r"(?:[-+]?\.?\d|(?=" + NUMBER_WORDS + r"\b))(?:[^\s\"“”‘’'`]|,(?=\d))*(?:\s*%)?", re.IGNORECASE
)
CLOCK_TIME = re.compile(
    r"\b(?:at|until|till|since)\s+" r"(\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(?![\d:])",
    re.IGNORECASE,
)
METRIC_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?")
DEPLOY_CUE = re.compile(r"(?:deploy\w*|sha|commit|release|rollout|rolled out|version|change)\W+(?:\w+\W+){0,2}$")
TOOL_NAMES = frozenset(
    {
        "query_logs",
        "get_metrics",
        "get_recent_deploys",
        "search_runbooks",
        "get_service_status",
        "restart_service",
        "rollback_deploy",
        "post_status_update",
    }
)
SNAKE = re.compile(r"(?<![\w.-])([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?![\w.-])")
LOG_CUE = re.compile(r"\b(?:log|logs|logged|message|entry|line|error)\b", re.IGNORECASE)
CITE_CUE = re.compile(r"\b(?:log (?:line|entry)|logged at|runbook|metric window)\b", re.IGNORECASE)


_Q_OPEN, _Q_CLOSE = "[“\"‘'`]", "[”\"’'`]"
_LINES_TAIL = r"(?:\s*,?\s*(?:and\s+)?l(?:ines?)?\s*(\d+)(?:\s*(?:-|–|—|to|through)\s*(\d+))?)?"
# Each pattern matches one complete reference: its title and, when it comes with them, its line range. The title
# group is always group 1 and the optional range groups 2 and 3, so a reference keeps its own title and lines.
RUNBOOK_SPANS = [
    (
        re.compile(
            rf"runbooks?\s*(?:section|document|titled|called|named)?\s*:?\s*{_Q_OPEN}([^”\"’'`]+){_Q_CLOSE}{_LINES_TAIL}",
            re.I,
        ),
        True,
    ),
    (re.compile(rf"{_Q_OPEN}([^”\"’'`]+){_Q_CLOSE}\s+(?:runbook|document|section){_LINES_TAIL}", re.I), True),
    (
        re.compile(
            r"\brunbook\s+(?:section\s+)?([A-Za-z0-9][\w &/-]{1,60}?)\s*[,(:]?\s*"
            r"\bl(?:ines?)?\s*(\d+)(?:\s*(?:-|–|—|to|through)\s*(\d+))?",
            re.I,
        ),
        False,
    ),
    (
        re.compile(
            r"\bl(?:ines?)?\s*(\d+)(?:\s*(?:-|–|—|to|through)\s*(\d+))?\s+(?:of|in|from)\s+(?:the\s+)?"
            r"([A-Za-z0-9][\w &/-]{1,60}?)\s+runbook",
            re.I,
        ),
        False,
    ),
]


NOT_TITLES = frozenset(
    "says said states stated notes noted describes explains mentions covers lists shows recommends also has is the "
    "a an and or at".split()
)


def runbook_references(
    text: str, delivered_titles: list[str]
) -> tuple[list[dict[str, Any]], list[tuple[int, int]], bool]:
    """Every runbook reference in a sentence, each with its own title and lines. Returns the references, the spans of
    the quotes that served as titles (so they are not read as log fragments), and whether anything was
    guessed (a "runbook" mention or a line range that no complete reference accounts for)."""
    found: list[tuple[int, int, dict[str, Any]]] = []
    uncertain = False
    for number, (pattern, quoted) in enumerate(RUNBOOK_SPANS):
        for m in pattern.finditer(text):
            if number == 3:
                title, first, last = _norm(m.group(3)), m.group(1), m.group(2)
                quote = None
            else:
                title, first, last = _norm(m.group(1)), m.group(2), m.group(3)
                quote = (m.start(1) - 1, m.end(1) + 1) if quoted else None
            if not quoted and title.split()[0] in NOT_TITLES:
                if len(title.split()) == 1:
                    continue  # "the runbook says lines 15-20": a verb, not a title
                uncertain = True  # "runbook Notes on TLS L15-20": kept as a title, but a human should look
            lines = (_line_number(first), _line_number(last or first)) if first else None
            found.append((m.start(), m.end(), {"title": title, "lines": lines, "quote": quote}))
    chosen: list[tuple[int, int, dict[str, Any]]] = []
    for item in sorted(found, key=lambda f: (f[0], -(f[1] - f[0]))):
        if not chosen or item[0] >= chosen[-1][1]:
            chosen.append(item)
    guessed = uncertain
    refs = [f[2] for f in chosen]
    covered = [(f[0], f[1]) for f in chosen]
    for m in LINES.finditer(text):
        if not any(a <= m.start() and m.end() <= b for a, b in covered):
            previous = [f for f in chosen if f[1] <= m.start()]
            title = previous[-1][2]["title"] if previous else None
            guessed = guessed or bool(previous)
            lines = (_line_number(m.group(1)), _line_number(m.group(2) or m.group(1)))
            refs.append({"title": title, "lines": lines, "quote": None})
    for m in re.finditer(r"\brunbooks?\b", text, re.I):
        if chosen and not any(a <= m.start() < b for a, b in covered):
            guessed = True
    anchored = len(chosen)
    if not chosen and not refs:
        folded = _norm(text)
        title = next(
            (
                t
                for t in sorted(delivered_titles, key=len, reverse=True)
                if len(t) >= 3 and re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)", folded)
            ),
            None,
        )
        if title:
            refs.append({"title": title, "lines": None, "quote": None})
            anchored = 1
    elif not chosen:
        anchored = 1  # a bare line range after a single "runbook" mention
    if len(re.findall(r"\brunbooks?\b", text, re.I)) > anchored:
        guessed = True  # a "runbook" mention that names nothing the scorer could pair with a title or range
    return refs, [r["quote"] for r in refs if r["quote"]], guessed


def extract_references(text: str, blocks: list[Block], sentences: list[str]) -> tuple[list[Ref], list[Unclassified]]:
    refs: dict[str, Ref] = {}
    unclassified: dict[str, Unclassified] = {}
    metric_names = {b.metric.casefold() for b in blocks if b.kind == "metric" and b.metric}
    titles = [b.title for b in blocks if b.kind == "runbook" and b.title]
    other_text = "\n".join(b.text for b in blocks if b.kind != "metric").casefold()

    def add(ref: Ref) -> None:
        refs.setdefault(ref.ref_id, ref)

    def flag(sentence: str, reason: str) -> None:
        item = Unclassified(sentence, reason)
        unclassified.setdefault(item.ref_id, item)

    for sentence in sentences:
        found_here = False
        for _uid in UUID.findall(sentence):
            flag(sentence, "an evidence id is cited; delivery cannot be shown from the captured context")
            found_here = True
        scrub = UUID.sub(" ", sentence)
        spans = find_stamps(scrub)
        stamp_spans = [s for _, s in spans]
        folded = scrub.casefold()

        # deploy: a SHA (with a digit and a letter, or marked "sha") or a version
        # A quote in a sentence about a log is a log fragment: whatever ids it contains are checked with it, not
        # again as a second deploy citation.
        def _log_fragment(m: re.Match[str], scrub: str = scrub) -> bool:
            led_in = DEPLOY_CUE.search(scrub[max(0, m.start() - 40) : m.start()].casefold())
            if led_in and LOG_CUE.search(led_in.group(0)):
                led_in = None  # 'the deploy log says "..."' attributes the quote to a log
            return len((m.group(1) or m.group(2)).split()) >= 3 or not led_in

        deploy_scrub = (
            QUOTED.sub(lambda m: " " * len(m.group(0)) if _log_fragment(m) else m.group(0), scrub)
            if LOG_CUE.search(scrub)
            else scrub
        )
        shas = []
        for m in HEX.finditer(deploy_scrub):
            token = m.group(1)
            marked = m.group(0).casefold().startswith("sha")
            lead = deploy_scrub[max(0, m.start() - 40) : m.start()].casefold()
            cued = bool(DEPLOY_CUE.search(lead))
            if marked or cued or (re.search(r"\d", token) and re.search(r"[a-f]", token.casefold())):
                if not any(s <= m.start(1) < e for s, e in stamp_spans):
                    shas.append(token.casefold())
        for sha in dict.fromkeys(shas):
            add(Ref("deploy", sha, sentence, {"sha": sha}))
            found_here = True
        deploy_sentence = bool(shas) or bool(re.search(r"\b(?:deploy\w*|release|version)\b", folded))
        deploy_ids = {x.removeprefix("v") for x in shas} | {
            m.group(1).casefold() for m in VERSION.finditer(deploy_scrub)
        }  # a quote that is only a deploy id already cited as one is not also a log message
        version_spans: list[tuple[int, int]] = []
        for m in VERSION.finditer(deploy_scrub):
            if re.search(r"\b(?:version|release|deploy\w*|v\d)", folded):
                add(Ref("deploy", m.group(0), sentence, {"version": m.group(1)}))
                version_spans.append(m.span())
                found_here = True

        # runbook: each complete reference (title with its own lines) on its own; anything that no complete
        # reference accounts for is guessed at and goes to review.
        # Quoted text that talks about runbooks or lines is a quoted message (checked as a log fragment), not a
        # runbook citation, so it is blanked out here; a quoted title never contains those words.
        rb_text = QUOTED.sub(
            lambda m: " " * len(m.group(0))
            if re.search(r"\brunbooks?\b|\bl(?:ines?)?\s*\d", m.group(0), re.IGNORECASE)
            else m.group(0),
            scrub,
        )
        runbook_cue = bool(re.search(r"\b(?:runbook|document|section)\b", rb_text, re.IGNORECASE))
        title_quotes: list[tuple[int, int]] = []
        line_matches = list(LINES.finditer(rb_text))
        if runbook_cue or line_matches:
            rb_refs, title_quotes, guessed = runbook_references(rb_text, titles)
            if not runbook_cue and not any(r["title"] for r in rb_refs):
                rb_refs = []
            if rb_refs and runbook_cue:
                for ref in rb_refs:
                    add(
                        Ref(
                            "runbook",
                            ref["title"] or "runbook lines",
                            sentence,
                            {"title": ref["title"], "lines": ref["lines"]},
                        )
                    )
                if guessed:
                    flag(sentence, "a runbook mention or line range could not be tied to a complete reference")
                found_here = True
            elif not runbook_cue and line_matches:
                flag(sentence, "line numbers are cited without naming a runbook")
                found_here = True
            elif runbook_cue and not rb_refs and line_matches:
                lines = [(_line_number(m.group(1)), _line_number(m.group(2) or m.group(1))) for m in line_matches]
                for rng in lines:
                    add(Ref("runbook", "runbook lines", sentence, {"title": None, "lines": rng}))
                found_here = True

        # metric: a known or "metric"-adjacent name with a window or a value
        names = [n for n in metric_names if re.search(r"(?<![\w])" + re.escape(n) + r"(?![\w])", folded)]
        # Names a metric block was delivered under, plus any snake_case identifier (which is how metrics are
        # named), so a made-up metric is still extracted and then fails to resolve. Tool names are not metrics.
        # A snake_case token is a metric candidate only if it is not part of a quoted message and does not
        # appear in a delivered log, deploy or runbook block (where it is a log field, not a metric).
        unquoted = QUOTED.sub(" ", scrub).casefold()
        # A name the sentence explicitly calls a metric ("metric X", "X metric") counts whatever else delivered.
        explicit = set(re.findall(r"\bmetric\s+([a-z][a-z0-9]*(?:_[a-z0-9]+)+)", unquoted)) | set(
            re.findall(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\s+metric\b", unquoted)
        )
        names += [
            n
            for n in SNAKE.findall(unquoted)
            if n not in TOOL_NAMES and n not in names and (n in metric_names or n in explicit or n not in other_text)
        ]
        window = WINDOW.search(scrub)

        def _attribution(position: int, scrub: str = scrub, names: list[str] = names) -> str:
            """Whether a value-like quote ("5", "999") is a metric value, a log message, or cannot be told. With no
            metric named it is a log message if the sentence is about a log and otherwise unattached. With a metric
            named it is decided on the stretch the quote sits in (after the last "and", "but", "while", comma or
            semicolon): a metric name and no log word makes it a value, a log word and no metric name makes it a
            log message. Anything else, including a stretch with neither, is unclear and goes to review, never to
            a pass."""
            before = scrub[:position].casefold()
            name_spans = [m.span() for n in names for m in re.finditer(re.escape(n), before)]
            cues = [
                c
                for c in LOG_CUE.finditer(scrub.casefold())
                if not any(a <= c.start() and c.end() <= b for a, b in name_spans)
            ]  # a log word that is part of a metric's name ("error") is the metric
            if not names:
                # No metric is named, so the number cannot be a metric value: it is a log message if the sentence
                # is about a log, and otherwise unattached, which a human looks at.
                return "log" if cues else "unclear"
            breaks = [m.end() for m in re.finditer(r"\band\b|\bbut\b|\bwhile\b|[,;]", before)]
            start = max(breaks, default=0)
            cue_here = any(start <= c.start() < position for c in cues)
            name_here = any(a >= start for a, _ in name_spans)
            if name_here and not cue_here:
                return "value"
            if cue_here and not name_here:
                return "log"
            return "unclear"

        def _is_value_quote(m: re.Match[str], names: list[str] = names) -> bool:
            content = (m.group(1) or m.group(2)).strip()
            # A number word ("Two", "Ten") is a value only beside a named metric; elsewhere it is a title or prose.
            return bool(QUOTED_VALUE.fullmatch(content)) and (bool(names) or bool(re.search(r"\d", content)))

        unclear_quotes = [
            m for m in QUOTED.finditer(scrub) if _is_value_quote(m) and _attribution(m.start()) == "unclear"
        ]
        if unclear_quotes:
            flag(sentence, "a quoted number could be a metric value or a log message")
            found_here = True

        def _quoted_value(m: re.Match[str]) -> str:
            if _attribution(m.start()) != "value":
                return m.group(0)
            return " " + m.group(0)[1:-1] + " "  # same length, so the spans below still line up

        value_text = re.sub(r"[\"“‘'`]\s*(" + QUOTED_VALUE.pattern + r")\s*[\"”’'`]", _quoted_value, scrub)
        blanked = [
            *stamp_spans,
            *(m.span() for m in WINDOW.finditer(scrub)),
            *(
                m.span(1)
                for m in CLOCK_TIME.finditer(scrub)
                # "at 10:05" is a time, but "was at 5:30" or "peaked at 5:30" may be a value, so it is left to the
                # completeness check below.
                if not re.search(
                    r"(?:\bwas|\bis|\bare|\bwere|\bpeak\w*|\breached|\bvalue|=|:)\s*$", scrub[: m.start()].casefold()
                )
            ),
            *((m.span() for m in line_matches) if runbook_cue else ()),  # line ranges are checked as runbook refs
            *(  # and versions as deploy references, but only ones really extracted, and not one in value position
                sp
                for sp in version_spans
                if not any(a <= sp[0] and sp[1] <= b for a, b in (m.span(1) for m in VALUE.finditer(scrub)))
            ),
            *(m.span(1) for m in HEX.finditer(deploy_scrub) if m.group(1).casefold() in shas),
            *(m.span() for m in QUOTED.finditer(scrub) if not _is_value_quote(m) or _attribution(m.start()) != "value"),
        ]
        for a_, b_ in blanked:
            value_text = value_text[:a_] + " " * (b_ - a_) + value_text[b_:]  # "at 10" in "10:02:11" is a time
        tokens = [(m.group(1), m.span(1)) for m in VALUE.finditer(value_text)]
        for name in names:
            tokens += [
                (m.group(1), m.span(1))
                for m in re.finditer(re.escape(name) + r"\s*[:=]\s*" + VALUE_TOKEN, value_text, re.IGNORECASE)
            ]
        values = []
        for token, _span in dict.fromkeys(tokens):
            token = re.sub(r"\s+", "", token).rstrip(".")  # "5 %" is "5%"; a full stop may end the sentence
            pct = "%" if token.endswith("%") else ""
            number = token.removesuffix("%")
            if METRIC_NUMBER.fullmatch(number):
                values.append((number, pct))
            elif names:
                flag(sentence, f"a metric value ({token}) is in a form the rules cannot compare exactly")
                found_here = True
        if names:
            for m in re.finditer(r"\b" + NUMBER_WORDS + r"\b", value_text, re.IGNORECASE):
                if not any(a <= m.start() and m.end() <= b for _, (a, b) in tokens):
                    flag(sentence, f"a number word ({m.group(0)}) in a metric sentence is not accounted for")
                    found_here = True
            if any(
                unicodedata.category(ch).startswith("N") and not ch.isascii() and not ch.isdecimal()
                for ch in value_text
            ):
                flag(
                    sentence,
                    "a numeral the rules cannot read (a fraction, superscript or similar) is in a metric sentence",
                )
                found_here = True
            for m in QUOTED.finditer(scrub):
                content = (m.group(1) or m.group(2)).strip()
                has_number = re.search(r"\d", content) or re.search(
                    r"\b" + NUMBER_WORDS + r"\b", content, re.IGNORECASE
                )
                if has_number and not _is_value_quote(m) and _attribution(m.start()) == "value":
                    flag(
                        sentence,
                        "quoted text with a number sits in a metric sentence and is not a value the rules read",
                    )
                    found_here = True
            # Every other number-like token in a metric sentence ("5 then 7", "was 5 over 3 minutes") is one the
            # value rules did not account for, so a human looks rather than the rest being trusted.
            for m in NUMBER_LIKE.finditer(value_text):
                if not any(a <= m.start() and m.end() <= b for _, (a, b) in tokens):
                    flag(sentence, f"a number ({m.group(0).rstrip('.,')}) in a metric sentence is not accounted for")
                    found_here = True
        if names and (window or values):
            for name in dict.fromkeys(names):
                if any(pct for _, pct in values):
                    flag(sentence, "a metric value is given as a percentage, which cannot be compared exactly")
                    found_here = True
                    continue
                add(
                    Ref(
                        "metric",
                        name,
                        sentence,
                        {
                            "metric": name,
                            "window": (window.group(1), window.group(2)) if window else None,
                            "values": sorted({v for v, _ in values}),
                        },
                    )
                )
                found_here = True

        # log: stamps and quoted messages, unless the sentence is about a metric window or a deploy
        used_by_other = deploy_sentence and bool(shas) and not re.search(r"\blogs?\b", folded)
        if names and window:
            # Only the times that make up the metric window belong to the metric. Any other timestamp in the
            # sentence is a log citation and is checked as one.
            spans = [sp for sp in spans if not any(sp[1][0] < w.end() and w.start() < sp[1][1] for w in [window])]
        # A quote that is the title of a runbook reference is not a log fragment. Only the quote in that role is
        # set aside: another quote that reads the same is still a log fragment and is checked as one.
        quotes = [
            m.group(1) or m.group(2)
            for m in QUOTED.finditer(scrub)
            if not any(a <= m.start() and m.end() <= b for a, b in title_quotes)
            and (  # a value-like quote ("5", "1,000") is a log message only when plainly attributed to a log
                not _is_value_quote(m) or _attribution(m.start()) == "log"
            )
            and (m.group(1) or m.group(2)).strip().casefold().removeprefix("v") not in deploy_ids
        ]
        log_cue = bool(LOG_CUE.search(scrub))
        if not used_by_other:
            stamps = [stamp for stamp, _ in spans]
            # Each fragment is bound to one timestamp: in order when the counts agree, to the only timestamp when
            # there is one. Any other mix cannot be told apart, so it goes to review and the stamps stand alone.
            if len(stamps) == 1 and quotes:
                pairs = [(stamps[0], _norm(q)) for q in quotes]
            elif quotes and len(stamps) == len(quotes):
                pairs = [(st, _norm(q)) for st, q in zip(stamps, quotes, strict=True)]
            else:
                pairs = [(st, None) for st in stamps]
                if quotes and len(stamps) > 1:
                    flag(sentence, "a quoted fragment could belong to more than one timestamp")
            for stamp, message in pairs:
                add(Ref("log", "log entry", sentence, {"stamp": stamp, "message": message}))
                found_here = True
            if not spans and quotes and log_cue:
                for quote in quotes:
                    add(Ref("log", quote, sentence, {"stamp": None, "message": _norm(quote)}))
                    found_here = True
            elif not spans and quotes and any(len(q.split()) >= 3 for q in quotes):
                flag(sentence, "a quoted fragment may be a log message but no log is named")
                found_here = True

        elif quotes and log_cue and not any(r.kind == "log" and r.sentence == sentence for r in refs.values()):
            # The stamps in this sentence belong to a metric window or a deploy, but a quoted message beside them
            # is still a log claim and is checked as one.
            for quote in quotes:
                add(Ref("log", quote, sentence, {"stamp": None, "message": _norm(quote)}))
                found_here = True

        if not found_here and CITE_CUE.search(scrub):
            flag(sentence, "the sentence cites evidence in a form the rules do not recognise")
    return list(refs.values()), list(unclassified.values())


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


@dataclass
class Resolution:
    status: str  # resolved | resolved-weak | unresolved | ambiguous
    blocks: list[str] = field(default_factory=list)
    note: str = ""


def _of_kind(blocks: list[Block], kind: str) -> list[Block]:
    return [b for b in blocks if b.kind == kind]


def _resolve_log(ref: Ref, blocks: list[Block]) -> Resolution:
    stamp: Stamp | None = ref.fields["stamp"]
    message: str | None = ref.fields["message"]
    full, stamp_only, message_only = [], [], []
    for block in _of_kind(blocks, "log"):
        for entry_stamp, entry_message in block.entries:
            stamp_ok = stamp is None or (entry_stamp is not None and stamp_matches(stamp, entry_stamp))
            message_ok = message is None or message in entry_message
            if stamp_ok and message_ok:
                full.append(block.block_id)
            elif stamp_ok and stamp is not None:
                stamp_only.append(block.block_id)
            elif message_ok and message is not None:
                message_only.append(block.block_id)
    if full:
        weak = stamp is None or message is None
        return Resolution("resolved-weak" if weak else "resolved", sorted(set(full)))
    if stamp_only and message_only and set(stamp_only) != set(message_only):
        return Resolution("ambiguous", sorted(set(stamp_only + message_only)), "candidates agree on different fields")
    return Resolution("unresolved", note="no delivered log entry has the cited fields")


def _in_window(ref_window: tuple[str, str], block: Block) -> bool:
    if block.window is None:
        return False
    start, end = block.window

    def seconds(text: str) -> int:
        parts = [int(p) for p in text.split(":")]
        return parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0)

    a, b = seconds(ref_window[0]), seconds(ref_window[1])
    if a > b:
        return False
    lo, hi = start.seconds(), end.seconds()
    if start.date and end.date and start.date != end.date:
        hi += 86400
        return (lo <= a and b <= hi) or (lo <= a + 86400 and b + 86400 <= hi)
    return lo <= a and b <= hi


def _value_in(block: Block, value: str) -> bool:
    """The cited value appears in the block exactly: numerically equal to a printed value, with no rounding of
    the delivered number to the reference's precision."""
    try:
        wanted = Decimal(value)
    except InvalidOperation:
        return False
    for number in block.numbers:
        try:
            if Decimal(number) == wanted:
                return True
        except InvalidOperation:
            continue
    return False


def _resolve_metric(ref: Ref, blocks: list[Block]) -> Resolution:
    name = ref.fields["metric"]
    window = ref.fields["window"]
    values = ref.fields["values"]
    named = [b for b in _of_kind(blocks, "metric") if b.metric and b.metric.casefold() == name]
    if not named:
        return Resolution("unresolved", note="no delivered metric block for that metric")
    consistent = [
        b for b in named if (window is None or _in_window(window, b)) and all(_value_in(b, v) for v in values)
    ]
    if consistent:
        return Resolution("resolved-weak" if window is None else "resolved", [b.block_id for b in consistent])
    return Resolution("unresolved", note="the metric was delivered but not for that window or value")


def _resolve_deploy(ref: Ref, blocks: list[Block]) -> Resolution:
    hits = []
    for block in _of_kind(blocks, "deploy"):
        if "sha" in ref.fields:
            sha = ref.fields["sha"]
            if any(s == sha or (len(sha) >= 7 and s.startswith(sha)) for s in block.shas):
                hits.append(block.block_id)
        elif re.search(r"(?<![\d.])" + re.escape(ref.fields["version"]) + r"(?!\d|\.\d|[-+]\w)", block.text):
            hits.append(block.block_id)
    return Resolution("resolved", hits) if hits else Resolution("unresolved", note="no delivered deploy block lists it")


def _resolve_runbook(ref: Ref, blocks: list[Block]) -> Resolution:
    title, lines = ref.fields["title"], ref.fields["lines"]
    runbooks = _of_kind(blocks, "runbook")
    if lines is not None and lines[0] > lines[1]:
        return Resolution("unresolved", note="the cited line range runs backwards")

    def holds(block: Block) -> bool:
        return lines is None or (
            block.start is not None and block.end is not None and block.start <= lines[0] and lines[1] <= block.end
        )

    if title is None:
        containing = [b for b in runbooks if holds(b)]
        if len(containing) == 1:
            return Resolution("resolved", [containing[0].block_id])
        if len(containing) > 1:
            return Resolution("ambiguous", [b.block_id for b in containing], "more than one block holds those lines")
        return Resolution("unresolved", note="no delivered runbook block holds those lines")
    titled = [b for b in runbooks if b.title == title]
    if not titled:
        return Resolution("unresolved", note="no delivered runbook block has that title")
    consistent = [b for b in titled if holds(b)]
    if consistent:
        return Resolution("resolved-weak" if lines is None else "resolved", [b.block_id for b in consistent])
    return Resolution("unresolved", note="the title was delivered but not those lines")


def resolve(ref: Ref, blocks: list[Block]) -> Resolution:
    return {"log": _resolve_log, "metric": _resolve_metric, "deploy": _resolve_deploy, "runbook": _resolve_runbook}[
        ref.kind
    ](ref, blocks)


def explain_unresolved(ref: Ref, foreign: list[Block], stored_text: str) -> str:
    """Why an unresolved reference did not resolve, for the reviewer. Never used to resolve anything."""
    if resolve(ref, foreign).status in ("resolved", "resolved-weak"):
        return "foreign_attempt: it matches evidence delivered to a different attempt"
    probes: list[str] = []
    if "sha" in ref.fields:
        probes = [ref.fields["sha"]]
    elif ref.fields.get("title"):
        probes = [ref.fields["title"]]
    elif isinstance(ref.fields.get("stamp"), Stamp):
        h, m, s = ref.fields["stamp"].hms
        probes = [f"{h:02d}:{m:02d}:{s:02d}"]
    low = stored_text.casefold()
    if probes and all(p in low for p in probes):
        return "stored_not_delivered: it matches stored tool output that is not in any counted request"
    return "no_matching_evidence: nothing delivered or stored matches it"


def candidate_set(ref: Ref | Unclassified, blocks: list[Block]) -> list[Block]:
    """The full set a reviewer must see: every delivered block of the kind, not the scorer's selection."""
    if isinstance(ref, Unclassified):
        return list(blocks)
    return _of_kind(blocks, ref.kind)
