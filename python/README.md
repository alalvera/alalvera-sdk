# alalvera

Sends each finished conversation of your AI chatbot to [Alalvera](https://alalvera.net) for continuous, independent oversight of what the bot tells your customers. Alalvera audits every conversation and reports only proven errors, with evidence. It works with any model (OpenAI, Claude, Gemini, Grok, self-hosted): it ships text, nothing else.

- Standard library only, Python 3.8+.
- Never blocks or breaks the bot: calls return at once, a background thread sends, nothing ever raises into your code.
- Retries network errors, timeouts, 429 (honouring `Retry-After`) and 5xx with backoff. Stops for good on a revoked key.

## Install

```sh
pip install alalvera
```

Create an integration key in the Alalvera dashboard and set it as `ALALVERA_API_KEY` in your server's environment. Without a key every call is a no-op, so local development needs nothing.

## Quick start

```python
import os
from datetime import datetime, timezone

from alalvera import Alalvera

# One client per process. The key comes only from the environment.
alalvera = Alalvera(api_key=os.environ.get("ALALVERA_API_KEY"))

# When a conversation is finished (closed, resolved or timed out), after the bot's last reply:
alalvera.send_conversation(
    external_id="conv-1042",
    ended_at=datetime.now(timezone.utc),
    messages=[
        {"id": "m1", "role": "customer", "text": "How long is delivery?", "sent_at": "2026-11-02T10:12:00Z"},
        {"id": "m2", "role": "bot", "text": "Delivery takes 3 to 5 business days.", "sent_at": "2026-11-02T10:12:05Z"},
    ],
)
```

Or record it as it happens; ids and times are filled in:

```python
recording = alalvera.conversation("conv-1042")
recording.customer("How long is delivery?")
recording.bot(reply)  # after your bot's reply is produced
recording.end()       # when the conversation is finished
```

Check the connection once (it blocks up to `timeout` seconds; the test is checked by the API and never stored):

```python
print(alalvera.test())  # {'ok': True, 'status': 200, 'error': None, 'message': None}
```

Roles are `"customer"`, `"bot"` and `"human_agent"` (map your `"user"` and `"assistant"`). Never send system prompts or tool calls. Times are `datetime`, ISO 8601 strings or epoch seconds; a naive `datetime` is local time.

**When to call it.** Once per conversation, when it is finished. Sending the same `external_id` again is ignored as a duplicate, so sending after every reply would audit only the first one. Never call it from the code that answers the customer and wait on it.

## FastAPI

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI

@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    alalvera.close()  # at shutdown, sends what is still queued (at most 5 s)

app = FastAPI(lifespan=lifespan)

# Your chat endpoint stays as it is. This one runs when a conversation ends.
@app.post("/chat/{conversation_id}/end")
async def end_chat(conversation_id: str):
    conversation = await load_conversation(conversation_id)  # your storage
    if conversation is not None:
        alalvera.send_conversation(**to_alalvera(conversation))  # never blocks, safe in async def
    return {"status": "ended"}
```

## Flask

```python
from flask import Flask

app = Flask(__name__)

@app.post("/chat/<conversation_id>/end")
def end_chat(conversation_id):
    conversation = load_conversation(conversation_id)  # your storage
    if conversation is not None:
        alalvera.send_conversation(**to_alalvera(conversation))
    return {"status": "ended"}
```

Under gunicorn (with or without `--preload`) each worker starts its own sender thread on first use.

## Options

`Alalvera(api_key=None, base_url=None, platform="sdk", redact="default", max_queue=1000, max_attempts=6, timeout=10, on_error=None, disabled=None)`

- `api_key`: defaults to `ALALVERA_API_KEY`; no key means every call does nothing.
- `base_url`: defaults to `ALALVERA_API_URL`, else `https://api.alalvera.net`.
- `platform`: name each bot when you run more than one.
- `redact`: `"default"`, `False`, or your own `fn(text, message) -> str`.
- `max_queue`: when full, new conversations are dropped and reported.
- `on_error`: called with an `AlalveraError` (`code`, `status`, `external_id`, `attempts`) once per conversation that will not be delivered; without it, a warning goes to the `alalvera` logger.
- `disabled`: `True` turns every call into a no-op; defaults to `ALALVERA_DISABLED`.

`flush(timeout=5)` returns `True` when everything queued is delivered, `False` at the timeout; call it before a script, task or serverless function ends. At a normal interpreter exit the SDK waits up to 2 seconds by itself. `close()` flushes and stops the client. No method ever raises.

## Privacy

- Sent: the conversation id, when it ended, and each message's id, role, text and time. No metadata, no customer profile, no IP address, hostname, environment variable, system prompt or model setting.
- By default e-mail addresses become `[email]`, card numbers `[card]` and phone numbers (9+ digits) `[phone]`, before anything leaves your server. Prices, percentages, day counts and order thresholds are kept: the audit checks exactly those.
- A custom `redact` function that raises drops the conversation; it is never sent unredacted.
- The key goes only in the `Authorization` header to the Alalvera API and is never logged.

## Disconnect

1. Revoke the key in the Alalvera dashboard. It stops working at once; the SDK stops sending and the bot keeps working.
2. Remove `ALALVERA_API_KEY` from your environment.
3. Remove the calls and run `pip uninstall alalvera`.

To pause without a deploy, set `ALALVERA_DISABLED=1` and restart.
