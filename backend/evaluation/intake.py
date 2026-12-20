"""What the model is told about an incident: a neutral title and a symptom-only description.

Nothing here names a scenario, a service's fault, a cause or a remedy, and the harness never sends a
scenario id, a manifest title or a scenario description. The four new development texts are the intake
wording agreed in the scenario design; the six for the existing scenarios are written in the same style.
A human reviews every text for any diagnosis, hint or elimination of a candidate before a run is
collected (docs/scenario-design.md section 5). Held-back intake lives outside the repo and is not here.
"""

INTAKE: dict[str, tuple[str, str]] = {
    "checkout-500s": (
        "Customers getting errors when they place an order",
        "Support has had several reports of orders failing at checkout in the last few minutes.",
    ),
    "payments-timeout": (
        "Card payments slow and some failing",
        "Card payments are taking much longer than usual and a share of them fail. It started a short while ago.",
    ),
    "inventory-oom": (
        "Stock reservations failing on and off",
        "Some orders fail at the stock reservation step. It comes and goes and is getting more frequent.",
    ),
    "checkout-slow-carrier": (
        "Checkout is much slower than usual",
        "Customers say the checkout page takes far longer to respond. Orders mostly still go through.",
    ),
    "payments-bad-credentials": (
        "Almost every card payment is declined",
        "Nearly every card payment attempt is failing right now, and retrying does not help.",
    ),
    "inventory-db-lock": (
        "Stock reservations timing out",
        "Reserving stock at checkout is timing out for a large share of orders.",
    ),
    "sx-n02": (
        "Intermittent order failures since early afternoon",
        "A share of customers report that placing an order fails and works on retry. Support first noticed it "
        "around 13:00. No one has reported a full outage.",
    ),
    "sx-n04": (
        "Some card payments failing, others succeeding",
        "Finance sees a mix of successful and declined card payments in the last few hours. Customers who retry "
        "sometimes succeed. Nothing was announced as changed.",
    ),
    "sx-n07": (
        "Stock reservations slower than usual this morning",
        "Warehouse staff say reserving stock at checkout takes noticeably longer since early morning. Orders "
        "still complete.",
    ),
    "sx-n09": (
        "Checkout feels slow and flaky for many customers",
        "Customers report that checkout is slow and sometimes errors out. Reports started in the late afternoon.",
    ),
}


def intake_for(scenario_id: str) -> tuple[str, str]:
    """(title, description) for a development scenario. Raises KeyError for anything else."""
    return INTAKE[scenario_id]
