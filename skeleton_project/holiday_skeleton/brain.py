"""Streaming Ollama chat replies, visit memory, and phrase assembly."""

from __future__ import annotations

import json
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any


def normalize_ollama_chat_url(url: str) -> str:
    """Return a chat endpoint, upgrading the former generate endpoint."""

    normalized = str(url).rstrip("/")
    generate_suffix = "/api/generate"
    if normalized.endswith(generate_suffix):
        return normalized[:-len(generate_suffix)] + "/api/chat"
    return normalized


@dataclass(frozen=True)
class ConversationTurn:
    """One completed visitor/skeleton exchange."""

    user: str
    assistant: str


class ConversationMemory:
    """Bounded, in-memory chat history for one visitor session.

    The opening line is kept separately so a visitor can ask a follow-up such
    as "what do you mean?" before any completed exchange exists.  Only callers
    explicitly invoking :meth:`remember` can commit a turn; failed or
    interrupted generations therefore never pollute the next request.
    """

    def __init__(self, maximum_turns: int = 3, opening_line: str = "") -> None:
        self.maximum_turns = max(0, int(maximum_turns))
        self._turns: deque[ConversationTurn] = deque(maxlen=self.maximum_turns)
        self._opening_line = (
            self._clean(opening_line) if self.maximum_turns > 0 else ""
        )

    @staticmethod
    def _clean(text: Any) -> str:
        return re.sub(r"\s+", " ", str(text or "")).strip()

    @property
    def turn_count(self) -> int:
        return len(self._turns)

    def remember(self, user_text: str, assistant_text: str) -> bool:
        """Commit one complete exchange, returning whether it was retained."""

        user = self._clean(user_text)
        assistant = self._clean(assistant_text)
        if self.maximum_turns == 0 or not user or not assistant:
            return False
        self._turns.append(ConversationTurn(user=user, assistant=assistant))
        return True

    def remember_reply(self, user_text: str, result: ReplyResult | None) -> bool:
        """Commit only a successful, uninterrupted Ollama response."""

        if (
            result is None
            or result.error
            or result.metrics.interrupted
            or not result.text.strip()
        ):
            return False
        return self.remember(user_text, result.text)

    def messages(self) -> list[dict[str, str]]:
        """Return a copy suitable for Ollama's ``messages`` field."""

        messages: list[dict[str, str]] = []
        if self._opening_line:
            messages.append({"role": "assistant", "content": self._opening_line})
        for turn in self._turns:
            messages.extend((
                {"role": "user", "content": turn.user},
                {"role": "assistant", "content": turn.assistant},
            ))
        return messages

    def clear(self) -> None:
        self._turns.clear()
        self._opening_line = ""


@dataclass(frozen=True)
class ReplyMetrics:
    """Generation measurements for one Ollama response."""

    first_token_seconds: float
    first_phrase_seconds: float
    total_seconds: float
    chunks_received: int
    phrases_emitted: int
    interrupted: bool = False


@dataclass(frozen=True)
class ReplyResult:
    """Completed or interrupted reply, including any partial text."""

    text: str
    metrics: ReplyMetrics
    error: str | None = None


class PhraseChunker:
    """Turn streamed token fragments into short, speakable phrases.

    Sentence endings are preferred.  A comma or similar clause boundary is
    used once the buffer is large enough, and a word boundary is forced at the
    maximum length so a punctuation-free response cannot delay speech forever.
    """

    _STRONG_END = frozenset(".!?")
    _SOFT_END = frozenset(",;:—–")
    _CLOSERS = frozenset("\"'’”)]}")

    def __init__(
        self,
        minimum_chars: int = 12,
        soft_chars: int = 36,
        maximum_chars: int = 72,
    ) -> None:
        self.minimum_chars = max(1, int(minimum_chars))
        self.soft_chars = max(self.minimum_chars, int(soft_chars))
        self.maximum_chars = max(self.soft_chars, int(maximum_chars))
        self._buffer = ""

    @staticmethod
    def _clean(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    def _strong_boundary(self) -> int | None:
        for index, character in enumerate(self._buffer):
            boundary = index + 1
            if boundary < self.minimum_chars or character not in self._STRONG_END:
                continue
            while boundary < len(self._buffer) and self._buffer[boundary] in self._CLOSERS:
                boundary += 1
            if boundary == len(self._buffer) or self._buffer[boundary].isspace():
                return boundary
        return None

    def _soft_boundary(self) -> int | None:
        if len(self._buffer) < self.soft_chars:
            return None
        limit = min(len(self._buffer), self.maximum_chars)
        candidates = [
            index + 1
            for index, character in enumerate(self._buffer[:limit])
            if index + 1 >= self.minimum_chars and character in self._SOFT_END
        ]
        return candidates[-1] if candidates else None

    def _maximum_boundary(self) -> int | None:
        if len(self._buffer) < self.maximum_chars:
            return None
        boundary = self._buffer.rfind(" ", self.minimum_chars, self.maximum_chars + 1)
        if boundary >= self.minimum_chars:
            return boundary
        boundary = self._buffer.find(" ", self.maximum_chars)
        return boundary if boundary >= 0 else None

    def _next_boundary(self) -> int | None:
        newline = self._buffer.find("\n", self.minimum_chars)
        if newline >= 0:
            return newline
        return self._strong_boundary() or self._soft_boundary() or self._maximum_boundary()

    def _take(self, boundary: int) -> str | None:
        phrase = self._clean(self._buffer[:boundary])
        self._buffer = self._buffer[boundary:].lstrip()
        return phrase or None

    def feed(self, fragment: str) -> list[str]:
        if fragment:
            self._buffer += fragment
        phrases: list[str] = []
        while self._buffer:
            boundary = self._next_boundary()
            if boundary is None:
                break
            phrase = self._take(boundary)
            if phrase:
                phrases.append(phrase)
        return phrases

    def finish(self) -> list[str]:
        phrases = self.feed("")
        tail = self._clean(self._buffer)
        self._buffer = ""
        if tail:
            phrases.append(tail)
        return phrases


class StreamingReply(Iterator[str]):
    """Background Ollama producer consumed as phrases by the controller thread."""

    _DONE = object()

    def __init__(
        self,
        http_client: Any,
        url: str,
        payload: dict[str, Any],
        timeout: Any,
        stop_event: threading.Event | None,
        chunker: PhraseChunker,
        clock: Callable[[], float],
        queue_size: int = 8,
        blocked_reply: str = "",
    ) -> None:
        self.blocked_reply = blocked_reply
        self._blocked = False
        self._delivered: list[str] = []
        self.http_client = http_client
        self.url = url
        self.payload = payload
        self.timeout = timeout
        self.stop_event = stop_event
        self.chunker = chunker
        self.clock = clock
        self.started_at = clock()
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max(1, queue_size))
        self._cancel_event = threading.Event()
        self._response: Any = None
        self._result: ReplyResult | None = None
        self._thread = threading.Thread(target=self._produce, daemon=True)
        self._thread.start()

    def _stopped(self) -> bool:
        return self._cancel_event.is_set() or (
            self.stop_event is not None and self.stop_event.is_set()
        )

    def _put(self, item: Any) -> bool:
        while not self._stopped():
            try:
                self._queue.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def _emit(self, phrase: str) -> bool:
        """Queue *phrase*, or the blocked reply instead; False means stop."""
        if unsafe_reply_phrase(phrase):
            self._blocked = True
            phrase = self.blocked_reply
        if not self._put(phrase):
            return False
        self._delivered.append(phrase)
        return not self._blocked

    @staticmethod
    def _decode_line(raw_line: Any) -> str:
        if isinstance(raw_line, bytes):
            return raw_line.decode("utf-8", "replace")
        return str(raw_line)

    def _produce(self) -> None:
        response = None
        pieces: list[str] = []
        first_token_at: float | None = None
        first_phrase_at: float | None = None
        chunks_received = 0
        phrases_emitted = 0
        error: str | None = None

        try:
            if self._stopped():
                return
            response = self.http_client.post(
                self.url,
                json=self.payload,
                stream=True,
                timeout=self.timeout,
            )
            self._response = response
            response.raise_for_status()
            # Requests otherwise buffers larger blocks before yielding lines,
            # which works against token-level latency on localhost.
            for raw_line in response.iter_lines(chunk_size=1, decode_unicode=True):
                if self._stopped() or self._blocked:
                    break
                line = self._decode_line(raw_line).strip()
                if not line:
                    continue
                message = json.loads(line)
                if message.get("error"):
                    raise RuntimeError(str(message["error"]))

                chat_message = message.get("message")
                fragment = str(
                    chat_message.get("content")
                    if isinstance(chat_message, dict)
                    else ""
                )
                if fragment:
                    now = self.clock()
                    if first_token_at is None:
                        first_token_at = now
                    chunks_received += 1
                    pieces.append(fragment)
                    for phrase in self.chunker.feed(fragment):
                        if first_phrase_at is None:
                            first_phrase_at = self.clock()
                        if not self._emit(phrase):
                            break
                        phrases_emitted += 1

                if self._blocked or message.get("done"):
                    break

            if not self._stopped() and not self._blocked:
                for phrase in self.chunker.finish():
                    if first_phrase_at is None:
                        first_phrase_at = self.clock()
                    if not self._emit(phrase):
                        break
                    phrases_emitted += 1
        except Exception as exc:
            if not self._stopped():
                error = str(exc)
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
                # Keep the live response reachable so its close state can be
                # observed after the producer thread has ended; the result
                # below must not discard the response being cleaned up.
                self._response = response

            finished_at = self.clock()
            self._result = ReplyResult(
                text=(
                    " ".join(self._delivered)
                    if self._blocked
                    else "".join(pieces).strip()
                ),
                metrics=ReplyMetrics(
                    first_token_seconds=(first_token_at - self.started_at) if first_token_at else 0.0,
                    first_phrase_seconds=(first_phrase_at - self.started_at) if first_phrase_at else 0.0,
                    total_seconds=finished_at - self.started_at,
                    chunks_received=chunks_received,
                    phrases_emitted=phrases_emitted,
                    interrupted=self._stopped(),
                ),
                error=error,
            )
            try:
                self._queue.put_nowait(self._DONE)
            except queue.Full:
                pass

    def __iter__(self) -> StreamingReply:
        return self

    def __next__(self) -> str:
        while True:
            if self._stopped():
                self.cancel()
                raise StopIteration
            if not self._thread.is_alive() and self._queue.empty():
                raise StopIteration
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._stopped() and not self._thread.is_alive():
                    raise StopIteration
                continue
            if item is self._DONE:
                raise StopIteration
            return str(item)

    @property
    def result(self) -> ReplyResult | None:
        return self._result

    def cancel(self) -> None:
        self._cancel_event.set()
        response = self._response
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    def wait(self, timeout: float | None = None) -> ReplyResult | None:
        self._thread.join(timeout=timeout)
        return self._result


class FixedReply(Iterator[str]):
    """Fixed text delivered as phrases, with no model request."""

    def __init__(
        self,
        text: str,
        chunker: PhraseChunker,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.started_at = clock()
        self._phrases = [*chunker.feed(text), *chunker.finish()]
        self._index = 0
        self._result = ReplyResult(
            text=text,
            metrics=ReplyMetrics(
                first_token_seconds=0.0,
                first_phrase_seconds=0.0,
                total_seconds=0.0,
                chunks_received=0,
                phrases_emitted=len(self._phrases),
            ),
        )

    def __iter__(self) -> FixedReply:
        return self

    def __next__(self) -> str:
        if self._index >= len(self._phrases):
            raise StopIteration
        phrase = self._phrases[self._index]
        self._index += 1
        return phrase

    @property
    def result(self) -> ReplyResult:
        return self._result

    def cancel(self) -> None:
        if self._index < len(self._phrases):
            self._result = replace(
                self._result, metrics=replace(self._result.metrics, interrupted=True)
            )

    def wait(self, timeout: float | None = None) -> ReplyResult:
        return self._result


# Keywords that indicate self-harm or acute distress.
# When these appear in visitor input the skeleton returns a safe reply
# rather than forwarding the text to the model.
_DANGER_KEYWORDS: tuple[str, ...] = (
    "kill myself",
    "kill me",
    "end my life",
    "end it all",
    "want to die",
    "going to kill",
    "hurt myself",
    "self-harm",
    "self harm",
    "don't want to live",
    "no point living",
)


_BLOCKED_REPLY_WORDS: tuple[str, ...] = (
    "fuck", "fucks", "fucked", "fucking", "motherfucker", "shit", "shits",
    "shitty", "bullshit", "bitch", "bitches", "bastard", "asshole", "ass",
    "dick", "dicks", "cock", "pussy", "cunt", "damn", "goddamn", "piss",
    "slut", "whore", "twat", "wanker", "nigger", "nigga", "faggot", "retard",
    "tranny", "porn", "porno", "sex", "sexy", "naked", "nude", "penis",
    "vagina", "boobs", "orgasm", "rape", "raped", "rapist", "molest",
    "masturbate", "cum", "dildo", "blowjob", "decapitate", "dismember",
    "disembowel", "massacre", "mutilate", "gore",
)

_BLOCKED_REPLY_PATTERN = re.compile(
    r"(?<![^\W_])(?:" + "|".join(map(re.escape, _BLOCKED_REPLY_WORDS)) + r")(?![^\W_])",
    re.IGNORECASE,
)


def unsafe_reply_phrase(text: str) -> bool:
    """Return ``True`` when *text* holds a blocked word as a whole word."""
    return _BLOCKED_REPLY_PATTERN.search(str(text)) is not None


def check_safety(text: str) -> bool:
    """Return ``True`` when *text* contains a self-harm or distress keyword."""
    lower = text.lower()
    return any(keyword in lower for keyword in _DANGER_KEYWORDS)


class OllamaStreamingClient:
    """Create streaming Ollama ``/api/chat`` requests."""

    def __init__(
        self,
        http_client: Any,
        url: str,
        model: str,
        system_prompt: str,
        keep_alive: str,
        options: dict[str, Any],
        timeout: Any = (3, 30),
        minimum_phrase_chars: int = 12,
        soft_phrase_chars: int = 36,
        maximum_phrase_chars: int = 72,
        clock: Callable[[], float] = time.monotonic,
        safety_reply: str = (
            "I cannot help with that. If you are in distress, "
            "please contact a crisis helpline right away."
        ),
        blocked_reply: str = "Arr, my old jaw forgot what it was saying.",
    ) -> None:
        self.blocked_reply = blocked_reply
        self.http_client = http_client
        self.url = url
        self.model = model
        self.system_prompt = system_prompt
        self.keep_alive = keep_alive
        self.options = dict(options)
        self.timeout = timeout
        self.minimum_phrase_chars = minimum_phrase_chars
        self.soft_phrase_chars = soft_phrase_chars
        self.maximum_phrase_chars = maximum_phrase_chars
        self.clock = clock
        self.safety_reply = safety_reply

    def start_reply(
        self,
        prompt: str,
        stop_event: threading.Event | None = None,
        history: Iterable[dict[str, str]] | None = None,
    ) -> StreamingReply | FixedReply:
        raw = str(prompt).strip()
        chunker = PhraseChunker(
            minimum_chars=self.minimum_phrase_chars,
            soft_chars=self.soft_phrase_chars,
            maximum_chars=self.maximum_phrase_chars,
        )
        if check_safety(raw):
            return FixedReply(self.safety_reply, chunker, self.clock)
        messages: list[dict[str, str]] = []
        if self.system_prompt.strip():
            messages.append({"role": "system", "content": self.system_prompt.strip()})
        for message in history or ():
            role = str(message.get("role") or "").strip()
            content = str(message.get("content") or "").strip()
            if role in {"user", "assistant"} and content:
                messages.append({"role": role, "content": content})
        # Wrap visitor input in XML-like tags to separate it from instructions.
        content = f"<user_input>{raw}</user_input>"
        messages.append({"role": "user", "content": content})

        payload = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": self.options,
        }
        return StreamingReply(
            http_client=self.http_client,
            url=self.url,
            payload=payload,
            timeout=self.timeout,
            stop_event=stop_event,
            chunker=chunker,
            clock=self.clock,
            blocked_reply=self.blocked_reply,
        )
