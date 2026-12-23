"""Divide a bill between people."""


def split_equally(total, people):
    """Return {person: paise}. Everyone pays the same."""
    return split_by_shares(total, {p: 1 for p in people})


def split_by_shares(total, shares):
    """Return {person: paise}, in proportion to each person's shares."""
    if not shares:
        raise ValueError("at least one person is needed")
    if any(s < 0 for s in shares.values()) or sum(shares.values()) == 0:
        raise ValueError("shares must be positive")
    whole = sum(shares.values())
    return {p: round(total * s / whole) for p, s in shares.items()}
