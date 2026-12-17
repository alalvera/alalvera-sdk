// @ts-check
/**
 * The default redaction: e-mail addresses, card numbers and phone numbers are
 * replaced before a message leaves the customer's server.
 *
 * The audit reads the bot's numbers (prices, day counts, thresholds,
 * percentages), so anything that could be one of those is left alone. Only
 * long digit runs (9 or more digits) are touched, never a price, a count of
 * days or a short number.
 *
 * The Python SDK uses the same patterns, character for character, and both
 * suites run the same cases (sdk/testdata/redaction.json). Classes are spelled
 * out ([0-9], [A-Za-z]) because \d and \w mean different things in JavaScript
 * and Python.
 */

// A link keeps its digits (product and variant ids), so links are cut out
// before digits are looked at; only e-mail addresses are removed inside them.
const URL_PATTERN = /https?:\/\/[^\s<>"']+/gi;

// The look-behind makes every match start at the beginning of a run, which
// keeps a long text without spaces linear instead of quadratic.
const EMAIL_PATTERN = /(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/g;

// A run of digit groups joined by one space, dot or dash, or by parentheses,
// optionally led by "+". A run never starts inside a word, a number, a price
// ("$49.99", "1,299") or an order reference ("#1042"), and never ends before
// a letter or "%".
const NUMBER_RUN_PATTERN =
  /(?<![A-Za-z0-9_$€£¥.,+#])\+?\(?[0-9]+(?:(?:[ .-]|[ .-]?\(|\)[ .-]?)[0-9]+)*\)?(?![A-Za-z0-9_%])/g;

// Two prices in a row ("19.99 29.99") look like a dotted phone number.
const DECIMAL_LIST_PATTERN = /(?:^| )[0-9]+\.[0-9]{1,2} [0-9]+\.[0-9]{1,2}(?: |$)/;

const CARD_SHAPE_PATTERN = /^[0-9]+(?:[ -][0-9]+)*$/;

/**
 * @param {string} run
 * @returns {string}
 */
function classifyNumberRun(run) {
  const groups = run.split(/[^0-9]+/).filter((group) => group.length > 0);
  const digits = groups.join("").length;
  if (digits < 9) return run;
  // Cards are written as one block or as groups of 3 or more digits; a list
  // like "6 7 8 9 10 11 12 13" is not a card.
  if (
    digits >= 13 &&
    digits <= 19 &&
    CARD_SHAPE_PATTERN.test(run) &&
    (groups.length === 1 || groups.every((group) => group.length >= 3))
  ) {
    return "[card]";
  }
  // Phone numbers have at most one single-digit group (a country or trunk
  // code); more than two means a list of small numbers, such as sizes.
  if (groups.filter((group) => group.length === 1).length > 2) return run;
  if (DECIMAL_LIST_PATTERN.test(run)) return run;
  return "[phone]";
}

/**
 * @param {string} text
 * @returns {string}
 */
function redactPlain(text) {
  return text.replace(EMAIL_PATTERN, "[email]").replace(NUMBER_RUN_PATTERN, classifyNumberRun);
}

/**
 * Replaces e-mail addresses with [email], card-like digit runs (13 to 19
 * digits) with [card] and phone-like runs (9 or more digits) with [phone].
 * Prices, percentages, day counts and other short numbers are kept.
 *
 * @param {string} text
 * @returns {string}
 */
export function redactText(text) {
  if (typeof text !== "string" || text.length === 0) return text;
  let out = "";
  let last = 0;
  for (const match of text.matchAll(URL_PATTERN)) {
    const start = match.index ?? 0;
    out += redactPlain(text.slice(last, start));
    out += match[0].replace(EMAIL_PATTERN, "[email]");
    last = start + match[0].length;
  }
  return out + redactPlain(text.slice(last));
}
