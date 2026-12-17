"""The client: queues finished conversations and sends them from a background
thread to the Alalvera API.

Built around one rule: it must never block or break the bot. Nothing here
raises into the caller, nothing on the caller's path waits for the network,
and every failure ends in ``on_error`` instead of an exception.
"""

from __future__ import annotations

import atexit
import heapq
import json
import logging
import math
import os
import queue
import random
import socket
import threading
import time
import urllib.error
import urllib.request
import weakref
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from ._redact import redact_text
from ._version import __version__

SCHEMA = "alalvera.conversation.v1"
DEFAULT_BASE_URL = "https://api.alalvera.net"
ROLES = ("customer", "bot", "human_agent")
# The API refuses bodies over 1 MiB with a 413; checking first saves the call.
MAX_BODY_BYTES = 1024 * 1024
# A broken Retry-After header must not park a conversation for hours.
MAX_RETRY_AFTER = 600.0
# Without an on_error handler, the same kind of problem is logged at most once
# a minute: a network outage must not flood the bot's logs.
WARN_EVERY = 60.0
# At interpreter exit the bot is shutting down; it waits this long, no more.
AT_EXIT_TIMEOUT = 2.0
READ_LIMIT = 64 * 1024

_logger = logging.getLogger("alalvera")
_STOP = object()

DateInput = Union[datetime, str, int, float]
Redact = Union[str, bool, None, Callable[[str, Dict[str, str]], str]]


class AlalveraError(Exception):
    """One problem the SDK reports through ``on_error``; never raised into your code.

    ``code`` says why: "disabled", "invalid_conversation", "redact_failed",
    "too_large", "queue_full", "network_error", "timeout", "rate_limited",
    "server_error", "invalid_api_key", "subscription_inactive", or another
    API error code.
    """

    def __init__(
        self,
        code: str,
        message: str,
        status: Optional[int] = None,
        external_id: Optional[str] = None,
        attempts: int = 0,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.external_id = external_id
        self.attempts = attempts


class _Invalid(Exception):
    def __init__(self, code: str, message: str, external_id: Optional[str]) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.external_id = external_id


class _Item:
    __slots__ = ("body", "external_id", "attempts")

    def __init__(self, body: bytes, external_id: str) -> None:
        self.body = body
        self.external_id = external_id
        self.attempts = 0


class _Outcome:
    __slots__ = ("kind", "status", "error", "message", "retry_after")

    def __init__(
        self,
        kind: str,
        status: int = 0,
        error: Optional[str] = None,
        message: Optional[str] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        self.kind = kind
        self.status = status
        self.error = error
        self.message = message
        self.retry_after = retry_after


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        # A redirect is reported, never followed with the key attached.
        return None


_opener_lock = threading.Lock()
_opener: Optional[urllib.request.OpenerDirector] = None


def _default_opener() -> urllib.request.OpenerDirector:
    """One opener per process, built on first use. Building one loads the
    system's certificates (over 100 ms on Windows), which must happen on the
    sender thread, never in the bot's constructor or request path."""
    global _opener
    with _opener_lock:
        if _opener is None:
            _opener = urllib.request.build_opener(_NoRedirect)
        return _opener


def _to_id(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _to_iso(value: Any) -> Optional[str]:
    """A datetime, an ISO 8601 string or epoch seconds, as UTC ISO 8601 with
    milliseconds (the same text the JavaScript SDK sends). A naive datetime is
    local time, as Python's own ``datetime.timestamp()`` reads it."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, datetime):
            moment = value
        elif isinstance(value, (int, float)):
            if not math.isfinite(value):
                return None
            moment = datetime.fromtimestamp(value, tz=timezone.utc)
        elif isinstance(value, str):
            text = value.strip()
            # fromisoformat reads "Z" only from Python 3.11.
            if text[-1:] in ("Z", "z"):
                text = text[:-1] + "+00:00"
            moment = datetime.fromisoformat(text)
        else:
            return None
        moment = moment.astimezone(timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (moment.microsecond // 1000)
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def _retry_after(header: Optional[str]) -> Optional[float]:
    """Retry-After is seconds; an HTTP date is read too."""
    if header is None or not header.strip():
        return None
    try:
        seconds = float(header)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
        except Exception:
            return None
    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


def _build_body(
    external_id: Any,
    ended_at: Any,
    messages: Any,
    platform: str,
    redact: Redact,
    test: bool = False,
) -> Tuple[Optional[bytes], str]:
    """Validates the developer's conversation and turns it into the exact
    request body of the API contract. Nothing but these fields is ever sent.
    Returns (None, id) when there is nothing to send; raises _Invalid."""
    eid = _to_id(external_id)
    if eid is None:
        raise _Invalid("invalid_conversation", "external_id is missing (a non-empty string or an int)", None)

    def invalid(message: str) -> _Invalid:
        return _Invalid("invalid_conversation", "conversation %s: %s" % (eid, message), eid)

    # Calling send_conversation means the conversation is finished, so a
    # missing end time is "now": the API skips conversations without one.
    ended = _to_iso(time.time() if ended_at is None else ended_at)
    if ended is None:
        raise invalid("ended_at is not a date")
    if isinstance(messages, (str, bytes)) or not isinstance(messages, Sequence):
        raise invalid("messages must be a list")
    # Nothing was said, so there is nothing to audit; not an error.
    if len(messages) == 0:
        return None, eid

    total_text = sum(len(raw.get("text") or "") for raw in messages if isinstance(raw, Mapping) and isinstance(raw.get("text"), str))
    if total_text > MAX_BODY_BYTES:
        raise _Invalid("too_large", "conversation %s is over the API's 1 MB limit; not sent" % eid, eid)

    built: List[Dict[str, str]] = []
    seen = set()
    for index, raw in enumerate(messages):
        if not isinstance(raw, Mapping):
            raise invalid("messages[%d] is not a dict" % index)
        raw_id = raw.get("id")
        mid = "m%d" % (index + 1) if raw_id is None else _to_id(raw_id)
        if mid is None:
            raise invalid("messages[%d].id must be a non-empty string or an int" % index)
        if mid in seen:
            raise invalid("message id %s appears twice" % mid)
        seen.add(mid)
        role = raw.get("role")
        if role not in ROLES:
            raise invalid(
                'messages[%d].role must be "customer", "bot" or "human_agent" '
                '(map "user" to "customer" and "assistant" to "bot")' % index
            )
        text = raw.get("text")
        if not isinstance(text, str):
            raise invalid("messages[%d].text must be a string" % index)
        raw_sent = raw.get("sent_at")
        sent_at = ended if raw_sent is None else _to_iso(raw_sent)
        if sent_at is None:
            raise invalid("messages[%d].sent_at is not a date" % index)
        built.append({"id": mid, "role": str(role), "text": text, "sent_at": sent_at})

    for message in built:
        if redact is False:
            continue
        try:
            if callable(redact):
                redacted = redact(message["text"], dict(message))
            else:
                redacted = redact_text(message["text"])
        except Exception as error:
            # Sending the unredacted text instead would break the developer's
            # own privacy rule, so the conversation is dropped.
            raise _Invalid("redact_failed", "conversation %s: the redact function raised (%s); not sent" % (eid, error), eid)
        if not isinstance(redacted, str):
            raise _Invalid("redact_failed", "conversation %s: the redact function did not return a str; not sent" % eid, eid)
        message["text"] = redacted

    body: Dict[str, Any] = {
        "schema": SCHEMA,
        "platform": platform,
        "external_id": eid,
        "ended_at": ended,
        "messages": built,
    }
    if test:
        body["test"] = True
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_BODY_BYTES:
        raise _Invalid("too_large", "conversation %s is over the API's 1 MB limit; not sent" % eid, eid)
    return data, eid


def _env(name: str) -> Optional[str]:
    value = os.environ.get(name)
    return value if isinstance(value, str) else None


class ConversationRecorder:
    """Records one conversation as it happens; ``end()`` sends it. Ids and
    times are filled in, so the bot's code only says who said what."""

    def __init__(self, client: "Alalvera", external_id: Union[str, int]) -> None:
        self._client = client
        self._external_id = external_id
        self._messages: List[Dict[str, str]] = []
        self._ended = False
        self._lock = threading.Lock()

    def customer(self, text: str) -> "ConversationRecorder":
        return self._add("customer", text)

    def bot(self, text: str) -> "ConversationRecorder":
        return self._add("bot", text)

    def human_agent(self, text: str) -> "ConversationRecorder":
        return self._add("human_agent", text)

    def end(self) -> None:
        """The conversation is finished: send it in the background. Returns at
        once; calling it again does nothing."""
        try:
            with self._lock:
                if self._ended:
                    return
                self._ended = True
                messages = list(self._messages)
            if messages:
                self._client.send_conversation(self._external_id, datetime.now(timezone.utc), messages)
        except Exception:
            pass  # Never reaches the bot.

    def _add(self, role: str, text: Any) -> "ConversationRecorder":
        try:
            eid = _to_id(self._external_id) or "(no id)"
            with self._lock:
                ended = self._ended
                if not ended and isinstance(text, str):
                    self._messages.append(
                        {
                            "id": "m%d" % (len(self._messages) + 1),
                            "role": role,
                            "text": text,
                            "sent_at": _to_iso(datetime.now(timezone.utc)) or "",
                        }
                    )
            if ended:
                self._client._report(AlalveraError("invalid_conversation", "conversation %s: a message was added after end(); ignored" % eid, external_id=eid))
            elif not isinstance(text, str):
                self._client._report(AlalveraError("invalid_conversation", "conversation %s: a %s message is not a str; ignored" % (eid, role), external_id=eid))
        except Exception:
            pass  # Never reaches the bot.
        return self


class Alalvera:
    """The client. Create one per process and share it; it is thread-safe."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        platform: str = "sdk",
        redact: Redact = "default",
        max_queue: int = 1000,
        max_attempts: int = 6,
        timeout: float = 10,
        on_error: Optional[Callable[[AlalveraError], Any]] = None,
        disabled: Optional[bool] = None,
        retry_base: float = 1.0,
        retry_max: float = 60.0,
    ) -> None:
        self._on_error = on_error if callable(on_error) else None
        self._last_warned: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._drained = threading.Condition(self._lock)
        self._incoming: "queue.Queue[Any]" = queue.Queue()
        self._held = 0
        self._thread: Optional[threading.Thread] = None
        self._pid: Optional[int] = None
        self._paused_until = 0.0
        self._stopped: Optional[Dict[str, Any]] = None
        self._disabled_reported = False
        self._at_exit: Optional[Callable[[], None]] = None
        # None means the shared opener; tests put a fake transport here.
        self._opener: Any = None
        self._disabled_reason: Optional[str] = None
        try:
            key = api_key if isinstance(api_key, str) else (_env("ALALVERA_API_KEY") or "")
            self._api_key = key.strip()
            raw_base = base_url if isinstance(base_url, str) and base_url.strip() else (_env("ALALVERA_API_URL") or DEFAULT_BASE_URL)
            base = raw_base.strip().rstrip("/")
            self._url = base + "/v1/conversations"
            self._platform = platform if isinstance(platform, str) and platform.strip() else "sdk"
            self._redact: Redact = redact if redact is False or callable(redact) else "default"
            self._max_queue = _positive(max_queue, 1000, whole=True)
            self._max_attempts = _positive(max_attempts, 6, whole=True)
            self._timeout = _positive(timeout, 10)
            self._retry_base = _positive(retry_base, 1.0)
            self._retry_max = _positive(retry_max, 60.0)
            env_disabled = (_env("ALALVERA_DISABLED") or "").strip().lower() in ("1", "true", "yes")
            if disabled is True:
                self._disabled_reason = "Alalvera is disabled (disabled=True); conversations are not sent"
            elif disabled is None and env_disabled:
                self._disabled_reason = "Alalvera is disabled (ALALVERA_DISABLED is set); conversations are not sent"
            elif not self._api_key:
                self._disabled_reason = "Alalvera is disabled: no API key (set ALALVERA_API_KEY); conversations are not sent"
            elif not (base.lower().startswith("http://") or base.lower().startswith("https://")) or len(base) <= len("https://"):
                self._disabled_reason = 'Alalvera is disabled: base_url "%s" is not an http(s) URL' % base
        except Exception as error:  # A constructor that raises would take the bot's startup down.
            self._api_key = ""
            self._url = DEFAULT_BASE_URL + "/v1/conversations"
            self._platform = "sdk"
            self._redact = "default"
            self._max_queue, self._max_attempts, self._timeout = 1000, 6, 10.0
            self._retry_base, self._retry_max = 1.0, 60.0
            self._disabled_reason = "Alalvera is disabled: could not read its settings (%s)" % error

    # -- public ---------------------------------------------------------------

    def send_conversation(
        self,
        external_id: Union[str, int, None] = None,
        ended_at: Optional[DateInput] = None,
        messages: Optional[Sequence[Mapping[str, Any]]] = None,
        **unexpected: Any,
    ) -> None:
        """Queues one finished conversation and returns at once; a background
        thread sends it. Never raises: a malformed conversation is reported
        through on_error and dropped.

        ``messages`` is a list of dicts ``{"id", "role", "text", "sent_at"}``;
        ``role`` is "customer", "bot" or "human_agent". ``id`` defaults to
        m1, m2, … and ``sent_at`` to ``ended_at``, which defaults to now.
        """
        try:
            if not self._usable():
                return
            if unexpected:
                raise _Invalid("invalid_conversation", "send_conversation got unexpected argument(s): %s" % ", ".join(sorted(unexpected)), _to_id(external_id))
            body, eid = _build_body(external_id, ended_at, messages, self._platform, self._redact)
            if body is None:
                return
            self._enqueue(body, eid)
        except _Invalid as invalid:
            self._report(AlalveraError(invalid.code, invalid.message, external_id=invalid.external_id))
        except Exception as error:
            self._report(AlalveraError("internal_error", "send_conversation failed inside the SDK: %s" % error))

    def conversation(self, external_id: Union[str, int]) -> ConversationRecorder:
        """A recorder: ``.customer(text)``, ``.bot(text)``, ``.human_agent(text)``,
        then ``.end()`` when the conversation is finished."""
        return ConversationRecorder(self, external_id)

    def flush(self, timeout: float = 5) -> bool:
        """Waits until everything queued is delivered or given up (True), or
        the timeout passes first (False). Never raises."""
        try:
            deadline = time.monotonic() + max(0.0, float(timeout))
            with self._drained:
                while self._held > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._drained.wait(remaining)
                return True
        except Exception:
            return False

    def close(self, timeout: float = 5) -> bool:
        """Flushes, then stops the client and its thread: later calls do
        nothing. Never raises."""
        drained = self.flush(timeout)
        try:
            with self._lock:
                if self._stopped is None:
                    self._stopped = {"code": "closed", "status": 0, "message": "the client was closed"}
                thread = self._thread
            if thread is not None:
                self._incoming.put(_STOP)
            if self._at_exit is not None:
                atexit.unregister(self._at_exit)
                self._at_exit = None
        except Exception:
            pass
        return drained

    def test(self) -> Dict[str, Any]:
        """Sends a tiny test conversation ("test": true: checked by the API,
        never stored, audited or counted) and returns
        ``{"ok", "status", "error", "message"}``. The one call meant to be
        waited for; it blocks up to ``timeout`` seconds. Never raises."""
        try:
            if self._disabled_reason is not None:
                self._report_disabled_once()
                return {"ok": False, "status": 0, "error": "disabled", "message": self._disabled_reason}
            stopped = self._stopped
            if stopped is not None:
                return {"ok": False, "status": stopped["status"], "error": stopped["code"], "message": stopped["message"]}
            now = time.time()
            body, _ = _build_body(
                "alalvera-sdk-test",
                now,
                [
                    {"id": "m1", "role": "customer", "text": "Connection test.", "sent_at": now - 1},
                    {"id": "m2", "role": "bot", "text": "Connection test from the Alalvera SDK.", "sent_at": now},
                ],
                self._platform,
                False,
                test=True,
            )
            outcome = self._post(body or b"")
            if outcome.kind != "response":
                return {"ok": False, "status": 0, "error": outcome.error, "message": outcome.message}
            if outcome.status == 401:
                self._stop(outcome, None)
            if 200 <= outcome.status < 300:
                return {"ok": True, "status": outcome.status, "error": None, "message": None}
            return {
                "ok": False,
                "status": outcome.status,
                "error": outcome.error or "http_%d" % outcome.status,
                "message": outcome.message or "the API answered %d" % outcome.status,
            }
        except Exception as error:
            return {"ok": False, "status": 0, "error": "internal_error", "message": str(error)}

    # -- reporting ------------------------------------------------------------

    def _report(self, error: AlalveraError) -> None:
        """An on_error handler that raises is ignored: it must not take the
        bot down with it."""
        try:
            if self._on_error is not None:
                self._on_error(error)
                return
            now = time.monotonic()
            last = self._last_warned.get(error.code)
            if last is not None and now - last < WARN_EVERY:
                return
            self._last_warned[error.code] = now
            _logger.warning("[alalvera] %s", error.message)
        except Exception:
            pass

    def _report_disabled_once(self) -> None:
        with self._lock:
            if self._disabled_reported or self._disabled_reason is None:
                return
            self._disabled_reported = True
        self._report(AlalveraError("disabled", self._disabled_reason))

    def _usable(self) -> bool:
        if self._disabled_reason is not None:
            self._report_disabled_once()
            return False
        return self._stopped is None

    # -- queue ----------------------------------------------------------------

    def _enqueue(self, body: bytes, external_id: str) -> None:
        if self._pid is not None and self._pid != os.getpid():
            self._after_fork()
        with self._lock:
            full = self._held >= self._max_queue
            if not full:
                self._held += 1
        if full:
            self._report(
                AlalveraError(
                    "queue_full",
                    "queue is full (%d conversations waiting); conversation %s dropped" % (self._max_queue, external_id),
                    external_id=external_id,
                )
            )
            return
        self._incoming.put(_Item(body, external_id))
        try:
            self._ensure_worker()
        except Exception as error:
            # No thread (the interpreter is shutting down): nothing can send it.
            self._done(1)
            self._report(AlalveraError("internal_error", "could not start the sender thread (%s); conversation %s dropped" % (error, external_id), external_id=external_id))

    def _after_fork(self) -> None:
        # A forked worker (gunicorn, multiprocessing) has the parent's client
        # but not its thread, and a lock copied mid-use could stay locked.
        self._lock = threading.Lock()
        self._drained = threading.Condition(self._lock)
        self._incoming = queue.Queue()
        self._held = 0
        self._thread = None
        self._pid = None
        self._at_exit = None

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._pid = os.getpid()
            thread = threading.Thread(target=self._run, name="alalvera-sender", daemon=True)
            thread.start()
            self._thread = thread
            if self._at_exit is None:
                self._at_exit = _flush_at_exit(self)
                atexit.register(self._at_exit)

    def _done(self, count: int) -> None:
        if count <= 0:
            return
        with self._drained:
            self._held = max(0, self._held - count)
            if self._held == 0:
                self._drained.notify_all()

    def _run(self) -> None:
        # Conversations waiting to be (re)tried, earliest first. Only this
        # thread touches it.
        waiting: List[Tuple[float, int, _Item]] = []
        sequence = 0
        incoming = self._incoming
        while True:
            try:
                wait: Optional[float] = None
                if waiting:
                    wait = max(0.0, max(waiting[0][0], self._paused_until) - time.monotonic())
                try:
                    got = incoming.get(timeout=wait)
                except queue.Empty:
                    got = None
                if got is _STOP:
                    self._done(len(waiting))
                    return
                if isinstance(got, _Item):
                    sequence += 1
                    heapq.heappush(waiting, (0.0, sequence, got))
                now = time.monotonic()
                if self._stopped is None and waiting and waiting[0][0] <= now and now >= self._paused_until:
                    _, _, item = heapq.heappop(waiting)
                    delay = self._deliver(item)
                    if delay is None:
                        self._done(1)
                    else:
                        sequence += 1
                        heapq.heappush(waiting, (time.monotonic() + delay, sequence, item))
                if self._stopped is not None and waiting:
                    # Stopped (401 or close): what is left is dropped at once,
                    # so a flush() waiting on it returns; the stop was reported.
                    self._done(len(waiting))
                    waiting.clear()
            except Exception as error:
                self._report(AlalveraError("internal_error", "the sender failed inside the SDK: %s" % error))

    def _deliver(self, item: _Item) -> Optional[float]:
        """What the contract (docs/api-v1.md) says the SDK does with each
        answer. None when the conversation is finished with (delivered or
        dropped), else the seconds to wait before the next try."""
        item.attempts += 1
        outcome = self._post(item.body)
        if self._stopped is not None:
            return None
        status = outcome.status
        if outcome.kind == "response" and 200 <= status < 300:
            return None
        if status == 401:
            self._stop(outcome, item.external_id)
            return None
        retriable = outcome.kind != "response" or status in (408, 429) or status >= 500
        if not retriable:
            code = outcome.error or "http_%d" % status
            detail = outcome.message or "the API answered %d" % status
            self._report(
                AlalveraError(
                    code,
                    "conversation %s not delivered (%d %s): %s" % (item.external_id, status, code, detail),
                    status=status,
                    external_id=item.external_id,
                    attempts=item.attempts,
                )
            )
            return None
        if item.attempts >= self._max_attempts:
            if outcome.kind != "response":
                code = outcome.kind
            elif status == 429:
                code = "rate_limited"
            elif status == 408:
                code = "timeout"
            else:
                code = "server_error"
            detail = outcome.message or "the API answered %d" % status
            self._report(
                AlalveraError(
                    code,
                    "conversation %s not delivered after %d attempts (%s): %s" % (item.external_id, item.attempts, code, detail),
                    status=status or None,
                    external_id=item.external_id,
                    attempts=item.attempts,
                )
            )
            return None
        if status == 429 and outcome.retry_after is not None:
            delay = outcome.retry_after
            # The limit is per key, so every queued conversation waits.
            self._paused_until = max(self._paused_until, time.monotonic() + delay)
            return delay
        # Exponential backoff with "equal jitter": half fixed, half random, so
        # many clients that failed together do not retry together.
        ceiling = min(self._retry_max, self._retry_base * (2 ** (item.attempts - 1)))
        return ceiling / 2 + random.random() * ceiling / 2

    def _stop(self, outcome: _Outcome, external_id: Optional[str]) -> None:
        """A 401 means the key is unknown, revoked or malformed: no later
        request can succeed, so the client stops for good and says so once."""
        code = outcome.error or "invalid_api_key"
        with self._lock:
            if self._stopped is not None:
                return
            self._stopped = {"code": code, "status": 401, "message": outcome.message or "the API key was refused"}
        self._report(
            AlalveraError(
                code,
                "the API key was refused (401 %s); no more conversations are sent by this client. Check ALALVERA_API_KEY." % code,
                status=401,
                external_id=external_id,
            )
        )

    # -- HTTP -----------------------------------------------------------------

    def _post(self, body: bytes) -> _Outcome:
        """One POST; never raises."""
        request = urllib.request.Request(
            self._url,
            data=body,
            method="POST",
            headers={
                "Authorization": "Bearer " + self._api_key,
                "Content-Type": "application/json",
                "User-Agent": "alalvera-python/" + __version__,
            },
        )
        try:
            opener = self._opener if self._opener is not None else _default_opener()
            with opener.open(request, timeout=self._timeout) as response:
                return _answer(response.status, response.headers, response.read(READ_LIMIT))
        except urllib.error.HTTPError as error:
            try:
                raw = error.read(READ_LIMIT)
            except Exception:
                raw = b""
            finally:
                try:
                    error.close()
                except Exception:
                    pass
            return _answer(error.code, error.headers, raw)
        except urllib.error.URLError as error:
            if isinstance(error.reason, (socket.timeout, TimeoutError)):
                return _Outcome("timeout", 0, "timeout", "no answer within %s s" % self._timeout)
            return _Outcome("network_error", 0, "network_error", str(error.reason))
        except (socket.timeout, TimeoutError):
            return _Outcome("timeout", 0, "timeout", "no answer within %s s" % self._timeout)
        except Exception as error:
            return _Outcome("network_error", 0, "network_error", "%s: %s" % (type(error).__name__, error))


def _answer(status: int, headers: Any, raw: bytes) -> _Outcome:
    error = None
    message = None
    try:
        parsed = json.loads(raw.decode("utf-8", "replace")) if raw else None
        if isinstance(parsed, dict):
            if isinstance(parsed.get("error"), str):
                error = parsed["error"]
            if isinstance(parsed.get("message"), str):
                message = parsed["message"]
    except ValueError:
        pass  # Not JSON (a proxy's error page): the status says enough.
    retry_after = _retry_after(headers.get("Retry-After") if headers is not None else None)
    return _Outcome("response", int(status), error, message, retry_after)


def _positive(value: Any, fallback: float, whole: bool = False) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return int(fallback) if whole else float(fallback)
    return int(value) if whole else float(value)


def _flush_at_exit(client: Alalvera) -> Callable[[], None]:
    # A weak reference, so registering at exit does not keep every client
    # ever made alive.
    ref = weakref.ref(client)

    def flush() -> None:
        target = ref()
        if target is not None:
            target.flush(AT_EXIT_TIMEOUT)

    return flush
