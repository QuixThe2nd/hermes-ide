"""Output speed, context size and cache share reach the footer from the usage each main-model
request reports: real conversation loop, real gateway result rebuild, real footer build."""

import threading
import time
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
import pytest

from tests.agent.test_run_agent import _mock_response, _mock_tool_call
from tests.agent.test_stream_interrupt_retry import _make_agent
from tests.agent.test_turn_phase_timing import phase_agent  # noqa: F401 - fixture
from tests.gateway.test_runtime_footer import _FooterEffortHost
from tests.gateway.test_turn_runner_phase_timing import _Clock, _drive_run_sync


@pytest.fixture()
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("time.perf_counter", clock)
    # Backoff costs wall time on the shared clock, so a leak into the speed would show.
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: clock.advance(7.0) or 0.0)
    monkeypatch.setattr("gateway.run._terminal_scope_cwd", lambda default="": "")
    return clock


def _reply(prompt=0, output=0, cached=None, **kwargs):
    usage = {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output,
             "prompt_tokens_details": SimpleNamespace(cached_tokens=cached)}
    return _mock_response(usage=usage if prompt else None, **kwargs)


def _tool_reply(*usage):
    return _reply(*usage, content="", finish_reason="tool_calls", tool_calls=[_mock_tool_call()])


def _provider(clock, *steps):
    """A fake request function: each (seconds, outcome) step takes that long, then returns or raises."""
    remaining = iter(steps)

    def request(*_args, **_kwargs):
        seconds, outcome = next(remaining)
        clock.advance(seconds)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome() if callable(outcome) else outcome
    return request


def _turn_footer(agent, clock, model="claude-opus-5-5", window=555_000):
    agent.model, agent.valid_tool_names, agent.context_compressor.context_length = model, {"web_search"}, window
    with (patch.multiple(agent, _flush_messages_to_session_db=lambda *a, **k: True, _persist_session=lambda *a, **k: None),
          patch("model_tools.handle_function_call", side_effect=lambda *a, **k: clock.advance(5.0) or "ok")):
        result = agent.run_conversation("please summarize the quarterly report")
    rebuilt = _drive_run_sync(clock=clock, setup_seconds=0, conversation_seconds=0, agent=agent, result=result)
    return _FooterEffortHost()._build_turn_footer_line(rebuilt, turn_seconds=None, response_time=None, api_calls=0)


def test_turns_aggregate_calls_and_reset(phase_agent, clock):  # noqa: F811
    def footer(*steps):
        phase_agent._interruptible_api_call = _provider(clock, *steps)
        return _turn_footer(phase_agent, clock).split(" · api ")[0]

    failure = Exception("upstream broke")
    failure.status_code = 500
    # Two calls sum; the failed attempt, its backoff and the tool run stay out of the speed.
    assert footer((30.0, failure), (2.0, _tool_reply(33_400, 100, 21_400)), (6.0, _reply(66_600, 260, 66_600))) \
        == "opus-5-5 · 45t/s · 66.6k ctx (12%) · 88% cache"
    # The cached agent starts over: a measured miss is 0%, unreported cache data is no field.
    assert footer((10.0, _reply(850, 74, 0))) == "opus-5-5 · 7.4t/s · 850 ctx (0%) · 0% cache"
    # A call without usage adds no seconds; a turn of only such calls shows no stale metric.
    assert footer((9.0, _tool_reply()), (2.0, _reply(1_000, 100))) == "opus-5-5 · 50t/s · 1.0k ctx (0%)"
    assert footer((9.0, _reply())) == "opus-5-5 · 1.0k ctx (0%)"


@pytest.mark.parametrize("first,last", [((100_000, 100, 90_000), (100_000, 100)), ((100_000, 100), (100_000, 100, 90_000))])
def test_call_without_a_cache_counter_stays_out_of_the_share(phase_agent, clock, first, last):  # noqa: F811
    phase_agent._interruptible_api_call = _provider(clock, (2.0, _tool_reply(*first)), (2.0, _reply(*last)))
    assert _turn_footer(phase_agent, clock).startswith("opus-5-5 · 50t/s · 100.0k ctx (18%) · 90% cache · ")


def test_iteration_limit_summary_request_counts(phase_agent, clock):  # noqa: F811
    phase_agent.max_iterations = 1
    phase_agent._interruptible_api_call = _provider(clock, (2.0, _tool_reply(1_000, 100, 0)))
    phase_agent.client.chat.completions.create.side_effect = _provider(clock, (6.0, _reply(1_000, 260, 1_000)))
    footer = _turn_footer(phase_agent, clock)
    assert " · 45t/s · " in footer and " · 50% cache" in footer


@pytest.mark.parametrize("wire", ["chat", "codex"])
def test_reconnect_inside_a_request_restarts_its_clock(clock, monkeypatch, wire):
    from agent.codex_runtime import run_codex_stream
    from agent.turn_usage_metrics import mark_request_start, request_seconds
    from tests.agent.test_llm_call_progress import _codex_stand_in
    from tests.agent.test_streaming import _make_stream_chunk

    monkeypatch.setattr("time.sleep", lambda *_: None)
    event = {"chat": _make_stream_chunk(content="Yes.", finish_reason="stop"),
             "codex": {"type": "response.completed", "response": {"id": "f", "status": "completed"}}}[wire]
    create = _provider(clock, (30.0, httpx.ConnectError("connect failure")), (2.0, iter([event])))
    client = SimpleNamespace(responses=SimpleNamespace(create=create),
                             chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    agent = _make_agent() if wire == "chat" else _codex_stand_in()
    agent._create_request_openai_client = agent._close_request_openai_client = lambda *a, **k: client
    mark_request_start(agent)
    if wire == "chat":
        agent._interruptible_streaming_api_call({"model": "m"})
    else:
        run_codex_stream(agent, {"model": "m"}, client=client)
    assert request_seconds(agent) == 2.0


def test_rejected_anthropic_stream_stays_out_of_a_plain_request(clock):
    from agent.turn_usage_metrics import mark_request_start, request_seconds

    agent = _make_agent()
    agent._anthropic_client = _aux_client("anthropic_messages", clock, (30.0, Exception("streaming is not supported")),
                                          (2.0, {"input_tokens": 1_000, "output_tokens": 90}))._real_client
    mark_request_start(agent)
    agent._anthropic_messages_create({"model": "m"})
    assert request_seconds(agent) == 2.0


def _moa_agent(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "moa: {default_preset: review, presets: {review: {reference_models: [{provider: openai-codex, model: gpt-5.5}],"
        " aggregator: {provider: openrouter, model: anthropic/claude-opus-4.8}, aggregator_temperature: 0.4}}}", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return _make_agent(model="review", provider="moa", enabled_toolsets=["file"])


def test_moa_advisors_stay_out_of_the_metrics(clock, monkeypatch, tmp_path):
    monkeypatch.setattr("agent.moa_loop.call_llm", _provider(
        clock, (20.0, _reply(90_000, 9_000, 0)), (2.0, _reply(1_000, 90, 500))))
    agent = _moa_agent(monkeypatch, tmp_path)
    assert _turn_footer(agent, clock, "review").startswith("review · 45t/s · 1.0k ctx (0%) · 50% cache · ")


def _chat_client(create):
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                           base_url="https://openrouter.ai/api/v1", api_key="k")


def _moa_footer(clock, monkeypatch, tmp_path, aggregator, stream=False, **kwargs):
    """A MoA turn's footer with both the advisor and the aggregator sent by the real ``call_llm``."""
    advisor = _chat_client(_provider(clock, (20.0, _reply(90_000, 9_000, 0))))
    monkeypatch.setattr("agent.auxiliary_client._get_cached_client",
                        lambda provider, *a, **k: (advisor if provider == "openai-codex" else aggregator, "m"))
    monkeypatch.setattr("agent.auxiliary_client.time", SimpleNamespace(**{**vars(time), "sleep": clock.advance}))
    agent = _moa_agent(monkeypatch, tmp_path)
    agent.stream_delta_callback = (lambda _text: None) if stream else None
    return _turn_footer(agent, clock, "review", **kwargs).split(" · api ")[0]


def _failure(status, message="upstream broke"):
    error = Exception(message)
    error.status_code = status
    return error


_DROPPED = openai.APIConnectionError(request=httpx.Request("POST", "https://openrouter.ai/api/v1"))


@pytest.mark.parametrize("stream,failures", [
    pytest.param(False, [_failure(503), _DROPPED], id="transient-retries"),
    pytest.param(False, [_failure(402, "can only afford 7117")], id="clamped-output-cap"),
    pytest.param(False, [_failure(400, "Unsupported parameter: temperature")], id="parameter-strip"),
    pytest.param(False, [_failure(401)], id="credential-refresh"),
    pytest.param(False, [_DROPPED] * 3, id="provider-fallback"),
    pytest.param(True, [_DROPPED], id="stream-reconnect"),
])
def test_moa_speed_counts_only_the_attempt_that_answered(clock, monkeypatch, tmp_path, stream, failures):
    client = _chat_client(_provider(clock, *((30.0, f) for f in failures), (2.0, _reply(1_000, 90, 500))))
    monkeypatch.setattr("agent.auxiliary_client._refresh_provider_credentials", lambda *a, **k: True)
    monkeypatch.setattr("agent.auxiliary_client._try_configured_fallback_chain", lambda *a, **k: (client, "fb", "openrouter"))
    footer = _moa_footer(clock, monkeypatch, tmp_path, client, stream)
    assert footer == "review · 45t/s · 1.0k ctx (0%) · 50% cache"


def _aux_client(wire, clock, *steps):
    """The real auxiliary adapter for one wire over a fake SDK client. A dict outcome is the usage of a
    good reply; an exception is a rejected stream, so the reply comes from the non-streaming resend."""
    from agent.auxiliary_client import AnthropicAuxiliaryClient, CodexAuxiliaryClient

    send = _provider(clock, *steps)
    if wire == "codex_responses":
        output = [{"type": "message", "content": [{"type": "output_text", "text": "Done."}]}]
        responses = SimpleNamespace(create=lambda **kw: SimpleNamespace(output=output, usage=send()))
        return CodexAuxiliaryClient(SimpleNamespace(responses=responses, api_key="k", base_url="https://codex.test"), "m")
    text = [SimpleNamespace(type="text", text="Done.")]
    messages = SimpleNamespace(create=lambda **kw: SimpleNamespace(
        content=text, stop_reason="end_turn", usage=SimpleNamespace(**send())))
    if isinstance(steps[0][1], Exception):
        messages.stream = send
    return AnthropicAuxiliaryClient(SimpleNamespace(messages=messages), "m", "k", "https://api.anthropic.com")


@pytest.mark.parametrize("stream", [False, True])
def test_moa_speed_leaves_out_a_rejected_anthropic_stream(clock, monkeypatch, tmp_path, stream):
    client = _aux_client("anthropic_messages", clock, (30.0, Exception("streaming is not supported")),
                         (2.0, {"input_tokens": 1_000, "output_tokens": 90}))
    assert " · 45t/s · " in _moa_footer(clock, monkeypatch, tmp_path, client, stream)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire,prompt,shown", [
    ("anthropic_messages", {"input_tokens": 600, "cache_read_input_tokens": 65_000, "cache_creation_input_tokens": 1_000},
     "66.6k ctx (33%) · 98% cache"),
    ("anthropic_messages", {"input_tokens": 600, "cache_read_input_tokens": 0}, "600 ctx (0%) · 0% cache"),
    ("anthropic_messages", {"input_tokens": 600, "cache_read_input_tokens": None}, "600 ctx (0%)"),
    ("codex_responses", {"input_tokens": 66_600, "input_tokens_details": {"cached_tokens": 65_000}},
     "66.6k ctx (33%) · 98% cache"),
    ("codex_responses", {"input_tokens": 600, "input_tokens_details": {"cached_tokens": 0}}, "600 ctx (0%) · 0% cache"),
    ("codex_responses", {"input_tokens": 600, "input_tokens_details": None}, "600 ctx (0%)"),
])
def test_moa_adapters_keep_the_cache_counters(clock, monkeypatch, tmp_path, stream, wire, prompt, shown):
    from agent.usage_pricing import normalize_usage

    raw = {**prompt, "output_tokens": 90}
    footer = _moa_footer(clock, monkeypatch, tmp_path, _aux_client(wire, clock, (2.0, raw)), stream, window=200_000)
    assert footer == f"review · 45t/s · {shown}"
    # Every other reader sees each token in the same single bucket the provider billed it in.
    usage = _aux_client(wire, clock, (2.0, raw)).chat.completions.create(messages=[{"role": "user", "content": "hi"}]).usage
    assert normalize_usage(usage) == normalize_usage(raw, api_mode=wire)
    assert usage.total_tokens == usage.prompt_tokens + 90


def test_concurrent_auxiliary_calls_leave_the_moa_speed_alone(clock, monkeypatch, tmp_path):
    from agent.auxiliary_client import call_llm

    def answer():
        """The aggregator's reply; two title calls, one on this thread, start and end while it runs."""
        title = partial(call_llm, task="title_generation", provider="openrouter", model="m",
                        messages=[{"role": "user", "content": "hi"}])
        title()
        worker = threading.Thread(target=title)
        worker.start()
        worker.join()
        return _reply(1_000, 90, 500)

    title_reply = (0.5, _reply(9_000, 900, 0))
    client = _chat_client(_provider(clock, (30.0, _failure(503)), (1.0, answer), title_reply, title_reply))
    assert _moa_footer(clock, monkeypatch, tmp_path, client) == "review · 45t/s · 1.0k ctx (0%) · 50% cache"


def test_abandoned_request_cannot_restart_the_next_requests_clock(clock):
    from agent.turn_usage_metrics import mark_request_start, request_seconds, request_stamper

    agent = SimpleNamespace()
    resend = request_stamper(agent)
    clock.advance(1.0)
    mark_request_start(agent)  # after /stop, while the old worker still retries
    clock.advance(2.0)
    resend()
    assert request_seconds(agent) == 2.0


@pytest.mark.parametrize("cached,field", [({"cachedInputTokens": 500}, " · 50% cache"), ({}, "")])
def test_codex_app_server_reports_cache_without_speed(clock, monkeypatch, cached, field):
    from agent.transports.codex_app_server_session import CodexAppServerSession, TurnResult
    from tests.agent.test_codex_app_server_integration import _make_codex_agent

    turn = TurnResult(final_text="ok", turn_id="t", thread_id="thread", model_context_window=100_000,
                      token_usage_last={"inputTokens": 1_000, "outputTokens": 90, "totalTokens": 1_090, **cached})
    monkeypatch.setattr(CodexAppServerSession, "ensure_started", lambda self: "thread")
    monkeypatch.setattr(CodexAppServerSession, "run_turn", lambda self, user_input, **kw: turn)
    assert _turn_footer(_make_codex_agent(), clock, "gpt-5.5").split(" · tools ")[0] == f"gpt-5.5 · 1.0k ctx (1%){field}"


def test_cache_read_reported_separates_zero_from_absent():
    from agent.gemini_native_adapter import _usage_from_metadata
    from agent.usage_pricing import cache_read_reported

    for usage, api_mode, reported in (
        ({"prompt_tokens_details": None, "prompt_cache_hit_tokens": 0}, "chat_completions", True),
        ({"input_tokens": 9, "cache_read_input_tokens": 0}, "anthropic_messages", True),
        ({"input_tokens": 9, "input_tokens_details": {}}, "codex_responses", False),
        (_usage_from_metadata({"cachedContentTokenCount": 0}), "chat_completions", True),
        (_usage_from_metadata({"promptTokenCount": 9}), "chat_completions", False),
    ):
        assert cache_read_reported(usage, api_mode=api_mode) is reported, usage
