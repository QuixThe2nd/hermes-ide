"""Split a Markdown guide (AGENTS.md and its alternatives) at its headings and render the sections one call needs.

A guide says when a section loads with an HTML comment on the line below its heading:

    <!-- guide: core -->                              on first contact with the guide
    <!-- guide: paths=gateway/*,tests/gateway/* -->   when a matching file is touched

Paths are relative to the guide's directory and ``*`` also crosses ``/``. A marker covers the section's
subsections until one carries its own. Any section also loads when the task or the call names its heading, and in a
guide without markers when its text names a touched path. Whatever stays out is listed with its line range.
A small guide without markers loads whole.

The content scan reads markers too, and a comment with "secret", "system", "hidden", "ignore" or "override" in it
blocks the whole guide: write ``*_scope.py``, not ``secret_scope.py``.
"""

import hashlib
import math
import re
from dataclasses import dataclass, field
from fnmatch import translate
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from agent.prompt_builder import _truncate_content

# An unmarked guide up to this size loads whole: guessing at sections would save less than it risks.
_WHOLE_GUIDE_CHARS = 16_000
_MAX_LIST_CHARS = 8_000   # neighbouring sections merge until naming all of them fits
_MIN_CUT_CHARS = 4_000    # less room than this is not worth cutting a section that is too large to load whole
_PROBE_CHARS = 500        # how much of each end of such a cut must still stand in the chat
_HEADING_MATCH = 0.7      # share of a heading's (rarity-weighted) words the task must name
_MAX_HEADING_MATCHES = 3  # best headings per call, so a long task text cannot pull in the whole guide

# Guides come from any checkout: each pattern stays linear on a long line that almost matches.
_MARKER = re.compile(r"^[ \t]*<!--[ \t]*guide:[ \t]*(?:(core)[ \t]*|paths=([^\n>]+))-->[ \t]*(?:\n|\Z)", re.M)
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+\S")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_PATH_LIKE = re.compile(r"(?<![\w.*-])(?:[\w.*-]+/)+[\w.*-]*|(?<![\w*-])[\w*-]+\.\w+")
_STOP_WORDS = frozenset(
    "about after all also and any are because been before but can could does don each every for from get had has have how "
    "into its just may more most must never new not now one only other our out over same should some such than that the "
    "their them then there these they this those too use very want was were what when where which while who why will with "
    "would you your".split())
_SUFFIX_WORDS = {
    "py": "python", "go": "golang", "ts": "typescript", "tsx": "typescript react", "js": "javascript",
    "jsx": "javascript react", "rs": "rust", "rb": "ruby", "kt": "kotlin", "cs": "csharp", "sql": "database",
}


def strip_markers(text: str) -> str:
    return _MARKER.sub("", text)


def shown_lines(text: str) -> str:
    """*text* as ``Guide.render`` compares it: whole lines, without markers or whitespace at their ends."""
    return "\n" + strip_markers("\n".join(map(str.rstrip, text.split("\n")))) + "\n"


def _shows(seen: str, text: str) -> bool:
    """Whether *seen* holds *text* as whole lines. Tools strip what they show, so the first may have lost its indent."""
    at = seen.find(f"{text}\n")
    while at >= 0 and seen[seen.rfind("\n", 0, at) + 1:at].strip():
        at = seen.find(f"{text}\n", at + 1)
    return at >= 0


def task_words(text: str) -> FrozenSet[str]:
    """Lower-case words without filler or inflection: ``testing`` = ``tests``, ``caching`` = ``cache``."""
    return frozenset(
        re.sub(r"(?<=\w{3})(?:ing|ed|ie|e|y)?s?$", "", word, count=1)
        for word in re.findall(r"[a-z][a-z0-9]{2,}", text.lower()) if word not in _STOP_WORDS
    )


@dataclass(frozen=True)
class Section:
    heading: str          # the heading line as written, or "first … last" when merged
    first: int            # 1-based line range in the file
    last: int
    text: str             # verbatim, without marker lines and trailing whitespace
    core: bool = False
    paths: Tuple[str, ...] = ()
    parents: Tuple[int, ...] = ()  # first lines of the enclosing sections
    scope: int = 0        # first line of the section whose marker applies here, 0 for none
    digest: str = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "digest", hashlib.sha256(self.text.strip().encode("utf-8")).hexdigest()[:8])

    @property
    def list_line(self) -> str:
        """Names the section by content, so a copy whose lines moved is recognised as already listed."""
        return f"- lines {self.first}-{self.last}: {self.heading} [{self.digest}]"


def _heading_lines(lines: Sequence[str]) -> List[Tuple[int, int]]:
    """``(line index, level)`` of every ATX heading outside a code fence."""
    found, fence = [], ""
    for index, line in enumerate(lines):
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
        elif mark and not (mark[1][0] == "`" and "`" in mark[2]):
            fence = mark[1]
        elif heading := _HEADING.match(line):
            found.append((index, len(heading[1])))
    return found


def _merge(pair: Sequence[Section]) -> Section:
    a, b = pair[0], pair[-1]
    if a is b:
        return a
    return Section(f"{a.heading.split(' … ')[0]} … {b.heading.split(' … ')[-1]}", a.first, b.last,
                   f"{a.text}\n{b.text}", a.core or b.core, a.paths + b.paths, a.parents, a.scope)


def _split(text: str) -> List[Section]:
    lines = [line.rstrip() for line in text.rstrip().split("\n")]
    starts = _heading_lines(lines)
    if not starts or any(line.strip() for line in lines[:starts[0][0]]):
        starts.insert(0, (next((i for i, line in enumerate(lines) if line.strip()), 0), 0))
    sections: List[Section] = []
    open_sections: List[Tuple[int, Section]] = []  # (level, section) from the outermost heading inwards
    for (start, level), (end, _) in zip(starts, [*starts[1:], (len(lines), 0)]):
        while open_sections and open_sections[-1][0] >= level:
            open_sections.pop()
        below = next((line for line in lines[start + 1:end] if line.strip()), "")
        marker = _MARKER.fullmatch(below) if level else None
        outer = open_sections[-1][1] if open_sections else None
        core, paths, scope = (outer.core, outer.paths, outer.scope) if outer else (False, (), 0)
        if marker:
            scope, core = start + 1, bool(marker[1])
            paths = tuple(p.strip() for p in (marker[2] or "").split(",") if p.strip())
        section = Section(
            lines[start].strip()[:100] if level else "Introduction", start + 1, end,
            strip_markers("\n".join(lines[start:end])), core, paths, tuple(s.first for _, s in open_sections), scope,
        )
        sections.append(section)
        open_sections.append((level, section))
    while len(sections) > 1 and sum(len(s.list_line) + 1 for s in sections) > _MAX_LIST_CHARS:
        sections = [_merge(sections[i:i + 2]) for i in range(0, len(sections), 2)]
    return sections


def _mentions(text: str) -> Tuple[FrozenSet[str], Tuple[str, ...]]:
    """``(names, globs)`` of the paths a guide section writes. A name is a file, the end of its path, or a directory
    above it (``dir/``): the forms ``_path_names`` gives a touched path, so matching is a lookup."""
    names, globs = set(), set()
    for mention in set(_PATH_LIKE.findall(text)):
        mention = mention.removeprefix("./").rstrip(".")
        if not re.search(r"\w", mention):
            continue  # "../" or the end of a comment points at nothing
        folder = [mention.rstrip("*/") + "/"] if "/" in mention else []
        if "*" in mention:
            globs.update([mention, f"*/{mention}", *(f"{f}*" for f in folder)])
        else:
            names.update([mention, *folder])
    return frozenset(names), tuple(sorted(globs))


def _path_names(paths: Iterable[str]) -> FrozenSet[str]:
    names = set()
    for path in paths:
        parts = path.split("/")
        for i in range(len(parts)):
            tail = "/".join(parts[i:])
            names |= {tail, f"{tail}/", "/".join(parts[:i + 1]) + "/"}
    return frozenset(names)


class Guide:
    """One parsed guide file. ``path`` is how the chat sees it; *ceiling* bounds each rendering."""

    def __init__(self, text: str, path: str, filename: str, ceiling: int):
        self.path, self._filename = path, filename
        self._sections = _split(text)
        self._room = ceiling - (sum(len(s.list_line) + 1 for s in self._sections) if len(self._sections) > 1 else 0)
        self._marked = any(s.scope for s in self._sections)
        self._whole = not self._marked and len(text) <= _WHOLE_GUIDE_CHARS
        # The project's or area's own name is in every task; on its own it points at no section.
        title = self._sections[0].heading
        self._title_words = task_words(title) if title.startswith("# ") else frozenset()
        self._heading_words: Dict[int, Dict[str, float]] = {}  # section index -> word -> rarity
        self._names: List[FrozenSet[str]] = []  # per section: the paths its text writes, in a guide without markers
        self._globs: List[Optional[re.Pattern]] = []  # per section: its marker, or the globs its text writes
        if self._whole:
            return
        texts = [task_words(s.text) for s in self._sections]
        for index, section in enumerate(self._sections):
            self._heading_words[index] = {
                word: math.log(1 + len(texts) / sum(word in t for t in texts))
                for word in sorted(task_words(strip_markers(section.heading)) & texts[index])
            }
            names, globs = (frozenset(), section.paths) if self._marked else _mentions(section.text)
            self._names.append(names)
            self._globs.append(re.compile("|".join(map(translate, globs))) if globs else None)

    def _wanted(self, touched: Sequence[str], words: FrozenSet[str]) -> List[int]:
        """Section indexes this call needs, most important first: core, touched paths, heading words."""
        everything = range(len(self._sections))
        if self._whole:
            return list(everything)
        # A touched directory matches ``dir/*`` as well.
        targets = [t for path in touched for t in (path, path + "/")]
        names = _path_names(touched)
        by_path = [
            i for i in everything
            if not names.isdisjoint(self._names[i]) or (globs := self._globs[i]) and any(map(globs.match, targets))
        ]
        path_words = task_words(" ".join(
            f"{path} {_SUFFIX_WORDS.get(path.rpartition('.')[2], '')}" for path in touched))
        scored = []
        for i in everything[1:]:
            weights = self._heading_words[i]
            # A path marker already says which files a section is for; their names do not overrule it.
            named = words if self._sections[i].paths else words | path_words
            named &= weights.keys()
            hit = sum(weights[word] for word in sorted(named))
            if named - self._title_words and hit >= _HEADING_MATCH * sum(weights.values()):
                scored.append((-hit, i))
        # A matched heading brings its subsections, where the rules often sit, except those with their own marker.
        best = {(self._sections[i].first, self._sections[i].scope) for _, i in sorted(scored)[:_MAX_HEADING_MATCHES]}
        by_word = [
            i for i, s in enumerate(self._sections) if any((line, s.scope) in best for line in (s.first, *s.parents))
        ]
        core = [i for i in everything if i == 0 or self._sections[i].core]
        return list(dict.fromkeys([*core, *by_path, *by_word]))

    def _visible(self, section: Section, visible: Iterable[str]) -> bool:
        """Whether the chat shows this section: all of it, or the two ends ``render`` cuts one over the ceiling to."""
        text = section.text.strip()
        ends = (text[:_PROBE_CHARS], f"[{section.digest}]]", text[-_PROBE_CHARS:]) if len(text) > self._room else ()
        return any(_shows(seen, text) or ends and all(part in seen for part in ends) for seen in visible)

    def render(self, touched: Sequence[str], words: FrozenSet[str], visible: Sequence[str]) -> Optional[str]:
        """Text to add for a call that touched *touched* (paths relative to the guide), or None.

        *visible* is the guide text the model can already see, each entry as ``shown_lines`` gives it.
        """
        room, chosen, repeated = self._room, {}, 0
        added = set()  # a guide may hold one text twice; under another parent it is another rule
        for index in self._wanted(touched, words):
            section = self._sections[index]
            if self._visible(section, visible) or (section.digest, section.parents) in added:
                repeated += 1
                continue
            text = section.text
            if len(text) > room:
                # Fits an uncut rendering later, or too little room left to be worth cutting: listed below.
                if len(text) <= self._room or room < _MIN_CUT_CHARS:
                    continue
                # The notice names the section by its content: a copy that differs in the middle is not this one.
                text = _truncate_content(
                    text.strip(), self._filename, max_chars=room, queue_warning=False,
                    read_path=f"{self.path}, lines {section.first}-{section.last} [{section.digest}]")
            chosen[index] = text
            added.add((section.digest, section.parents))
            room -= len(text)
        skipped = [
            s.list_line for i, s in enumerate(self._sections)
            if (s.digest, s.parents) not in added
            and not any(f"[{s.digest}]" in seen for seen in visible) and not self._visible(s, visible)
        ]
        if not chosen and not skipped:
            return None
        parts = [f"[Subdirectory context discovered: {self.path}]"]
        if chosen:
            parts.append("\n".join(chosen[i] for i in sorted(chosen)).strip())
        if chosen and repeated:
            parts.append(f"\n[{repeated} more matching section(s) of this guide are already in this chat.]")
        if skipped:
            parts.append(
                f"\n[Sections of {self.path} not loaded. They load when a call touches their area; to open one now, "
                "read_file that path with offset = first line and limit = number of lines.]")
            parts.extend(skipped)
        return "\n".join(parts)
