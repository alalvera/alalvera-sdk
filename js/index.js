// @ts-check
/**
 * Alalvera SDK for JavaScript: sends each finished chatbot conversation to the
 * Alalvera API, where it is audited.
 *
 * Built around one rule: it must never block or break the bot. Nothing here
 * throws into the caller, nothing on the caller's path waits for the network,
 * and every failure ends in `onError` instead of an exception.
 *
 * Plain JavaScript with JSDoc, no build step and no dependencies, so it runs
 * as published on Node 18+, Bun, Deno and edge runtimes (anything with fetch).
 */

import { redactText } from "./redact.js";

export { redactText };

export const VERSION = "0.1.0";
export const SCHEMA = "alalvera.conversation.v1";

const DEFAULT_BASE_URL = "https://api.alalvera.net";
const ROLES = ["customer", "bot", "human_agent"];
// The API refuses bodies over 1 MiB with a 413; checking first saves the call.
const MAX_BODY_BYTES = 1024 * 1024;
// A few requests at once, so one slow answer does not hold up the rest.
const MAX_IN_FLIGHT = 4;
// A broken Retry-After header must not park a conversation for hours.
const MAX_RETRY_AFTER_MS = 10 * 60 * 1000;
// Without an onError handler, the same kind of problem is printed at most once
// a minute: a network outage must not flood the bot's logs.
const WARN_EVERY_MS = 60 * 1000;

/**
 * @typedef {import("./index.js").AlalveraOptions} AlalveraOptions
 * @typedef {import("./index.js").ConversationInput} ConversationInput
 * @typedef {import("./index.js").SentMessage} SentMessage
 * @typedef {import("./index.js").TestResult} TestResult
 * @typedef {import("./index.js").Role} Role
 * @typedef {"default" | false | ((text: string, message: SentMessage) => string)} RedactMode
 * @typedef {{ body: string, externalId: string, attempts: number, notBefore: number }} Item
 * @typedef {{ kind: "response", status: number, error: string | null, message: string | null, retryAfterMs: number | null }
 *   | { kind: "network_error" | "timeout", status: 0, error: string, message: string, retryAfterMs: null }} Outcome
 */

/** One problem the SDK reports through `onError`; never thrown. */
export class AlalveraError extends Error {
  /**
   * @param {string} code
   * @param {string} message
   * @param {{ status?: number | null, externalId?: string | null, attempts?: number }} [details]
   */
  constructor(code, message, details = {}) {
    super(message);
    this.name = "AlalveraError";
    /** @type {string} */
    this.code = code;
    /** @type {number | null} */
    this.status = details.status ?? null;
    /** @type {string | null} */
    this.externalId = details.externalId ?? null;
    /** @type {number} */
    this.attempts = details.attempts ?? 0;
  }
}

/**
 * @param {unknown} value
 * @returns {value is Record<string, unknown>}
 */
function isRecord(value) {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Reads an environment variable where one exists. Deno without --allow-env
 * throws on access, and edge runtimes have no `process` at all.
 *
 * @param {string} name
 * @returns {string | undefined}
 */
function readEnv(name) {
  try {
    const value = /** @type {any} */ (globalThis).process?.env?.[name];
    return typeof value === "string" ? value : undefined;
  } catch {
    return undefined;
  }
}

/**
 * @param {unknown} value
 * @param {number} fallback
 * @returns {number}
 */
function positiveNumber(value, fallback) {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : fallback;
}

/**
 * @param {unknown} value
 * @returns {string | null}
 */
function toId(value) {
  if (typeof value === "string" && value.trim().length > 0) return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return null;
}

/**
 * A Date, an ISO 8601 string or epoch milliseconds, as UTC ISO 8601.
 *
 * @param {unknown} value
 * @returns {string | null}
 */
function toIso(value) {
  let time = Number.NaN;
  if (value instanceof Date) time = value.getTime();
  else if (typeof value === "string") time = Date.parse(value);
  else if (typeof value === "number") time = value;
  if (!Number.isFinite(time)) return null;
  const date = new Date(time);
  return Number.isNaN(date.getTime()) ? null : date.toISOString();
}

/**
 * @param {unknown} error
 * @returns {string}
 */
function describe(error) {
  if (error instanceof Error) {
    const cause = /** @type {{ cause?: unknown }} */ (error).cause;
    return cause instanceof Error ? `${error.message} (${cause.message})` : error.message;
  }
  return String(error);
}

/**
 * Retry-After is seconds; an HTTP date is read too.
 *
 * @param {string | null} header
 * @returns {number | null}
 */
function retryAfterMs(header) {
  if (header === null || header.trim() === "") return null;
  const seconds = Number(header);
  const ms = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(header) - Date.now();
  if (!Number.isFinite(ms)) return null;
  return Math.min(Math.max(ms, 0), MAX_RETRY_AFTER_MS);
}

/**
 * @param {unknown} timer
 */
function unref(timer) {
  // Node only: a pending retry must never keep the bot's process alive.
  const handle = /** @type {{ unref?: () => void } | null} */ (typeof timer === "object" ? timer : null);
  handle?.unref?.();
}

/**
 * @typedef {{ ok: true, body: string | null, externalId: string }
 *   | { ok: false, code: string, message: string, externalId: string | null }} Built
 */

/**
 * Validates the developer's conversation and turns it into the exact request
 * body of the API contract. Nothing but these fields is ever sent.
 *
 * @param {unknown} input
 * @param {string} platform
 * @param {RedactMode} redact
 * @param {boolean} test
 * @returns {Built}
 */
function buildBody(input, platform, redact, test) {
  if (!isRecord(input)) {
    return { ok: false, code: "invalid_conversation", message: "sendConversation needs an object { externalId, endedAt, messages }", externalId: null };
  }
  const externalId = toId(input.externalId);
  if (externalId === null) {
    return { ok: false, code: "invalid_conversation", message: "externalId is missing (a non-empty string or a number)", externalId: null };
  }
  /** @param {string} message @returns {Built} */
  const invalid = (message) => ({ ok: false, code: "invalid_conversation", message: `conversation ${externalId}: ${message}`, externalId });

  // Calling sendConversation means the conversation is finished, so a missing
  // end time is "now": the API skips conversations without one.
  const endedAt = input.endedAt === undefined || input.endedAt === null ? new Date().toISOString() : toIso(input.endedAt);
  if (endedAt === null) return invalid("endedAt is not a date");
  if (!Array.isArray(input.messages)) return invalid("messages must be an array");
  // Nothing was said, so there is nothing to audit; not an error.
  if (input.messages.length === 0) return { ok: true, body: null, externalId };

  let totalText = 0;
  for (const raw of input.messages) totalText += isRecord(raw) && typeof raw.text === "string" ? raw.text.length : 0;
  if (totalText > MAX_BODY_BYTES) {
    return { ok: false, code: "too_large", message: `conversation ${externalId} is over the API's 1 MB limit; not sent`, externalId };
  }

  /** @type {SentMessage[]} */
  const messages = [];
  const seen = new Set();
  for (const [index, raw] of input.messages.entries()) {
    if (!isRecord(raw)) return invalid(`messages[${index}] is not an object`);
    const id = raw.id === undefined || raw.id === null ? `m${index + 1}` : toId(raw.id);
    if (id === null) return invalid(`messages[${index}].id must be a non-empty string or a number`);
    if (seen.has(id)) return invalid(`message id ${id} appears twice`);
    seen.add(id);
    if (typeof raw.role !== "string" || !ROLES.includes(raw.role)) {
      return invalid(`messages[${index}].role must be "customer", "bot" or "human_agent" (map "user" to "customer" and "assistant" to "bot")`);
    }
    if (typeof raw.text !== "string") return invalid(`messages[${index}].text must be a string`);
    const sentAt = raw.sentAt === undefined || raw.sentAt === null ? endedAt : toIso(raw.sentAt);
    if (sentAt === null) return invalid(`messages[${index}].sentAt is not a date`);
    messages.push({ id, role: /** @type {Role} */ (raw.role), text: raw.text, sentAt });
  }

  for (const message of messages) {
    let text;
    try {
      text = redact === false ? message.text : redact === "default" ? redactText(message.text) : redact(message.text, { ...message });
    } catch (error) {
      // Sending the unredacted text instead would break the developer's own
      // privacy rule, so the conversation is dropped.
      return { ok: false, code: "redact_failed", message: `conversation ${externalId}: the redact function threw (${describe(error)}); not sent`, externalId };
    }
    if (typeof text !== "string") {
      return { ok: false, code: "redact_failed", message: `conversation ${externalId}: the redact function did not return a string; not sent`, externalId };
    }
    message.text = text;
  }

  /** @type {Record<string, unknown>} */
  const body = {
    schema: SCHEMA,
    platform,
    external_id: externalId,
    ended_at: endedAt,
    messages: messages.map((message) => ({ id: message.id, role: message.role, text: message.text, sent_at: message.sentAt })),
  };
  if (test) body.test = true;
  const json = JSON.stringify(body);
  if (new TextEncoder().encode(json).length > MAX_BODY_BYTES) {
    return { ok: false, code: "too_large", message: `conversation ${externalId} is over the API's 1 MB limit; not sent`, externalId };
  }
  return { ok: true, body: json, externalId };
}

/**
 * Records one conversation as it happens; `end()` sends it. Ids and times are
 * filled in, so the bot's code only says who said what.
 */
export class ConversationRecorder {
  /**
   * @param {Alalvera} client
   * @param {unknown} externalId
   */
  constructor(client, externalId) {
    /** @private */
    this._client = client;
    /** @private */
    this._externalId = externalId;
    /** @private @type {{ id: string, role: Role, text: string, sentAt: string }[]} */
    this._messages = [];
    /** @private */
    this._ended = false;
  }

  /** @param {string} text */
  customer(text) {
    return this._add("customer", text);
  }

  /** @param {string} text */
  bot(text) {
    return this._add("bot", text);
  }

  /** @param {string} text */
  humanAgent(text) {
    return this._add("human_agent", text);
  }

  /**
   * The conversation is finished: send it in the background. Returns at once;
   * calling it again does nothing.
   */
  end() {
    try {
      if (this._ended) return;
      this._ended = true;
      if (this._messages.length === 0) return;
      this._client.sendConversation({ externalId: /** @type {string} */ (this._externalId), endedAt: new Date(), messages: this._messages });
    } catch {
      // Never reaches the bot.
    }
  }

  /**
   * @private
   * @param {Role} role
   * @param {unknown} text
   * @returns {this}
   */
  _add(role, text) {
    try {
      const id = toId(this._externalId) ?? "(no id)";
      if (this._ended) {
        this._client._report(new AlalveraError("invalid_conversation", `conversation ${id}: a message was added after end(); ignored`, { externalId: id }));
      } else if (typeof text !== "string") {
        this._client._report(new AlalveraError("invalid_conversation", `conversation ${id}: a ${role} message is not a string; ignored`, { externalId: id }));
      } else {
        this._messages.push({ id: `m${this._messages.length + 1}`, role, text, sentAt: new Date().toISOString() });
      }
    } catch {
      // Never reaches the bot.
    }
    return this;
  }
}

/** The client. Create one per process and share it. */
export class Alalvera {
  /** @param {AlalveraOptions} [options] */
  constructor(options = {}) {
    const opts = isRecord(options) ? options : {};
    /** @private @type {((error: AlalveraError) => void) | null} */
    this._onError = typeof opts.onError === "function" ? /** @type {(error: AlalveraError) => void} */ (opts.onError) : null;
    /** @private @type {Map<string, number>} */
    this._lastWarned = new Map();
    /** @private @type {Item[]} */
    this._queue = [];
    /** @private */
    this._inFlight = 0;
    /** @private */
    this._pausedUntil = 0;
    /** @private @type {unknown} */
    this._timer = null;
    /** @private */
    this._timerAt = 0;
    /** @private @type {Set<(drained: boolean) => void>} */
    this._waiters = new Set();
    /** @private @type {{ code: string, status: number, message: string } | null} */
    this._stopped = null;
    /** @private */
    this._disabledReported = false;

    /** @private */
    this._apiKey = (typeof opts.apiKey === "string" ? opts.apiKey : readEnv("ALALVERA_API_KEY") ?? "").trim();
    const rawBase = typeof opts.baseUrl === "string" && opts.baseUrl.trim() !== "" ? opts.baseUrl : readEnv("ALALVERA_API_URL") || DEFAULT_BASE_URL;
    const baseUrl = rawBase.trim().replace(/\/+$/, "");
    /** @private */
    this._url = `${baseUrl}/v1/conversations`;
    /** @private */
    this._platform = typeof opts.platform === "string" && opts.platform.trim() !== "" ? opts.platform : "sdk";
    /** @private @type {RedactMode} */
    this._redact = opts.redact === false || typeof opts.redact === "function" ? /** @type {RedactMode} */ (opts.redact) : "default";
    /** @private */
    this._maxQueue = Math.floor(positiveNumber(opts.maxQueue, 1000));
    /** @private */
    this._maxAttempts = Math.floor(positiveNumber(opts.maxAttempts, 6));
    /** @private */
    this._timeoutMs = positiveNumber(opts.timeoutMs, 10_000);
    /** @private */
    this._retryBaseMs = positiveNumber(opts.retryBaseMs, 1000);
    /** @private */
    this._retryMaxMs = positiveNumber(opts.retryMaxMs, 60_000);
    /** @private @type {typeof fetch | null} */
    this._fetch = typeof opts.fetch === "function" ? /** @type {typeof fetch} */ (opts.fetch) : null;

    const envDisabled = /^(1|true|yes)$/i.test((readEnv("ALALVERA_DISABLED") ?? "").trim());
    /** @private @type {string | null} */
    this._disabledReason =
      opts.disabled === true
        ? "Alalvera is disabled (disabled: true); conversations are not sent"
        : opts.disabled === undefined && envDisabled
          ? "Alalvera is disabled (ALALVERA_DISABLED is set); conversations are not sent"
          : this._apiKey === ""
            ? "Alalvera is disabled: no API key (set ALALVERA_API_KEY); conversations are not sent"
            : !/^https?:\/\/[^/\s]+/i.test(baseUrl)
              ? `Alalvera is disabled: baseUrl "${baseUrl}" is not an http(s) URL`
              : this._fetch === null && typeof globalThis.fetch !== "function"
                ? "Alalvera is disabled: this runtime has no fetch (pass the fetch option)"
                : null;
  }

  /**
   * Queues one finished conversation and returns at once; it is sent in the
   * background. Never throws: a malformed conversation is reported through
   * onError and dropped.
   *
   * @param {ConversationInput} conversation
   * @returns {void}
   */
  sendConversation(conversation) {
    try {
      if (!this._usable()) return;
      const built = buildBody(conversation, this._platform, this._redact, false);
      if (!built.ok) {
        this._report(new AlalveraError(built.code, built.message, { externalId: built.externalId }));
        return;
      }
      if (built.body === null) return;
      if (this._held() >= this._maxQueue) {
        this._report(
          new AlalveraError("queue_full", `queue is full (${this._maxQueue} conversations waiting); conversation ${built.externalId} dropped`, {
            externalId: built.externalId,
          }),
        );
        return;
      }
      this._queue.push({ body: built.body, externalId: built.externalId, attempts: 0, notBefore: 0 });
      this._schedule(0);
    } catch (error) {
      this._report(new AlalveraError("internal_error", `sendConversation failed inside the SDK: ${describe(error)}`));
    }
  }

  /**
   * A recorder for one conversation: `.customer(text)`, `.bot(text)`,
   * `.humanAgent(text)`, then `.end()` when it is finished.
   *
   * @param {string | number} externalId
   * @returns {ConversationRecorder}
   */
  conversation(externalId) {
    return new ConversationRecorder(this, externalId);
  }

  /**
   * Resolves `true` once everything queued has been delivered or given up, or
   * `false` when the timeout passes first. For serverless functions, scripts
   * and shutdown. Never rejects.
   *
   * @param {number} [timeoutMs]
   * @returns {Promise<boolean>}
   */
  flush(timeoutMs = 5000) {
    try {
      if (this._held() === 0) return Promise.resolve(true);
      const ms = positiveNumber(timeoutMs, 5000);
      return new Promise((resolve) => {
        /** @type {(drained: boolean) => void} */
        const waiter = (drained) => {
          clearTimeout(timer);
          this._waiters.delete(waiter);
          resolve(drained);
        };
        // Kept referenced on purpose: the caller is waiting for this, so the
        // process must not exit before it settles.
        const timer = setTimeout(() => waiter(false), ms);
        this._waiters.add(waiter);
      });
    } catch {
      return Promise.resolve(false);
    }
  }

  /**
   * Flushes, then stops the client: later calls do nothing.
   *
   * @param {number} [timeoutMs]
   * @returns {Promise<boolean>}
   */
  async close(timeoutMs = 5000) {
    let drained = false;
    try {
      drained = await this.flush(timeoutMs);
    } catch {
      // flush never rejects; this only guards against the impossible.
    }
    try {
      this._stopped ??= { code: "closed", status: 0, message: "the client was closed" };
      this._dropQueue();
      if (this._timer !== null) clearTimeout(/** @type {any} */ (this._timer));
      this._timer = null;
    } catch {
      // Never reaches the caller.
    }
    return drained;
  }

  /**
   * Sends a tiny test conversation (`"test": true`: checked by the API, never
   * stored, audited or counted) and resolves with the answer. The one call
   * meant to be awaited. Never rejects.
   *
   * @returns {Promise<TestResult>}
   */
  async test() {
    try {
      if (this._disabledReason !== null) {
        this._reportDisabledOnce();
        return { ok: false, status: 0, error: "disabled", message: this._disabledReason };
      }
      if (this._stopped !== null) {
        return { ok: false, status: this._stopped.status, error: this._stopped.code, message: this._stopped.message };
      }
      const now = Date.now();
      const built = buildBody(
        {
          externalId: "alalvera-sdk-test",
          endedAt: now,
          messages: [
            { id: "m1", role: "customer", text: "Connection test.", sentAt: now - 1000 },
            { id: "m2", role: "bot", text: "Connection test from the Alalvera SDK.", sentAt: now },
          ],
        },
        this._platform,
        false,
        true,
      );
      if (!built.ok || built.body === null) return { ok: false, status: 0, error: "internal_error", message: "could not build the test conversation" };
      const outcome = await this._post(built.body);
      if (outcome.kind !== "response") return { ok: false, status: 0, error: outcome.error, message: outcome.message };
      if (outcome.status === 401) this._stop(outcome, null);
      if (outcome.status >= 200 && outcome.status < 300) return { ok: true, status: outcome.status };
      return {
        ok: false,
        status: outcome.status,
        error: outcome.error ?? `http_${outcome.status}`,
        message: outcome.message ?? `the API answered ${outcome.status}`,
      };
    } catch (error) {
      return { ok: false, status: 0, error: "internal_error", message: describe(error) };
    }
  }

  /**
   * Reports one problem. An onError handler that throws is ignored: it must
   * not take the bot down with it.
   *
   * @param {AlalveraError} error
   * @returns {void}
   */
  _report(error) {
    try {
      if (this._onError !== null) {
        this._onError(error);
        return;
      }
      const now = Date.now();
      const last = this._lastWarned.get(error.code);
      if (last !== undefined && now - last < WARN_EVERY_MS) return;
      this._lastWarned.set(error.code, now);
      console.warn(`[alalvera] ${error.message}`);
    } catch {
      // Ignored on purpose.
    }
  }

  /** @private */
  _reportDisabledOnce() {
    if (this._disabledReported || this._disabledReason === null) return;
    this._disabledReported = true;
    this._report(new AlalveraError("disabled", this._disabledReason));
  }

  /** @private @returns {boolean} */
  _usable() {
    if (this._disabledReason !== null) {
      this._reportDisabledOnce();
      return false;
    }
    return this._stopped === null;
  }

  /** @private @returns {number} */
  _held() {
    return this._queue.length + this._inFlight;
  }

  /**
   * Runs the sender after `delayMs`, keeping only the earliest wake-up.
   *
   * @private
   * @param {number} delayMs
   */
  _schedule(delayMs) {
    const at = Date.now() + delayMs;
    if (this._timer !== null && this._timerAt <= at) return;
    if (this._timer !== null) clearTimeout(/** @type {any} */ (this._timer));
    this._timerAt = at;
    // A timer even for "now", so the caller's own code (sending the bot's
    // reply) runs before any of ours.
    this._timer = setTimeout(() => {
      this._timer = null;
      this._pump();
    }, delayMs);
    unref(this._timer);
  }

  /** @private */
  _pump() {
    try {
      if (this._stopped === null) {
        const now = Date.now();
        while (this._inFlight < MAX_IN_FLIGHT && now >= this._pausedUntil) {
          const index = this._queue.findIndex((item) => item.notBefore <= now);
          if (index === -1) break;
          const [item] = this._queue.splice(index, 1);
          if (item === undefined) break;
          this._inFlight += 1;
          void this._deliver(item);
        }
        this._scheduleNext();
      }
      // Also after a stop: requests still in flight end here, and a flush()
      // waiting on them must resolve.
      this._settleWaiters();
    } catch (error) {
      this._report(new AlalveraError("internal_error", `the sender failed inside the SDK: ${describe(error)}`));
    }
  }

  /** @private */
  _scheduleNext() {
    if (this._queue.length === 0 || this._inFlight >= MAX_IN_FLIGHT) return;
    let next = Number.POSITIVE_INFINITY;
    for (const item of this._queue) next = Math.min(next, item.notBefore);
    this._schedule(Math.max(0, Math.max(next, this._pausedUntil) - Date.now()));
  }

  /** @private */
  _settleWaiters() {
    if (this._held() !== 0) return;
    for (const waiter of [...this._waiters]) waiter(true);
  }

  /**
   * @private
   * @param {Item} item
   */
  async _deliver(item) {
    item.attempts += 1;
    /** @type {Outcome} */
    let outcome;
    try {
      outcome = await this._post(item.body);
    } catch (error) {
      outcome = { kind: "network_error", status: 0, error: "network_error", message: describe(error), retryAfterMs: null };
    }
    this._inFlight -= 1;
    try {
      this._handle(item, outcome);
    } catch (error) {
      this._report(new AlalveraError("internal_error", `the sender failed inside the SDK: ${describe(error)}`, { externalId: item.externalId }));
    }
    this._pump();
  }

  /**
   * What the contract (docs/api-v1.md) says the SDK does with each answer.
   *
   * @private
   * @param {Item} item
   * @param {Outcome} outcome
   */
  _handle(item, outcome) {
    // The client stopped while this was in flight: drop it quietly; the stop
    // was already reported.
    if (this._stopped !== null) return;
    const status = outcome.status;
    if (outcome.kind === "response" && status >= 200 && status < 300) return;
    if (status === 401) {
      this._stop(outcome, item.externalId);
      return;
    }
    const retriable = outcome.kind !== "response" || status === 408 || status === 429 || status >= 500;
    if (!retriable) {
      const code = outcome.error ?? `http_${status}`;
      const detail = outcome.message ?? `the API answered ${status}`;
      this._report(
        new AlalveraError(code, `conversation ${item.externalId} not delivered (${status} ${code}): ${detail}`, {
          status,
          externalId: item.externalId,
          attempts: item.attempts,
        }),
      );
      return;
    }
    if (item.attempts >= this._maxAttempts) {
      const code =
        outcome.kind !== "response" ? outcome.kind : status === 429 ? "rate_limited" : status === 408 ? "timeout" : "server_error";
      const detail = outcome.message ?? `the API answered ${status}`;
      this._report(
        new AlalveraError(code, `conversation ${item.externalId} not delivered after ${item.attempts} attempts (${code}): ${detail}`, {
          status: status === 0 ? null : status,
          externalId: item.externalId,
          attempts: item.attempts,
        }),
      );
      return;
    }
    let delay;
    if (status === 429 && outcome.retryAfterMs !== null) {
      delay = outcome.retryAfterMs;
      // The limit is per key, so every queued conversation waits, not just this one.
      this._pausedUntil = Math.max(this._pausedUntil, Date.now() + delay);
    } else {
      // Exponential backoff with "equal jitter": half fixed, half random, so
      // many clients that failed together do not retry together.
      const ceiling = Math.min(this._retryMaxMs, this._retryBaseMs * 2 ** (item.attempts - 1));
      delay = ceiling / 2 + Math.random() * (ceiling / 2);
    }
    item.notBefore = Date.now() + delay;
    this._queue.push(item);
  }

  /**
   * A 401 means the key is unknown, revoked or malformed: no later request can
   * succeed, so the client stops for good and says so once.
   *
   * @private
   * @param {Outcome} outcome
   * @param {string | null} externalId
   */
  _stop(outcome, externalId) {
    if (this._stopped !== null) return;
    const code = outcome.error ?? "invalid_api_key";
    const dropped = this._queue.length + (externalId === null ? 0 : 1);
    this._stopped = { code, status: 401, message: outcome.message ?? "the API key was refused" };
    this._dropQueue();
    this._report(
      new AlalveraError(
        code,
        `the API key was refused (401 ${code}); no more conversations are sent by this client` +
          (dropped > 0 ? ` (${dropped} dropped)` : "") +
          ". Check ALALVERA_API_KEY.",
        { status: 401, externalId },
      ),
    );
  }

  /** @private */
  _dropQueue() {
    this._queue.length = 0;
    this._settleWaiters();
  }

  /**
   * One POST; never rejects. The timeout covers the whole exchange, body
   * included, because a server that sends headers and then hangs must not
   * hold a slot forever.
   *
   * @private
   * @param {string} body
   * @returns {Promise<Outcome>}
   */
  async _post(body) {
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    /** @type {unknown} */
    let timer = null;
    /** @type {Promise<Outcome>} */
    const timeout = new Promise((resolve) => {
      timer = setTimeout(() => {
        try {
          controller?.abort();
        } catch {
          // An abort that throws changes nothing: the timeout answer wins.
        }
        resolve({ kind: "timeout", status: 0, error: "timeout", message: `no answer within ${this._timeoutMs} ms`, retryAfterMs: null });
      }, this._timeoutMs);
      unref(timer);
    });
    /** @type {Promise<Outcome>} */
    const exchange = (async () => {
      try {
        const fetchImpl = this._fetch ?? globalThis.fetch;
        const response = await fetchImpl(this._url, {
          method: "POST",
          headers: {
            authorization: `Bearer ${this._apiKey}`,
            "content-type": "application/json",
            "user-agent": `alalvera-js/${VERSION}`,
          },
          body,
          // A redirect is reported, never followed with the key attached.
          redirect: "manual",
          signal: controller?.signal ?? null,
        });
        const text = await response.text().catch(() => "");
        let error = null;
        let message = null;
        try {
          const parsed = JSON.parse(text);
          if (isRecord(parsed)) {
            if (typeof parsed.error === "string") error = parsed.error;
            if (typeof parsed.message === "string") message = parsed.message;
          }
        } catch {
          // Not JSON (a proxy's error page): the status says enough.
        }
        return { kind: "response", status: response.status, error, message, retryAfterMs: retryAfterMs(response.headers.get("retry-after")) };
      } catch (error) {
        return { kind: "network_error", status: 0, error: "network_error", message: describe(error), retryAfterMs: null };
      }
    })();
    try {
      return await Promise.race([exchange, timeout]);
    } finally {
      clearTimeout(/** @type {any} */ (timer));
    }
  }
}
