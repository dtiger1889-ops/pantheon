"""Codex tokens per 1% of the plan window, from the burn runs in the limits log.

    python calibration/derive_codex.py <limits.jsonl> <rows-used-out.jsonl>

Shared by that script and the planner's Codex lane (`pantheon/planning/fit.py::codex_rate`).
Standard library only. Reads the log, keeps the `provider == "codex"` rows, and prints one table for
the 5-hour window and one for the weekly window. Writes the rows it used (same feed shape as
`usage-burn-2026-09-03.jsonl`, repo and note fields generalised) to the second path.

Method, in short (the README has the plain-words version):

* A job is an `after` row whose note starts `burn-` and that carries tokens. The planner pairs a
  `before` with the next `after` of the same (provider, repo) (`pantheon/hud/limits.py::_match`).
  The Codex runner writes every `before` under the repo `burn-check` (a poll of the bar) and every
  `after` under the job's own repo, so that rule pairs nothing. The `before` reading is instead the
  latest codex row with a reading at or before the job's start (`after.utc - duration_ms`).
* A job whose `before` and `after` readings carry different `five_hour_resets_at` or
  `seven_day_resets_at` crossed a window reset and is dropped (counted). Reset times within
  RESET_TOLERANCE_S of each other are one window: the same window's reset time is logged a second
  or two apart.
* Jobs ran several at once, so one job's before/after difference holds other jobs. Per window the
  script adds the tokens of every kept job and divides by the rise of the window's percent from the
  first kept job's `before` reading to the last kept job's `after` reading.
* `tokens` is what the runner wrote: uncached input plus output (see the README).
"""
from __future__ import annotations

import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

RESET_TOLERANCE_S = 120          # reset times closer than this are one window
MIN_RISE = 5.0                   # windows with a smaller percent rise are listed, not summarised
JOB_NOTE_PREFIX = "burn-"
WINDOWS = {
    "five_hour": ("five_hour", "five_hour_resets_at", timedelta(hours=5)),
    "seven_day": ("seven_day", "seven_day_resets_at", timedelta(days=7)),
}


def _time(text) -> Optional[datetime]:
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _num(value) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def load_rows(path: str) -> list[dict]:
    """Every codex row of the log, in time order (a bad line is skipped, never fatal)."""
    rows = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and row.get("provider") == "codex" and _time(row.get("utc")):
                rows.append(row)
    rows.sort(key=lambda r: _time(r["utc"]))
    return rows


def _is_job(row: dict) -> bool:
    return (row.get("event") == "after" and str(row.get("note") or "").startswith(JOB_NOTE_PREFIX)
            and (_num(row.get("tokens")) or 0) > 0)


def _same_reset(a, b) -> bool:
    ta, tb = _time(a), _time(b)
    if ta is None or tb is None:
        return False
    return abs((ta - tb).total_seconds()) <= RESET_TOLERANCE_S


def _readings(rows: list[dict], field_name: str, reset_name: str) -> list[dict]:
    return [r for r in rows if _num(r.get(field_name)) is not None and _time(r.get(reset_name))]


def _before_reading(readings: list[dict], start: datetime) -> Optional[dict]:
    """The latest reading at or before `start`. `readings` is in time order."""
    found = None
    for row in readings:
        if _time(row["utc"]) <= start:
            found = row
        else:
            break
    return found


@dataclass
class Job:
    after: dict
    before: dict                 # the reading taken at or before the job started
    tokens: int


@dataclass
class WindowStat:
    kind: str
    reset: str                   # the window's reset time (earliest spelling in the group)
    start: str                   # reset minus the window length
    jobs: int
    tokens: int
    first: float
    last: float
    rise: float
    per_point: Optional[float]   # tokens per 1% of the window; None when the rise is 0 or negative
    capped: bool                 # the last reading was 100: tokens past the cap were never measured


@dataclass
class Result:
    jobs_seen: int = 0
    unusable: int = 0            # no reading before the job, or a null reading
    dropped: int = 0             # crossed a window reset (five-hour or weekly)
    kept: list = field(default_factory=list)
    five_hour: list = field(default_factory=list)
    seven_day: list = field(default_factory=list)
    used_rows: list = field(default_factory=list)


def derive(rows: Iterable[dict]) -> Result:
    rows = sorted((r for r in rows if r.get("provider") == "codex" and _time(r.get("utc"))),
                  key=lambda r: _time(r["utc"]))
    out = Result()
    five = _readings(rows, *WINDOWS["five_hour"][:2])
    week = _readings(rows, *WINDOWS["seven_day"][:2])
    for after in rows:
        if not _is_job(after):
            continue
        out.jobs_seen += 1
        duration = timedelta(milliseconds=_num(after.get("duration_ms")) or 0)
        start = _time(after["utc"]) - duration
        b5, b7 = _before_reading(five, start), _before_reading(week, start)
        if (b5 is None or b7 is None or _num(after.get("five_hour")) is None
                or _num(after.get("seven_day")) is None
                or not _time(after.get("five_hour_resets_at")) or not _time(after.get("seven_day_resets_at"))):
            out.unusable += 1
            continue
        if (not _same_reset(b5.get("five_hour_resets_at"), after.get("five_hour_resets_at"))
                or not _same_reset(b7.get("seven_day_resets_at"), after.get("seven_day_resets_at"))):
            out.dropped += 1
            continue
        out.kept.append((Job(after, b5, int(_num(after["tokens"]))), b7))
    for kind in WINDOWS:
        setattr(out, kind, _windows(kind, out.kept))
    seen = set()
    for job, b7 in out.kept:
        for row in (job.before, b7, job.after):
            if id(row) not in seen:
                seen.add(id(row))
                out.used_rows.append(row)
    out.used_rows.sort(key=lambda r: _time(r["utc"]))
    return out


def _windows(kind: str, kept: list) -> list[WindowStat]:
    field_name, reset_name, length = WINDOWS[kind]
    # (job, before reading for this window kind)
    items = [(job, job.before if kind == "five_hour" else b7) for job, b7 in kept]
    groups: list[list] = []
    for job, before in sorted(items, key=lambda x: _time(x[0].after[reset_name])):
        if groups and _same_reset(groups[-1][0][0].after[reset_name], job.after[reset_name]):
            groups[-1].append((job, before))
        else:
            groups.append([(job, before)])
    stats = []
    for group in groups:
        first = min((b for _, b in group), key=lambda r: _time(r["utc"]))
        last = max((j.after for j, _ in group), key=lambda r: _time(r["utc"]))
        a, z = _num(first[field_name]), _num(last[field_name])
        tokens = sum(j.tokens for j, _ in group)
        rise = z - a
        reset = group[0][0].after[reset_name]
        stats.append(WindowStat(
            kind=kind, reset=reset, start=(_time(reset) - length).strftime("%Y-%m-%d %H:%MZ"),
            jobs=len(group), tokens=tokens, first=a, last=z, rise=rise,
            per_point=(tokens / rise) if rise > 0 else None, capped=z >= 100.0))
    return stats


def summarise(stats: list[WindowStat], min_rise: float = MIN_RISE) -> dict:
    """Median and spread of tokens per 1% over windows with at least `min_rise` points of rise."""
    use = [s for s in stats if s.rise >= min_rise and s.per_point is not None]
    out = {"windows": len(use), "median": None, "min": None, "max": None, "pooled": None,
           "uncapped_windows": 0, "uncapped_median": None}
    if use:
        values = [s.per_point for s in use]
        out.update(median=statistics.median(values), min=min(values), max=max(values),
                   pooled=sum(s.tokens for s in use) / sum(s.rise for s in use))
        clean = [s.per_point for s in use if not s.capped]
        out["uncapped_windows"] = len(clean)
        if clean:
            out["uncapped_median"] = statistics.median(clean)
    return out


def _generalise(result: Result) -> list[dict]:
    """The used rows with project names and note slugs removed: each job's repo becomes
    `job-repo-NN` (stable by first appearance) and its note keeps only `burn-YYYY-MM-DD`."""
    alias: dict = {}
    kept = {id(j.after) for j, _ in result.kept}
    out = []
    for row in result.used_rows:
        is_job = id(row) in kept
        row = dict(row)
        if is_job:
            repo = str(row.get("repo") or "")
            alias.setdefault(repo, f"job-repo-{len(alias) + 1:02d}")
            row["repo"] = alias[repo]
            row["note"] = str(row.get("note") or "")[:len("burn-2026-12-06")]
        else:
            note = str(row.get("note") or "")
            row["repo"] = row.get("repo") if row.get("repo") in ("", "burn-check") else "poll"
            row["note"] = note if note == "" or note.startswith("collector;") else ""
        out.append(row)
    return out


def _fmt_table(title: str, stats: list[WindowStat]) -> list[str]:
    lines = [title,
             f"{'window start':<18}{'jobs':>5}{'tokens':>12}{'from':>6}{'to':>6}{'rise':>6}{'tokens per 1%':>15}  note"]
    for s in stats:
        pp = f"{s.per_point:,.0f}" if s.per_point is not None else "-"
        note = []
        if s.rise < MIN_RISE:
            note.append(f"rise under {MIN_RISE:g}, not summarised")
        if s.capped:
            note.append("bar hit 100")
        lines.append(f"{s.start:<18}{s.jobs:>5}{s.tokens:>12,}{s.first:>6g}{s.last:>6g}{s.rise:>6g}{pp:>15}  {'; '.join(note)}")
    return lines


def _fmt_summary(label: str, summary: dict) -> str:
    if summary["median"] is None:
        return f"{label}: no window with at least {MIN_RISE:g} points of rise; no figure."
    text = (f"{label}: {summary['windows']} windows with at least {MIN_RISE:g} points of rise; "
            f"median {summary['median']:,.0f} tokens per 1%, min {summary['min']:,.0f}, "
            f"max {summary['max']:,.0f}, pooled {summary['pooled']:,.0f}")
    if summary["uncapped_median"] is not None and summary["uncapped_windows"] != summary["windows"]:
        text += f"; without windows that hit 100: {summary['uncapped_windows']} windows, median {summary['uncapped_median']:,.0f}"
    return text


def report(result: Result) -> str:
    lines = [f"codex burn jobs seen {result.jobs_seen}, kept {len(result.kept)}, "
             f"dropped (crossed a window reset) {result.dropped}, unusable (no reading) {result.unusable}", ""]
    lines += _fmt_table("5-hour window", result.five_hour)
    lines += ["", _fmt_summary("5-hour", summarise(result.five_hour)), ""]
    lines += _fmt_table("Weekly window", result.seven_day)
    lines += ["", _fmt_summary("weekly", summarise(result.seven_day))]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2:
        print("usage: derive_codex.py <limits.jsonl> <rows-used-out.jsonl>", file=sys.stderr)
        return 2
    result = derive(load_rows(argv[0]))
    with open(argv[1], "w", encoding="utf-8", newline="\n") as handle:
        for row in _generalise(result):
            handle.write(json.dumps(row) + "\n")
    print(report(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
