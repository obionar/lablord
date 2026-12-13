from decimal import Decimal, InvalidOperation

MAX_CENTS = 2**63 - 1


def parse_cents(text):
    if not str(text).strip():
        raise ValueError("enter an amount (0 for none)")
    try:
        amount = Decimal(text)
        if not amount.is_finite() or amount < 0:
            raise ValueError("amount must be a finite non-negative number")
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("amount has more than two decimal places")
        cents = int(amount * 100)
        if cents > MAX_CENTS:
            raise ValueError("amount is too large")
        return cents
    except InvalidOperation:
        raise ValueError(f"invalid amount: {text!r}")


def format_cents(cents):
    return f"{cents // 100}.{cents % 100:02d}"
