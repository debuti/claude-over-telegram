"""The plan usage over time: every reading (at most one each few minutes) kept for good in
state/usage_history.jsonl (~70 KB a day), for what may be done with it later;
and charts of it as PNGs: the weeks one over the other from their reset, and the 5-hour session over the last days,
with a coloured asterisk over each burst of use saying which conversation spent most in it (from usage.jsonl)."""

import io
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

EVERY = 240.0  # seconds: readings closer than this to the last one kept aren't kept
CHART_DAYS = 31  # what the charts look back over; the file keeps everything
GAP = 1800.0  # seconds without readings after which the lines break instead of joining the dots
WEEK = 7 * 86400

SURFACE, INK, MUTED, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e6e5e1"
SESSION_COLOUR = "#2a78d6"
# One hue, from the current week (intense) to the oldest ones (towards the surface): sequential, not categorical.
WEEK_REDS = ["#c8102e", "#e0525f", "#eb8a91", "#f2b6b9", "#f6d4d5"]
SESSION = "5-hour session"
# The bursts: hours in which a limit rose at least this much, run together, each marked with an asterisk
# in a strip above 100% (nothing else is drawn there) coloured by the conversation that spent most in it.
BURST = {"week": 2.0, SESSION: 15.0}
BURST_STRIP = 112  # y of the asterisks
# Categorical, away from the lines' red and blue; the conversations past them share OTHER.
BURST_COLOURS = ["#6a3d9a", "#ff7f00", "#2ca02c", "#e7298a", "#00acc1", "#8c510a"]
OTHER = "#9a9893"
# The weekly reset when a reading doesn't carry its own: Friday 20:00 UTC.
FALLBACK_RESET = datetime(2026, 1, 2, 20, tzinfo=timezone.utc).timestamp()

_last_at = 0.0


def record(path: Path, data: dict, now: float | None = None) -> bool:
    """Keep this reading, unless one was kept less than EVERY seconds ago."""
    global _last_at
    from .usage import _label, epoch  # here: usage imports this module

    now = time.time() if now is None else now
    if not _last_at and path.exists():
        _last_at = _tail_time(path)
    if now - _last_at < EVERY:
        return False
    limits = {_label(lim): round(lim.get("percent") or 0, 1) for lim in data.get("limits") or []}
    if not limits:
        return False
    resets = {}
    for lim in data.get("limits") or []:
        try:
            resets[_label(lim)] = round(epoch(lim["resets_at"]))
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps({"t": round(now), "l": limits, "r": resets}, ensure_ascii=False) + "\n")
    _last_at = now
    return True


def _tail_time(path: Path) -> float:
    try:
        with path.open("rb") as f:
            f.seek(max(f.seek(0, 2) - 4096, 0))
            line = f.read().decode(errors="ignore").strip().rsplit("\n", 1)[-1]
        return float(json.loads(line)["t"])
    except (OSError, ValueError, KeyError, IndexError):
        return 0.0


def load(path: Path, since: float) -> list[dict]:
    """The readings since then, as {"t", "l": {label: percent}, "r": {label: reset epoch}}."""
    rows = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
            if row["t"] >= since:
                rows.append({"t": float(row["t"]), "l": row["l"], "r": row.get("r") or {}})
        except (ValueError, KeyError, TypeError):
            continue
    return rows


def week_start(row: dict, label: str) -> float:
    """When the week this reading belongs to began: a week before its reset (to the hour, so the
    reset's jitter doesn't split a week), or the last Friday 20:00 UTC without one."""
    reset = row["r"].get(label)
    if reset:
        return round((reset - WEEK) / 3600) * 3600
    return row["t"] - (row["t"] - FALLBACK_RESET) % WEEK


def _broken(points):
    """(xs, ys) with a NaN where readings stop for longer than GAP, so the line breaks there."""
    xs, ys, prev = [], [], None
    for t, x, y in points:
        if prev is not None and t - prev > GAP:
            xs.append(x)
            ys.append(float("nan"))
        xs.append(x)
        ys.append(y)
        prev = t
    return xs, ys


def _turns(path: Path, since: float) -> list[tuple[float, float, str, float]]:
    """(start, end, conversation, cost) of the turns in usage.jsonl ending since then."""
    out = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            e = json.loads(line)
            end = datetime.fromisoformat(e["at"]).timestamp()  # local time, as usagelog writes it
            if end >= since and e.get("cost"):
                start = end - max(float(e.get("seconds") or 0), 1.0)
                out.append((start, end, str(e["conversation"]), float(e["cost"])))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def bursts(rows: list[dict], label: str, turns: list, threshold: float) -> list[tuple[float, float, str]]:
    """(time, rise, conversation) of each burst of that limit: hours in which it rose at least threshold,
    run together; the conversation is the one whose turns cost most in it (each turn's cost spread
    over its duration), or "" if none ran."""
    rise: dict[int, float] = {}
    prev = None
    for row in rows:
        if label not in row["l"]:
            continue
        if prev and row["t"] - prev[0] <= GAP and row["l"][label] > prev[1]:  # a reset only falls
            rise[int(row["t"] // 3600)] = rise.get(int(row["t"] // 3600), 0.0) + row["l"][label] - prev[1]
        prev = (row["t"], row["l"][label])
    runs: list[list[int]] = []
    for hour in sorted(h for h, r in rise.items() if r >= threshold):
        if runs and hour - runs[-1][-1] <= 1:
            runs[-1].append(hour)
        else:
            runs.append([hour])
    out = []
    for run in runs:
        lo, hi = run[0] * 3600, (run[-1] + 1) * 3600
        spent: dict[str, float] = {}
        for start, end, conv, cost in turns:
            overlap = min(end, hi) - max(start, lo)
            if overlap > 0:
                spent[conv] = spent.get(conv, 0.0) + cost * overlap / (end - start)
        peak = max(run, key=lambda h: rise[h])
        out.append(((peak + 0.5) * 3600, sum(rise[h] for h in run), max(spent, key=spent.get) if spent else ""))
    return out


def _mark_bursts(ax, found: list[tuple[float, float, str]], x_of, rows: list[dict], label: str) -> None:
    """The asterisks in the strip above 100%, each tied by a thin line, under everything else, to the
    reading it marks; and under the chart a legend of whose they are, with the points of the limit each
    one's bursts add up to."""
    if not found:
        return
    total: dict[str, float] = {}
    for _, rise, conv in found:
        total[conv] = total.get(conv, 0.0) + rise
    ranked = sorted(total, key=lambda c: (c == "", -total[c]))
    top = [c for c in ranked if c][: len(BURST_COLOURS)]
    first = {}
    for t, _, conv in found:
        first[conv] = min(t, first.get(conv, t))
    named = sorted(top, key=first.__getitem__)  # in the order they happened, each colour next to a different one
    colour = {c: BURST_COLOURS[i] for i, c in enumerate(named)}
    readings = [(r["t"], r["l"][label]) for r in rows if label in r["l"]]
    for t, _, conv in found:
        level = next((v for rt, v in reversed(readings) if rt <= t), readings[0][1] if readings else 0)
        ax.plot([x_of(t)] * 2, [level, BURST_STRIP], color=colour.get(conv, OTHER), linewidth=0.7,
                alpha=0.6, zorder=-1, clip_on=False)
        ax.plot([x_of(t)], [BURST_STRIP], marker="*", markersize=11, color=colour.get(conv, OTHER),
                markeredgecolor=SURFACE, markeredgewidth=0.6, linestyle="none", zorder=30, clip_on=False)
    rest = sum(total[c] for c in ranked if c not in colour)
    handles = [ax.plot([], [], marker="*", markersize=10, color=colour[c], linestyle="none")[0] for c in named]
    names = [f"{c}  +{total[c]:.0f}%" for c in named]
    if rest:
        handles.append(ax.plot([], [], marker="*", markersize=10, color=OTHER, linestyle="none")[0])
        names.append(f"others  +{rest:.0f}%")
    old = ax.get_legend()
    cols = min(len(names), 3)
    rowwise = [i for c in range(cols) for i in range(c, len(names), cols)]  # matplotlib fills by column
    handles, names = [handles[i] for i in rowwise], [names[i] for i in rowwise]
    ax.legend(handles, names, loc="upper center", bbox_to_anchor=(0.5, -0.1), frameon=False,
              ncol=cols, fontsize=9, handletextpad=0.2, columnspacing=1.2)
    if old:
        ax.add_artist(old)


def _plt():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.size": 10, "text.color": INK, "axes.labelcolor": MUTED,
                         "xtick.color": MUTED, "ytick.color": MUTED})
    return plt


def _style(ax, title: str) -> None:
    ax.set_facecolor(SURFACE)
    ax.set_ylim(0, 120)
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.yaxis.set_major_formatter(lambda v, _: f"{v:.0f}%")
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(length=0)
    ax.set_title(title, loc="left", fontsize=11, color=INK, fontweight="bold")


def _png(fig, plt) -> bytes:
    fig.text(0.99, 0.005, "UTC", ha="right", va="bottom", fontsize=8, color=MUTED)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=SURFACE)
    plt.close(fig)
    return buf.getvalue()


def weekly_chart(path: Path, now: float | None = None, turns: Path | None = None) -> bytes | None:
    """PNG with one panel per weekly limit: x the week from its reset, one line per week, the current one
    intense red and the older ones fading, and this week's bursts. None without readings."""
    now = time.time() if now is None else now
    rows = load(path, now - CHART_DAYS * 86400)
    spent = _turns(turns or path.with_name("usage.jsonl"), now - 8 * 86400)
    labels = sorted({x for row in rows for x in row["l"] if x != SESSION},
                    key=lambda x: (x != "Week, all models", x))
    if not rows or not labels:
        return None
    plt = _plt()
    fig, axes = plt.subplots(len(labels), 1, figsize=(9, 3.6 * len(labels)), squeeze=False,
                             facecolor=SURFACE, dpi=150)
    for ax, label in zip(axes[:, 0], labels, strict=True):
        weeks: dict[float, list] = {}
        for row in rows:
            if label in row["l"]:
                start = week_start(row, label)
                weeks.setdefault(start, []).append((row["t"], (row["t"] - start) / 86400, row["l"][label]))
        starts = sorted(weeks, reverse=True)[: len(WEEK_REDS)]
        for i, start in reversed(list(enumerate(starts))):  # the current one drawn last, on top
            xs, ys = _broken(weeks[start])
            name = "This week" if i == 0 else f"From {datetime.fromtimestamp(start, timezone.utc):%b %d}"
            ax.plot(xs, ys, color=WEEK_REDS[i], linewidth=2.2 if i == 0 else 1.6, solid_capstyle="round",
                    label=f"{name}  {weeks[start][-1][2]:.0f}%", zorder=10 - i)
            if i == 0:  # its value at its end: colour alone doesn't say which line is which
                ax.annotate(f"{ys[-1]:.0f}%", (xs[-1], ys[-1]), xytext=(5, 0), textcoords="offset points",
                            va="center", fontsize=9, color=INK, fontweight="bold", zorder=20,
                            bbox={"boxstyle": "round,pad=0.2", "facecolor": SURFACE, "edgecolor": "none"})
        _style(ax, label.replace("Week, ", "Weekly limit, "))
        ax.set_xlim(0, 7)
        first = datetime.fromtimestamp(starts[0], timezone.utc)
        ax.set_xticks(range(8))
        ax.set_xticklabels([f"{first + timedelta(days=d):%a %H:%M}" if d < 7 else "reset" for d in range(8)])
        ax.axvline((now - starts[0]) / 86400, color=GRID, linewidth=1, zorder=0)  # now
        handles, names = ax.get_legend_handles_labels()
        ax.legend(handles[::-1], names[::-1], loc="lower right", bbox_to_anchor=(1, 1), frameon=False,
                  ncol=min(len(names), 3), fontsize=9, borderaxespad=0.2)
        this_week = [r for r in rows if label in r["l"] and week_start(r, label) == starts[0]]
        _mark_bursts(ax, bursts(this_week, label, spent, BURST["week"]),
                     lambda t, s=starts[0]: (t - s) / 86400, this_week, label)
    return _png(fig, plt)


def session_chart(path: Path, days: int = 7, now: float | None = None, turns: Path | None = None) -> bytes | None:
    """PNG of the 5-hour session over the last days, with its bursts; None with fewer than two readings."""
    now = time.time() if now is None else now
    rows = [row for row in load(path, now - days * 86400) if SESSION in row["l"]]
    if len(rows) < 2:
        return None
    plt = _plt()
    import matplotlib.dates as mdates

    fig, ax = plt.subplots(figsize=(9, 3.8), facecolor=SURFACE, dpi=150)
    xs, ys = _broken([(r["t"], datetime.fromtimestamp(r["t"], timezone.utc), r["l"][SESSION]) for r in rows])
    ax.plot(xs, ys, color=SESSION_COLOUR, linewidth=1.6, solid_capstyle="round")
    ax.annotate(f"{ys[-1]:.0f}%", (xs[-1], ys[-1]), xytext=(5, 0), textcoords="offset points",
                va="center", fontsize=9, color=INK, fontweight="bold")
    _style(ax, SESSION)
    start = datetime.fromtimestamp(max(rows[0]["t"], now - days * 86400), timezone.utc)
    end = datetime.fromtimestamp(now, timezone.utc)
    ax.set_xlim(start, end)
    span = (end - start).total_seconds() / 86400
    if span <= 3:
        ax.xaxis.set_major_locator(mdates.HourLocator(byhour=range(0, 24, 6 if span <= 1.5 else 12)))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%a %Hh"))
    else:
        ax.xaxis.set_major_locator(mdates.DayLocator(interval=max(1, round(span / 8))))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%a %d"))
    spent = _turns(turns or path.with_name("usage.jsonl"), now - (days + 1) * 86400)
    _mark_bursts(ax, bursts(rows, SESSION, spent, BURST[SESSION]),
                 lambda t: datetime.fromtimestamp(t, timezone.utc), rows, SESSION)
    return _png(fig, plt)
