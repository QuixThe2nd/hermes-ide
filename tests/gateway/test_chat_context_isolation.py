"""Chat context isolation: one chat's turns never reach another chat's context.

The seam that matters is source -> session resolution, not transcript storage:
a chat's turn is assembled from the session id the store resolves for its
``SessionSource``. This file pins that seam.

Motivating failure (2026-11-29, live): a routed Discord channel answered from
the default profile's session, so the model saw a transcript that was never its
own. That is what these tests make impossible to ship silently.

Covered:
  * two chats resolve to different sessions and different session keys;
  * the transcript replayed for a chat contains only that chat's rows;
  * interleaved writes stay separated;
  * a thread is its own chat, distinct from its parent channel;
  * the profile namespace in a key follows the multiplex flag, not source.profile alone.

Not covered here (unchanged by design): auth, schema, single-chat behaviour.
"""

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run import _build_gateway_agent_history
from gateway.session import SessionSource, SessionStore

GUILD = "1073124563619168347"
CHAT_ALPHA = "1576432547498430615"
CHAT_BRAVO = "1073124564927787092"
THREAD_IN_ALPHA = "1576440753972838481"


def _source(chat_id: str, *, thread_id=None, parent_chat_id=None, profile=None) -> SessionSource:
    return SessionSource(
        platform=Platform.DISCORD,
        chat_id=chat_id,
        chat_type="thread" if thread_id else "group",
        user_id="392686399226380294",
        user_name="tester",
        thread_id=thread_id,
        scope_id=GUILD,
        parent_chat_id=parent_chat_id,
        profile=profile,
    )


@pytest.fixture
def store(tmp_path) -> SessionStore:
    return SessionStore(sessions_dir=tmp_path / "gw", config=GatewayConfig())


def _replay_text(store: SessionStore, session_id: str) -> str:
    """Exactly what the agent receives as prior conversation for this session."""
    history, _observed = _build_gateway_agent_history(store.load_transcript(session_id))
    return "\n".join(str(msg.get("content") or "") for msg in history)


def _write(store: SessionStore, session_id: str, text: str) -> None:
    db = store._db
    assert db is not None
    db.append_message(session_id, "user", text)


def test_two_chats_resolve_to_different_sessions_and_stay_apart(store):
    entry_alpha = store.get_or_create_session(_source(CHAT_ALPHA))
    entry_bravo = store.get_or_create_session(_source(CHAT_BRAVO))

    assert entry_alpha.session_key != entry_bravo.session_key, "distinct chats shared a session key"
    assert entry_alpha.session_id != entry_bravo.session_id, "distinct chats shared a session id"

    _write(store, entry_alpha.session_id, "ALPHA-ONE only chat alpha")
    _write(store, entry_bravo.session_id, "BRAVO-ONE only chat bravo")

    # Re-resolve as the next inbound message would; the chat must find its own session.
    again_alpha = store.get_or_create_session(_source(CHAT_ALPHA))
    again_bravo = store.get_or_create_session(_source(CHAT_BRAVO))
    assert again_alpha.session_id == entry_alpha.session_id
    assert again_bravo.session_id == entry_bravo.session_id

    text_alpha = _replay_text(store, again_alpha.session_id)
    text_bravo = _replay_text(store, again_bravo.session_id)

    assert "ALPHA-ONE" in text_alpha
    assert "BRAVO" not in text_alpha, f"chat alpha leaked chat bravo: {text_alpha!r}"
    assert "BRAVO-ONE" in text_bravo
    assert "ALPHA" not in text_bravo, f"chat bravo leaked chat alpha: {text_bravo!r}"


def test_interleaved_turns_stay_in_their_chat(store):
    """Alternating writes must not cross-contaminate: isolation is per resolved session."""
    entry_alpha = store.get_or_create_session(_source(CHAT_ALPHA))
    entry_bravo = store.get_or_create_session(_source(CHAT_BRAVO))
    for i in range(5):
        _write(store, entry_alpha.session_id, f"ALPHA-{i}")
        _write(store, entry_bravo.session_id, f"BRAVO-{i}")

    text_alpha = _replay_text(store, entry_alpha.session_id)
    text_bravo = _replay_text(store, entry_bravo.session_id)

    for i in range(5):
        assert f"ALPHA-{i}" in text_alpha
        assert f"BRAVO-{i}" not in text_alpha
        assert f"BRAVO-{i}" in text_bravo
        assert f"ALPHA-{i}" not in text_bravo


def test_thread_is_its_own_chat_not_the_parent_channel(store):
    entry_channel = store.get_or_create_session(_source(CHAT_ALPHA))
    entry_thread = store.get_or_create_session(
        _source(CHAT_ALPHA, thread_id=THREAD_IN_ALPHA, parent_chat_id=CHAT_ALPHA)
    )
    assert entry_channel.session_id != entry_thread.session_id

    _write(store, entry_channel.session_id, "CHANNEL-ONLY text")
    _write(store, entry_thread.session_id, "THREAD-ONLY text")

    text_channel = _replay_text(store, entry_channel.session_id)
    text_thread = _replay_text(store, entry_thread.session_id)
    assert "CHANNEL-ONLY" in text_channel and "THREAD" not in text_channel
    assert "THREAD-ONLY" in text_thread and "CHANNEL" not in text_thread


def test_profile_namespace_follows_multiplex_flag_not_source_alone(tmp_path):
    """Why a routed chat still showed up as agent:main: the flag decides, not the source.

    ``_resolve_profile_for_key`` returns None while multiplex is off, so every
    chat stays in the legacy ``agent:main`` namespace and the chat id is the
    only boundary. Setting ``source.profile`` alone changes nothing, which is
    exactly what made the 2026-11-29 lane answer out of the default profile.
    """
    legacy = SessionStore(sessions_dir=tmp_path / "legacy", config=GatewayConfig())
    plain = legacy._generate_session_key(_source(CHAT_ALPHA))
    routed = legacy._generate_session_key(_source(CHAT_ALPHA, profile="uncensored"))
    assert plain.startswith("agent:main:")
    assert routed == plain, f"multiplex off must stay legacy, got {routed!r}"

    split = SessionStore(
        sessions_dir=tmp_path / "split", config=GatewayConfig(multiplex_profiles=True)
    )
    split_default = split._generate_session_key(_source(CHAT_ALPHA))
    split_routed = split._generate_session_key(_source(CHAT_ALPHA, profile="uncensored"))
    assert split_default.startswith("agent:main:")
    assert split_routed.startswith("agent:uncensored:")
    assert split_routed != split_default


def test_unprovisioned_routed_profile_fails_closed(tmp_path):
    """A routed chat with no resolvable profile home must never land in the default store.

    ``_db_for_session_key`` returns None instead of the ambient DB when a named
    profile home cannot be resolved, so the routed turn cannot read or write the
    default chat's rows. That is the structural half of the isolation contract.
    """
    split = SessionStore(
        sessions_dir=tmp_path / "split", config=GatewayConfig(multiplex_profiles=True)
    )
    default_entry = split.get_or_create_session(_source(CHAT_ALPHA))
    _write(split, default_entry.session_id, "DEFAULT-ONLY text")

    try:
        routed_entry = split.get_or_create_session(_source(CHAT_ALPHA, profile="uncensored"))
        _write(split, routed_entry.session_id, "LANE-ONLY text")
    except Exception:
        # Fail-closed: the routed turn is refused (the profile has no home yet)
        # rather than redirected into the default store.
        pass

    text_default = _replay_text(split, default_entry.session_id)
    assert "DEFAULT-ONLY" in text_default
    assert "LANE" not in text_default, f"routed chat leaked into default: {text_default!r}"