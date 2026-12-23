"""Work out who owes whom after a trip."""

from .split import split_equally


def balances(expenses):
    """expenses: [(payer, paise, [people])]. Positive means the person should get money back."""
    out = {}
    for payer, total, people in expenses:
        out[payer] = out.get(payer, 0) + total
        for person, part in split_equally(total, people).items():
            out[person] = out.get(person, 0) - part
    return out


def settle_up(expenses):
    """Return [(from, to, paise)] payments that clear every balance."""
    left = balances(expenses)
    payments = []
    while any(left.values()):
        debtor = min(left, key=left.get)
        creditor = max(left, key=left.get)
        amount = min(-left[debtor], left[creditor])
        if amount <= 0:
            raise ValueError("balances do not add up to zero")
        payments.append((debtor, creditor, amount))
        left[debtor] += amount
        left[creditor] -= amount
    return payments
