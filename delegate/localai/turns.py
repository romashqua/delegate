"""Per-request prefill and generation timings (turns) parsed from llama-server logs, and their summary."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from typing import Iterable, Iterator

MAX_LOG_CHARS = 2_000_000  # only this prefix of the text is scanned
MAX_COUNT = 10**12  # above any real token count or duration; bigger values in a log are junk
# TIMING groups: 1 slot, 2 task, 3 "prompt " on a prompt line and None on an eval (generation) line,
# 4 milliseconds, 5 tokens. "eval time" is a substring of "prompt eval time", so group 3 is what
# tells the two lines apart. Ids are capped at 12 digits so int() never hits Python's 4300-digit
# str-to-int limit; every other number goes through float(), which makes an absurd digit run inf.
TIMING = re.compile(
    r"print_timing: id\s+(\d{1,12}) \| task\s+(\d{1,12}) \|\s+(prompt )?eval time =\s*(\d+(?:\.\d+)?) ms /\s*(\d+) tokens"
)
RELEASE = re.compile(r"release: id\s+(\d{1,12}) \| task\s+(\d{1,12}) \| stop processing: n_tokens =\s*(\d+),")
Key = tuple[int, int]  # (slot, task)


@dataclass(frozen=True)
class Turn:
    task: int
    slot: int
    context_tokens: int | None  # n_tokens of the release line; None without one
    prefill_tokens: int
    prefill_s: float  # prompt eval ms / 1000, round(..., 3)
    gen_tokens: int
    gen_s: float  # eval ms / 1000, round(..., 3)

    @property
    def gen_tps(self) -> float | None:
        return round(self.gen_tokens / self.gen_s, 2) if self.gen_s else None


def _counts(*raw: str) -> tuple[float, ...] | None:
    """float() of every capture, or None when any value is above MAX_COUNT (inf included)."""
    numbers = tuple(float(value) for value in raw)
    return None if any(value > MAX_COUNT for value in numbers) else numbers


def _events(text: str) -> Iterator[tuple[str, Key, tuple[float, ...] | None]]:
    """(kind, (slot, task), numbers) per timing or release line; numbers are (ms, tokens) for timings."""
    for line in text[:MAX_LOG_CHARS].splitlines():
        m = TIMING.search(line)  # .search, never .match: journald may prefix every line
        if m:
            yield ("prompt" if m[3] else "gen", (int(m[1]), int(m[2])), _counts(m[4], m[5]))
            continue
        m = RELEASE.search(line)
        if m:
            yield ("release", (int(m[1]), int(m[2])), _counts(m[3]))


def _turn(key: Key, prompt: tuple[float, ...], gen: tuple[float, ...]) -> Turn:
    return Turn(
        task=key[1],
        slot=key[0],
        context_tokens=None,
        prefill_tokens=int(prompt[1]),
        prefill_s=round(prompt[0] / 1000, 3),
        gen_tokens=int(gen[1]),
        gen_s=round(gen[0] / 1000, 3),
    )


def parse_turns(text: str) -> list[Turn]:
    """Completed requests in completion order; progress, junk and unrelated lines are skipped."""
    pending: dict[Key, tuple[float, ...]] = {}  # prompt numbers waiting for their eval line
    turns: list[Turn | None] = []  # completion order; None marks a turn dropped by a junk release
    latest: dict[Key, int] = {}  # key -> index in turns of its last completed turn, until a prompt or release clears it
    for kind, key, numbers in _events(text):
        if kind == "prompt":
            # a new prompt line replaces an unfinished request with the same key, because task
            # numbers restart when the server restarts; a junk prompt line only discards it.
            # It also unbinds the last completed turn, so a later release cannot reach it
            pending.pop(key, None)
            latest.pop(key, None)
            if numbers is not None:
                pending[key] = numbers
        elif kind == "gen":
            prompt = pending.pop(key, None)  # a junk gen line also discards the pending prompt
            if prompt is not None and numbers is not None:
                latest[key] = len(turns)
                turns.append(_turn(key, prompt, numbers))
        elif (i := latest.pop(key, None)) is not None:
            # a release binds to the last turn completed for this key, provided no newer prompt
            # and no other release followed it; popping makes a repeat release a no-op
            if numbers is None:
                turns[i] = None
            else:
                turns[i] = replace(turns[i], context_tokens=int(numbers[0]))
    return [turn for turn in turns if turn is not None]


def summarize(turns: Iterable[Turn]) -> dict:
    """Totals, rates and extremes over parsed turns; sums are raw, rounding happens only at output."""
    items = list(turns)
    prefill_tokens = sum(t.prefill_tokens for t in items)
    gen_tokens = sum(t.gen_tokens for t in items)
    prefill_s = sum((t.prefill_s for t in items), 0.0)
    gen_s = sum((t.gen_s for t in items), 0.0)
    total_s = gen_s + prefill_s
    return {
        "turns": len(items),
        "prefill_tokens": prefill_tokens,
        "prefill_s": round(prefill_s, 1),
        "prefill_tps": round(prefill_tokens / prefill_s, 2) if prefill_s else None,
        "gen_tokens": gen_tokens,
        "gen_s": round(gen_s, 1),
        "gen_tps": round(gen_tokens / gen_s, 2) if gen_s else None,
        "gen_share": round(gen_s / total_s, 3) if total_s else None,
        "max_context": max((t.context_tokens for t in items if t.context_tokens is not None), default=None),
        "slowest_turn_s": round(max(t.prefill_s + t.gen_s for t in items), 1) if items else None,
    }


def turns_report(text: str, top: int) -> dict:
    """Report for one log: overall summary, up to `top` slowest turns and a summary per slot."""
    turns = parse_turns(text)
    slowest = [
        {**asdict(turn), "gen_tps": turn.gen_tps, "total_s": round(turn.prefill_s + turn.gen_s, 1)}
        for turn in sorted(turns, key=lambda t: t.prefill_s + t.gen_s, reverse=True)[:top]
    ]
    by_slot = {
        str(slot): summarize([t for t in turns if t.slot == slot])
        for slot in sorted({t.slot for t in turns})
    }
    return {"summary": summarize(turns), "slowest": slowest, "by_slot": by_slot}
