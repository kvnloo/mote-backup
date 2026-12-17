"""Recall by search, not by loading. grep names the files that hold a word of the query, and what comes back is the
lines around the hits that share the most words with it, never a file whole. With a part of a file comes the head of
that file, the text before its first empty line, so the part says what it is a part of. A file beside the SKILL.md of
a skill is a part of that skill, and comes with the head of that entry too. No index: the files are it.

It searches the Markdown of the whole home, so it knows no memory, skill or problem by name, and a folder that a home
makes up for itself is searched like the rest. Left out is what is not knowledge: SOUL.md, which the prompt has whole,
the calendar, which is a list of jobs, and the transcripts."""
import re
import subprocess

from .home import HOME

BEFORE, AFTER, HEAD = 2, 6, 400  # lines shown before and after a hit, and the most characters of the head of a file


def parts(lines, terms):
    """The windows of lines around the hits, as (first line, last line, the terms found there). Hits that are near
    each other are one window."""
    start = end = None
    for n, line in enumerate(lines):
        if any(t in line.lower() for t in terms):
            if start is not None and n - BEFORE > end:
                yield start, end
                start = None
            start, end = max(0, n - BEFORE) if start is None else start, min(len(lines) - 1, n + AFTER)
    if start is not None:
        yield start, end


def recall(query, limit=5, width=1200):
    terms = sorted({t for t in re.findall(r"\w+", query.lower()) if len(t) > 2})
    if not terms:
        return "nothing found"
    found = subprocess.run(["grep", "-rliIE", "--include=*.md", "--exclude=SOUL.md", "--exclude-dir=calendar", "--exclude-dir=sessions",
                            "--exclude-dir=.git", "|".join(terms), "."], cwd=HOME, capture_output=True, text=True).stdout.split("\n")
    hits = []
    for name in sorted(f.removeprefix("./") for f in found if f):
        try:
            lines = (HOME / name).read_text(errors="replace").splitlines()
        except OSError:
            continue
        for start, end in parts(lines, terms):
            low = "\n".join(lines[start:end + 1]).lower()
            has = [t for t in terms if t in low]
            hits.append((-len(has), -sum(low.count(t) for t in has) / (1 + len(low) / 1000), name, start, end, lines))
    out, last = [], None
    for _, _, name, start, end, lines in sorted(sorted(hits)[:limit], key=lambda h: (h[2], h[3])):  # in reading order
        if name != last:
            head = "\n".join(lines).split("\n\n")[0].strip()[:HEAD]
            entry = next((d / "SKILL.md" for d in (HOME / name).parents if HOME in d.parents and (d / "SKILL.md").is_file()), None)
            if entry and entry != HOME / name:  # a topic of a skill: the entry says what the skill is for, and has its shared rules
                first = entry.read_text(errors="replace").split("\n\n")[0].strip()[:HEAD]
                out.append(f"## {entry.relative_to(HOME)} (the entry of this skill)\n{first}")
            out.append(f"## {name}" + (f"\n{head}" if start else ""))  # a part from the top of the file holds the head
            last = name
        chunk = "\n".join(lines[start:end + 1]).strip()
        out.append(f"[{name}:{start + 1}]\n{chunk[:width]}{' ...' if len(chunk) > width else ''}")
    return "\n\n".join(out) or "nothing found"
