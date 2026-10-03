"""Per-run conservative token-cost ledger; values are integer nanodollars.

This is a local request budget, not an OpenAI account billing limit. Cache misses
are priced as writes so unknown cache-write details cannot undercount spending.
"""
from datetime import date
from decimal import Decimal, InvalidOperation
from transport import Failure
from pricing import PRICE_DATE, PRICE_SOURCE, LONG_CONTEXT, MAX_OUTPUT, rates, receipt_cost, fresh

NANO = 1_000_000_000


def amount(value):
    try:
        if isinstance(value, bool):
            raise ValueError()
        number = Decimal(str(value))
        if not number.is_finite() or number <= 0 or number.as_tuple().exponent < -2:
            raise ValueError()
        return int(number * NANO)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise Failure("Budget must be a positive dollar amount with at most two decimal places") from None


def dollars(value):
    return format(Decimal(value) / NANO, '.9f')


def new_ledger(state):
    costs = [receipt_cost(r) for r in state.get('receipts', [])]
    complete = len(costs) == state.get('turns', 0) and all(c is not None for c in costs)
    return {'limit_nano': None, 'unlimited': False, 'spent_nano': sum(c or 0 for c in costs),
            'reserved_nano': 0, 'complete': complete, 'history': [], 'price_date': PRICE_DATE}


def validated_ledger(state):
    """Recheck historical receipts; a persisted completeness flag is not evidence.

    Migration never releases reservations or lowers already charged spending.
    Unknown old retries remain unknown even if an older helper marked them paid.
    """
    derived = new_ledger(state)
    ledger = state.setdefault('budget', derived)
    ledger['complete'] = bool(ledger.get('complete') and derived['complete'])
    ledger['spent_nano'] = max(ledger['spent_nano'], derived['spent_nano'])
    return ledger


def configure(state, budget_usd=None, unlimited=False):
    if type(unlimited) is not bool or (unlimited and budget_usd is not None):
        raise Failure("Choose a dollar budget or explicit unlimited, not both")
    limit = None if unlimited else amount(budget_usd)
    ledger = validated_ledger(state)
    if not unlimited and not ledger['complete']:
        raise Failure("Prior spending is unknown; a finite total cap cannot be established for this run")
    if limit is not None and limit < ledger['spent_nano'] + ledger['reserved_nano']:
        raise Failure("New total budget is below already accounted spending")
    ledger.update(limit_nano=limit, unlimited=unlimited)
    ledger['history'].append({'limit_usd': None if unlimited else dollars(limit), 'unlimited': unlimited})


def prepare(state, payload, client):
    ledger = validated_ledger(state)
    if ledger.get('guard_error'):
        raise Failure(ledger['guard_error'])
    if ledger['unlimited']:
        ledger['current_reservation_nano'] = 0
        return dict(payload)
    if ledger['limit_nano'] is None:
        raise Failure("Budget required: ask the human once for this run's dollar cap or explicit no cap")
    if not ledger['complete'] or ledger['reserved_nano']:
        raise Failure("Unresolved spending prevents another budgeted request")
    if not fresh():
        raise Failure("Refresh the official Ultrafast price table before budgeted requests")
    count = client.count_input_tokens(payload)
    if type(count) is not int or count < 0:
        raise Failure("Invalid input token count; no generation was sent")
    input_rate, _, output_rate = rates(count)
    input_cost = count * input_rate
    remaining = ledger['limit_nano'] - ledger['spent_nano']
    output_limit = min(MAX_OUTPUT, (remaining - input_cost) // output_rate)
    if output_limit < 16:
        raise Failure("Budget reached: next input and output will not fit; raise the total cap to continue")
    ledger['reserved_nano'] = input_cost + output_limit * output_rate
    ledger['current_reservation_nano'] = ledger['reserved_nano']
    ledger['reservation'] = {'input_tokens': count, 'max_output_tokens': output_limit,
                             'price_date': PRICE_DATE}
    return dict(payload, max_output_tokens=output_limit)


def settle(state, receipt):
    ledger = state['budget']
    current_reservation = ledger.pop('current_reservation_nano', 0)
    cost = receipt_cost(receipt) if isinstance(receipt, dict) else None
    if cost is None:
        # Keep the entire reservation unavailable if the provider omitted usage.
        ledger['complete'] = False
        return
    ledger['spent_nano'] += cost
    ledger['reserved_nano'] -= current_reservation
    if current_reservation and cost > current_reservation:
        ledger['guard_error'] = 'Provider usage exceeded the funded reservation; reconcile counts/prices before continuing'
    if current_reservation:
        ledger.pop('reservation', None)


def public(state):
    ledger = state.get('budget')
    if not ledger:
        return {'required': True}
    ledger = validated_ledger(state)
    limit = ledger['limit_nano']
    return {'limit_usd': None if limit is None else dollars(limit),
            'unlimited': ledger['unlimited'],
            'estimated_spend_upper_usd': dollars(ledger['spent_nano']),
            'reserved_usd': dollars(ledger['reserved_nano']),
            'remaining_usd': None if limit is None else dollars(max(0, limit - ledger['spent_nano'] - ledger['reserved_nano'])),
            'complete_accounting': ledger['complete'], 'guard_error': ledger.get('guard_error'), 'price_date': PRICE_DATE,
            'price_source': PRICE_SOURCE, 'scope': 'this coding run; token charges only'}
