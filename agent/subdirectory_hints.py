"""Progressive subdirectory hint discovery: as the agent navigates into
subdirectories via tool calls, load project context files (AGENTS.md, CLAUDE.md)
from them and append to the tool result — context arrives without
touching the system prompt (prompt caching preserved). Complements the startup
CWD-only loading in ``prompt_builder.py``. ``guide_sections.py`` decides which
sections of a large file a call needs."""

import json
import logging
import os
import re
import shlex
from pathlib import Path
from typing import Dict, Any, FrozenSet, List, Optional, Sequence, Tuple

from agent.guide_sections import Guide, shown_lines, task_words
from agent.message_content import flatten_message_text
from agent.prompt_builder import _read_text_with_timeout, _scan_context_content
from agent.search_policy import SEARCH_PRUNE_DIR_NAMES
from agent.tool_dispatch_helpers import _extract_file_mutation_targets
from tools.terminal_tool_sudo import _scan_shell
from utils import file_signature

logger = logging.getLogger(__name__)

# Same filenames as prompt_builder.py, in priority order (first match wins per dir).
_HINT_FILENAMES = ["AGENTS.override.md", "AGENTS.md", "agents.md", "CLAUDE.md", "claude.md"]
# Per-file ceiling for on-demand subdirectory hints. 32 KiB matches Codex's `project_doc_max_bytes` default
# (Claude Code applies none); it is a guard against a stray huge CLAUDE.md in a vendored tree, not a
# target — keep area AGENTS.md files well under it (~8k) because this text lands in a tool result on the first
# touch of that directory. Sections past the ceiling are listed by line range; a single section over it keeps
# head+tail, a marker with the path so the agent can read_file it, and a WARNING in the log (the old 8k silent
# tail-chop cut apps/desktop/AGENTS.md for months unnoticed).
_MAX_HINT_CHARS = 32_000
_PATH_ARG_KEYS = ("path", "file_path", "workdir")
_TASK_ARG_KEYS = ("command", "pattern", "goal", "task")  # what a call says it is about, matched against headings
_TASK_MESSAGES = 3           # newest user messages describing the task ("do it" needs the ones before it)
_TASK_TEXT_CHARS = 2_000     # read from the start of each task text
_COMMAND_TOOLS = {"terminal"}
_MAX_ANCESTOR_WALK = 5  # ancestor levels walked per path — bounds deep-path scans

# Shared with broad recursive search probes so context discovery and search never drift into
# different dependency/cache/build trees (those hold *copies* of context files, never authoritative ones).
_EXCLUDED_DIR_NAMES = SEARCH_PRUNE_DIR_NAMES


_HINT_HEADER = "[Subdirectory context discovered: "
_LINE_NUMBER = re.compile(r"^\d+\|", re.M)
_FILE_TEXT_KEYS = {"read_file": "content", "terminal": "output"}  # where a tool's JSON result shows a file's text


def _file_state(path: Path) -> Optional[Tuple[int, ...]]:
    """Differs after every edit or replacement of the file; None when there is none to read."""
    try:
        return file_signature(path.stat())
    except OSError:
        return None


def _guide_text(content: str, tool_name: Optional[str]) -> str:
    """The guide text one tool result shows the model, normalised for ``Guide.render``; "" when it has none.
    A guide the agent opened itself counts too: the list of skipped sections tells it to."""
    shown = ""
    if key := _FILE_TEXT_KEYS.get(tool_name or ""):
        try:
            result, end = json.JSONDecoder().raw_decode(content)
            shown = result[key].replace("\r", "").removeprefix("\ufeff")
            content = content[end:]  # a hint appended to this result
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    if tool_name == "read_file":
        shown = _LINE_NUMBER.sub("", shown)
    if _HINT_HEADER in content:
        shown += f"\n{content}"
    return shown_lines(shown) if shown else ""


_NAV_COMMANDS = ("cd", "pushd")
_HEREDOC = re.compile(r"""(?<!<)<<(?!<)-?[ \t]*\\?(['"]?)([^\s'"<>;&|()\\]+)\1""")


def _without_heredoc_bodies(cmd: str) -> str:
    """Their text is data, and a stray quote in it would swallow the commands behind it. Drops every body, where
    the guards' ``strip_inert_heredoc_bodies`` keeps any that might run (``ssh``, ``$(cat <<E``)."""
    lines = cmd.split("\n")
    last = {line.strip("\t\r"): index for index, line in enumerate(lines)}
    kept, end = [], -1
    for index, line in enumerate(lines):
        if index <= end:
            continue
        kept.append(line)
        end = index
        for _quote, word in _HEREDOC.findall(line):
            if last.get(word, -1) > end:
                end = next(i for i in range(end + 1, len(lines)) if lines[i].strip("\t\r") == word)
    return "\n".join(kept)


def _bare_word(word: str) -> str:
    """*word* without quotes and backslashes, up to a redirect glued to it (`cd repo>/dev/null`)."""
    lexer = shlex.shlex(word, posix=True, punctuation_chars="<>")
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        return lexer.get_token() or ""
    except ValueError:
        return ""  # its quote never closes


def _nav_targets(cmd: str) -> List[str]:
    """Operands of `cd` / `pushd` that begin a shell segment. `cd -` and bare `cd` yield nothing."""
    cmd = _without_heredoc_bodies(cmd).replace("\\\n", " ")
    if not any(command in cmd for command in _NAV_COMMANDS):
        return []
    targets, operand_next, after_paren = [], False, False
    for kind, start, end, begins_command in _scan_shell(cmd):
        word = cmd[start:end]
        if kind == "op" or word == "\n":
            operand_next, after_paren = False, word == ")"
        elif kind == "word" and (operand_next or begins_command or after_paren):  # `x) cd repo;;` in a `case`
            word, after_paren = _bare_word(word), False
            if not operand_next:
                operand_next = word in _NAV_COMMANDS
            elif not word.startswith("-"):
                targets.extend(filter(None, [word]))
                operand_next = False
    return targets


class SubdirectoryHintTracker:
    """Load the guide sections each tool call needs and the chat does not show yet.

    Usage: after each tool call, ``hints = tracker.check_tool_call(name, args)``
    and append the returned text to the tool result. ``last_loaded_paths``
    holds the display paths of the files that call loaded (structured detail
    for the progress card — never parsed back out of the hint text).

    ``transcript`` is ``(live messages, system prompt)``. What is already loaded is read from
    there, never remembered: a resumed chat or a fresh agent repeats nothing, and a section that
    compaction removed can load again. Without one, the tracker counts what it returned itself.
    """

    def __init__(self, working_dir: Optional[str] = None, *, enabled: bool = True):
        # ``enabled=False`` mirrors ``skip_context_files``: a session that opted out of
        # AGENTS.md/CLAUDE.md injection at startup must not get the same files spliced into
        # tool results later — cron jobs relaying exact stdout leaked them to chat (#9441).
        self.enabled = enabled
        self.working_dir = Path(working_dir or os.getcwd()).resolve()
        self.transcript: Optional[Tuple[Sequence[Dict[str, Any]], Optional[str]]] = None
        self.last_loaded_paths: List[str] = []
        self._guides: Dict[Path, Tuple[Any, Optional[Guide]]] = {}  # directory -> (state of its hint files, guide)
        self._shown: Dict[str, str] = {}  # tool result -> its guide text, for the rows of the live transcript
        self._returned: List[str] = []
        # The working dir's own guide is startup context (a copy of it elsewhere must not repeat it).
        self._startup = self._read_startup_guide() if enabled else ""

    def _read_startup_guide(self) -> str:
        for filename in _HINT_FILENAMES:
            try:
                return shown_lines((self.working_dir / filename).read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError):
                continue
        return ""

    def check_tool_call(self, tool_name: str, tool_args: Dict[str, Any]) -> Optional[str]:
        """Return the guide text this call needs and the chat lacks, or None;
        record the loaded files' display paths on ``last_loaded_paths``."""
        self.last_loaded_paths = []
        if not self.enabled:
            return None
        touched = self._touched_paths(tool_name, tool_args)
        # A name with a dot is a file that may be gone by now, unless a directory has that name.
        folders = {
            path.parent if os.path.isfile(path) or path.suffix and not os.path.isdir(path) else path for path in touched
        }
        directories = {d for folder in folders for d in self._guide_directories(folder)}
        directories = [d for d in directories if self._guide(d)]
        if not directories:
            return None
        visible, words, hints = self._visible_guide_text(), self._task_words(tool_args), []
        names = [f"{path.as_posix()}/" for path in touched]
        # Outermost first: a repository's general rules read before an area's.
        for directory in sorted(directories, key=lambda d: (len(d.parts), d)):
            if text := self._load_hints_for_directory(directory, names, words, visible):
                hints.append(text)
                visible.append(f"\n{text}\n")
        if self.transcript is None:
            self._returned.extend(f"\n{text}\n" for text in hints)
        return "\n\n" + "\n\n".join(hints) if hints else None

    def _visible_guide_text(self) -> List[str]:
        """Guide text the model can see now: the system prompt and earlier tool results."""
        if self.transcript is None:
            return [self._startup, *self._returned]
        messages, system_prompt = self.transcript
        rows = [
            (flatten_message_text(m.get("api_content") or m.get("content")), m.get("tool_name") or m.get("name"))
            for m in messages if m.get("role") == "tool"
        ]
        # Rebuilt per call, so it holds exactly the live rows and each is only parsed once.
        self._shown = {
            text: self._shown[text] if text in self._shown else _guide_text(text, name) for text, name in rows
        }
        startup = shown_lines(system_prompt) if isinstance(system_prompt, str) else self._startup
        return [startup, *filter(None, self._shown.values())]

    def _task_words(self, tool_args: Dict[str, Any]) -> FrozenSet[str]:
        """Words of the newest user messages and of the call itself (paths in a command are touched files, not words)."""
        messages = self.transcript[0] if self.transcript else ()
        asked = [flatten_message_text(m.get("content")) for m in messages if m.get("role") == "user"]
        named = {k: v for k in _TASK_ARG_KEYS if isinstance(v := tool_args.get(k), str)}
        if "command" in named:
            named["command"] = " ".join(w for w in named["command"].split() if "/" not in w and "." not in w)
        return task_words(" ".join(text[:_TASK_TEXT_CHARS] for text in (*asked[-_TASK_MESSAGES:], *named.values())))

    def _touched_paths(self, tool_name: str, args: Dict[str, Any]) -> List[Path]:
        """Every path the call's arguments name, in order."""
        touched: Dict[Path, None] = {}
        for raw in (*map(args.get, _PATH_ARG_KEYS), *_extract_file_mutation_targets(tool_name, args)):
            if isinstance(raw, str) and raw.strip() and (path := self._resolve(raw, self.working_dir)):
                touched[path] = None
        cmd = args.get("command")
        if tool_name in _COMMAND_TOOLS and isinstance(cmd, str):
            workdir = args.get("workdir")
            base = self._resolve(workdir, self.working_dir) if isinstance(workdir, str) and workdir else None
            self._add_command_paths(cmd, base or self.working_dir, touched)
        return list(touched)

    @staticmethod
    def _resolve(raw_path: str, base: Path) -> Optional[Path]:
        try:
            return (base / Path(raw_path).expanduser()).resolve()
        except (OSError, ValueError, RuntimeError):
            return None

    def _add_command_paths(self, cmd: str, base: Path, touched: Dict[Path, None]) -> None:
        """Add path-like tokens (contain / or .; not flags or URLs) of a shell command. A relative one counts from
        the command's start directory, and from each directory it changes to that holds the file or its folder."""
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        # `cd backend && ls`: a bare directory name has no `/` or `.`, so the generic filter below drops
        # it; the operand of a navigation command is a path by construction (#11032). Only a `cd` at the
        # START of a shell segment counts (`echo cd backend` is prose); punctuation-aware tokenizing keeps
        # a quoted `'backend;'` literal while splitting bare `backend;ls` at the operator.
        tokens = [
            token for token in dict.fromkeys(tokens)
            if not token.startswith(("-", "http://", "https://", "git@")) and ("/" in token or "." in token)
        ]
        # Subshells, `cd -` and `popd` return to an earlier directory, so each `cd` may start from any of them.
        starts = {base: None}
        for target in _nav_targets(cmd):
            for start in list(starts):
                moved = self._resolve(target, start)
                if moved and os.path.isdir(moved):
                    starts[moved] = touched[moved] = None
        # A long file list or a heredoc body holds thousands of tokens in few folders: resolve each folder once.
        folders: Dict[Tuple[Path, str], Optional[Path]] = {}
        for token in tokens:
            folder, name = os.path.split(token)
            if name == "..":
                folder, name = token, ""
            for start in [base] if token.startswith(("/", "~")) else starts:
                if (start, folder) not in folders:
                    # Few of the directories hold the folder, and resolving is far slower than asking the disk.
                    exists = start == base or os.path.isdir(os.path.join(start, folder))
                    folders[start, folder] = self._resolve(folder, start) if exists else None
                if (found := folders[start, folder]) is None:
                    continue
                path = found / name
                if os.path.islink(path):
                    path = self._resolve(str(path), start)
                if path and (folder or start == base or os.path.lexists(path)):
                    touched[path] = None

    def _guide_directories(self, folder: Path) -> List[Path]:
        """Directories whose guide applies in *folder*: itself and its ancestors (up to
        ``_MAX_ANCESTOR_WALK`` levels, below the working dir), so reading
        ``project/src/main.py`` still discovers ``project/AGENTS.md``."""
        found = []
        for candidate in (folder, *folder.parents)[:_MAX_ANCESTOR_WALK]:
            if candidate == self.working_dir:
                break
            if self._is_valid_subdir(candidate):
                found.append(candidate)
        return found

    def _within_working_dir(self, path: Path) -> bool:
        """Reject paths outside the working-dir tree: loading ~/.codex/AGENTS.md
        or ~/.claude/CLAUDE.md would mix another agent's instructions into this
        session. Falls back to an ancestor check when ``is_relative_to`` fails."""
        try:
            return path.is_relative_to(self.working_dir)
        except (OSError, ValueError):
            try:
                path.relative_to(self.working_dir)
                return True
            except ValueError:
                return False

    def _is_valid_subdir(self, path: Path) -> bool:
        """Directory inside the working-dir tree, not the working dir itself, not an excluded copy dir."""
        try:
            if not path.is_dir():
                return False
        except OSError:
            return False
        return path != self.working_dir and self._within_working_dir(path) and not self._is_excluded(path)

    def _is_excluded(self, path: Path) -> bool:
        """True when a segment *below* the working dir is an excluded copy dir
        (a user deliberately working inside ``vendor/`` keeps that segment legitimate)."""
        try:
            rel_parts = path.relative_to(self.working_dir).parts
        except ValueError:
            return True  # outside the tree — already rejected upstream
        return any(part in _EXCLUDED_DIR_NAMES for part in rel_parts)

    def _load_hints_for_directory(
        self, directory: Path, touched: Sequence[str] = (), words: FrozenSet[str] = frozenset(),
        visible: Sequence[str] = (),
    ) -> Optional[str]:
        """What the guide in *directory* adds to the *visible* text for a call that touched *touched* (POSIX paths
        ending in ``/``), or None."""
        guide = self._guide(directory)
        if guide is None:
            return None
        prefix = f"{directory.as_posix()}/"
        below = [name[len(prefix):-1] or "." for name in touched if name.startswith(prefix)]
        text = guide.render(below, words, visible)
        if text:
            self.last_loaded_paths.append(guide.path)
            logger.debug("Loaded subdirectory hints from %s", guide.path)
        return text

    def _guide(self, directory: Path) -> Optional[Guide]:
        """The guide in *directory*, read again only when one of its hint files changed."""
        state = [_file_state(directory / filename) for filename in _HINT_FILENAMES]
        if directory not in self._guides or self._guides[directory][0] != state:
            self._guides[directory] = (state, self._read_guide(directory))
        return self._guides[directory][1]

    def _read_guide(self, directory: Path) -> Optional[Guide]:
        """Parse the first non-empty hint file in *directory* (first match wins per directory)."""
        if not self._within_working_dir(directory):
            logger.debug("Skipping hint files in %s — outside working_dir %s", directory, self.working_dir)
            return None
        for filename in _HINT_FILENAMES:
            hint_path = directory / filename
            shown_path = self._display_path(hint_path)
            try:
                content = _read_text_with_timeout(hint_path) if hint_path.is_file() else None
                if content and content.strip():
                    # Same security scan as startup context loading. A blocked guide leaves only the notice, so
                    # the notice carries the path: two of them are two guides the agent did not get.
                    return Guide(_scan_context_content(content, shown_path), shown_path, filename, _MAX_HINT_CHARS)
            except Exception as exc:
                logger.debug("Could not read %s: %s", hint_path, exc)
        return None

    def _display_path(self, hint_path: Path) -> str:
        """Working-dir-relative, else ``~/``-relative (POSIX rendering so Windows
        never shows ``~/AppData\\Local\\...`` chimeras), else absolute."""
        try:
            return str(hint_path.relative_to(self.working_dir))
        except (ValueError, RuntimeError):
            pass
        try:
            return "~/" + hint_path.relative_to(Path.home()).as_posix()
        except (ValueError, RuntimeError):
            return str(hint_path)
