from __future__ import annotations

import json
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from mkv_subtitle_translator.client import OpenRouterClient
from mkv_subtitle_translator.models import DEFAULT_MODEL, SUBTITLE_MODELS
from mkv_subtitle_translator.progress import ProgressCallback

REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
DEFAULT_EFFORT = "max"

# One CLI call costs thousands of tokens of agent scaffolding regardless of
# payload, and takes 10s+, so translate in far bigger batches than the API path.
DEFAULT_BATCH_SIZE = 200
API_CHUNK_SIZE = 50
CLI_WORKERS = 5

CLAUDE_MODEL = "claude"
CLAUDE_EFFORT = "max"
API_FALLBACK_MODEL = "gpt-5.6-sol"
TIMEOUT = 1800.0

CODEX_INSTALL_HINT = "codex CLI not found on PATH. Install: npm install -g @openai/codex"
CLAUDE_INSTALL_HINT = "claude CLI not found on PATH. See https://claude.com/claude-code"

# Covers codex (UsageLimitReached, QuotaExceeded, "rate limit") and Claude Code
# ("Usage limit reached", "Credit balance is too low", rate_limit_error). Kept
# specific on purpose: a false match demotes a free backend onto the paid one,
# and the text we search can hold a reply's "[429] ..." subtitle lines.
_QUOTA_PATTERN = re.compile(
    r"usage.?limit|rate.?limit|too many requests|quota|credit balance"
    r"|out of credits|insufficient.{0,20}(credit|quota|balance|fund)",
    re.IGNORECASE,
)


class QuotaExhausted(RuntimeError):
    """A backend is out of credits - the next one in the chain should take over."""


class CliMissing(QuotaExhausted):
    """A backend's CLI is not installed - the next one in the chain should take over."""


def _error(name: str, detail: str) -> Exception:
    # Search the whole output, report only the tail: the quota line is often
    # buried above a long transcript, and truncating first would lose it.
    detail = detail.strip()
    quota = _QUOTA_PATTERN.search(detail)
    detail = detail[-500:]
    if quota:
        return QuotaExhausted(f"{name} is out of credits: {detail}")
    return RuntimeError(f"{name} failed: {detail}")


def _without_echo(output: str, prompt: str) -> str:
    """Drop the prompt lines a CLI printed back, because a subtitle can say "quota"."""
    echoed = set(prompt.splitlines())
    return "\n".join(line for line in output.splitlines() if line not in echoed)


def _run(
    cmd: list[str | bytes], prompt: str, workdir: str, install_hint: str
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, input=prompt, capture_output=True, encoding="utf-8", timeout=TIMEOUT, cwd=workdir
        )
    except FileNotFoundError as exc:
        raise CliMissing(install_hint) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"{cmd[0]} timed out after {TIMEOUT / 60:g}m waiting for a response"
        ) from exc


def _strip_code_fence(text: str) -> str:
    """Drop a ```-fenced wrapper if the model added one."""
    lines = text.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
    return "\n".join(lines).strip()


class CodexClient:
    """Translate through the local Codex CLI instead of a paid API.

    Runs on the ChatGPT subscription, so token usage and cost are always
    reported as zero. Same surface as OpenRouterClient.
    """

    def __init__(self, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT):
        self.model_config = SUBTITLE_MODELS[model]
        self.model_id = self.model_config["id"]
        self.effort = effort

    def translate(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 500,
        *,
        progress: ProgressCallback | None = None,
        effort: str | None = None,
    ) -> tuple[str, int, int]:
        """Translate text and return (translation, 0, 0).

        max_tokens is ignored - codex exec has no output-length knob.
        """
        effort = effort or self.effort
        with tempfile.TemporaryDirectory() as workdir:
            last_message = Path(workdir) / "last_message.txt"
            cmd = [
                "codex",
                "exec",
                "--skip-git-repo-check",
                "--ephemeral",
                "--ignore-user-config",
                "--color",
                "never",
                "-s",
                "read-only",
                "-C",
                workdir,
                "-m",
                self.model_id,
                "-c",
                f"model_reasoning_effort={effort}",
                "-o",
                str(last_message),
                "-",
            ]
            if progress:
                progress(
                    f"Waiting for Codex response ({effort} effort; "
                    f"timeout {TIMEOUT / 60:g}m per call)"
                )
            prompt = f"{system_prompt}\n\n{user_prompt}"
            result = _run(cmd, prompt, workdir, CODEX_INSTALL_HINT)

            if result.returncode != 0:
                # codex prints the whole prompt to stderr before it starts.
                raise _error("codex", _without_echo(f"{result.stderr}\n{result.stdout}", prompt))

            text = ""
            if last_message.exists():
                text = last_message.read_text(encoding="utf-8").strip()

        if not text:
            raise RuntimeError("codex exec returned an empty response")

        return _strip_code_fence(text), 0, 0

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        """Always free - billed to the ChatGPT subscription, not per token."""
        return 0.0


class ClaudeClient:
    """Translate through the local Claude Code CLI.

    Runs on the Claude subscription. --tools "" matters a lot here: it drops
    the tool definitions the agent would otherwise send, cutting the per-call
    overhead from ~34k tokens to ~6.5k.
    """

    def __init__(self, model: str = CLAUDE_MODEL):
        self.model_config = SUBTITLE_MODELS[model]

    def translate(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 500,
        *,
        progress: ProgressCallback | None = None,
        effort: str | None = None,
    ) -> tuple[str, int, int]:
        """Translate text and return (translation, 0, 0). effort is ignored."""
        with tempfile.TemporaryDirectory() as workdir:
            cmd = [
                "claude",
                "-p",
                "--model",
                self.model_config["id"],
                "--effort",
                CLAUDE_EFFORT,
                "--output-format",
                "json",
                "--strict-mcp-config",
                "--no-session-persistence",
                "--disable-slash-commands",
                "--tools",
                "",
                "--system-prompt",
                # Bytes, because Python encodes a str argument with the locale's encoding.
                system_prompt.encode(),
            ]
            if progress:
                progress(
                    f"Waiting for Claude response ({CLAUDE_EFFORT} effort; "
                    f"timeout {TIMEOUT / 60:g}m per call)"
                )
            result = _run(cmd, user_prompt, workdir, CLAUDE_INSTALL_HINT)

        detail = f"{result.stderr}\n{result.stdout}"
        if result.returncode != 0:
            raise _error("claude", detail)

        try:
            last = json.loads(result.stdout)[-1]
        except (json.JSONDecodeError, IndexError, KeyError, TypeError) as exc:
            raise _error("claude", detail) from exc

        if last.get("is_error"):
            raise _error("claude", str(last.get("result") or detail))

        text = (last.get("result") or "").strip()
        if not text:
            raise RuntimeError("claude returned an empty response")

        return _strip_code_fence(text), 0, 0

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        """Always free - billed to the Claude subscription, not per token."""
        return 0.0


class FallbackClient:
    """Run the first backend that still has credits, in order.

    A backend that is out of credits or not installed is dropped for the rest of
    the run - no point retrying it on every batch.
    """

    def __init__(self, clients: list):
        self.clients = list(clients)
        self._lock = threading.Lock()
        self._api_lock = threading.Lock()
        self.stopping = threading.Event()

    @property
    def model_config(self) -> dict:
        return self.clients[0].model_config

    def translate(
        self, *args, progress: ProgressCallback | None = None, **kwargs
    ) -> tuple[str, int, int]:
        if progress:
            kwargs["progress"] = progress
        while True:
            client = self.clients[0]
            try:
                if isinstance(client, OpenRouterClient):
                    with self._api_lock:
                        if self.stopping.is_set():
                            raise RuntimeError("Stopped before this call started")
                        return client.translate(*args, **kwargs)
                return client.translate(*args, **kwargs)
            except QuotaExhausted as error:
                with self._lock:
                    # Another call that failed at the same time may already have moved on.
                    if self.clients[0] is client:
                        if len(self.clients) == 1:
                            raise
                        self.clients.pop(0)
                        reason = error if isinstance(error, CliMissing) else "Out of credits"
                        message = f"{reason} - switching to {self.model_config['name']}"
                        if progress:
                            progress(message)
                        else:
                            print(f"\n{message}")

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        return self.clients[0].estimate_cost(input_tokens, output_tokens)


def uses_cli(model: str) -> bool:
    """True when the model translates through a local CLI instead of the API."""
    return "backend" in SUBTITLE_MODELS[model]


def build_chain(model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT, api_key: str = ""):
    """Codex -> Claude Code -> OpenRouter, entering at the requested backend.

    Each step takes over only once the one before it runs out of credits or
    turns out not to be installed. OpenRouter is only reachable when an API key
    is available.
    """
    if not uses_cli(model):
        return OpenRouterClient(api_key, model)

    backend = SUBTITLE_MODELS[model]["backend"]
    chain = []
    if backend == "codex":
        chain.append(CodexClient(model, effort))
    chain.append(ClaudeClient(model if backend == "claude" else CLAUDE_MODEL))
    if api_key:
        chain.append(OpenRouterClient(api_key, API_FALLBACK_MODEL))
    return FallbackClient(chain)
