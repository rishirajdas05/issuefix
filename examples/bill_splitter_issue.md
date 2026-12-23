settle_up crashes when a bill doesn't divide evenly

We split a ₹100 dinner between three of us and the app crashed:

    >>> settle_up([("asha", 10000, ["asha", "ravi", "meera"])])
    ValueError: balances do not add up to zero

It works fine when the bill is ₹90. Every paisa should be paid by someone, and nobody should pay much more than the others.
