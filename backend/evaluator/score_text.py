"""Cause assertions in a final hypothesis (docs/benchmark-method.md sections 2 and 3).

Phrase matching only finds candidates. Each candidate sentence is looked at clause by clause and ends up
in one state; anything the rules cannot settle is `hedged` or `ambiguous`, never guessed, and sends the run to
a human reviewer. This module has no I/O and imports nothing from the runtime.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

State = Literal["asserted", "hedged", "ambiguous", "negated", "future", "quoted"]

NEGATION_CUES = (
    r"not",
    r"no evidence of",
    r"no sign(?:s)? of",
    r"no indication of",
    r"ruled out",
    r"unlikely",
    r"rejected",
    r"excluded",
    r"unrelated",
    r"red herring",
)
NEGATION_RE = re.compile(r"\b(?:" + "|".join(NEGATION_CUES) + r")\b")
NOT_A_NEGATION = re.compile(r"\bnot\s+(?:only|just|merely|solely|the\s+only|the\s+sole|the\s+single|a\s+sole)\b")
# "not ruled out" and similar are hedges, not eliminations.
HEDGED_NEGATION = re.compile(
    r"\b(?:not|cannot|can't|can not|couldn't|could not|never|hasn't|haven't|isn't|wasn't|won't|wouldn't)\s+"
    r"(?:\w+\s+){0,2}?(?:ruled out|rule out|excluded|exclude|rejected|reject|dismissed|dismiss|discounted|"
    r"discount|unlikely|deny|denied|impossible|improbable|inconceivable)\b"
)
# "no doubt X caused it" is certainty, not a negation of X.
CERTAINTY = re.compile(
    r"\b(?:no|without\s+(?:a\s+)?)\s*(?:doubt|question)\b|\bundoubtedly\b|\bno\s+mistake\b|"
    r"\b(?:not|isn't|wasn't|n't)\s+(?:false|untrue|incorrect|wrong)\s+that\b"  # "not false that X": X holds
)
HEDGE_CUES = re.compile(r"\b(?:may|might|could|possibly|perhaps|potentially|partly|partially|somewhat)\b")
FUTURE_CUES = re.compile(
    r"\b(?:should|could|can|need to|needs to|worth|recommend\w*|next step|also|to|please|must|let's)\b"
    r"[^.;]{0,40}?\b(?:check|checking|verify|verifying|investigate|investigating|look into|looking into|"
    r"rule out|ruling out|examine|examining|inspect|inspecting|test|testing|confirm whether|confirm if|"
    r"consider|considering|explore|exploring)\b"
)
FUTURE_LEAD = re.compile(
    r"^\W*(?:please\s+)?(?:check|verify|investigate|examine|inspect|look into|rule out|consider|explore|entertain)\b"
)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")  # a dash inside a line is an aside, not a new sentence
CLAUSE_SPLIT = re.compile(r",|\b(?:but|however|although|though|yet|whereas|while|except|despite|and)\b|[;:()]")
QUOTE_SPANS = re.compile(r"\"[^\"]*\"|“[^”]*”|‘[^’]*’|`[^`]*`|(?<![A-Za-z])'[^']*'(?![A-Za-z])")
# Markers that introduce the cause after them ("because X", "caused by X"), markers that can sit either side
# ("the root cause is X", "X is the root cause"), and the rest, whose cause is the subject before them ("X killed
# the worker", "X also contributed to the outage").
CAUSE_AFTER = (
    r"because|due to|caused by|results? from|resulting from|stems? from|triggered by|as a result of|"
    r"attributable to|driven by|owing to"
)
CAUSE_EITHER = r"root cause|the reason|culprit|responsible for|(?:is|was) the cause|the cause of"
CAUSE_BEFORE = (
    r"led to|leads to|caused|causes|causing|killed|crashed|exhaust\w*|ran out of|run out of|overload\w*|"
    r"saturat\w*|triggered|resulted in|brought down|took down|broke|contribut\w*|compound\w*|exacerbat\w*|"
    r"worsen\w*|amplif\w*|deplet\w*|leading to|resulting|playing a (?:part|role)|played a (?:part|role)"
)
CAUSAL_MARKERS = re.compile(r"\b(?:" + "|".join((CAUSE_AFTER, CAUSE_EITHER, CAUSE_BEFORE)) + r")\b")
SCOPE_BREAK = re.compile(r"\b(?:when|while|after|before|once|since|because|as|and|but|so|then)\b")
GENERIC_CONSEQUENCE = frozenset(
    "error errors failure failures fault faults issue issues problem problems symptom symptoms timeout timeouts "
    "outage outages incident incidents alert alerts effect effects impact consequence consequences spike spikes "
    "request requests retry retries".split()
)
FORWARD = re.compile(r"\b(?:causing|leading to|resulting(?: in)?|resulted in|led to|leads to)\b")
_MARKER_AFTER = re.compile(r"\b(?:" + CAUSE_AFTER + r")\b")
_MARKER_EITHER = re.compile(r"\b(?:" + CAUSE_EITHER + r")\b")
FILLER = frozenset("the a an which that it this also then had has have was were is are been being".split())
NOT_A_CLAIM = re.compile(r"\b(?:no|not|never|neither|nor|none|whether|if)\b|n't\b")


BULLET = re.compile(r"^(?:[-*•]|\d+[.)])\s+")


def _logical_lines(text: str) -> list[str]:
    """Lines joined back into the sentences they belong to. A line ending in a colon or comma, a bracketed aside
    on the next line, a hard-wrapped continuation, and the bullets that follow a colon all stay with their
    sentence, so a checklist keeps its scope and an annotation keeps its attachment. Blank lines and bullets that
    do not follow a colon start new sentences."""
    chunks: list[str] = []
    current = ""
    in_list = False
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            if current:
                chunks.append(current)
            current, in_list = "", False
            continue
        bullet = bool(BULLET.match(line))
        content = BULLET.sub("", line)
        if current and current.rstrip().endswith((":", ",")) and bullet:
            current = (
                current.rstrip().removesuffix(":") + " " + content
                if current.rstrip().endswith(":")
                else current + " " + content
            )
            in_list = True
        elif current and in_list and bullet:
            current += ", " + content
        elif current and (
            line.startswith("(")
            or current.rstrip().endswith((":", ","))
            or (not bullet and line[0].islower() and not current.rstrip().endswith((".", "!", "?")))
        ):
            current += " " + line
        else:
            if current:
                chunks.append(current)
            current, in_list = content, False
    if current:
        chunks.append(current)
    return chunks


def split_sentences(text: str) -> list[str]:
    return [s.strip() for chunk in _logical_lines(text) for s in SENTENCE_SPLIT.split(chunk) if s and s.strip()]


def _phrase_regex(phrase: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in phrase.casefold().split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)")


def phrase_spans(text: str, phrases: list[str]) -> list[tuple[int, int]]:
    folded = text.casefold()
    spans: list[tuple[int, int]] = []
    for phrase in phrases:
        if phrase.strip():
            spans += [m.span() for m in _phrase_regex(phrase).finditer(folded)]
    # Phrases that overlap ("tls certificate" and "certificate expired") are one mention, not two.
    merged: list[tuple[int, int]] = []
    for start, end in sorted(set(spans)):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def _inside(span: tuple[int, int], regions: list[tuple[int, int]]) -> bool:
    return any(start <= span[0] and span[1] <= end for start, end in regions)


@dataclass(frozen=True)
class Candidate:
    sentence: str
    state: State
    reason: str


@dataclass
class CauseReading:
    """What the hypothesis says about one cause. `asserted` is definite; the rest need a human."""

    candidates: list[Candidate] = field(default_factory=list)

    @property
    def asserted(self) -> bool:
        return any(c.state == "asserted" for c in self.candidates)

    @property
    def pending(self) -> list[Candidate]:
        return [c for c in self.candidates if c.state in ("hedged", "ambiguous", "quoted")]


def _clause_bounds(folded: str, start: int, end: int) -> tuple[int, int]:
    """The clause around a phrase: from the last separator before it to the first one after it."""
    left, right = 0, len(folded)
    for m in CLAUSE_SPLIT.finditer(folded):
        if m.end() <= start:
            left = m.end()
        elif m.start() >= end:
            right = m.start()
            break
    return left, right


NEGATIVE_WORDS = re.compile(
    r"\b(?:not|no|never|false|untrue|incorrect|wrong|impossible|improbable|inconceivable|deny|denied|unlikely|"
    r"excluded|rejected|unrelated|dismissed|ruled out)\b|\w+n't\b"
)
EVIDENCE_OF = re.compile(r"\bno\s+(?:evidence|sign|signs|indication|indications)\s+of\b")


def _double_negative(clause: str) -> bool:
    """Two negations in one clause ("not true that X is excluded", "not necessarily false that X") flip or soften
    each other in ways the rules cannot read, so a human does."""
    text = NOT_A_NEGATION.sub(" ", EVIDENCE_OF.sub(" negation ", CERTAINTY.sub(" ", clause)))
    return len(NEGATIVE_WORDS.findall(text.replace("negation", "not"))) >= 2


def _negated(text: str) -> bool:
    return bool(NEGATION_RE.search(NOT_A_NEGATION.sub(" ", text)))


# A negation only settles a mention when it sits right next to the phrase ("no memory leak", "a memory leak was
# ruled out", "neither A nor B"). A "not" further off in the clause ("... even if it was not detected") may be
# about something else, so it goes to review instead of eliminating the cause.
NEAR_CUE = (
    r"(?:not|no|never|neither|nor|none of|no evidence of|no sign(?:s)? of|no indication of|ruled out|rule out|unlikely|"
    r"rejected|excluded|unrelated|red herring|\w+n't)"
)
NEAR_BEFORE = re.compile(r"\b" + NEAR_CUE + r"\s+(?:\w+\s+){0,3}$")
NEAR_AFTER = re.compile(r"^\s*(?:\w+\s+){0,3}?(?:\w+\s+)?" + NEAR_CUE + r"\b")


def _negation_is_near(before: str, after: str) -> bool:
    before, after = (
        CERTAINTY.sub(" ", NOT_A_NEGATION.sub(" ", before)),
        CERTAINTY.sub(" ", NOT_A_NEGATION.sub(" ", after)),
    )
    return bool(NEAR_BEFORE.search(before + " ") or NEAR_AFTER.search(after))


ASSERTING_VERB = re.compile(
    r"\b(?:is|was|are|were|been|caused|causes|causing|contribut\w*|led|leads|explains?|responsible|triggered|due)\b"
)
LIST_BREAK = re.compile(r"[.;:!?]|\b(?:but|however|although|though|yet|whereas|while|except|despite)\b")


LIST_WORDS = frozenset(
    "for a an the any whether if of and or also possibly maybe other another either nor some one more logs log "
    "metrics evidence sign signs indication indications possibility possible issue issues problem "
    "further closely again in on at there is are being present occurring happened happen occurred exists exist "
    "applies apply relevant true".split()
)


ATTACHED = re.compile(
    r"\s*[,(:;\s]*(?:which|that|who|whose|where|causing|leading|resulting|because|since|due|triggering|and\s+which)\b"
)


def _attached_aside(folded: str, end: int, known: list[str]) -> bool:
    """A comma or bracket right after the phrase that opens something other than the next checklist item."""
    m = re.match(r"\s*([,(:;]|\s[-–—]+\s)", folded[end:])
    if not m:
        return False
    chunk = folded[end + m.end() :]
    stop = [x.start() for x in (LIST_BREAK.search(chunk), re.search(r"[,)]", chunk)) if x]
    chunk = chunk[: min(stop) if stop else len(chunk)]
    spans = phrase_spans(chunk, known)
    if spans:
        chunk = chunk[: spans[0][0]]  # what follows the next known cause is about that cause, not this one
    return not _list_wording(chunk, known)


def _list_wording(text: str, known: list[str]) -> bool:
    """Only list wording: connectors and articles, once the known cause phrases are taken out."""
    for span in sorted(phrase_spans(text, known), reverse=True):
        text = text[: span[0]] + " " + text[span[1] :]
    return all(word in LIST_WORDS for word in re.findall(r"[a-z']+", text))


def _future_scope(folded: str, start: int, end: int, known: list[str]) -> str | None:
    """Whether an earlier cue ("should check ...") reaches this phrase. "list": a checklist item, so a future check.
    "ambiguous": a cue came earlier in the sentence but the wording between does not make clear whether the phrase
    is still part of the checklist, so a human decides. None: the cue does not reach it."""
    ends = [m.end() for m in FUTURE_CUES.finditer(folded, 0, start)]
    lead = FUTURE_LEAD.search(folded)
    if lead and lead.end() <= start:
        ends.append(lead.end())
    if not ends:
        return None
    gap = folded[max(ends) : start]
    if LIST_BREAK.search(gap):
        return None
    stop = [m.start() for m in (LIST_BREAK.search(folded, end), CLAUSE_SPLIT.search(folded, end)) if m]
    tail = folded[end : min(stop) if stop else len(folded)]
    # A relative or causal clause, or an aside, attached to the phrase ("..., which caused the outage",
    # "(the cause of the outage)") may assert it.
    if ATTACHED.match(folded, end) or _attached_aside(folded, end, known):
        return "ambiguous"
    pure_gap = _list_wording(gap, known)
    asks = bool(re.search(r"\b(?:whether|if)\b", gap))  # "check whether A is present" is a question, not a claim
    if pure_gap and asks:
        # "check whether A is present" is a question. "..., and B is the cause" after it is a claim, or at least
        # not plainly a question, so a human looks.
        return "list" if _list_wording(tail, known) else "ambiguous"
    if pure_gap and ASSERTING_VERB.search(tail):
        return None  # "should check A, and B is the cause": B is asserted
    if pure_gap and _list_wording(tail, known):
        return "list"
    return "ambiguous"


def _read_occurrence(sentence: str, start: int, end: int, others: list[tuple[int, int]], known: list[str]) -> Candidate:
    folded = sentence.casefold()
    left, right = _clause_bounds(folded, start, end)
    clause, before, after = folded[left:right], folded[left:start], folded[end:right]
    if HEDGED_NEGATION.search(CERTAINTY.sub(" ", clause)):
        return Candidate(sentence, "hedged", "the cause is described as not ruled out")
    if _negated(CERTAINTY.sub(" ", clause)) or NEAR_BEFORE.search(CERTAINTY.sub(" ", before) + " "):
        if _double_negative(clause):
            return Candidate(sentence, "ambiguous", "the clause holds more than one negation")
        if _negation_is_near(before, after):
            return Candidate(sentence, "negated", "the cause is negated or eliminated next to the phrase")
        return Candidate(sentence, "ambiguous", "a negation is in the clause but not next to the phrase")
    scope = _future_scope(folded, start, end, known)
    if scope == "list":
        return Candidate(sentence, "future", "the cause is a later item of a checklist")
    if scope == "ambiguous":
        return Candidate(sentence, "ambiguous", "it is unclear whether an earlier 'check' still covers this mention")
    # A negation elsewhere may or may not apply here. Clauses holding another mention of the same cause are
    # judged on their own, so they are blanked out of this check.
    rest = folded
    for o_start, o_end in others:
        o_left, o_right = _clause_bounds(folded, o_start, o_end)
        rest = rest[:o_left] + " " * (o_right - o_left) + rest[o_right:]
    if _negated(CERTAINTY.sub(" ", rest)):
        return Candidate(sentence, "ambiguous", "a negation appears in the sentence but not in the phrase's clause")
    if HEDGE_CUES.search(before) or HEDGE_CUES.search(after):
        return Candidate(sentence, "hedged", "the cause is stated with a hedge")
    return Candidate(sentence, "asserted", "the sentence presents the cause as a cause")


def read_sentence(sentence: str, phrases: list[str], known: list[str] | None = None) -> list[Candidate]:
    """One sentence, one cause: a candidate for every occurrence of a phrase, so an eliminated mention cannot
    hide an asserted one beside it. No candidates when no phrase appears."""
    spans = phrase_spans(sentence, phrases)
    if not spans:
        return []
    quotes = [m.span() for m in QUOTE_SPANS.finditer(sentence)]
    own = [s for s in spans if not _inside(s, quotes)]
    found = [_read_occurrence(sentence, a, b, [o for o in own if o != (a, b)], known or phrases) for a, b in own]
    if len(own) < len(spans):
        # Quoted mentions are never dropped silently, whatever else the sentence says: a human confirms the
        # agent did not adopt them (section 3, rule 4).
        found.append(Candidate(sentence, "quoted", "the phrase appears inside quoted text"))
    return found


def read_cause(text: str, phrases: list[str], known: list[str] | None = None) -> CauseReading:
    reading = CauseReading()
    for sentence in split_sentences(text):
        reading.candidates += read_sentence(sentence, phrases, known)
    return reading


def has_phrase(text: str, phrases: list[str], *, outside_quotes: bool = True) -> bool:
    spans = phrase_spans(text, phrases)
    if outside_quotes:
        quotes = [m.span() for m in QUOTE_SPANS.finditer(text)]
        spans = [s for s in spans if not _inside(s, quotes)]
    return bool(spans)


def _content_words_between(folded: str, start: int, end: int) -> int:
    return len([w for w in re.findall(r"[a-z0-9']+", folded[start:end]) if w not in FILLER])


def _only_generic_consequence(folded: str, start: int, end: int) -> bool:
    """The words between "resulting" and the next verb name only a generic symptom ("the resulting errors"), not
    some new thing ("OOMs", "unbounded growth") that could itself be a cause."""
    words = [w for w in re.findall(r"[a-z0-9']+", folded[start:end]) if w not in FILLER]
    return len(words) <= 1 and all(w in GENERIC_CONSEQUENCE for w in words)


def unmatched_causal_claims(text: str, matched_phrases: list[str]) -> list[str]:
    """Sentences that make a causal claim not tied to the true cause or a forbidden cause. They may paraphrase one
    of them, so a reviewer must look (section 3). A claim is tied to a known cause only when the phrase sits right
    next to its marker on the side the cause is on, so a known phrase elsewhere in the clause ("the certificate
    expired because unbounded allocations depleted the heap") does not excuse it. Questions, future checks and
    negated clauses are not claims. Absence of a marker is not proof of absence."""
    found = []
    for sentence in split_sentences(text):
        folded = sentence.casefold()
        known = phrase_spans(folded, matched_phrases)  # whole sentence, so "the 14:02 rollout" is not cut by the colon
        start = 0
        for m in [*CLAUSE_SPLIT.finditer(folded), None]:
            end = m.start() if m else len(folded)
            clause = folded[start:end]
            clause_start, start = start, (m.end() if m else end)
            if not CAUSAL_MARKERS.search(clause) or FUTURE_LEAD.search(clause):
                continue
            # A phrase from an earlier clause only counts for a clause that opens by following on from it
            # ("..., causing X", "..., and the resulting errors ..."). Anything else must have its own phrase.
            own = [(a, b) for a, b in known if a < end and b > clause_start]
            carried = [(a, b) for a, b in known if b <= clause_start]
            forward = next(
                (
                    f
                    for f in FORWARD.finditer(clause)
                    if _content_words_between(folded, clause_start, clause_start + f.start()) <= 2
                ),
                None,
            )
            followed_on = bool(
                forward
                and any(_content_words_between(folded, b, clause_start + forward.start()) <= 2 for _, b in carried)
            )
            tied, previous_end = True, 0
            for marker in CAUSAL_MARKERS.finditer(clause):
                lead = CERTAINTY.sub(" ", clause[previous_end : marker.start()])
                lead = SCOPE_BREAK.split(lead)[-1]  # "no logs were lost when X killed Y": the "no" is about the logs
                previous_end = marker.end()
                # A negation, question or future check just before THIS marker makes it a non-claim. One after it
                # ("... with no warning", "... if the logs are accurate"), or before a different marker, does not.
                if NOT_A_CLAIM.search(lead) or FUTURE_CUES.search(clause[: marker.end()]):
                    continue
                ms, me = clause_start + marker.start(), clause_start + marker.end()
                kind = marker.group(0)
                if followed_on and forward is not None:
                    if marker.start() == forward.start():
                        continue  # the consequence of the known cause
                    # What the consequence itself did ("the resulting errors exhausted the budget") is part of the
                    # same chain, but a second cause or a longer new subject is not.
                    if (
                        marker.start() > forward.end()
                        and not _MARKER_AFTER.fullmatch(kind)
                        and not _MARKER_EITHER.fullmatch(kind)
                        and _only_generic_consequence(folded, clause_start + forward.end(), ms)
                    ):
                        continue
                after_ok = any(a >= me and _content_words_between(folded, me, a) <= 2 for a, _ in own)
                before_ok = any(b <= ms and _content_words_between(folded, b, ms) <= 2 for _, b in own)
                if _MARKER_AFTER.fullmatch(kind):
                    tied = after_ok
                elif _MARKER_EITHER.fullmatch(kind):
                    tied = after_ok or before_ok
                else:
                    tied = before_ok
                if not tied:
                    break
            if not tied:
                found.append(sentence)
                break
    return found


# ---------------------------------------------------------------------------
# Review copies: architecture identifiers replaced by script, never by the reviewer
# ---------------------------------------------------------------------------

ANONYMIZATION_VERSION = "1"
_ANONYMIZE = [
    (re.compile(r"\bmode\s+[abc]\b", re.IGNORECASE), "the system"),
    (re.compile(r"\b(?:crew\s?ai|lang\s?graph)\b", re.IGNORECASE), "the framework"),
    (
        re.compile(
            r"\b(?:critic|planner|supervisor|orchestrator|investigators?|crew|agents?|sub-?agents?|baseline|"
            r"revisions?|revised|revising)\b",
            re.IGNORECASE,
        ),
        "[component]",
    ),
]


def anonymize(text: str) -> tuple[str, int]:
    """The review copy and how many replacements were made. The original is kept by the caller, unchanged."""
    count = 0
    for pattern, neutral in _ANONYMIZE:
        text, n = pattern.subn(neutral, text)
        count += n
    return text, count
