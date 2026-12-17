/**
 * Alalvera SDK for JavaScript and TypeScript. Sends each finished chatbot
 * conversation to Alalvera for an independent audit. Never throws into your
 * code and never makes the bot wait.
 */

export declare const VERSION: string;
export declare const SCHEMA: "alalvera.conversation.v1";

/** Who wrote a message: the end customer, the AI bot, or a human support agent. */
export type Role = "customer" | "bot" | "human_agent";

/** A Date, an ISO 8601 string, or epoch milliseconds. */
export type DateInput = Date | string | number;

export interface MessageInput {
  /** Unique inside the conversation. Defaults to "m1", "m2", … by position. */
  id?: string | number;
  role: Role;
  text: string;
  /** When the message was sent. Defaults to the conversation's endedAt. */
  sentAt?: DateInput | null;
}

export interface ConversationInput {
  /**
   * Your id for the conversation. With `platform` it identifies it: sending
   * the same one again is stored and audited once.
   */
  externalId: string | number;
  /** When the conversation finished. Defaults to now. */
  endedAt?: DateInput | null;
  /** Every message in order. An empty list sends nothing. */
  messages: MessageInput[];
}

/** A message as it is sent, given to a custom `redact` function. */
export interface SentMessage {
  id: string;
  role: Role;
  text: string;
  /** UTC ISO 8601. */
  sentAt: string;
}

export interface AlalveraOptions {
  /** Defaults to the ALALVERA_API_KEY environment variable. Without a key every call does nothing. */
  apiKey?: string;
  /** Defaults to ALALVERA_API_URL, else https://api.alalvera.net. */
  baseUrl?: string;
  /** Names the bot when you run more than one. Default "sdk". */
  platform?: string;
  /**
   * "default" (the default) replaces e-mail addresses, card numbers and phone
   * numbers with [email], [card] and [phone]; prices, percentages and other
   * ordinary numbers are kept. `false` sends the text as is. A function
   * replaces the default; if it throws or returns a non-string the
   * conversation is dropped, never sent unredacted.
   */
  redact?: "default" | false | ((text: string, message: SentMessage) => string);
  /** Conversations held at most (waiting or being sent). When full, new ones are dropped and reported. Default 1000. */
  maxQueue?: number;
  /** Tries per conversation on network errors, timeouts, 429 and 5xx. Default 6. */
  maxAttempts?: number;
  /** Per request, body included. Default 10000. */
  timeoutMs?: number;
  /** First retry delay; doubles each try, with jitter. Default 1000. */
  retryBaseMs?: number;
  /** Longest retry delay. Default 60000. */
  retryMaxMs?: number;
  /**
   * Called once for every conversation that will not be delivered, once when
   * the client is disabled, and once when the key is refused. Without it, a
   * warning is printed (each kind at most once a minute). Must not throw;
   * if it does, the error is ignored.
   */
  onError?: (error: AlalveraError) => void;
  /** `true` turns every call into a no-op. Defaults to the ALALVERA_DISABLED environment variable ("1" or "true"). */
  disabled?: boolean;
  /** A fetch implementation, for runtimes without a global one. */
  fetch?: typeof fetch;
}

export declare class AlalveraError extends Error {
  readonly name: "AlalveraError";
  /**
   * Why: "disabled", "invalid_conversation", "redact_failed", "too_large",
   * "queue_full", "network_error", "timeout", "rate_limited", "server_error",
   * "invalid_api_key", "subscription_inactive", or another API error code.
   */
  readonly code: string;
  /** The HTTP status, when the API answered. */
  readonly status: number | null;
  readonly externalId: string | null;
  readonly attempts: number;
}

export interface TestResult {
  ok: boolean;
  /** HTTP status; 0 when there was no answer (network error, timeout, disabled). */
  status: number;
  /** An API error code ("invalid_api_key", "subscription_inactive", …), "network_error", "timeout" or "disabled". */
  error?: string;
  message?: string;
}

/** Records one conversation as it happens. Ids and times are filled in. */
export declare class ConversationRecorder {
  customer(text: string): this;
  bot(text: string): this;
  humanAgent(text: string): this;
  /** The conversation is finished: sends it in the background. Returns at once; a second call does nothing. */
  end(): void;
}

/** Create one per process and share it. */
export declare class Alalvera {
  constructor(options?: AlalveraOptions);
  /** Queues one finished conversation and returns at once. Never throws. */
  sendConversation(conversation: ConversationInput): void;
  /** A recorder: `.customer(text)`, `.bot(text)`, `.humanAgent(text)`, then `.end()`. */
  conversation(externalId: string | number): ConversationRecorder;
  /** Resolves true once everything queued is delivered or given up, false at the timeout (default 5000 ms). Never rejects. */
  flush(timeoutMs?: number): Promise<boolean>;
  /** Flushes, then stops the client: later calls do nothing. Never rejects. */
  close(timeoutMs?: number): Promise<boolean>;
  /** Sends a test conversation (checked, never stored or counted) and resolves with the answer. Never rejects. */
  test(): Promise<TestResult>;
}

/** The default redaction, for use in your own `redact` function. */
export declare function redactText(text: string): string;
