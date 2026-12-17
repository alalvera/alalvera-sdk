# @alalvera/sdk

Sends each finished conversation of your AI chatbot to [Alalvera](https://alalvera.net) for continuous, independent oversight of what the bot tells your customers. Alalvera audits every conversation and reports only proven errors, with evidence. It works with any model (OpenAI, Claude, Gemini, Grok, self-hosted): it ships text, nothing else.

- Zero dependencies. ES module for Node 18+, Bun, Deno and edge runtimes (anything with `fetch`).
- Never blocks or breaks the bot: calls return at once, sending happens in the background, nothing ever throws into your code.
- Retries network errors, timeouts, 429 (honouring `Retry-After`) and 5xx with backoff. Stops for good on a revoked key.

## Install

```sh
npm install @alalvera/sdk
```

Create an integration key in the Alalvera dashboard and set it as `ALALVERA_API_KEY` in your server's environment. Without a key every call is a no-op, so local development needs nothing.

## Quick start

```ts
import { Alalvera } from "@alalvera/sdk";

// One client per process. Reads ALALVERA_API_KEY from the environment.
const alalvera = new Alalvera({ apiKey: process.env.ALALVERA_API_KEY });

// When a conversation is finished (closed, resolved or timed out), after the bot's last reply:
alalvera.sendConversation({
  externalId: "conv-1042",
  endedAt: new Date(),
  messages: [
    { id: "m1", role: "customer", text: "How long is delivery?", sentAt: "2026-11-02T10:12:00Z" },
    { id: "m2", role: "bot", text: "Delivery takes 3 to 5 business days.", sentAt: "2026-11-02T10:12:05Z" },
  ],
});
```

Or record it as it happens; ids and times are filled in:

```ts
const recording = alalvera.conversation("conv-1042");
recording.customer("How long is delivery?");
recording.bot(reply); // after your bot's reply is produced
recording.end(); // when the conversation is finished
```

Check the connection once (the only call you await on purpose; it is checked by the API and never stored):

```ts
console.log(await alalvera.test()); // { ok: true, status: 200 }
```

Roles are `"customer"`, `"bot"` and `"human_agent"` (map your `"user"` and `"assistant"`). Never send system prompts or tool calls.

**When to call it.** Once per conversation, when it is finished. Sending the same `externalId` again is ignored as a duplicate, so sending after every reply would audit only the first one. Never await it on the code path that answers the customer.

## Express

```ts
import express from "express";
import { Alalvera } from "@alalvera/sdk";

const alalvera = new Alalvera({ apiKey: process.env.ALALVERA_API_KEY });
const app = express();
app.use(express.json());

// Your chat route stays as it is. This one runs when a conversation ends.
app.post("/chat/:id/end", async (req, res) => {
  const conversation = await loadConversation(req.params.id); // your storage
  if (conversation) alalvera.sendConversation(toAlalvera(conversation)); // not awaited
  res.sendStatus(204);
});
```

## Next.js

Keep the client in server code only, and never name the key `NEXT_PUBLIC_…`.

```ts
// lib/alalvera.ts
import { Alalvera } from "@alalvera/sdk";
export const alalvera = new Alalvera({ apiKey: process.env.ALALVERA_API_KEY });

// app/api/chat/[id]/end/route.ts
import { after } from "next/server";
import { alalvera } from "@/lib/alalvera";

export async function POST(_request: Request, { params }: { params: Promise<{ id: string }> }) {
  const conversation = await loadConversation((await params).id); // your storage
  if (conversation) {
    alalvera.sendConversation(toAlalvera(conversation));
    after(() => alalvera.flush(5000)); // keeps a serverless function alive until delivered
  }
  return new Response(null, { status: 204 });
}
```

On Next.js before 15.1, `await alalvera.flush(5000)` before returning instead. On Cloudflare Workers, pass the key explicitly and use `ctx.waitUntil(alalvera.flush())`.

## Options

| Option | Default | |
|---|---|---|
| `apiKey` | `ALALVERA_API_KEY` | No key: every call does nothing. |
| `baseUrl` | `ALALVERA_API_URL` or `https://api.alalvera.net` | |
| `platform` | `"sdk"` | Name each bot when you run more than one. |
| `redact` | `"default"` | `false`, or your own `(text, message) => string`. |
| `maxQueue` | `1000` | When full, new conversations are dropped and reported. |
| `maxAttempts` | `6` | Per conversation. |
| `timeoutMs` | `10000` | Per request. |
| `onError` | prints a warning | Called once per conversation that will not be delivered. |
| `disabled` | `ALALVERA_DISABLED` | `true` turns every call into a no-op. |
| `fetch` | global `fetch` | |

`flush(timeoutMs = 5000)` resolves `true` when everything queued is delivered, `false` at the timeout; call it before a script or serverless function ends. `close()` flushes and stops the client. No method ever throws or rejects.

## Privacy

- Sent: the conversation id, when it ended, and each message's id, role, text and time. No metadata, no customer profile, no IP address, hostname, environment variable, system prompt or model setting.
- By default e-mail addresses become `[email]`, card numbers `[card]` and phone numbers (9+ digits) `[phone]`, before anything leaves your server. Prices, percentages, day counts and order thresholds are kept: the audit checks exactly those.
- A custom `redact` function that throws drops the conversation; it is never sent unredacted.
- The key goes only in the `Authorization` header to the Alalvera API and is never logged.

## Disconnect

1. Revoke the key in the Alalvera dashboard. It stops working at once; the SDK stops sending and the bot keeps working.
2. Remove `ALALVERA_API_KEY` from your environment.
3. Remove the calls and run `npm uninstall @alalvera/sdk`.

To pause without a deploy, set `ALALVERA_DISABLED=1` and restart.

CommonJS projects: `require("@alalvera/sdk")` works on Node 20.19+ and 22.12+; on older Node use `await import("@alalvera/sdk")`.
