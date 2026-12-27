"""Gateway lifecycle guard for cron job creation.

A cron job that restarts/stops the gateway from inside the gateway (``hermes gateway restart``,
``launchctl kickstart ai.hermes.gateway``, ``systemctl restart hermes-gateway``) kills the process,
the supervisor revives it, auto-resume re-runs the turn: a SIGTERM-respawn loop.
``cron.jobs.create_job`` rejects such specs on every creation path. Patterns are command-shaped —
anchored on concrete command identifiers — so they cannot fire on prose. Defence-in-depth layer.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import stat
import sys
from pathlib import Path
from typing import Callable, Iterator, Optional

from hermes_constants import CLI_COMMAND_NAMES

logger = logging.getLogger(__name__)


class GatewayLifecycleBlocked(ValueError):
    """Raised when a cron job spec contains a gateway-lifecycle command."""


# Shell-level command shapes that target the gateway lifecycle; each branch is anchored on a
# concrete command identifier so it fires only on command-shaped strings, never prose.
_GATEWAY_LIFECYCLE_PATTERN = re.compile(
    r"(?i)"
    # Branch A: destructive `hermes gateway` ops. `start` is excluded: starting from inside a
    # gateway is benign and a job may legitimately start a sibling profile. The lookbehind keeps
    # `hermes` from being a path component or word tail (`/docs/hermes gateway restart-notes.md`)
    # while every real command position (text start, whitespace, `;`/`&`/`|`, `$(`, backtick,
    # U+FFFD) still matches.
    # See #77173.
    # Windows spells the CLI with a launcher suffix (`hermes.exe`, npm-style `hermes.cmd`/`.ps1`);
    # same command, so the suffix is optional here.
    r"(?:(?<![/\w.\-])(?:hermes|mesmer)(?:\.(?:exe|cmd|bat|com|ps1))?\s+gateway\s+(?:restart|stop|uninstall)\b)"
    # Branch B: launchctl ops anchored on a hermes-gateway label so unrelated hermes services stay
    # unblocked. `submit`/`bootstrap` register a NEW keepalive job wrapping an arbitrary helper (a
    # laundered restart); neutral-label submissions are caught by
    # `contains_launchctl_submit_command`. `bootout`/`remove`/`disable` are the
    # modern/legacy/durable forms of `unload`.
    # `submit` and `bootstrap` are included alongside the direct verbs (kickstart/etc.): `launchctl submit
    # -l ai.hermes.gateway-<suffix> -- <helper-script>` (or `launchctl bootstrap gui/<uid> <plist>`) creates
    # a NEW keepalive job wrapping an arbitrary helper, which is how a blocked direct restart/kill gets
    # laundered into a persistent restart loop instead (#62891) — same foot-gun, indirect shape.
    # Neutral-label submissions that dodge this text anchor are caught separately by
    # `contains_launchctl_submit_command` (execution-aware, label-independent). `bootout`/`remove`/`disable`
    # sit alongside `unload`: Apple deprecated load/unload in favour of bootstrap/bootout, so `bootout` is
    # the modern spelling of an already-listed verb, `remove` is its legacy sibling, and `disable` is what
    # makes an unload durable across boots. Omitting them left the bypassable approval layer
    # (tools/approval.py, skipped on force=True) as the only cover, while this hard block — documented as
    # "force=True cannot help here" — let them through (#80260).
    r"|(?:launchctl\s+(?:kickstart|unload|load|stop|restart|submit|bootstrap|bootout|remove|disable)\b[^\n]*\bhermes[.\-]?gateway)"
    # Branch C: systemctl ops on a hermes-gateway unit.
    r"|(?:systemctl\s+(?:-\S+\s+)*(?:restart|stop|start)\b[^\n]*\bhermes[.\-]?gateway)"
    # Branch D: pkill/kill of the gateway process, both token orders. Leading \b keeps "skill" from
    # matching as "kill".
    # `taskkill` / `Stop-Process` are the Windows spellings of the same operation; `\bp?kill\b`
    # cannot reach inside `taskkill`, so they are named outright. Service-control forms (`net stop`,
    # `sc stop`) presuppose a service install this guard has no evidence of and stay uncovered.
    r"|(?:\b(?:p?kill|taskkill|stop-process)\b[^\n]*\b(?:hermes|mesmer)\b[^\n]*\bgateway)"
    r"|(?:\b(?:p?kill|taskkill|stop-process)\b[^\n]*\bgateway\b[^\n]*\b(?:hermes|mesmer))"
)

# Branch E: process killers whose TARGET is the interpreter image hosting the gateway. A supervised
# gateway is literally `python.exe` / `python3.12` (`python -m hermes_cli.main gateway run`), so
# `taskkill /F /IM python.exe`, `pkill -9 python3` or `killall python` carry no hermes/gateway token
# yet terminate it (#113667). Token-aware rather than a line regex: option VALUES are never read as
# targets (`pkill -u <user> chrome`), `-f` cmdline patterns are judged as patterns, and other image
# names (`taskkill /F /IM node.exe`) stay available. Numeric-PID kills are out of scope:
# the explicit PID / `proc_*` id IS the ownership-scoped route the rejection points to.
_INTERPRETER_IMAGE_RE = re.compile(r"^pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?$")
_HOST_INTERPRETER_NAME = Path(sys.executable).name.lower() if sys.executable else ""
_KILLER_VALUE_OPTIONS = {
    # procps pkill/pgrep options that consume the next token, so the value is never the pattern.
    "pkill": frozenset({
        "-g", "--pgroup", "-G", "--group", "-P", "--parent", "-s", "--session", "-t", "--terminal",
        "-u", "--euid", "-U", "--uid", "-F", "--pidfile", "--ns", "--nslist", "-d", "--delimiter",
        "--signal", "-O", "--older", "-r", "--runstates", "--cgroup", "-A", "--ignore-ancestors",
    }),
    "killall": frozenset({"-s", "--signal", "-u", "--user", "-o", "--older-than", "-y", "--younger-than",
                          "-n", "--ns", "-Z", "--context"}),
}
_KILLER_VALUE_OPTIONS["pgrep"] = _KILLER_VALUE_OPTIONS["pkill"]
_KILLER_VALUE_OPTIONS["pidof"] = frozenset({"-o", "--omit-pid", "-S", "--separator"})
# Regex metacharacters a pkill/pgrep ERE may carry around the interpreter name (`^python3?$`, `python.*`).
_ERE_TAIL = re.compile(r"[.*+?\\\[\](){}|].*$")
_ERE_WILDCARD_ONLY = re.compile(r"^[.*+?$\s]*$")
_NAME_KILLERS = frozenset({"pkill", "killall", "taskkill", "stop-process"})
_NAME_ENUMERATORS = frozenset({"pgrep", "pidof", "get-process"})
_KILL_VERB_RE = re.compile(r"(?i)\b(?:kill|taskkill|stop-process)\b")
# A `-f` pattern that does not start with the interpreter reaches the gateway cmdline
# (`python -m hermes_cli.main gateway run` / `hermes gateway run`) only through its own tokens;
# an unrelated script that merely contains "hermes" (`hermes-polis/run.sh`, `my_hermes_bot.py`)
# cannot match it. Same hermes+gateway pairing as Branch D, plus the module path.
_GATEWAY_CMDLINE_TOKEN_RE = re.compile(
    r"(?i)hermes_cli|\b(?:hermes|mesmer)\b[^\n]*\bgateway\b|\bgateway\b[^\n]*\b(?:hermes|mesmer)\b")
# Rejection text for Branch E, shared by every tool surface that runs the guard so the agent is
# pointed at the ownership-scoped route (proc_* id / explicit PID) rather than the shell.
HOST_INTERPRETER_KILL_REJECTION = (
    "Blocked: this command kills every process whose image/name matches the Python "
    "interpreter, which is the process hosting this gateway (and this command). "
    "Stop only the process you own instead: process(action=\"kill\", session_id=\"proc_…\") "
    "for a background job Mesmer started, or kill/taskkill by its explicit PID."
)


def _is_interpreter_image(value: str, *, substring: bool = False) -> bool:
    """True when *value* (a process/image name, `*`-wildcard allowed) denotes the Python interpreter
    that hosts the gateway. *substring*: pkill/pgrep match an ERE anywhere in the name, so `py`
    reaches `python3` too."""
    name = value.strip().strip("\"'").lower().removesuffix(".exe")
    if not name:
        return False
    if name.endswith("*"):
        prefix = name.rstrip("*")
        return "python".startswith(prefix) or _HOST_INTERPRETER_NAME.startswith(prefix)
    if _INTERPRETER_IMAGE_RE.match(name) or name == _HOST_INTERPRETER_NAME.removesuffix(".exe"):
        return True
    return substring and len(name) >= 2 and "python".startswith(name)


def _pattern_reaches_host_interpreter(pattern: str, *, full_cmdline: bool, exact: bool) -> bool:
    """pkill/pgrep/killall operand semantics: an ERE against the process NAME (or, with `-f`, the full
    command line). `python -m hermes_cli.main …` is the gateway's own cmdline, so a `-f` pattern
    that names the interpreter and then only wildcards or a `hermes` token reaches it, while
    `python mt_add.py` (a specific script) does not."""
    core = pattern.strip().strip("\"'").lstrip("^")
    if core.endswith("$"):
        core = core[:-1]
    head, _, rest = core.partition(" ") if full_cmdline else (core, "", "")
    # A literal interpreter name first (`python3.12`: the dot is a version separator, not an ERE
    # wildcard); only then read the head as an ERE with a metacharacter tail (`python3?`, `python.*`).
    match = None if _is_interpreter_image(head, substring=not exact) else _ERE_TAIL.search(head)
    if match:
        rest = head[match.start():] + " " + rest
        head = head[: match.start()]
    if not _is_interpreter_image(head, substring=not exact):
        return full_cmdline and bool(_GATEWAY_CMDLINE_TOKEN_RE.search(core))
    return (not rest.strip() or bool(_ERE_WILDCARD_ONLY.match(rest))
            or any(command in rest.lower() for command in CLI_COMMAND_NAMES))


def _killer_targets_host_interpreter(name: str, args: list[str]) -> bool:
    """Whether killer/enumerator *name* with argv *args* would select the host interpreter."""
    if name in ("pkill", "pgrep", "killall", "pidof"):
        # pkill/pgrep: ERE anywhere in the name unless -x; killall: exact name unless -r; pidof: exact.
        exact = name == "pidof" or (name == "killall") != any(t in ("-r", "--regexp", "-x", "--exact") for t in args)
        full_cmdline = name in ("pkill", "pgrep") and any(t in ("-f", "--full") for t in args)
        operands: list[str] = []
        position = 0
        while position < len(args):
            token = args[position]
            if token == "--":
                operands += args[position + 1:]
                break
            if token in _KILLER_VALUE_OPTIONS[name]:
                position += 2
                continue
            if not token.startswith("-"):
                operands.append(token)
            position += 1
        return any(_pattern_reaches_host_interpreter(op, full_cmdline=full_cmdline, exact=exact) for op in operands)
    if name == "taskkill":
        for position, token in enumerate(args[:-1]):
            option = token.lower().lstrip("/-")
            value = args[position + 1]
            if option == "im" and _is_interpreter_image(value):
                return True
            if option == "fi":
                filter_match = re.match(r"(?i)\s*['\"]?imagename\s+eq\s+(\S+)", value)
                if filter_match and _is_interpreter_image(filter_match.group(1)):
                    return True
        return False
    # Stop-Process / Get-Process: `-Name`/`-ProcessName` (also `-Name:value`), comma lists, positional
    # names for Get-Process.
    values: list[str] = []
    for position, token in enumerate(args):
        option, _, inline_value = token.partition(":")
        if option.lower() in ("-name", "-processname", "-n"):
            values.append(inline_value if inline_value else (args[position + 1] if position + 1 < len(args) else ""))
        elif name == "get-process" and not token.startswith("-") and (position == 0 or not args[position - 1].startswith("-")):
            values.append(token)
    return any(_is_interpreter_image(part) for value in values for part in value.split(","))


def _segment_names_host_interpreter(tokens: list[str], killers: frozenset[str]) -> bool:
    """Whether a tokenized segment runs one of *killers* against the host interpreter. The
    executable is read at the wrapper-peeled position first, then at the first killer token anywhere
    in the segment (`xargs kill`, Python argv lists)."""
    index = _executed_command_index(tokens)
    candidates = [index] if index is not None else []
    candidates += [i for i, token in enumerate(tokens) if _executable_name(token).lower().removesuffix(".exe") in killers]
    for position in candidates:
        name = _executable_name(tokens[position]).lower().removesuffix(".exe")
        if name in killers and _killer_targets_host_interpreter(name, tokens[position + 1:]):
            return True
    return False


def contains_host_interpreter_kill(text: str) -> bool:
    """Branch E entrypoint: a process killer aimed at the interpreter image hosting the gateway, or a
    name-derived PID feed into one (`pgrep python | xargs kill`, `kill $(pidof python3)`,
    `Get-Process python | Stop-Process`). Segment-tokenized, so quoted/spliced spellings and Python
    argv lists resolve the same way the shell resolves them."""
    normalized = _SHELL_LINE_CONTINUATION.sub(" ", text)
    kill_verb_present = bool(_KILL_VERB_RE.search(normalized))
    for segment in _iter_command_segments(normalized):
        joined = " ".join(segment)
        stripped = _ARGV_LIST_PUNCTUATION.sub(" ", joined)
        # Python argv lists (`subprocess.run(["taskkill", "/IM", "python.exe"])`) re-split only when
        # list punctuation was present, so a quoted `-f 'python my_script.py'` stays one operand.
        for tokens in ([segment, stripped.split()] if stripped != joined else [segment]):
            if _segment_names_host_interpreter(tokens, _NAME_KILLERS):
                return True
            if kill_verb_present and _segment_names_host_interpreter(tokens, _NAME_ENUMERATORS):
                return True
    return False

# Every branch uses `[^\n]*` between verb and label so matches cannot span unrelated lines. A POSIX
# backslash-newline continuation is therefore collapsed to a space before matching (as the shell
# does) rather than loosening `[^\n]*`.
# Every branch above uses `[^\n]*` between its verb and the gateway identifier so the match can't span
# unrelated lines of a longer cron prompt/script, but that also means a real multi-line shell invocation
# split across continuation lines (e.g. `launchctl submit \` / `  -l ai.hermes.gateway-... \` / `  -- ...`,
# the exact reported shape in #62891) would otherwise slip past. Collapse continuations to a single space
# before matching, mirroring what the shell itself does, rather than loosening `[^\n]*` and risking false
# positives across genuinely separate lines.
_SHELL_LINE_CONTINUATION = re.compile(r"\\\r?\n[ \t]*")

# Python argv-list punctuation (`subprocess.run(["launchctl", "bootout", ...])`) separates exec'd
# words with brackets/commas. Stripped only for the token-join re-scan, never from raw text.
# See #68289.
_ARGV_LIST_PUNCTUATION = re.compile(r"[\[\],]+")

# Branch A2: `hermes -p <profile> gateway restart|stop` (also `--profile <name>` /
# `--profile=<name>`). The selector breaks Branch A's adjacency. A sibling-profile restart is a
# legitimate fleet operation, so the profile name is captured and blocked only when it equals the
# profile running the guard. `start` stays excluded as in Branch A.
# Unlike Branch A this form is NOT unconditionally self-targeting: issued from inside gateway `zeus`,
# `hermes -p venus gateway restart` operates on a sibling profile's gateway and is a legitimate fleet
# operation. The pattern captures the named profile so `contains_gateway_lifecycle_command` can block only
# the self-targeting shape (named profile == the profile running the guard). See #78028.
_PROFILE_FLAG_LIFECYCLE_PATTERN = re.compile(
    r"(?i)"
    r"(?:hermes|mesmer)\s+"
    # Any global flags before the profile selector (each may carry a value).
    r"(?:-{1,2}\S+(?:\s+\S+)?\s+)*"
    # The selector: exactly the shapes the CLI's `_apply_profile_override` accepts.
    r"(?:--profile=([^\s]+)|(?:-p|--profile)\s+([^\s]+))"
    # Any global flags between the selector and the subcommand.
    r"(?:\s+-{1,2}\S+(?:\s+\S+)?)*"
    r"\s+gateway\s+(?:restart|stop)"
)

# Branch B needs the label AFTER the verb in one `[^\n]*` span; a loop that builds the label in an
# EARLIER `;`-segment (`label=${item%%:*}; launchctl bootout "gui/$uid/$label"`) leaves only
# `$label` next to the verb. These verbs act on an EXISTING job, so the hermes-gateway label anchor
# stays correct, but the check is "verb anywhere AND label anywhere".
# No profile identity available: cannot prove self-targeting, so do not block — sibling restarts must stay
# allowed (#78028).
_LAUNCHCTL_LIFECYCLE_VERBS_RE = re.compile(
    r"(?i)\blaunchctl\s+(?:kickstart|unload|load|stop|restart|bootout|kill|disable|remove)\b"
)
_HERMES_GATEWAY_LABEL_RE = re.compile(r"(?i)\bhermes[.\-]?gateway\b")

_SHELL_EXECUTABLES = frozenset({"sh", "bash", "dash", "ksh", "zsh"})
_SHELL_OPTIONS_WITH_VALUES = frozenset({"-O", "+O", "-o", "+o"})
_SHELL_COMMAND_FLAGS = {"-c", "--command"}
_MAX_REFERENCED_SCRIPT_BYTES = 1024 * 1024
_MAX_REFERENCED_SCRIPT_DEPTH = 8
_CONTROL_CHARS = frozenset(";&|()")

# Directory names directly under `Library` that mark a FileProvider-backed subtree: `Mobile
# Documents` is iCloud Drive; `CloudStorage` hosts third-party providers (Dropbox, OneDrive, Google
# Drive, ...).
_CLOUD_PLACEHOLDER_MARKERS = frozenset({"Mobile Documents", "CloudStorage"})

# Executables whose arguments are DATA (search patterns, SQL, log filters) and cannot execute their
# argument text. Deliberately conservative: no `awk` (system()), no `sed` (`s///e`), no
# `echo`/`printf` (routinely piped into a shell), no `mysql` (`\\!` and `system` escapes).
_DATA_SINK_EXECUTABLES = frozenset(
    {"grep", "egrep", "fgrep", "rg", "ag", "ack", "journalctl", "sqlite3", "psql"}
)
# ``python -c`` payloads are interpreter source, not a POSIX shell. A quoted
# lifecycle phrase (``print('hermes gateway restart' in html)``) is data
# (pc_ecfa8ae20555 / pc_0f42c0116df41). Only payloads that fully match a narrow
# inert observation grammar — read a file into a local, then ``print`` over it —
# are masked. Everything else (aliased/dynamic imports, ``exec``, ``getattr``,
# f-string expressions, format specs, annotations) keeps its text for the plain
# lifecycle regex: unknown Python shapes must not gain a blanket exemption.
_PYTHON_INTERPRETER_RE = re.compile(
    r"(?i)^(?:pythonw?|pypy3?)(?:\d+(?:\.\d+)*)?(?:\.exe)?$"
)
_PYTHON_STRING_LITERAL_RE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
_PYTHON_INERT_IMPORT_RE = re.compile(r"^from pathlib import Path$")
_PYTHON_INERT_READ_EXPR = r"(?:open|Path)\(''\)\.(?:read|read_text)\(\)"
_PYTHON_INERT_READ_RE = re.compile(
    rf"^[A-Za-z_]\w*\s*=\s*{_PYTHON_INERT_READ_EXPR}$"
)
_PYTHON_INERT_PRINT_RE = re.compile(
    r"^print\((?:''\s+in\s+)?(?:[A-Za-z_]\w*(?:\.count\(''\))?|"
    + _PYTHON_INERT_READ_EXPR
    + r")"
    r"(?:\s*,\s*(?:''\s+in\s+)?[A-Za-z_]\w*(?:\.count\(''\))?)*\)$"
)
# Argument shapes that smuggle execution back INTO a data sink (command/process substitution, psql
# `\!`). Any hit disables masking for the whole segment — fail closed to the plain regex verdict.
_UNSAFE_DATA_ARG_MARKERS = ("`", "$(", "<(", ">(", "\\!")
# sqlite3 dot-commands (`.shell`, `.system`) also disable masking. Dot must be followed by a NAME
# character so relative paths (`.`, `./x`) stay paths.
_DOT_COMMAND_ARGUMENT = re.compile(r"^\.[A-Za-z]")
# A data sink piped into a shell/interpreter can feed matched lines to execution; never mask it.
_PIPE_TO_INTERPRETER = re.compile(
    r"\|\s*&?\s*(?:sudo\s+)?(?:sh|bash|dash|ksh|zsh|xargs|eval|source)\b"
)

# Bytes sniffed before reading a referenced file in full (see _BINARY_MAGICS).
_BINARY_SNIFF_BYTES = 4096

_ReadRemoteScriptFn = Callable[[str], Optional[str]]

# Wrappers that hand execution to their argument tail: the real command sits further right, so a
# first-token-only guard would let `sudo bash ~/restart.sh` / `sudo launchctl submit ...` walk past.
# A guard that reads only the first token sees `sudo`/`env`/`nohup` and never inspects what they run, so
# `sudo bash ~/restart.sh` walked past the same walk that stops `bash ~/restart.sh`, and `sudo launchctl
# submit ...` past the label-independent submit block (#62891). `_PIPE_TO_INTERPRETER` above already reads
# `sudo ` this way for the pipe case; this generalises that reading to the command position.
_TRANSPARENT_COMMAND_PREFIXES = frozenset({
    "sudo", "doas", "env", "nohup", "setsid", "nice", "ionice", "stdbuf",
    "timeout", "exec", "command", "builtin", "eatmydata",
    # Privilege and namespace wrappers: options, then the command they run.
    "pkexec", "su", "runuser", "setpriv", "systemd-run", "nsenter", "unshare",
})

# Wrapper options that consume the NEXT token, so a value is never mistaken for the command.
_TRANSPARENT_PREFIX_VALUE_OPTIONS = {
    "sudo": {"-u", "-g", "-U", "-C", "-p", "-r", "-t", "-T", "--user", "--group", "--prompt"},
    "doas": {"-u", "-C"},
    "env": {"-u", "--unset", "-S", "--split-string", "-C", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "--class", "--classdata"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "pkexec": {"--user"},
    "su": {"-s", "--shell", "-g", "--group", "-G", "--supp-group"},
    "runuser": {"-u", "--user", "-s", "--shell", "-g", "--group", "-G", "--supp-group"},
    "setpriv": {"--reuid", "--regid", "--groups", "--inh-caps", "--ambient-caps", "--bounding-set",
                "--selinux-label", "--apparmor-profile"},
    "systemd-run": {"-u", "--unit", "-p", "--property", "-E", "--setenv", "--slice",
                    "--description", "--uid", "--gid", "--on-calendar", "--service-type",
                    "--working-directory", "--nice", "--timer-property", "--timezone",
                    "--on-active", "--on-boot", "--on-startup", "--on-unit-active",
                    "--on-unit-inactive", "-M", "--machine", "-H", "--host"},
    "nsenter": {"-t", "--target", "-S", "--setuid", "-G", "--setgid", "-r", "--root", "-w", "--wd"},
    "unshare": {"--map-user", "--map-group", "--setgroups", "-R", "--root", "-w", "--wd"},
}

# Wrapper options carrying a COMMAND STRING (shell source, re-scanned like `sh -c`); treating it as
# an opaque value would hide whatever it runs (`env -S 'bash ~/restart.sh'`).
_STRING_COMMAND_OPTIONS = {
    "env": ("-S", "--split-string"),
    "su": ("-c", "--command"),
    "runuser": ("-c", "--command"),
}

# Attached short-option spellings of the command-string options above: `env -S'sh -s'` — and the
# GNU combined form `env -iS'sh -s'` — tokenize with the value glued to the flag cluster (one
# token), so `_iter_option_values` — exact flag or `=`-joined long form only — sees nothing while
# the wrapper still executes the embedded command string. Any token whose short-option cluster
# carries one of these letters with a value attached means the resolution crossed a command string.
_ATTACHED_STRING_COMMAND_RES = {
    name: tuple(
        re.compile("-[A-Za-z]*" + option[1:] + ".+")
        for option in options
        if not option.startswith("--")
    )
    for name, options in _STRING_COMMAND_OPTIONS.items()
}

# Wrappers whose first non-option operand is a VALUE, not the command (`timeout 60 bash x.sh`).
_TRANSPARENT_PREFIX_OPERANDS = {"timeout": 1}

# Wrapper flags proven optionless (no operand) that may precede a trusted text consumer. The
# consumer-trust peeler below refuses every OTHER `-` token: an unlisted option may take an
# operand (`sudo -D cat sh -s` runs `sh -s`, with `cat` as its chdir argument), so an unknown
# option layout makes the executed command ambiguous and the consumer unprovable. Deliberately
# minimal — e.g. `sudo -i`/`-s` spawn a shell and are absent on purpose.
_CONSUMER_SAFE_WRAPPER_FLAGS = {
    "env": frozenset({"-i", "-0", "--ignore-environment", "--null"}),
}

_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# Bound the walk: a pathological token run must not spin here.
_MAX_PREFIX_PEELS = 8

_BINARY_MAGICS = (
    b"\x7fELF",              # ELF — Linux/BSD executables and shared objects
    b"\xfe\xed\xfa\xce",     # Mach-O 32-bit
    b"\xfe\xed\xfa\xcf",     # Mach-O 64-bit
    b"\xce\xfa\xed\xfe",     # Mach-O 32-bit, byte-swapped
    b"\xcf\xfa\xed\xfe",     # Mach-O 64-bit, byte-swapped
    b"\xca\xfe\xba\xbe",     # Mach-O universal ("fat") binary
    b"MZ",                   # PE/COFF — Windows .exe/.dll
    b"!<arch>",              # static archive (.a)
    b"\x1f\x8b",             # gzip
    b"PK\x03\x04",           # zip (also .jar/.whl/.egg)
)


# --- profile identity -------------------------------------------------------------------------

def _current_profile_name() -> Optional[str]:
    """Profile running the guard: ``HERMES_PROFILE_NAME``/``HERMES_PROFILE`` env first, then
    ``hermes_cli.profiles.get_active_profile_name`` (from ``HERMES_HOME``); ``None`` if neither."""
    for env_name in ("HERMES_PROFILE_NAME", "HERMES_PROFILE"):
        value = os.environ.get(env_name)
        if value and value.strip():
            return value.strip()
    try:
        from hermes_cli.profiles import get_active_profile_name

        return get_active_profile_name() or None
    except Exception:
        return None


def _named_profile_is_current(named: str) -> bool:
    """True when *named* is the profile executing the guard. Without a profile identity
    self-targeting cannot be proven, so nothing is blocked (sibling restarts stay allowed)."""
    current = _current_profile_name()
    return bool(current) and named.strip().casefold() == current.strip().casefold()


# --- direct string scans ----------------------------------------------------------------------

def _contains_launchctl_gateway_lifecycle(normalized_text: str) -> bool:
    """Order-independent companion to Branch B — see the verbs regex comment."""
    return bool(_LAUNCHCTL_LIFECYCLE_VERBS_RE.search(normalized_text)) and bool(
        _HERMES_GATEWAY_LABEL_RE.search(normalized_text)
    )


def contains_gateway_lifecycle_command(text: str) -> bool:
    """Return True if *text* contains a gateway lifecycle command pattern.

    Passes, in order: raw-text regex (the only pass that fires on inputs shlex cannot tokenize, e.g.
    Python source); profile-flag form; the same regex on each shell-tokenized segment with quotes/
    escapes resolved (closes splice bypasses like ``kick"start"`` / ``kick\\start``);
    order-independent launchctl pass. Single choke point for every recursion level of
    ``_contains_unsafe_gateway_action``.

    That second pass exists because a real shell resolves quote-splicing (``kick"start"``) and
    backslash-escaping (``kick\\start``) into one literal word — ``kickstart`` — before the command ever
    runs. The raw text still has the quote or backslash sitting between the verb's two halves, so the first
    pass alone lets a spliced verb reach ``launchctl``/``systemctl`` untouched while still executing as the
    blocked lifecycle command (#80269, reported against #80260's bootout parity fix). Tokenizing closes that
    gap while keeping the same gateway-label anchoring (``_GATEWAY_LIFECYCLE_PATTERN`` still requires a
    ``hermes``/``gateway`` token) — this function is the single choke point
    ``_contains_unsafe_gateway_action`` calls at every recursion level, so referenced-script and ``sh -c``
    payload scanning inherit the fix automatically.
    """
    if not text:
        return False
    # Provably inert heredoc bodies (quoted delimiter, data-sink consumer like `cat > f <<'EOF'`)
    # are documentation, not commands. The stripper fails open on ANY ambiguity (unquoted delimiter,
    # shell consumer, unterminated body), so executable heredocs are still scanned.
    # Heredoc bodies that are provably inert data (quoted delimiter, data-sink consumer like `cat > file
    # <<'EOF'`) are masked before scanning (#88336): a runbook line "a human can run: hermes gateway
    # restart" inside such a body is documentation, not a command this shell will execute.
    from tools.shell_heredoc import strip_inert_heredoc_bodies

    text = strip_inert_heredoc_bodies(text)
    normalized = _SHELL_LINE_CONTINUATION.sub(" ", text)
    if _GATEWAY_LIFECYCLE_PATTERN.search(normalized):
        return True
    # Profile-flag form: blocked only when the named profile IS the one running the guard.
    # Profile-flag form (#78028): `hermes -p <profile> gateway restart|stop` bypasses Branch A because the
    # selector sits between `hermes` and `gateway`. It is only the same foot-gun when the named profile IS
    # the profile running the guard — sibling-profile restarts are legitimate fleet operations and stay
    # allowed.
    profile_match = _PROFILE_FLAG_LIFECYCLE_PATTERN.search(normalized)
    if profile_match:
        named = profile_match.group(1) or profile_match.group(2)
        # Profile ids cannot contain quotes (`^[a-z0-9][a-z0-9_-]{0,63}$`), so a shell-quoted
        # `-p 'zeus'` compares equal to the bare name.
        if named and _named_profile_is_current(named.strip().strip("\"'")):
            return True
    # Token-aware pass. Tokens are also re-joined with Python argv-list punctuation stripped, since
    # `subprocess.run(["launchctl", "bootout", ...])` separates argv words with commas/brackets.
    # Token-aware second pass (#80269): re-run the pattern on shell-tokenized segments where quotes/escapes
    # are resolved, closing splice bypasses like `kick"start"`. Runs after the profile-flag check so both
    # passes apply independently.
    for segment in _iter_command_segments(normalized):
        if _contains_absolute_hermes_lifecycle(segment):
            return True
        joined = " ".join(segment)
        if joined and _GATEWAY_LIFECYCLE_PATTERN.search(joined):
            return True
        stripped = _ARGV_LIST_PUNCTUATION.sub(" ", joined)
        if stripped != joined and _GATEWAY_LIFECYCLE_PATTERN.search(stripped):
            return True
    if re.search(r"(?:\||\|&)\s*(?:\S+\s+)*at(?:\s|$)", normalized):
        # ``at`` executes its stdin. Inspect quoted producer arguments only when
        # this really is an at pipeline; the same text in documentation stays inert.
        for segment in _iter_command_segments(normalized):
            for token in segment:
                if any(char.isspace() for char in token) and contains_gateway_lifecycle_command(token):
                    return True
    # The label may be built in an earlier `;`-segment, so no pass above sees verb + label together.
    # Order-independent launchctl pass (#77083): a shell loop can build the gateway label from a variable
    # defined in an earlier `;`-separated segment (`label=${item%%:*}; launchctl bootout
    # "gui/$uid/$label"`), so neither the same-span regex nor same-segment tokenization sees verb and label
    # together. Check "verb anywhere AND label anywhere" instead.
    # Branch E (#113667): killers aimed at the interpreter image itself carry no hermes/gateway token.
    return _contains_launchctl_gateway_lifecycle(normalized) or contains_host_interpreter_kill(normalized)


# Whole-walk work limits. The per-file cap and depth bound above limit one read, not the walk: a
# command can reference arbitrarily many scripts, and the pure-Python shlex pass (quadratic on a
# giant token) once held the GIL for minutes. These caps bound one whole walk and are charged
# BEFORE any text reaches shlex. Exhaustion fails closed (an unscanned script could hide a
# lifecycle command) and is logged at WARNING so an operator can tell it from a real block. Sizes
# sit well above any legitimate wrapper graph; remote reads are a backend roundtrip each, so they
# get a far tighter cap.
# See #78398.
_MAX_LIFECYCLE_SCAN_BYTES = _MAX_REFERENCED_SCRIPT_BYTES  # 1 MiB across the walk
_MAX_LIFECYCLE_SCAN_LINES = 16384
_MAX_LIFECYCLE_SCAN_LINE_BYTES = 64 * 1024
_MAX_LIFECYCLE_SCAN_PATHS = 1024
_MAX_LIFECYCLE_SCAN_REMOTE_READS = 64


class _LifecycleScanBudget:
    """Shared work budget for one complete referenced-script walk. ``refusal`` records why the walk
    failed closed for a reason other than a lifecycle command (budget, size, device, live SQLite,
    cloud placeholder) so the caller can tell the model the real reason (#113944)."""

    __slots__ = ("bytes_remaining", "lines_remaining", "paths_remaining", "remote_reads_remaining",
                 "refusal")

    def __init__(self) -> None:
        # Read the module constants at construction so tests/operators can lower them at runtime.
        self.bytes_remaining = _MAX_LIFECYCLE_SCAN_BYTES
        self.lines_remaining = _MAX_LIFECYCLE_SCAN_LINES
        self.paths_remaining = _MAX_LIFECYCLE_SCAN_PATHS
        self.remote_reads_remaining = _MAX_LIFECYCLE_SCAN_REMOTE_READS
        self.refusal: Optional[str] = None

    def charge_text(self, text: str) -> bool:
        """Charge *text* before tokenization; False when it does not fit."""
        # UTF-8 is >= one byte per code point, so the char count is a free lower bound.
        if len(text) > self.bytes_remaining:
            return False
        encoded = len(text.encode("utf-8", errors="replace"))
        if encoded > self.bytes_remaining:
            return False
        lines = text.count("\n") + 1
        if lines > self.lines_remaining:
            return False
        # One huge token is the quadratic shlex case; bound the longest physical line (chars, a
        # lower bound on bytes — tight enough for a DoS bound without a per-line encode).
        longest = max((len(line) for line in text.split("\n")), default=0)
        if longest > _MAX_LIFECYCLE_SCAN_LINE_BYTES:
            return False
        self.bytes_remaining -= encoded
        self.lines_remaining -= lines
        return True

    def charge_path(self) -> bool:
        """Charge one unique referenced path before any local/remote read."""
        if self.paths_remaining <= 0:
            return False
        self.paths_remaining -= 1
        return True

    def charge_remote_read(self) -> bool:
        """Charge one remote-backend read (a network roundtrip each)."""
        if self.remote_reads_remaining <= 0:
            return False
        self.remote_reads_remaining -= 1
        return True


def _capped_read_limit(max_bytes: Optional[int]) -> int:
    """Per-read byte cap: never above the per-file cap, never negative. One definition so local and
    remote reads cannot diverge.

    See #76762, #77703.
    """
    if max_bytes is None:
        return _MAX_REFERENCED_SCRIPT_BYTES
    return min(_MAX_REFERENCED_SCRIPT_BYTES, max(0, int(max_bytes)))


def lifecycle_scan_root_within_budget(text: str) -> bool:
    """Whether *text* may safely enter an optional tokenizer pass (``tools/terminal_tool.py`` gates
    its launchctl pre-scan on this). A FRESH budget, independent of the full guard's walk: the
    pre-scan may pass while the walk later exhausts, still fail-closed — only the friendlier
    launchctl diagnostic is lost. ``False`` is not a verdict: callers must still run the full guard."""
    try:
        return _LifecycleScanBudget().charge_text(text)
    except Exception:
        return False


def _budget_exhausted(budget: _LifecycleScanBudget, what: str, depth: int) -> bool:
    logger.warning(
        "lifecycle guard scan budget exhausted (%s at depth %d); "
        "failing closed — see _MAX_LIFECYCLE_SCAN_* in cron/lifecycle_guard.py",
        what, depth,
    )
    budget.refusal = f"the scan budget was exhausted ({what} at depth {depth})"
    return True


def _unreadable_reason(path: Path) -> str:
    """Name why an *executed* script failed closed without being scanned (live SQLite, device,
    oversized). Message-only: the fail-closed verdict itself came from the bounded reader."""
    from hermes_cli.sqlite_safe_read import has_live_connection

    if has_live_connection(path):
        return f"`{path}` is a SQLite database open in this gateway process"
    try:
        metadata = os.stat(path)
    except OSError:
        return f"`{path}` could not be read"
    if not stat.S_ISREG(metadata.st_mode):
        return f"`{path}` is not a regular file"
    return f"`{path}` is larger than the scan cap ({_MAX_REFERENCED_SCRIPT_BYTES} bytes) or the remaining walk budget"


def _refuse_unreadable(budget: _LifecycleScanBudget, path: Path, reason: str) -> bool:
    logger.warning("lifecycle guard cannot scan referenced script %s: %s; failing closed", path, reason)
    budget.refusal = reason
    return True


# --- shell tokenization -----------------------------------------------------------------------

def _split_logical_lines(text: str) -> list[str]:
    """Split on newlines outside quotes (a quoted newline is data, not a separator); honors
    escapes."""
    lines: list[str] = []
    current: list[str] = []
    in_single = in_double = escape = False
    for ch in text:
        if escape:
            escape = False
        elif ch == "\\":
            escape = True
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "\n" and not in_single and not in_double:
            lines.append("".join(current))
            current = []
            continue
        current.append(ch)
    if current:
        lines.append("".join(current))
    return lines


def _shlex_tokens(line: str) -> list[str]:
    """POSIX-tokenize one shell line, honoring quotes and `#` comments; raises ValueError."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return list(lexer)


def _split_segments(tokens: list[str], *, keep_controls: bool = False) -> Iterator[list[str]]:
    """Yield non-empty runs of *tokens* between control-operator tokens; with *keep_controls* each
    control token is also yielded as its own segment so the line can be rebuilt in order."""
    segment: list[str] = []
    for token in tokens:
        if token and set(token) <= _CONTROL_CHARS:
            if segment:
                yield segment
                segment = []
            if keep_controls:
                yield [token]
            continue
        segment.append(token)
    if segment:
        yield segment


def _iter_command_segments(command: str) -> Iterator[list[str]]:
    """Yield shell-tokenized command segments per logical line; a line shlex rejects (unbalanced
    quotes) falls back to per-physical-line tokenization."""
    for line in _split_logical_lines(command.replace("\\\n", "")):
        try:
            tokens = _shlex_tokens(line)
        except ValueError:
            for physical_line in line.splitlines():
                try:
                    yield from _split_segments(_shlex_tokens(physical_line))
                except ValueError:
                    continue
            continue
        yield from _split_segments(tokens)


def _executable_name(token: str) -> str:
    """Command name of an executable token. ``Path(token).name`` is "" for ``.``, ``..`` and ``/``;
    the POSIX dot-source builtin is spelled ``.``, so fall back to the raw token or ``.
    ./helper.sh`` would escape the sourced-script scan."""
    return Path(token).name or token


def _peel_transparent_prefixes(segment: list[str], index: int) -> int:
    """Index of the command a wrapper chain actually executes. Unchanged if not a wrapper; may be
    ``len(segment)`` when a wrapper has no operand — callers must bounds-check."""
    for _ in range(_MAX_PREFIX_PEELS):
        if index >= len(segment):
            return index
        name = _executable_name(segment[index])
        if name not in _TRANSPARENT_COMMAND_PREFIXES:
            return index
        value_options = _TRANSPARENT_PREFIX_VALUE_OPTIONS.get(name, frozenset())
        index += 1
        while index < len(segment):
            token = segment[index]
            if token == "--":
                # POSIX end-of-options: the command starts at the next token.
                index += 1
                break
            if token in value_options:
                index += 2
                continue
            if token.startswith("-") or _ENV_ASSIGNMENT.match(token):
                index += 1
                continue
            break
        for _ in range(_TRANSPARENT_PREFIX_OPERANDS.get(name, 0)):
            if index < len(segment) and not segment[index].startswith("-"):
                index += 1
    return index


def _command_token_index(segment: list[str]) -> Optional[int]:
    """Return the executable token index after simple env assignments."""
    return next((i for i, token in enumerate(segment) if not _ENV_ASSIGNMENT.match(token)), None)


def _executed_command_index(segment: list[str]) -> Optional[int]:
    """Index of the command a segment actually executes (env assignments and wrappers peeled)."""
    index = _command_token_index(segment)
    if index is None:
        return None
    index = _peel_transparent_prefixes(segment, index)
    return index if index < len(segment) else None


_HERMES_LAUNCHER_RE = re.compile(r"(?i)^(?:hermes|mesmer)(?:\.(?:exe|cmd|bat|com|ps1))?$")


def _contains_absolute_hermes_lifecycle(segment: list[str]) -> bool:
    """Read the wrapper-peeled executable, not a bare-``hermes`` text anchor.

    Absolute venv paths otherwise evade Branch A through every transparent
    wrapper. Shell payloads and ``at`` here-strings recurse through the same
    choke point; path-shaped prose never occupies an executable position.
    """
    index = _executed_command_index(segment)
    if index is None:
        return False
    executable = re.split(r"[/\\]", segment[index])[-1]
    arguments = segment[index + 1:]
    if _HERMES_LAUNCHER_RE.fullmatch(executable):
        return (
            len(arguments) >= 2
            and arguments[0].lower() == "gateway"
            and arguments[1].lower() in {"restart", "stop", "uninstall"}
        )
    name = executable.lower().removesuffix(".exe")
    if name in _SHELL_EXECUTABLES:
        for position, token in enumerate(arguments[:-1]):
            if token in _SHELL_COMMAND_FLAGS:
                return contains_gateway_lifecycle_command(arguments[position + 1])
    if name == "at":
        for position, token in enumerate(arguments[:-1]):
            if token == "<<<":
                return contains_gateway_lifecycle_command(arguments[position + 1])
    return False


def contains_launchctl_submit_command(command: str) -> bool:
    """Detect an executed ``launchctl submit``/``bootstrap``, not quoted text.

    Label-independent by design: a NEW job's label is attacker-chosen, so a neutral name defeats any
    label-anchored regex. Both verbs register a persistent launchd job — never safe in the gateway.

    See #62891.
    """
    for segment in _iter_command_segments(command):
        index = _executed_command_index(segment)
        if index is not None and _executable_name(segment[index]) == "launchctl":
            arguments = segment[index + 1 :]
            if arguments and arguments[0].lower() in {"submit", "bootstrap"}:
                return True
    return False


def _is_python_interpreter(token: str) -> bool:
    """True when *token* names a CPython/PyPy interpreter (``python3.12.exe`` included)."""
    return bool(_PYTHON_INTERPRETER_RE.fullmatch(Path(token).name))


def _is_inert_python_observation(payload: str) -> bool:
    """True only when *payload* is a read-then-print observation one-liner.

    String literals are blanked first (a quoted lifecycle phrase is data), then the
    remaining code must be at most ``from pathlib import Path``, one ``x = open/Path(
    ...)\\.read[_text]()`` assignment, and a single ``print`` over atoms — nothing else.
    Aliased/dynamic imports, ``exec``/``eval``, ``getattr``, f-string or format-spec
    expressions, and any unknown shape return False so the payload stays visible to the
    plain lifecycle regex.
    """
    if "{" in payload or "__" in payload:
        return False
    code = _PYTHON_STRING_LITERAL_RE.sub("''", payload)
    statements = [statement.strip() for statement in code.split(";") if statement.strip()]
    position = 0
    if position < len(statements) and _PYTHON_INERT_IMPORT_RE.match(statements[position]):
        position += 1
    if position < len(statements) and _PYTHON_INERT_READ_RE.match(statements[position]):
        position += 1
    return position == len(statements) - 1 and bool(
        _PYTHON_INERT_PRINT_RE.match(statements[position])
    )


# Piped stdin may be masked only when every ``|``/``|&`` consumer is a known text reader.
_KNOWN_TEXT_STDIN_CONSUMERS = frozenset({"cat", "grep", "egrep", "fgrep"})
# A path-qualified consumer token is trusted only in system bin directories: elsewhere on the
# filesystem a `cat`-named path is replaceable (a symlink to a shell), so its basename proves
# nothing about what executes. Bare names resolve through PATH, same as every executed command.
_TRUSTED_CONSUMER_DIRECTORIES = frozenset({"/bin", "/usr/bin"})


def _split_line_on_pipe_operators(line: str) -> list[str]:
    """Split *line* on real ``|``/``|&`` operators outside quotes and shell comments.

    An unquoted ``#`` at word-start (line start or after unquoted, unescaped whitespace or a
    control operator) begins a comment through end-of-line; characters in the comment are not pipe
    operators or command words. ``||`` is not a pipe.
    """
    segments: list[str] = []
    current: list[str] = []
    in_single = in_double = escape = False
    at_word_start = True
    position = 0
    while position < len(line):
        character = line[position]
        if escape:
            escape = False
            at_word_start = False
            current.append(character)
            position += 1
            continue
        if in_single:
            if character == "'":
                in_single = False
            at_word_start = False
            current.append(character)
            position += 1
            continue
        if in_double:
            if character == "\\":
                escape = True
                at_word_start = False
                current.append(character)
                position += 1
                continue
            if character == '"':
                in_double = False
            at_word_start = False
            current.append(character)
            position += 1
            continue
        if character == "\\":
            escape = True
            at_word_start = False
            current.append(character)
            position += 1
            continue
        if character == "'":
            in_single = True
            at_word_start = False
            current.append(character)
            position += 1
            continue
        if character == '"':
            in_double = True
            at_word_start = False
            current.append(character)
            position += 1
            continue
        if character == "#" and at_word_start:
            current.append(line[position:])
            break
        if character == "|":
            if position + 1 < len(line) and line[position + 1] == "|":
                # A control operator ends the token: the next `#` can begin a comment.
                at_word_start = True
                current.append("|")
                current.append("|")
                position += 2
                continue
            segments.append("".join(current))
            current = []
            at_word_start = True
            position += 2 if position + 1 < len(line) and line[position + 1] == "&" else 1
            continue
        if character in ";&()":
            # POSIX control operators terminate a word like a blank does; `foo ;# bar` is a
            # comment, not a literal `#` word — same word-start rule as the other raw scanners.
            at_word_start = True
            current.append(character)
            position += 1
            continue
        if character in (" ", "\t"):
            at_word_start = True
            current.append(character)
            position += 1
            continue
        at_word_start = False
        current.append(character)
        position += 1
    segments.append("".join(current))
    return segments


def _resolution_crossed_string_command_option(segment: list[str]) -> bool:
    """True when wrapper peeling would execute a command embedded in ``-S``/``-c``/``--command``."""
    index = _command_token_index(segment)
    if index is None:
        return False
    for _ in range(_MAX_PREFIX_PEELS):
        if index >= len(segment):
            return False
        name = _executable_name(segment[index])
        if name not in _TRANSPARENT_COMMAND_PREFIXES:
            return False
        for option in _STRING_COMMAND_OPTIONS.get(name, ()):
            if list(_iter_option_values(segment, index, option)):
                return True
        # Glued short-option form (`env -S'sh -s' cat`): the value rides the same token.
        if any(
            pattern.match(token)
            for pattern in _ATTACHED_STRING_COMMAND_RES.get(name, ())
            for token in segment[index + 1 :]
        ):
            return True
        value_options = _TRANSPARENT_PREFIX_VALUE_OPTIONS.get(name, frozenset())
        index += 1
        while index < len(segment):
            token = segment[index]
            if token == "--":
                index += 1
                break
            if token in value_options:
                index += 2
                continue
            if token.startswith("-") or _ENV_ASSIGNMENT.match(token):
                index += 1
                continue
            break
        for _ in range(_TRANSPARENT_PREFIX_OPERANDS.get(name, 0)):
            if index < len(segment) and not segment[index].startswith("-"):
                index += 1
    return False


def _line_has_output_redirection(line: str) -> bool:
    """True when *line* carries an unquoted, unescaped output redirection or process substitution.

    Covers ``>``/``>>``/``&>``/``>&``/``>|``, ``>(`` and ``<(`` — any shape that carries a segment's
    output somewhere other than the pipeline the guard reasoned about: a file executed later
    (``> run.sh; sh run.sh``) or an interpreter fed through process substitution (``> >(sh)``).
    Quote/escape aware: a ``>`` inside quotes or after a backslash is data, and a backslash is
    literal inside single quotes (``'foo\\'`` closes its word — the escape cannot eat the quote
    and hide a later real redirection). Text after a word-start unquoted ``#`` is a true comment
    and ignored; a mid-word ``#`` is part of its word and shields nothing. Input-only ``<`` and
    heredoc ``<<`` do not redirect producer output and are deliberately not flagged.

    Lines carrying a shell expansion are refused earlier, by ``_line_has_expandable_shell_dollar``
    in ``_mask_data_sink_arguments`` — a ``${v:- #}`` hash is word data inside the expansion, not a
    comment, so such a line never reaches a scan that would have to disambiguate it here.
    """
    in_single = in_double = escape = False
    at_word_start = True
    for position, character in enumerate(line):
        if escape:
            escape = False
            at_word_start = False
        elif in_single:
            if character == "'":
                in_single = False
        elif in_double:
            if character == "\\":
                escape = True
            elif character == '"':
                in_double = False
        elif character == "\\":
            escape = True
            at_word_start = False
        elif character == "'":
            in_single = True
            at_word_start = False
        elif character == '"':
            in_double = True
            at_word_start = False
        elif character == "#":
            if at_word_start:
                return False
        elif character in (" ", "\t", ";", "&", "|", "(", ")"):
            # Blanks AND control operators can begin a new word; `;# note` is a comment.
            at_word_start = True
        elif character == ">" or (
            character == "<" and line[position + 1 : position + 2] == "("
        ):
            return True
        else:
            at_word_start = False
    return False


def _mid_word_hash_tail(line: str) -> Optional[str]:
    """Tail of *line* from the first unquoted ``#`` when it is NOT at a POSIX word start.

    shlex drops a comment from the first unquoted ``#`` ANYWHERE; a POSIX shell starts a comment
    only where a word could begin (line start or after an unquoted blank). When the two disagree
    (``foo#; hermes gateway restart``), the text shlex would drop is real shell text the rebuilt
    line must keep. ``None`` when every unquoted ``#`` starts a true comment (or
    there is none): the drop is then POSIX-correct and nothing needs preserving. Word-start
    semantics match ``_split_line_on_pipe_operators`` (blanks only — escaped blanks and non-IFS
    Unicode spaces do not begin a word). Lines carrying a shell expansion are refused earlier by
    ``_line_has_expandable_shell_dollar``, so a ``${v:- #}`` hash never reaches this scan either.
    """
    in_single = in_double = escape = False
    at_word_start = True
    for position, character in enumerate(line):
        if escape:
            escape = False
            at_word_start = False
        elif in_single:
            if character == "'":
                in_single = False
        elif in_double:
            if character == "\\":
                escape = True
            elif character == '"':
                in_double = False
        elif character == "\\":
            escape = True
            at_word_start = False
        elif character == "'":
            in_single = True
            at_word_start = False
        elif character == '"':
            in_double = True
            at_word_start = False
        elif character == "#":
            return None if at_word_start else line[position:]
        elif character in (" ", "\t", ";", "&", "|", "(", ")"):
            # Blanks AND control operators can begin a new word; `;# note` is a comment.
            at_word_start = True
        else:
            at_word_start = False
    return None


def _strict_consumer_command_index(segment: list[str]) -> Optional[int]:
    """Command index for consumer trust only: like ``_peel_transparent_prefixes`` but any
    wrapper option NOT known here (value option, ``--``, optionless whitelist flag, glued short
    value like ``-n5``/``-oL``) refuses the segment instead of being skipped.

    ``_peel_transparent_prefixes`` serves generic execution detection and must tolerate unknown
    flags; consumer trust cannot — ``sudo -D cat sh -s`` looks identical to ``sudo cat`` unless
    ``-D``'s operand is accounted for, and an unlisted option's operand may be the real command.
    """
    index = _command_token_index(segment)
    if index is None:
        return None
    for _ in range(_MAX_PREFIX_PEELS):
        if index >= len(segment):
            return None
        name = _executable_name(segment[index])
        if name not in _TRANSPARENT_COMMAND_PREFIXES:
            return index
        value_options = _TRANSPARENT_PREFIX_VALUE_OPTIONS.get(name, frozenset())
        safe_flags = _CONSUMER_SAFE_WRAPPER_FLAGS.get(name, frozenset())
        index += 1
        while index < len(segment):
            token = segment[index]
            if token == "--":
                index += 1
                break
            if token in value_options:
                index += 2
                continue
            if token in safe_flags:
                index += 1
                continue
            if (
                token.startswith("--")
                and token.partition("=")[0] in value_options
            ):
                index += 1
                continue
            if (
                not token.startswith("--")
                and len(token) > 2
                and token.startswith("-")
                and token[:2] in value_options
            ):
                # Glued short value option (`nice -n5 cat`, `stdbuf -oL cat`): value rides the token.
                index += 1
                continue
            if _ENV_ASSIGNMENT.match(token):
                index += 1
                continue
            if token.startswith("-"):
                return None  # unknown/ambiguous wrapper option: executed command not provable
            break
        for _ in range(_TRANSPARENT_PREFIX_OPERANDS.get(name, 0)):
            if index < len(segment) and not segment[index].startswith("-"):
                index += 1
    return index if index < len(segment) else None


def _command_prefix_tokens_trusted(prefix: list[str]) -> bool:
    """True when the tokens PRECEDING an executed command keep its identity provable.

    Command identity must be trusted all the way back, not just at the command token: a
    ``PATH=`` assignment (bare or inside ``env``) retargets every later bare-name lookup at a
    scratch directory whose ``cat`` is a shell symlink, and a path-qualified wrapper token
    (``<scratch>/env -i cat``) is as replaceable as a path-qualified consumer. Both precede
    the command, so any prefix assignment or slash token outside the system bin dirs refuses.

    ``_PERSISTENT_ENV_NAMES`` assignments are included so the same predicate also covers a
    wrapper-carried ``PYTHONPATH=`` ahead of an interpreter-owned consumer segment."""
    if any(
        _ENV_ASSIGNMENT.match(token)
        and token.split("=", 1)[0] in _PERSISTENT_ENV_NAMES
        for token in prefix
    ):
        return False
    return not any(
        "/" in token and str(Path(token).parent) not in _TRUSTED_CONSUMER_DIRECTORIES
        for token in prefix
    )


def _is_known_text_stdin_consumer_segment(raw_segment: str) -> bool:
    """True when *raw_segment* unambiguously runs ``cat``/``grep``/``egrep``/``fgrep`` on stdin.

    Refused when the segment itself redirects or substitutes: a nominal text reader whose output
    feeds a file or an interpreter (``grep . > >(sh)``) is not an inert consumer. A path-qualified
    consumer is trusted only under the system bin directories — anywhere else a ``cat``-basename
    path is replaceable (symlinked to a shell) and its basename proves nothing."""
    if _line_has_output_redirection(raw_segment):
        return False
    try:
        tokens = _shlex_tokens(raw_segment)
    except ValueError:
        return False
    if not tokens:
        return False
    if _resolution_crossed_string_command_option(tokens):
        return False
    index = _strict_consumer_command_index(tokens)
    if index is None:
        return False
    if not _command_prefix_tokens_trusted(tokens[:index]):
        return False
    consumer = tokens[index]
    if "/" in consumer:
        # Wrapper peeling and env assignments above already resolved the command identity; what
        # remains is the literal executable token, and only the system bin dirs are non-replaceable.
        path = Path(consumer)
        if str(path.parent) not in _TRUSTED_CONSUMER_DIRECTORIES:
            return False
    return _executable_name(consumer) in _KNOWN_TEXT_STDIN_CONSUMERS


def _line_has_untrusted_pipe_consumers(line: str) -> bool:
    """True when a real pipeline includes a consumer outside the known text-reader set."""
    segments = _split_line_on_pipe_operators(line)
    if len(segments) <= 1:
        return False
    return any(not _is_known_text_stdin_consumer_segment(segment) for segment in segments[1:])


def _mask_python_c_arguments(arguments: list[str]) -> Optional[list[str]]:
    """Mask only the leading standalone ``-c`` code operand when inert; else ``None``.

    After the interpreter accepts ``-c`` <program>, remaining tokens are program ``sys.argv``
    (a later ``-c`` is data, not another code operand). Unsupported layouts stay literal by
    returning ``None``. Execution markers in any argument disable masking (fail closed).
    """
    if any(marker in argument for argument in arguments for marker in _UNSAFE_DATA_ARG_MARKERS):
        return None
    if not arguments or arguments[0] != "-c" or len(arguments) < 2:
        return None
    if not _is_inert_python_observation(arguments[1]):
        return None
    return ["-c", "arg", *arguments[2:]]


def _starts_shell_expansion(line: str, position: int) -> bool:
    """True when the ``$`` at *position* names something a POSIX shell would expand:
    ``${``/``$(``, a parameter name (letters, digits, ``_``), or a special/positional parameter
    (``$@ $* $# $? $- $$ $! $0``–``$9``). A bare ``$`` before a blank or quote stays literal."""
    nxt = line[position + 1 : position + 2]
    if not nxt:
        return False
    return nxt in "{(" or nxt == "_" or nxt.isalnum() or nxt in "@*#?-$!0123456789"


def _line_has_expandable_shell_dollar(line: str) -> bool:
    """True when *line* carries a ``$``/backtick a shell would expand before execution.

    One conservative gate, run on the raw line BEFORE any token reconstruction: shlex resolves
    quotes during tokenization, so an expandable ``$var`` reaches every downstream classifier as
    literal text and expands only at execution — after classification. Unquoted operand
    substitution (``${v:- #}`` swallowing a later ``|``/``>`` behind what shlex reads as a
    comment) and double-quoted ``python -c "…$var…"`` operands are then the same failure, so both
    refuse here: the whole line stays literal and the plain regex sees the lifecycle text.

    What the shell cannot expand is still supported: single-quoted and backslash-escaped text is
    literal, and a word-start unquoted ``#`` begins a true comment (nothing after it can expand,
    ending the scan). Inside double quotes only ``\\ $ " ` `` are escapable; a backslash before
    anything else is data, but the following character is still consumed so a ``\\$`` never
    misreads.
    """
    in_single = in_double = escape = False
    at_word_start = True
    for position, character in enumerate(line):
        if escape:
            escape = False
        elif in_single:
            if character == "'":
                in_single = False
        elif in_double:
            if character == "\\":
                escape = True
            elif character == '"':
                in_double = False
            elif character == "`" or (
                character == "$" and _starts_shell_expansion(line, position)
            ):
                return True
        elif character == "\\":
            escape = True
            at_word_start = False
        elif character == "'":
            in_single = True
            at_word_start = False
        elif character == '"':
            in_double = True
            at_word_start = False
        elif character == "#" and at_word_start:
            return False  # a true comment: nothing after it can expand
        elif character == "`" or (
            character == "$" and _starts_shell_expansion(line, position)
        ):
            return True
        elif character in (" ", "\t", ";", "&", "|", "(", ")"):
            # Blanks AND control operators can begin a new word; `;# note $PATH` is a comment.
            at_word_start = True
        else:
            at_word_start = False
    return False


# Environment names whose retargeting (persistent or command-local) makes later bare-name
# lookups unprovable at this masking boundary.
_PERSISTENT_ENV_NAMES = frozenset({"PATH", "PYTHONPATH"})

# Shell builtins whose execution provably does nothing (`false || grep …`): no output, no
# environment, no name-table change — only the exit status the shell keeps anyway.
_STATELESS_BUILTIN_NAMES = frozenset({"true", "false", ":"})


def _segment_provably_stateless(segment: list[str]) -> bool:
    """True when one command segment is a shape this guard can prove leaves no persistent shell
    state: a strict inert ``python -c`` observation, or one of its own lexical readers
    (``cat``/``grep``/… stdin consumers and ``_DATA_SINK_EXECUTABLES``) with an unretargeted
    command identity.

    Provable, not enumerated: the question is never whether the segment matches a known
    state-DECLARING shape (``alias cat=sh``, ``cat(){ sh; }``, ``builtin alias 'cat=sh'``, a
    definition behind ``if true; then`` … cannot all be enumerated), but whether the segment is
    one of the few supported stateless shapes. Anything else — an unknown command, a wrapper
    option this guard cannot resolve, an assignment retargeting PATH/PYTHONPATH — may shadow a
    consumer or interpreter name and therefore counts as persistent state. Quote-resolved
    through ``_shlex_tokens`` upstream: ``alias 'cat=sh'`` arrives as the resolved tokens
    ``alias cat=sh``, an unknown command, and refuses.
    """
    index = _command_token_index(segment)
    if index is None:
        # No command past the assignments: a bare `FOO=bar` line keeps value in the shell.
        return False
    prefix = segment[:index]
    if any(
        _ENV_ASSIGNMENT.match(token)
        and token.split("=", 1)[0] in _PERSISTENT_ENV_NAMES
        for token in prefix
    ):
        # `PATH=x cmd` / `env PYTHONPATH=/evil python3 …` retarget later name lookups whether
        # the assignment is persistent or wrapper-carried.
        return False
    executable = segment[index]
    name = _executable_name(executable)
    if "/" in executable and str(Path(executable).parent) not in _TRUSTED_CONSUMER_DIRECTORIES:
        # The interpreter token itself is an executed path: only the system bin dirs are
        # non-replaceable, so `./python3 -c <accepted payload>` cannot prove statelessness
        # on the strength of its basename alone.
        return False
    if _is_python_interpreter(name):
        return _mask_python_c_arguments(segment[index + 1 :]) is not None
    consumer_index = _strict_consumer_command_index(segment)
    if consumer_index is None:
        return False
    # The same all-the-way-back trust the pipe-consumer check owns: only the peeled consumer
    # token was validated before, so `./env cat` / `env PATH=/evil cat` passed on the strength of
    # the final `cat` alone. The complete wrapper chain must stay provable.
    if not _command_prefix_tokens_trusted(segment[:consumer_index]):
        return False
    consumer = segment[consumer_index]
    if "/" in consumer and str(Path(consumer).parent) not in _TRUSTED_CONSUMER_DIRECTORIES:
        return False
    return _executable_name(consumer) in (
        _KNOWN_TEXT_STDIN_CONSUMERS | _DATA_SINK_EXECUTABLES | _STATELESS_BUILTIN_NAMES
    )


def _command_has_output_redirection(text: str) -> bool:
    """True when ANY line of the command redirects output. Refusal is deliberately command-wide:
    a redirection can outlive its line or observe text written on another one — ``exec > run.sh``
    on an earlier line keeps redirecting later lines' stdout, a parenthesized/braced group or a
    ``while ...; done > run.sh`` loop redirects body lines from the CLOSING line — so per-line
    masking cannot prove where masked text lands. Every explicit output sink stays visible."""
    return any(
        _line_has_output_redirection(line) for line in text.splitlines() or [text]
    )


def _mask_data_sink_arguments(text: str) -> str:
    """Replace data-sink executables' arguments with a neutral placeholder.

    The regex cannot tell an EXECUTED lifecycle command from the same characters as *data* (a grep
    pattern, a SQL literal): every argument of a ``_DATA_SINK_EXECUTABLES`` segment becomes ``arg``
    and a match that survives is a real command. Strictly fail-closed: masking is skipped when the
    line pipes into a shell/interpreter, any argument carries an execution marker, or the line
    cannot be tokenized. Masking can only ALLOW what the plain regex would block, never block more.

    ``python -c`` payloads are the same class when they fully match the inert observation
    grammar above: the quoted text is source, not a shell command.

    Refused outright when the line redirects output, process-substitutes, or carries a shell
    expansion: the masked text can land in an executed file or interpreter, and an expansion
    rewrites the line only at execution — either way the line stays literal for the plain regex.
    When shlex's comment drop would swallow real shell text (an unquoted mid-word ``#``), the
    dropped tail is preserved on the rebuilt
    line instead — masking never loses characters a POSIX shell would still execute.

    Masking is admitted only inside a provably stateless prefix: each earlier segment — on the
    same line or an earlier one — must be one of the supported stateless shapes
    (``_segment_provably_stateless``). A command or shell
    definition, ``PATH``/``PYTHONPATH`` retargeting, ``cd``, an unknown command, a definition
    behind ``if true; then``) keeps that segment and every later line literal: a shadowed
    consumer or interpreter name makes per-line classification unprovable, and this boundary
    refuses rather than enumerating declarations. Any explicit output redirection anywhere in
    the command refuses masking entirely (``_command_has_output_redirection``). Ambient
    interpreter/PATH state outside the command text is not visible to this boundary and is
    documented rather than guessed about.
    """
    if _command_has_output_redirection(text):
        return text
    lines_out: list[str] = []
    changed = False
    # Provability of the prefix seen so far. Once a line or segment cannot be proved stateless,
    # every later segment stays literal.
    prefix_stateless = True
    for line in text.splitlines() or [text]:
        if (
            _PIPE_TO_INTERPRETER.search(line)
            or _line_has_output_redirection(line)
            or _line_has_expandable_shell_dollar(line)
            or _line_has_untrusted_pipe_consumers(line)
        ):
            # Refused before token reconstruction — and unprovable, so the prefix is poisoned:
            # a redirection can feed an executed file, and a shell expansion rewrites the line
            # only AFTER shlex has classified it.
            prefix_stateless = False
            lines_out.append(line)
            continue
        preserved_tail = _mid_word_hash_tail(line)
        try:
            tokens = _shlex_tokens(line)
        except ValueError:
            prefix_stateless = False
            lines_out.append(line)
            continue

        rebuilt: list[str] = []
        for segment in _split_segments(tokens, keep_controls=True):
            if len(segment) == 1 and segment[0] and set(segment[0]) <= _CONTROL_CHARS:
                if set(segment[0]) <= {"(", ")"}:
                    # Parentheses after a name are a function definition (`cat ( ) { …; }`,
                    # `c'a't(){ …; }`); after anything else they open a subshell/group — neither
                    # shape's body can be proved stateless by name.
                    prefix_stateless = False
                rebuilt.extend(segment)
                continue
            if not prefix_stateless:
                rebuilt.extend(segment)
                continue
            index = _command_token_index(segment)
            if index is not None and any(
                _ENV_ASSIGNMENT.match(token)
                and token.split("=", 1)[0] in _PERSISTENT_ENV_NAMES
                for token in segment[:index]
            ):
                # `PYTHONPATH=/evil python3 -c …` / `PATH=x grep …`: the assignment retargets
                # THIS segment's name resolution, so its own arguments stay literal too.
                prefix_stateless = False
                rebuilt.extend(segment)
                continue
            # Masking eligibility and prefix provability are the same question: a segment whose
            # command identity cannot be proved stateless (`./grep …`, an unknown wrapper) must
            # poison the prefix here, not only when it falls through unmasked below.
            stateless = _segment_provably_stateless(segment)
            if (
                index is not None
                and stateless
                and Path(segment[index]).name in _DATA_SINK_EXECUTABLES
            ):
                arguments = segment[index + 1 :]
                if not any(
                    _DOT_COMMAND_ARGUMENT.match(argument)
                    or any(marker in argument for marker in _UNSAFE_DATA_ARG_MARKERS)
                    for argument in arguments
                ):
                    changed = True
                    rebuilt.extend(segment[: index + 1])
                    rebuilt.extend("arg" for _ in arguments)
                    continue
            if index is not None and stateless and _is_python_interpreter(segment[index]):
                masked_args = _mask_python_c_arguments(segment[index + 1 :])
                if masked_args is not None:
                    changed = True
                    rebuilt.extend(segment[: index + 1])
                    rebuilt.extend(masked_args)
                    continue
            if not stateless:
                # An unprovable segment (`alias cat=sh`, `shopt -s expand_aliases`, `cd /x`,
                # `python3 script.py`, a definition behind `if true; then` …) shadows every
                # later segment on this line and every later line the same way.
                prefix_stateless = False
            rebuilt.extend(segment)
        rebuilt_line = " ".join(rebuilt)
        if preserved_tail:
            rebuilt_line = f"{rebuilt_line} {preserved_tail}"
        lines_out.append(rebuilt_line)
    return "\n".join(lines_out) if changed else text


def _lifecycle_command_scan_with_data_exemption(text: str) -> bool:
    """Lifecycle scan exempting matches inside data arguments: cheap regex first (no-match pays
    nothing), then re-scan with data-sink arguments masked; only a surviving match blocks."""
    if not contains_gateway_lifecycle_command(text):
        return False
    normalized = _SHELL_LINE_CONTINUATION.sub(" ", text)
    return contains_gateway_lifecycle_command(_mask_data_sink_arguments(normalized))


def _direct_lifecycle_scan(command: str) -> bool:
    """Pure-string direct scans: lifecycle regex (data-exempted) + submit."""
    return (
        _lifecycle_command_scan_with_data_exemption(command)
        or contains_launchctl_submit_command(command)
    )


# --- path handling ----------------------------------------------------------------------------

def _resolve_lenient(path: Path) -> Path:
    """``path.resolve(strict=False)``, falling back to *path* on OSError (unreadable/long) or
    ValueError (embedded NUL from decoded binary tokenized as a path) — never crash the guard."""
    try:
        return path.resolve(strict=False)
    except (OSError, ValueError):
        return path


def _is_cloud_placeholder_path(path: Path) -> bool:
    """True for paths inside a macOS FileProvider-backed subtree. ``O_NONBLOCK`` does not make
    regular-file reads non-blocking, so opening an evicted placeholder can wait indefinitely for
    hydration before any command timeout starts: identify the boundary from the path alone."""
    parts = path.parts
    return any(
        parts[index - 1] == "Library" and part in _CLOUD_PLACEHOLDER_MARKERS
        for index, part in enumerate(parts)
        if index
    )


def _on_cloud_path(path: Path) -> bool:
    """Lexical OR resolved cloud check: covers direct cloud paths and local symlinks into one."""
    return _is_cloud_placeholder_path(path) or _is_cloud_placeholder_path(_resolve_lenient(path))


def _expand_candidate_path(candidate: str) -> Optional[Path]:
    """Sanitize a tokenized path candidate at the ingestion boundary. Tokens from shlex-splitting
    arbitrary (possibly binary-decoded) text can carry NUL or junk that each downstream ``Path`` op
    rejects differently (ValueError, RuntimeError when HOME is unset under launchd, OSError); reject
    once here. ``None`` = not a real path, nothing to scan.

    Every OS-facing ``Path`` operation downstream (``expanduser``, ``os.open``, ``resolve``) raises a
    *different* exception for the same junk (``ValueError: embedded null byte``, ``RuntimeError: Could not
    determine home directory`` when HOME is unset under launchd, OSError for over-long paths). Rejecting
    here — once, before any OS call — is the whole-class fix; catching per-syscall was the whack-a-mole that
    produced #76762, #77703, #77780, and #78256.
    """
    if not candidate or "\x00" in candidate:
        return None
    try:
        return Path(candidate).expanduser()
    except (ValueError, RuntimeError, OSError):
        return None


def _resolved_or_nothing(candidate: str, cwd: Optional[str]) -> Iterator[Path]:
    """Yield *candidate* anchored on *cwd* (or the process cwd) when it is a real path."""
    path = _expand_candidate_path(candidate)
    if path is None:
        return
    if not path.is_absolute():
        try:
            path = Path(cwd or Path.cwd()) / path
        except OSError:
            # Path.cwd() can raise when the process cwd was deleted.
            return
    yield path


def _resolve_script_path(script_path: str) -> Optional[Path]:
    """Resolve a cron ``script`` value the way ``cron.scheduler`` does (relative paths live under
    ``<HERMES_HOME>/scripts/``) so the guard scans the file that will actually run."""
    from hermes_constants import get_hermes_home

    raw = _expand_candidate_path(script_path)
    if raw is None:
        return None
    if raw.is_absolute():
        return raw
    try:
        return get_hermes_home() / "scripts" / raw
    except (RuntimeError, OSError):
        # get_hermes_home() falls back to Path.home(), which raises when neither HERMES_HOME nor
        # HOME is resolvable (launchd/systemd) — same ingestion contract: nothing to scan.
        return None


def _resolve_script_directory(script_path: str) -> Optional[str]:
    """Return the directory *script_path* resolves to, handling relative names."""
    try:
        path = _resolve_script_path(script_path)
        if path is not None and path.is_absolute():
            return str(path.parent)
    except Exception:
        pass
    return None


# --- referenced-script discovery --------------------------------------------------------------

def _iter_option_values(segment: list[str], start: int, option: str) -> Iterator[str]:
    """Yield values given to *option*, in both ``--opt v`` and ``--opt=v`` form."""
    prefix = option + "="
    for position in range(start + 1, len(segment)):
        token = segment[position]
        if token == option and position + 1 < len(segment):
            yield segment[position + 1]
        elif token.startswith(prefix):
            yield token[len(prefix):]


def _references_at(segment: list[str], index: int, cwd: Optional[str]) -> Iterator[tuple[Path, bool]]:
    """Yield ``(script, honors_shebang)`` for scripts the token at *index* executes.

    A shell or ``source`` invocation ignores the file's shebang; direct exec
    honors it. The distinction prevents a Node/Python shim from being walked
    as shell without weakening ``bash <that-same-file>``.
    """
    if index >= len(segment):
        return
    executable = segment[index]
    executable_name = _executable_name(executable)

    if executable_name in {".", "source"}:
        if len(segment) > index + 1:
            for path in _resolved_or_nothing(segment[index + 1], cwd):
                yield path, False
        return

    if executable_name in _SHELL_EXECUTABLES:
        arguments = segment[index + 1 :]
        arg_index = 0
        while arg_index < len(arguments):
            argument = arguments[arg_index]
            if argument == "--":
                arg_index += 1
                break
            if argument in _SHELL_COMMAND_FLAGS:
                break
            if argument in _SHELL_OPTIONS_WITH_VALUES:
                arg_index += 2
                continue
            if argument.startswith("-"):
                arg_index += 1
                continue
            break
        if arg_index < len(arguments) and arguments[arg_index] not in _SHELL_COMMAND_FLAGS:
            for path in _resolved_or_nothing(arguments[arg_index], cwd):
                yield path, False
        return

    # A bare "/" is pathlib's division operator in Python sources, not an executable; resolving it
    # hits the filesystem root and fails the regular-file check, hard-blocking innocent .py scripts.
    if executable.strip("/") and ("/" in executable or executable.endswith((".sh", ".bash", ".zsh"))):
        for path in _resolved_or_nothing(executable, cwd):
            yield path, True


def _iter_referenced_shell_scripts(command: str, *, cwd: Optional[str] = None) -> Iterator[tuple[Path, bool]]:
    """Yield scripts executed directly or through a POSIX shell. Each segment is read at the
    original token AND at the peeled wrapper target — additive on purpose: peeling must never REMOVE
    a reference (a local ``./timeout`` is a script, not the coreutils wrapper)."""
    for segment in _iter_command_segments(command):
        index = _command_token_index(segment)
        if index is None:
            continue
        yield from _references_at(segment, index, cwd)
        peeled = _peel_transparent_prefixes(segment, index)
        if peeled != index:
            yield from _references_at(segment, peeled, cwd)


def _has_non_shell_shebang(text: str) -> bool:
    """Whether a directly executed file is interpreted by something other than a POSIX shell."""
    first_line = text.split("\n", 1)[0]
    if not first_line.startswith("#!"):
        return False
    try:
        tokens = shlex.split(first_line[2:])
    except ValueError:
        return False
    if not tokens:
        return False
    interpreter = tokens[0]
    if _executable_name(interpreter) == "env":
        arguments = tokens[1:]
        if arguments[:1] in (["-S"], ["--split-string"]):
            arguments = arguments[1:]
            if len(arguments) == 1:
                try:
                    arguments = shlex.split(arguments[0])
                except ValueError:
                    return False
        # Unknown env options and assignments stay on the conservative shell-walk path.
        if not arguments or arguments[0].startswith("-") or "=" in arguments[0]:
            return False
        interpreter = arguments[0]
    return _executable_name(interpreter) not in _SHELL_EXECUTABLES


def _iter_shell_command_payloads(command: str) -> Iterator[str]:
    """Yield code passed through ``sh|bash|... -c`` (and ``su -c`` / ``env -S``) for recursive
    scanning."""
    for segment in _iter_command_segments(command):
        index = _command_token_index(segment)
        if index is None:
            continue
        # Read at the ORIGINAL token: peeling past `su`/`env` would discard the command option.
        for option in _STRING_COMMAND_OPTIONS.get(_executable_name(segment[index]), ()):
            yield from _iter_option_values(segment, index, option)
        index = _executed_command_index(segment)
        if index is None or _executable_name(segment[index]) not in _SHELL_EXECUTABLES:
            continue
        arguments = segment[index + 1 :]
        for arg_index, argument in enumerate(arguments[:-1]):
            if argument in _SHELL_COMMAND_FLAGS:
                yield arguments[arg_index + 1]
                break


# --- referenced-script reading ----------------------------------------------------------------

def _has_binary_magic(data: bytes) -> bool:
    """True when *data* starts with a known compiled-binary signature. Deliberately narrower than
    "contains a NUL": ``bash`` still executes a NUL-bearing script, so a padded script must not
    bypass the scan. A shebang always wins (interpreted, never binary). Extensions are not
    consulted: a suffixless script must still be scanned and fail closed if oversized."""
    if data.startswith(b"#!"):
        return False
    return data.startswith(_BINARY_MAGICS)


def _read_referenced_script(
    path: Path, *, max_bytes: Optional[int] = None
) -> tuple[Optional[str], bool]:
    """Read a referenced script without racing SQLite connection lifecycle.

    The registry check must cover the complete ``open``/``read``/``close``
    sequence. A separate ``has_live_connection`` check would leave a race in
    which another thread opens SQLite after the check but before this function
    closes its descriptor, cancelling that connection's POSIX locks.
    """
    from hermes_cli.sqlite_safe_read import LiveConnectionError, offline_file_access

    try:
        with offline_file_access(path, what="read referenced script"):
            return _read_referenced_script_unlocked(path, max_bytes=max_bytes)
    except LiveConnectionError:
        return None, True
    except (OSError, ValueError):
        # Invalid path values, including embedded NULs, are not scripts.
        return None, False


def _read_referenced_script_unlocked(
    path: Path, *, max_bytes: Optional[int] = None
) -> tuple[Optional[str], bool]:
    """Return ``(text, unsafe)`` using bounded, regular-file-only reads.

    Shared choke point for every local script read, so the cloud-placeholder refusal lives here: a
    FileProvider path is never opened — not even to check hydration — because an evicted
    placeholder's ``open()`` can hang preflight. Lexical check: direct paths; resolved: symlinks.
    ``max_bytes`` lowers the per-file cap to what the calling walk can still afford.

    See #88052.
    """
    byte_limit = _capped_read_limit(max_bytes)
    if _on_cloud_path(path):
        return None, True
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except (OSError, ValueError):
        # OSError: unreadable/missing/over-long. ValueError: embedded NUL in *path*. Either is
        # "nothing to scan" — never crash the guard.
        return None, False
    try:
        # ValueError: an embedded NUL byte in *path* itself — a binary's decoded bytes tokenized into a
        # bogus script path by the recursion (#77703).
        metadata = os.fstat(descriptor)
        # Directories are not scripts. Docker Desktop writes ``fpath=(~/.docker/completions …)`` into
        # ``~/.zshrc``; the walk then treats that dir as a referenced script and used to fail-closed,
        # blocking ``source ~/.zshrc`` (#86753). Devices/sockets stay fail-closed.
        if not stat.S_ISREG(metadata.st_mode):
            # Directories are not scripts (`fpath=(~/.docker/completions …)` in ~/.zshrc must not
            # block `source ~/.zshrc`). Devices/sockets stay fail-closed.
            return None, not stat.S_ISDIR(metadata.st_mode)
        # Sniff a small prefix first: compiled binaries are never shell scripts, so skip them
        # WITHOUT reading the rest or feeding decoded garbage into the recursion.
        # Deliberately NOT keyed on the mere presence of a NUL byte (#77927): bash executes a text script
        # straight past an embedded NUL, so NUL-bearing text must fall through to the magic-number check +
        # NUL-strip below.
        data = os.read(descriptor, _BINARY_SNIFF_BYTES)
        if _has_binary_magic(data):
            return None, False
        # A regular file whose size already exceeds the cap fails closed without reading it (the
        # walk budget can be far below 1 MiB).
        if metadata.st_size > byte_limit:
            return None, True
        # Read the remainder (bounded); loop because os.read may return short.
        while len(data) <= byte_limit:
            chunk = os.read(descriptor, byte_limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError:
        return None, False
    finally:
        os.close(descriptor)
    if _has_binary_magic(data):
        return None, False
    # Size check BEFORE NUL stripping: stripping shrinks the buffer and would let an oversized file
    # slip under the threshold past this fail-closed branch.
    if len(data) > byte_limit:
        return None, True
    if b"\x00" in data:
        data = data.replace(b"\x00", b"")
    return data.decode("utf-8", errors="replace"), False


def _sanitize_remote_script_text(
    text: Optional[str], *, max_bytes: Optional[int] = None
) -> tuple[Optional[str], bool]:
    """Apply the local-read contract to text from an untrusted ``read_remote_script`` callback: NUL
    means binary (nothing to scan, checked first); oversized fails closed. Size compares re-encoded
    *bytes* (matching the ``head -c`` wire bound): a >1 MiB multibyte file truncated at the byte cap
    decodes to fewer chars, and a char count would scan instead of failing.

    The recursion boundary must not trust its callbacks: any backend (SSH, Modal, Daytona, or a future one)
    can hand back raw binary bytes decoded as text, or arbitrarily large output. Enforced here rather than
    inside each callback so the guarantee holds for every callback, not just the ones we hardened. See
    #76762, #77703.
    """
    if not text or "\x00" in text:
        return None, False
    byte_limit = _capped_read_limit(max_bytes)
    if len(text) > byte_limit:
        return None, True  # chars <= bytes: over the cap without encoding
    if len(text.encode("utf-8", errors="replace")) > byte_limit:
        return None, True
    return text, False


def _read_script_for_scanning(script_path: str) -> tuple[str, Optional[str]]:
    """``(text, refusal)``: read a cron script with the bounded scanner. Non-regular/oversized/live
    SQLite inputs fail closed with a NAMED *refusal* (never a lifecycle-shaped verdict); missing or
    unreadable paths stay empty so scheduler validation reports them."""
    resolved = _resolve_script_path(script_path)
    if resolved is None:
        return "", None
    script_text, unsafe = _read_referenced_script(resolved)
    if unsafe:
        return "", _unreadable_reason(resolved)
    return script_text or "", None


# --- recursive walk ---------------------------------------------------------------------------

def _contains_unsafe_gateway_action(
    command: str, *, cwd: Optional[str], depth: int, visited: set[Path], budget: _LifecycleScanBudget,
    read_remote_script: Optional[_ReadRemoteScriptFn] = None, executed: bool = True,
) -> bool:
    """``executed=False`` means *command* is the content of a file that is only MENTIONED in inert
    (masked) text: it is still scanned for a literal lifecycle command, but "could not scan" (budget,
    depth, size, device, live SQLite, cloud) is "nothing to scan" there, never a block (#113944)."""
    # Charge BEFORE _direct_lifecycle_scan: every scan in it tokenizes with shlex.
    if not budget.charge_text(command):
        return _budget_exhausted(budget, "text", depth) if executed else False
    if _direct_lifecycle_scan(command):
        return True
    if depth >= _MAX_REFERENCED_SCRIPT_DEPTH:
        return executed

    def recurse(text: str, cwd: Optional[str], executed: bool) -> bool:
        return _contains_unsafe_gateway_action(
            text, cwd=cwd, depth=depth + 1, visited=visited, budget=budget,
            read_remote_script=read_remote_script, executed=executed,
        )

    # The walks below must see the same masked view `_direct_lifecycle_scan` sees (#110422): a
    # path or `sh -c` payload inside a provably-inert heredoc body is never shell-executed, and an
    # oversized data file mentioned there otherwise fails closed as a "script".
    from tools.shell_heredoc import strip_inert_heredoc_bodies

    walk_command = strip_inert_heredoc_bodies(command)

    for payload in _iter_shell_command_payloads(walk_command):
        if recurse(payload, cwd, executed):
            return True

    # Paths named only inside a masked body are still READ: an interpreter body that hands
    # `/x/restart.sh` to os.system() executes it. Only the fail-closed verdicts (cloud placeholder,
    # oversized/binary, budget) stay restricted to the executed view — a mere data mention must not
    # trip them. Executed candidates come first so a mention never starves a real script's budget.
    candidates = [
        (path, executed, honors_shebang) for path, honors_shebang
        in _iter_referenced_shell_scripts(walk_command, cwd=cwd)
    ]
    if walk_command != command:
        candidates += [
            (path, False, honors_shebang) for path, honors_shebang
            in _iter_referenced_shell_scripts(command, cwd=cwd)
        ]

    for script_path, candidate_executed, honors_shebang in candidates:
        if not isinstance(script_path, Path):
            continue
        # Do not touch a FileProvider path even to discover whether the file is hydrated.
        if _on_cloud_path(script_path):
            if candidate_executed:
                return _refuse_unreadable(
                    budget, script_path,
                    f"`{script_path}` lives on a cloud-synced path (iCloud Drive / "
                    "~/Library/CloudStorage) that the guard refuses to open",
                )
            continue
        resolved = _resolve_lenient(script_path)
        if resolved in visited:
            continue
        if not budget.charge_path():
            if candidate_executed:
                return _budget_exhausted(budget, "paths", depth)
            break  # remaining candidates are all mentions
        visited.add(resolved)
        # Never read more than the walk can still afford to tokenize; a file larger than the
        # remainder fails closed exactly like an oversized one.
        script_text, unsafe = _read_referenced_script(script_path, max_bytes=budget.bytes_remaining)
        if unsafe:
            if candidate_executed:
                return _refuse_unreadable(budget, script_path, _unreadable_reason(script_path))
            continue
        if script_text is None and read_remote_script is not None:
            # Local path missing; the remote backend's output crosses the same trust boundary as a
            # local read — sanitize identically (binary skip + size fail-closed).
            if not budget.charge_remote_read():
                if candidate_executed:
                    return _budget_exhausted(budget, "remote reads", depth)
                break
            script_text, unsafe = _sanitize_remote_script_text(
                read_remote_script(str(script_path)), max_bytes=budget.bytes_remaining
            )
            if unsafe:
                if candidate_executed:
                    return _refuse_unreadable(
                        budget, script_path,
                        f"`{script_path}` read from the backend exceeds the scan cap "
                        f"({_MAX_REFERENCED_SCRIPT_BYTES} bytes) or the remaining walk budget",
                    )
                continue
        if not script_text:
            continue
        if honors_shebang and _has_non_shell_shebang(script_text):
            # The interpreter is not a shell: scan the whole file for literal lifecycle commands,
            # but do not mistake its language's path expressions for nested shell references.
            if not budget.charge_text(script_text):
                if candidate_executed:
                    return _budget_exhausted(budget, "text", depth)
                continue
            if _direct_lifecycle_scan(script_text):
                return True
            continue
        # Relative references inside a script resolve against that script's directory, not the cwd.
        if recurse(script_text, _resolve_script_directory(str(resolved)) or cwd, candidate_executed):
            return True
    return False


def scan_gateway_lifecycle(
    command: str, *, cwd: Optional[str] = None,
    read_remote_script: Optional[_ReadRemoteScriptFn] = None,
) -> tuple[bool, Optional[str]]:
    """``(unsafe, refusal)``: *refusal* names a non-lifecycle reason the walk failed closed (budget,
    size, device, live SQLite, cloud) so callers can tell the model; ``None`` when the verdict is a
    real lifecycle command or the command is allowed.

    Total by construction: never raises. Direct scans are pure string ops; the referenced-script
    walk (filesystem, remote backends, shlex on decoded bytes) is best-effort defense-in-depth — an
    unexpected failure is logged and treated as "walk found nothing".

    This is the contract #76762 established ("a guarded path must never crash the guard") enforced at the
    boundary instead of per-syscall: a guard crash propagates out of ``tools/terminal_tool.py`` and breaks
    every terminal command until the gateway restarts (#77780, #78256), which is strictly worse than either
    verdict.
    """
    budget = _LifecycleScanBudget()
    try:
        unsafe = _contains_unsafe_gateway_action(
            command, cwd=cwd, depth=0, visited=set(), budget=budget,
            read_remote_script=read_remote_script,
        )
        return unsafe, budget.refusal if unsafe else None
    except Exception:
        logger.warning(
            "lifecycle guard referenced-script walk failed; "
            "falling back to direct-scan verdict",
            exc_info=True,
        )
        try:
            return _direct_lifecycle_scan(command), None
        except Exception:
            # If even the data-argument masker fails, fall to raw regex + submit scan: stay total.
            return (contains_gateway_lifecycle_command(command)
                    or contains_launchctl_submit_command(command)), None


def contains_gateway_lifecycle_command_or_referenced_script(
    command: str, *, cwd: Optional[str] = None,
    read_remote_script: Optional[_ReadRemoteScriptFn] = None,
) -> bool:
    """Detect lifecycle/submit commands, including bounded nested scripts (see
    ``scan_gateway_lifecycle`` for the contract)."""
    return scan_gateway_lifecycle(command, cwd=cwd, read_remote_script=read_remote_script)[0]


def check_gateway_lifecycle(prompt: Optional[str], script: Optional[str] = None) -> None:
    """Raise ``GatewayLifecycleBlocked`` if *prompt* or *script* contains a gateway-lifecycle
    command. The script is read from disk and concatenated with the prompt so a command cannot slip
    through by being split across the two. Callers let the ``ValueError``-shaped exception
    propagate."""
    combined = prompt or ""
    python_script = False
    refusal: Optional[str] = None
    if script:
        resolved_script = _resolve_script_path(script)
        # Attribute the refusal correctly: not a lifecycle command, but a cloud path never opened.
        if resolved_script is not None and _on_cloud_path(resolved_script):
            raise GatewayLifecycleBlocked(
                # Attribute the refusal correctly: the script is not known to contain a lifecycle command —
                # it lives on a cloud-synced FileProvider path (iCloud Drive / ~/Library/CloudStorage) that
                # the guard refuses to open because an evicted placeholder can hang preflight indefinitely
                # (#88052). Fail closed with the real reason instead of implying a dangerous lifecycle
                # command.
                "Blocked: the cron script lives on a cloud-synced path "
                "(iCloud Drive / ~/Library/CloudStorage). Opening an "
                "evicted FileProvider placeholder can hang the guard's "
                "preflight scan indefinitely, so it is refused without "
                "being read. Move the script to a local, non-cloud path "
                "(e.g. ~/.hermes/scripts/) and recreate the job."
            )
        python_script = resolved_script is not None and resolved_script.suffix == ".py"
        script_text, refusal = _read_script_for_scanning(script)
        if script_text:
            combined = f"{combined}\n{script_text}"

    if refusal:
        unsafe = True
    elif python_script:
        # Python runs via the interpreter, never a POSIX shell, and the shell reference walk is a
        # false-positive generator on Python sources (pathlib "/" resolves to the filesystem root).
        # The regex still scans the full text; non-regular/oversized files fail closed above (named refusal).
        # The data-exemption masker tokenizes with shlex, so it is charged against the walk budget.
        # The direct command regex below still scans the full text, so a literal `hermes gateway restart`
        # embedded in a .py script is still blocked. See #77131, #78398.
        budget = _LifecycleScanBudget()
        if not budget.charge_text(combined):
            unsafe = _budget_exhausted(budget, "text", 0)
            refusal = budget.refusal
        else:
            unsafe = _lifecycle_command_scan_with_data_exemption(combined)
    else:
        unsafe, refusal = scan_gateway_lifecycle(
            combined, cwd=_resolve_script_directory(script) if script else None
        )
    if unsafe and refusal:
        raise GatewayLifecycleBlocked(
            f"Blocked: the lifecycle guard could not scan this cron job or referenced script: {refusal}. "
            "Nothing in the job is known to contain a gateway lifecycle command, but a script "
            "the job executes must be scannable (a regular text file under 1 MiB) before it can run."
        )
    if unsafe:
        raise GatewayLifecycleBlocked(
            "Blocked: cron job contains a gateway lifecycle command or persistent "
            "launchctl submit operation. This is blocked to prevent agent-driven "
            "SIGTERM-respawn loops under launchd/systemd supervision "
            "(#30719). Run `hermes gateway restart` from a shell outside "
            "the running gateway instead."
        )
