"""The days as line charts: grade, dollars and seconds for each arm, one line each, across the recorded days.

    python benchmarks/history.py                                   # ~/.hermes/cache/mote-daily/history.jsonl
    python benchmarks/history.py --file path/to/history.jsonl --out path/to/history.svg

The history is one JSON object per day, written by the daily comparison: {"day": "...", "rows": {"arm": {...}}}.
Each panel is a line per arm, coloured by harness, so one model can be followed twice: blue for mote, amber for Hermes.
"""
import json
import sys
from pathlib import Path

DEFAULT = Path("~/.hermes/cache/mote-daily/history.jsonl").expanduser()
OUT = Path("~/.hermes/cache/mote-daily/history.svg").expanduser()
PANELS = [("grade", "grade, higher is better", False), ("usd", "dollars a day", True), ("sec", "seconds a day", False)]
BLUE = ["#1f6feb", "#4f9bff", "#7fbaff", "#a8d0ff"]
AMBER = ["#d29922", "#e0b445", "#e8c66d", "#f0d894"]
W, H, PAD = 560, 300, 52


def load(path):
    days = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line:
            try:
                record = json.loads(line)
                if isinstance(record, dict):
                    days.append(record)
            except ValueError:
                pass
    return days


def series(days):
    """{arm: {day: {grade, usd, sec}}}, in the order the arms first appear."""
    out = {}
    for d in days:
        for arm, row in (d.get("rows") or {}).items():
            out.setdefault(arm, {})[d["day"]] = row
    return out


def color(arm):
    hermes = arm.startswith("hermes")
    tier = ["haiku", "sonnet", "opus", "fable"]
    idx = next((i for i, t in enumerate(tier) if t in arm), 0)
    return (AMBER if hermes else BLUE)[idx]


def panel(x, y, key, title, fmt_big):
    out = [f'<text x="{x + PAD}" y="{y + 20}" class="title">{title}</text>']
    vals = [(a, [(day, row.get(key)) for day, row in by.items() if isinstance(row.get(key), (int, float))])
            for a, by in arms.items()]
    vals = [(a, v) for a, v in vals if v]
    if not vals:
        return out
    lo = min(min(v for _, v in pts) for _, pts in vals)
    hi = max(max(v for _, v in pts) for _, pts in vals)
    if hi == lo:
        hi = lo + 1
    days = sorted({d["day"] for d in days_seen})
    at = lambda i: x + PAD + (i / max(1, len(days) - 1)) * (W - 2 * PAD)
    ay = lambda v: y + H - PAD - (v - lo) / (hi - lo) * (H - 2 * PAD)
    for i, day in enumerate(days):
        out.append(f'<text x="{at(i):.0f}" y="{y + H - PAD + 16}" class="tick" text-anchor="middle">{day[5:]}</text>')
    for k in range(4):
        v = lo + (hi - lo) * k / 3
        out.append(f'<line x1="{x + PAD}" y1="{ay(v):.0f}" x2="{x + W - PAD}" y2="{ay(v):.0f}" class="grid"/>')
        out.append(f'<text x="{x + PAD - 8}" y="{ay(v) + 4:.0f}" class="tick" text-anchor="end">'
                   f'{("%.2f" % v) if fmt_big else "%d" % round(v)}</text>')
    for arm, pts in vals:
        path = " ".join(f"{at(days.index(day)):.1f},{ay(v):.1f}" for day, v in pts)
        out.append(f'<polyline points="{path}" fill="none" stroke="{color(arm)}" stroke-width="2"/>')
        for day, v in pts:
            out.append(f'<circle cx="{at(days.index(day)):.1f}" cy="{ay(v):.1f}" r="3" fill="{color(arm)}"/>')
    return out


def main():
    path, out = DEFAULT, OUT
    args = sys.argv[1:]
    if "--file" in args:
        path = Path(args[args.index("--file") + 1]).expanduser()
    if "--out" in args:
        out = Path(args[args.index("--out") + 1]).expanduser()
    if not path.exists():
        print(f"no history at {path}: the daily comparison writes one line a day")
        return 1
    global arms, days_seen
    days_seen = load(path)
    arms = series(days_seen)
    if not days_seen:
        print(f"{path} has no days yet")
        return 1
    h = H * len(PANELS)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{h}" viewBox="0 0 {W} {h}"',
             ' font-family="-apple-system,Segoe UI,Helvetica,Arial,sans-serif">',
             "<style>.title{font-size:13px;font-weight:600;fill:#1f2328}.tick{font-size:9px;fill:#57606a}"
             ".label{font-size:10px;fill:#1f2328}.grid{stroke:#e6eaef;stroke-width:1}</style>",
             f'<rect width="{W}" height="{h}" fill="#ffffff"/>']
    for i, (key, title, big) in enumerate(PANELS):
        parts += panel(0, i * H, key, title, big)
    legend = " ".join(f'<tspan fill="{color(a)}">&#9679; {a}</tspan>' for a in sorted(arms))
    parts.append(f'<text x="16" y="{h - 12}" class="label">{legend}</text>')
    parts.append("</svg>")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(parts))
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
