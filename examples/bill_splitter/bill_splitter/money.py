"""Amounts are whole paise (1 rupee = 100 paise), so there are no fractions to lose."""


def to_paise(rupees):
    return round(float(rupees) * 100)


def format_rupees(paise):
    sign = "-" if paise < 0 else ""
    return f"{sign}₹{abs(paise) // 100}.{abs(paise) % 100:02d}"
