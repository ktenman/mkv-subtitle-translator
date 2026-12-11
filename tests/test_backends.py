from __future__ import annotations

import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mkv_subtitle_translator.backends import (
    ClaudeClient,
    CodexClient,
    FallbackClient,
    QuotaExhausted,
    build_chain,
)
from mkv_subtitle_translator.client import OpenRouterClient


def _fake_run(reply: str = "Tere", returncode: int = 0, stderr: str = ""):
    """Stand in for codex exec: write the reply to the -o file it was given."""

    def run(cmd, **kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_text(reply, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, returncode, "", stderr)

    return run


def _fake_claude_run(result: str = "Tere", is_error: bool = False):
    """Stand in for claude -p --output-format json."""
    stdout = json.dumps([{"type": "result", "is_error": is_error, "result": result}])

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    return run


class TestTranslate:
    def test_reports_waiting_and_timeout_before_launching_codex(self, mocker):
        messages = []
        at_launch = []

        def run(cmd, **kwargs):
            at_launch.extend(messages)
            return _fake_run()(cmd, **kwargs)

        mocker.patch("mkv_subtitle_translator.backends.subprocess.run", side_effect=run)
        result = CodexClient(effort="high").translate("system", "user", progress=messages.append)

        assert result == ("Tere", 0, 0)
        assert len(at_launch) == 1
        assert "Waiting for Codex" in at_launch[0]
        assert "high" in at_launch[0] and "30m" in at_launch[0]

    def test_timeout_message_is_concise_and_omits_the_prompt(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["codex", "private prompt"], 1800),
        )

        with pytest.raises(RuntimeError, match="codex timed out after 30m") as exc:
            CodexClient().translate("system", "user")

        assert "private prompt" not in str(exc.value)

    def test_returns_last_message_with_zero_token_counts(self, mocker):
        mocker.patch("mkv_subtitle_translator.backends.subprocess.run", side_effect=_fake_run())
        client = CodexClient("codex")

        assert client.translate("system", "user") == ("Tere", 0, 0)

    @pytest.mark.parametrize(
        ("kwargs", "expected_effort"), [({}, "max"), ({"effort": "high"}, "high")]
    )
    def test_passes_sol_and_effort_to_codex(self, mocker, kwargs, expected_effort):
        run = mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=_fake_run()
        )
        CodexClient(**kwargs).translate("system", "user")

        cmd = run.call_args.args[0]
        assert cmd[:2] == ["codex", "exec"]
        assert cmd[cmd.index("-m") + 1] == "gpt-6.2-astra"
        assert cmd[cmd.index("-c") + 1] == f"model_reasoning_effort={expected_effort}"
        assert run.call_args.kwargs["input"] == "system\n\nuser"

    def test_strips_code_fence_from_reply(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=_fake_run("```text\n[1] Tere\n```"),
        )

        text, _, _ = CodexClient("codex").translate("system", "user")
        assert text == "[1] Tere"

    def test_nonzero_exit_raises(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=_fake_run(returncode=1, stderr="stream error"),
        )

        with pytest.raises(RuntimeError, match="stream error"):
            CodexClient("codex").translate("system", "user")

    def test_empty_reply_raises(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=_fake_run("   ")
        )

        with pytest.raises(RuntimeError, match="empty response"):
            CodexClient("codex").translate("system", "user")

    def test_missing_codex_binary_raises_with_install_hint(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=FileNotFoundError()
        )

        with pytest.raises(RuntimeError, match="npm install -g @openai/codex"):
            CodexClient("codex").translate("system", "user")

    @pytest.mark.parametrize(
        "stderr",
        [
            "stream error: UsageLimitReached",
            "QuotaExceeded: plan limit hit",
            "You've hit your usage limit",
            "rate limit: retry after 3600s",
        ],
    )
    def test_quota_errors_are_distinguishable(self, mocker, stderr):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=_fake_run(returncode=1, stderr=stderr),
        )

        with pytest.raises(QuotaExhausted):
            CodexClient("codex").translate("system", "user")

    def test_quota_signal_above_a_long_transcript_is_still_seen(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=_fake_run(returncode=1, stderr="UsageLimitReached\n" + "noise\n" * 300),
        )

        with pytest.raises(QuotaExhausted):
            CodexClient("codex").translate("system", "user")

    @pytest.mark.parametrize(
        "stderr",
        [
            "[429] Ta ütles, et tuleb tagasi.",  # echoed subtitle line, not an HTTP status
            "insufficient disk space in /tmp",
            "stream disconnected before completion",
        ],
    )
    def test_ordinary_failures_are_not_mistaken_for_quota(self, mocker, stderr):
        # A false match here silently demotes a free backend onto the paid one.
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=_fake_run(returncode=1, stderr=stderr),
        )

        with pytest.raises(RuntimeError) as exc:
            CodexClient("codex").translate("system", "user")
        assert not isinstance(exc.value, QuotaExhausted)

    @pytest.mark.parametrize("stream", ["stderr", "stdout"])
    def test_a_prompt_printed_back_is_not_a_quota_error(self, mocker, stream):
        # The real codex prints the whole prompt to stderr, and subtitles can say "quota".
        output = "user\nsystem\n\n[1] The quota is gone.\nERROR: stream disconnected"

        def run(cmd, **kwargs):
            streams = {"stdout": "", "stderr": "", stream: output}
            return subprocess.CompletedProcess(cmd, 1, streams["stdout"], streams["stderr"])

        mocker.patch("mkv_subtitle_translator.backends.subprocess.run", side_effect=run)

        with pytest.raises(RuntimeError, match="stream disconnected") as exc:
            CodexClient("codex").translate("system", "[1] The quota is gone.")

        assert not isinstance(exc.value, QuotaExhausted)
        assert "quota" not in str(exc.value)

    def test_a_quota_error_below_the_printed_prompt_still_counts(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=_fake_run(
                returncode=1, stderr="user\nsystem\n\n[1] Hi\nERROR: You've hit your usage limit"
            ),
        )

        with pytest.raises(QuotaExhausted):
            CodexClient("codex").translate("system", "[1] Hi")


class TestEffortOverride:
    def test_a_call_can_override_the_codex_effort(self, mocker):
        run = mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=_fake_run()
        )
        messages = []

        CodexClient(effort="max").translate("s", "u", progress=messages.append, effort="high")

        assert "model_reasoning_effort=high" in run.call_args.args[0]
        assert "high effort" in messages[0]

    def test_claude_accepts_and_ignores_effort(self, mocker):
        run = mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=_fake_claude_run()
        )

        ClaudeClient().translate("s", "u", effort="high")

        command = run.call_args.args[0]
        assert command[command.index("--effort") + 1] == "max"


class TestClaudeTranslate:
    def test_reports_waiting_before_launching_claude(self, mocker):
        messages = []
        at_launch = []

        def run(cmd, **kwargs):
            at_launch.extend(messages)
            return _fake_claude_run()(cmd, **kwargs)

        mocker.patch("mkv_subtitle_translator.backends.subprocess.run", side_effect=run)
        assert ClaudeClient().translate("system", "user", progress=messages.append) == (
            "Tere",
            0,
            0,
        )
        assert len(at_launch) == 1
        assert "Waiting for Claude" in at_launch[0] and "30m" in at_launch[0]

    def test_returns_result_field(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=_fake_claude_run()
        )

        assert ClaudeClient().translate("system", "user") == ("Tere", 0, 0)

    def test_passes_model_effort_and_system_prompt(self, mocker):
        run = mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=_fake_claude_run()
        )
        ClaudeClient().translate("system", "user")

        cmd = run.call_args.args[0]
        assert cmd[:2] == ["claude", "-p"]
        assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"
        assert cmd[cmd.index("--effort") + 1] == "max"
        assert cmd[cmd.index("--system-prompt") + 1] == b"system"
        assert run.call_args.kwargs["input"] == "user"

    def test_fable_runs_fable(self, mocker):
        run = mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=_fake_claude_run()
        )
        ClaudeClient("fable").translate("system", "user")

        cmd = run.call_args.args[0]
        assert cmd[cmd.index("--model") + 1] == "claude-fable-5-2"

    def test_error_result_raises(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=_fake_claude_run("Something broke", is_error=True),
        )

        with pytest.raises(RuntimeError, match="Something broke"):
            ClaudeClient().translate("system", "user")

    def test_credit_error_is_quota_exhausted(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run",
            side_effect=_fake_claude_run("Credit balance is too low", is_error=True),
        )

        with pytest.raises(QuotaExhausted):
            ClaudeClient().translate("system", "user")


class _StubClient:
    def __init__(self, name, reply=None):
        self.model_config = {"name": name}
        self.reply = reply
        self.calls = 0

    def translate(self, *args, **kwargs):
        self.calls += 1
        if self.reply is None:
            raise QuotaExhausted(f"{self.model_config['name']} is out of credits")
        return self.reply, 0, 0

    def estimate_cost(self, input_tokens, output_tokens):
        return 0.0


class TestFallbackClient:
    def test_reports_switch_and_new_backend_wait_in_order(self, mocker):
        messages = []

        def run(cmd, **kwargs):
            if cmd[0] == "codex":
                return _fake_run(returncode=1, stderr="UsageLimitReached")(cmd, **kwargs)
            return _fake_claude_run()(cmd, **kwargs)

        mocker.patch("mkv_subtitle_translator.backends.subprocess.run", side_effect=run)
        chain = FallbackClient([CodexClient(), ClaudeClient()])

        assert chain.translate("s", "u", progress=messages.append) == ("Tere", 0, 0)
        assert len(messages) == 3
        assert "Waiting for Codex" in messages[0]
        assert "switching to" in messages[1] and "Claude" in messages[1]
        assert "Waiting for Claude" in messages[2]

    def test_uses_first_client_while_it_has_credits(self):
        first, second = _StubClient("first", "Tere"), _StubClient("second", "Tere teine")
        assert FallbackClient([first, second]).translate("s", "u") == ("Tere", 0, 0)
        assert second.calls == 0

    def test_switches_on_quota_and_stays_switched(self):
        first, second = _StubClient("first"), _StubClient("second", "Tere teine")
        chain = FallbackClient([first, second])

        assert chain.translate("s", "u") == ("Tere teine", 0, 0)
        chain.translate("s", "u")

        assert first.calls == 1  # not retried after it went dry
        assert chain.model_config["name"] == "second"

    def test_last_client_out_of_credits_propagates(self):
        chain = FallbackClient([_StubClient("first"), _StubClient("second")])

        with pytest.raises(QuotaExhausted):
            chain.translate("s", "u")

    def test_dry_codex_skips_a_missing_claude_and_reaches_the_api(self, mocker):
        def run(cmd, **kwargs):
            if cmd[0] == "claude":
                raise FileNotFoundError(cmd[0])
            return _fake_run(returncode=1, stderr="UsageLimitReached")(cmd, **kwargs)

        mocker.patch("mkv_subtitle_translator.backends.subprocess.run", side_effect=run)
        api = _StubClient("api", "Tere")
        chain = FallbackClient([CodexClient(), ClaudeClient(), api])

        assert chain.translate("s", "u") == ("Tere", 0, 0)
        assert chain.clients == [api]

    def test_a_missing_cli_is_named_when_the_chain_moves_on(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=FileNotFoundError()
        )
        messages = []
        chain = FallbackClient([ClaudeClient(), _StubClient("next", "Tere")])

        chain.translate("s", "u", progress=messages.append)

        assert "claude CLI not found" in messages[-1] and "switching to next" in messages[-1]

    def test_no_installed_backend_stops_the_chain(self, mocker):
        mocker.patch(
            "mkv_subtitle_translator.backends.subprocess.run", side_effect=FileNotFoundError()
        )

        with pytest.raises(QuotaExhausted, match="claude CLI not found"):
            FallbackClient([CodexClient(), ClaudeClient()]).translate("s", "u")

    def test_two_calls_failing_together_advance_the_chain_once(self):
        barrier = threading.Barrier(2)

        class Dry(_StubClient):
            def translate(self, *args, **kwargs):
                barrier.wait(timeout=5)
                return super().translate(*args, **kwargs)

        first = Dry("first")
        second, third = _StubClient("second", "Tere"), _StubClient("third", "Vale")
        chain = FallbackClient([first, second, third])

        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: chain.translate("s", "u"), range(2)))

        assert [reply[0] for reply in replies] == ["Tere", "Tere"]
        assert chain.clients == [second, third]

    def test_api_backend_reached_by_the_chain_runs_one_call_at_a_time(self, mocker):
        api = OpenRouterClient("sk-key", "gpt-5.6-sol")
        lock = threading.Lock()
        running = peak = 0

        def translate(*args, **kwargs):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.02)
            with lock:
                running -= 1
            return "Tere", 1, 1

        mocker.patch.object(api, "translate", side_effect=translate)
        chain = FallbackClient([api])

        with ThreadPoolExecutor(5) as pool:
            list(pool.map(lambda _: chain.translate("s", "u"), range(5)))

        assert peak == 1


class TestBuildChain:
    def test_codex_falls_back_to_claude_then_openrouter(self):
        chain = build_chain("codex", "high", "sk-key")
        assert [type(c).__name__ for c in chain.clients] == [
            "CodexClient",
            "ClaudeClient",
            "OpenRouterClient",
        ]

    def test_openrouter_is_skipped_without_an_api_key(self):
        chain = build_chain("codex", "high", "")
        assert [type(c).__name__ for c in chain.clients] == ["CodexClient", "ClaudeClient"]

    def test_claude_model_starts_at_claude(self):
        chain = build_chain("claude", "high", "")
        assert [type(c).__name__ for c in chain.clients] == ["ClaudeClient"]

    def test_fable_model_starts_at_fable(self):
        chain = build_chain("fable", "high", "")
        assert [c.model_config["id"] for c in chain.clients] == ["claude-fable-5-2"]

    def test_openrouter_model_is_used_directly(self):
        assert type(build_chain("gpt-5.4", "high", "sk-key")).__name__ == "OpenRouterClient"


class TestEstimateCost:
    def test_subscription_usage_is_free(self):
        assert CodexClient("codex").estimate_cost(1_000_000, 1_000_000) == 0.0
        assert ClaudeClient().estimate_cost(1_000_000, 1_000_000) == 0.0
