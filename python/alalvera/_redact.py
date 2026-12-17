"""The default redaction: e-mail addresses, card numbers and phone numbers are
replaced before a message leaves the customer's server.

The audit reads the bot's numbers (prices, day counts, thresholds,
percentages), so anything that could be one of those is left alone. Only long
digit runs (9 or more digits) are touched, never a price, a count of days or a
short number.

The JavaScript SDK uses the same patterns, character for character, and both
suites run the same cases (sdk/testdata/redaction.json). Classes are spelled
out ([0-9], [A-Za-z]) because \\d and \\w mean different things in Python and
JavaScript.
"""

import re

# A link keeps its digits (product and variant ids), so links are cut out
# before digits are looked at; only e-mail addresses are removed inside them.
_URL = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)

# The look-behind makes every match start at the beginning of a run, which
# keeps a long text without spaces linear instead of quadratic.
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")

# A run of digit groups joined by one space, dot or dash, or by parentheses,
# optionally led by "+". A run never starts inside a word, a number, a price
# ("$49.99", "1,299") or an order reference ("#1042"), and never ends before a
# letter or "%".
_NUMBER_RUN = re.compile(
    r"(?<![A-Za-z0-9_$€£¥.,+#])\+?\(?[0-9]+(?:(?:[ .-]|[ .-]?\(|\)[ .-]?)[0-9]+)*\)?(?![A-Za-z0-9_%])"
)

# Two prices in a row ("19.99 29.99") look like a dotted phone number.
_DECIMAL_LIST = re.compile(r"(?:^| )[0-9]+\.[0-9]{1,2} [0-9]+\.[0-9]{1,2}(?: |$)")

_CARD_SHAPE = re.compile(r"^[0-9]+(?:[ -][0-9]+)*$")

_NOT_DIGITS = re.compile(r"[^0-9]+")


def _classify_number_run(match: "re.Match[str]") -> str:
    run = match.group(0)
    groups = [group for group in _NOT_DIGITS.split(run) if group]
    digits = sum(len(group) for group in groups)
    if digits < 9:
        return run
    # Cards are written as one block or as groups of 3 or more digits; a list
    # like "6 7 8 9 10 11 12 13" is not a card.
    if (
        13 <= digits <= 19
        and _CARD_SHAPE.match(run)
        and (len(groups) == 1 or all(len(group) >= 3 for group in groups))
    ):
        return "[card]"
    # Phone numbers have at most one single-digit group (a country or trunk
    # code); more than two means a list of small numbers, such as sizes.
    if sum(1 for group in groups if len(group) == 1) > 2:
        return run
    if _DECIMAL_LIST.search(run):
        return run
    return "[phone]"


def _redact_plain(text: str) -> str:
    return _NUMBER_RUN.sub(_classify_number_run, _EMAIL.sub("[email]", text))


def redact_text(text: str) -> str:
    """Replaces e-mail addresses with [email], card-like digit runs (13 to 19
    digits) with [card] and phone-like runs (9 or more digits) with [phone].
    Prices, percentages, day counts and other short numbers are kept."""
    if not isinstance(text, str) or not text:
        return text
    out = []
    last = 0
    for match in _URL.finditer(text):
        out.append(_redact_plain(text[last : match.start()]))
        out.append(_EMAIL.sub("[email]", match.group(0)))
        last = match.end()
    out.append(_redact_plain(text[last:]))
    return "".join(out)
