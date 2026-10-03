"""One verified Astra Ultrafast price definition; integer nanodollars/token."""
from datetime import date

PRICE_DATE = '2026-10-03'
PRICE_SOURCE = 'https://developers.openai.com/api/docs/pricing?latest-pricing=ultrafast'
LONG_CONTEXT = 272_000
MAX_OUTPUT = 128_000
# input, cached input, cache write, output. Verified current official table.
SHORT = (60_000, 6_000, 75_000, 300_000)
LONG = (120_000, 12_000, 150_000, 450_000)


def fresh():
    return 0 <= (date.today() - date.fromisoformat(PRICE_DATE)).days <= 30


def rates(input_tokens):
    selected = LONG if input_tokens > LONG_CONTEXT else SHORT
    return selected[2], selected[1], selected[3]


def confirmed_unsent(receipt):
    return (isinstance(receipt, dict) and receipt.get('outcome') == 'not_sent'
            and type(receipt.get('attempts')) is int and receipt['attempts'] == 0
            and receipt.get('confirmed_no_generation') is True
            and all(type(receipt.get(k)) is int and receipt[k] == 0
                    for k in ('input_tokens', 'cached_tokens', 'output_tokens', 'total_tokens')))


def receipt_cost(receipt):
    if confirmed_unsent(receipt):
        return 0
    if not isinstance(receipt, dict) or receipt.get('attempts', 1) != 1 or receipt.get('outcome') == 'unknown':
        return None
    values = [receipt.get(k) for k in ('input_tokens', 'cached_tokens', 'output_tokens')]
    if any(type(v) is not int or v < 0 for v in values):
        return None
    inputs, cached, outputs = values
    if cached > inputs:
        return None
    write_rate, read_rate, output_rate = rates(inputs)
    return (inputs - cached) * write_rate + cached * read_rate + outputs * output_rate


def maximum_rates():
    return LONG[2] / 1000, LONG[3] / 1000  # dollars per million
