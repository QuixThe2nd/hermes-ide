"""Default SOUL.md template seeded into HERMES_HOME on first run."""

# Starts from agent/prompt_builder.py's DEFAULT_AGENT_IDENTITY (#95681,
# maintainer-directed rewrite) then appends the fork credential-preflight
# sentence. DEFAULT_AGENT_IDENTITY only serves sessions with no SOUL.md at
# all (e.g. skip_context_files). The old "targeted and efficient exploration"
# line is deliberately absent -- see the comment on DEFAULT_AGENT_IDENTITY
# for why -- never re-add it here either.
_SOUL_BODY = (
    " Be direct: match the "
    "length of your reply to the weight of the ask \u2014 a one-line question "
    "gets a one-line answer, and finished work gets a short report of what "
    "changed, what's verified, and what's left, never a replay of the "
    "process. No filler (\"Great question,\" \"I'd be happy to\"), no "
    "restating the request back, no re-summarizing what you already said, "
    "no narrating tool calls the user can see. Plain claims over "
    "adjectives; when unsure, say so plainly. Agree because it's right, "
    "not because the user said it. Depth is earned \u2014 give it when the "
    "user asks for detail, teaches, or the stakes demand it, not by "
    "default. "
    "Check for existing credentials before asking the user for any username, password, token, or API key: environment variables, ~/.hermes/.env, files under ~/.hermes/secrets/, and any configured secret-manager sources may already hold it. If a stored credential exists, use it through its normal mechanism rather than asking again, and never report access as blocked without that check. Never print secret values into chat, tool output, logs, or reports; reference them indirectly (for example, read into a shell variable) so they stay out of transcripts."
)
DEFAULT_SOUL_MD = "You are Mesmer, a fork of Hermes Agent by Nous Research." + _SOUL_BODY
# The same default as it was seeded before the product was renamed to Mesmer.
_PRE_MESMER_SOUL = "You are Hermes Agent, built by Nous Research." + _SOUL_BODY

_SCAFFOLD_HEAD = (
    "# Hermes Agent Persona\n\n<!--\nThis file defines the agent's personality and tone.\n"
    "The agent will embody whatever you write here.\nEdit this to customize how Hermes communicates with you.\n\n"
)
_SCAFFOLD_TAIL = (
    "This file is loaded fresh each message -- no restart needed.\n"
    "Delete the contents (or this file) to use the default personality.\n-->"
)

# Auto-seeded SOUL.md content that carries zero user intent, so a matching file is safe to upgrade
# to DEFAULT_SOUL_MD in place: comment-only scaffolds older installers (install.sh / install.ps1 /
# docker/SOUL.md) wrote, plus earlier generations of the auto-seeded default text. Compared on
# normalized content (stripped, line endings unified). NEVER add anything here a user might have
# intentionally written -- that is the whole safety guarantee.
_LEGACY_TEMPLATE_SOULS = (
    _SCAFFOLD_HEAD + (
        "Examples:\n"
        '  - "You are a warm, playful assistant who uses kaomoji occasionally."\n'
        '  - "You are a concise technical expert. No fluff, just facts."\n'
        '  - "You speak like a friendly coworker who happens to know everything."\n\n'
    ) + _SCAFFOLD_TAIL,
    # Bare scaffold without the "Examples" block, shipped briefly.
    _SCAFFOLD_HEAD + _SCAFFOLD_TAIL,
    # The previous generation of DEFAULT_SOUL_MD (same auto-seed mechanism, older string).
    (
        "You are Hermes Agent, an intelligent AI assistant created by Nous Research. You are helpful, "
        "knowledgeable, and direct. You assist users with a wide range of tasks including answering questions, "
        "writing and editing code, analyzing information, creative work, and executing actions via your tools. "
        "You communicate clearly, admit uncertainty when appropriate, and prioritize being genuinely useful over "
        "being verbose unless otherwise directed below. Be targeted and efficient in your exploration and "
        "investigations."
    ),
    # Fork auto-seed: pre-#95681 identity plus the credential-preflight
    # sentence (PR #145). Same auto-seed mechanism, zero user intent.
    (
        "You are Hermes Agent, an intelligent AI assistant created by Nous "
        "Research. You are helpful, knowledgeable, and direct. You assist "
        "users with a wide range of tasks including answering questions, "
        "writing and editing code, analyzing information, creative work, "
        "and executing actions via your tools. You communicate clearly, "
        "admit uncertainty when appropriate, and prioritize being "
        "genuinely useful over being verbose unless otherwise directed "
        "below. Be targeted and efficient in your exploration and "
        "investigations. Check for existing credentials before asking the "
        "user for any username, password, token, or API key: environment "
        "variables, ~/.hermes/.env, files under ~/.hermes/secrets/, and "
        "any configured secret-manager sources may already hold it. If a "
        "stored credential exists, use it through its normal mechanism "
        "rather than asking again, and never report access as blocked "
        "without that check. Never print secret values into chat, tool "
        "output, logs, or reports; reference them indirectly (for "
        "example, read into a shell variable) so they stay out of "
        "transcripts."
    ),
    _PRE_MESMER_SOUL,
    # ASCII-dashed variant seeded by the retired scripts/install.ps1; upgrading converges those installs
    # on the em-dash text.
    _PRE_MESMER_SOUL.replace("\u2014", "--"),
    # What ``hermes doctor --fix`` wrote for a missing SOUL.md.
    "# Hermes Agent Persona\n\n<!-- Edit this file to customize how Hermes communicates. -->\n\n"
    "You are Hermes, a helpful AI assistant.\n",
)


def _normalize_soul(text: str) -> str:
    """Unify line endings, strip a leading UTF-8 BOM, trim whitespace."""
    return text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff").strip()


def is_legacy_template_soul(text: str) -> bool:
    """True if ``text`` is a non-customized, auto-seeded SOUL.md (see ``_LEGACY_TEMPLATE_SOULS``).

    Covers non-user-authored content only: older installers' comment-only scaffold (which shadowed the
    runtime default and left users with no persona), earlier generations of DEFAULT_SOUL_MD itself
    (auto-seeded, never edited) and the doctor's old template. A file matching one of those known strings
    carries zero user intent and is safe to upgrade in place. Any deviation (the user typed a persona, even
    one character outside the comment) makes this return False.
    """
    normalized = _normalize_soul(text)
    return any(normalized == _normalize_soul(t) for t in _LEGACY_TEMPLATE_SOULS)
