from gateway.response_filters import (
    is_autonomous_silence_response,
    is_intentional_silence_agent_result,
    is_intentional_silence_response,
)


def test_exact_silence_tokens_are_intentional_silence():
    for token in ("[SILENT]", " SILENT ", "NO_REPLY", "no reply"):
        assert is_intentional_silence_response(token)


def test_autonomous_silence_accepts_marker_with_own_line_note():
    """The loose rule for cron/webhook lanes: marker + explanation suppresses."""
    assert is_autonomous_silence_response("[SILENT]")
    assert is_autonomous_silence_response("[SILENT]\n\nNothing new this tick.")
    assert is_autonomous_silence_response("2 deals filtered\n\n[SILENT]")
    assert is_autonomous_silence_response("no_reply\nduplicate inbound, already handled")
    assert is_autonomous_silence_response("[SILENT] No changes detected")


def test_translated_sentinel_is_silence_in_every_form_the_english_one_is():
    """#110935: a lane that answers the cron instruction in its own language translates the
    sentinel; ``[静默]`` must suppress delivery exactly like ``[SILENT]`` (exact, own-line note,
    reordered lines, bracketless, edge punctuation)."""
    assert is_intentional_silence_response("[静默]")
    assert is_intentional_silence_response("**沉默**")
    assert is_autonomous_silence_response("[静默]\n\nNothing new this tick.")
    assert is_autonomous_silence_response("2 deals filtered\n\n[沉默]")
    assert is_autonomous_silence_response("静默")


def test_prose_mentioning_the_translated_sentinel_is_delivered():
    assert not is_intentional_silence_response("status: 静默 means the lane is quiet")
    assert not is_autonomous_silence_response("the lane said 静默 mid-sentence and kept talking")


def test_autonomous_lane_agrees_with_interactive_lane_on_cjk_punctuation_variants():
    """A Chinese lane emits fullwidth brackets or a trailing ``。``; cron/webhook must suppress
    exactly what the interactive predicate suppresses, or the two lanes drift on the new tokens."""
    for variant in ("【静默】", "静默。", "【沉默】", "沉默。", "**[静默]**", "NO_REPLY."):
        assert is_intentional_silence_response(variant)
        assert is_autonomous_silence_response(variant) == is_intentional_silence_response(variant), variant


def test_autonomous_marker_with_same_line_signature_is_silence():
    """pc_9e1b08e6bc75: the style rule's 🚬 lands after the token on one line."""
    for text in (
        "All quiet.\n\n[SILENT] 🚬", "Nothing new to report\n\n[SILENT] 🚬",
        "[SILENT]🚬", "[SILENT] 🚬", "ok\n\nNO_REPLY ---", "【静默】🚬",
    ):
        assert is_autonomous_silence_response(text), text


def test_sentence_ending_in_marker_and_signature_is_delivered():
    """Prose before the token on the same line is a report, not a marker line."""
    for text in (
        "Nothing new since the 04:12 run, so this run goes out silent. [SILENT] 🚬",
        "The documented token is [SILENT]🚬",
        "Ran 12 checks, 1 failed: disk\n[SILENT] failed to apply",
    ):
        assert not is_autonomous_silence_response(text), text
    assert not is_intentional_silence_response("[SILENT] 🚬")


def test_autonomous_silence_ignores_trailing_signature_lines():
    for text in (
        "Nothing new at 04:46.\n\n[SILENT]\n\n🚬",   # the leaked shape (blank line between)
        "Nothing new.\n\n[SILENT]\n🚬",               # adjacent (already live-true; pin it)
        "Nothing new.\n\n[SILENT]\n---\n🚬",          # a rule line counts as signature
        "Nothing new.\n\n[SILENT]\n\n🚬\n🚬",          # more than one signature line
    ):
        assert is_autonomous_silence_response(text), text


def test_autonomous_silence_trailing_signature_trim_keeps_guards():
    for text in (
        "[SILENT]\n\nNothing new this tick.",        # head is never trimmed
        "Nothing new.\n\n[SILENT]\n\nTo stop this job, send a new message. 🚬",  # words after token
        "counts changed\n[SILENT]\nSee the report.",  # prose after the token is content
        "🚬",                                         # signature alone is not silence
        "The job printed [SILENT] and ran.",          # prose mention
        "Silent retry succeeded",
        "",
    ):
        if text == "":
            assert not is_autonomous_silence_response(text)
            continue
        if text == "[SILENT]\n\nNothing new this tick.":
            assert is_autonomous_silence_response(text)   # unchanged from live
            continue
        assert not is_autonomous_silence_response(text), text
    assert not is_autonomous_silence_response(None)
    assert is_intentional_silence_response("[SILENT]")   # interactive rule untouched
    assert not is_intentional_silence_response("[SILENT]\n🚬")
