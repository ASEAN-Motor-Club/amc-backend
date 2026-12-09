"""One depot payout per handover.

The restocked-depot chat line used to pay a flat subsidy on top of whatever the
handover itself paid. It carries no depot GUID, no quantity and no fill, and it
fires on a handover as well as on the owner pressing Restock — so with the
resupply ramp live it settles one handover twice (flat + ramp).

The payout lives in `amc/handlers/depot_resupply.py` now. `amc.tasks` must not
hold a reference to the profit pipeline; re-adding that import re-arms the
double payout.
"""

import amc.tasks


def test_restock_chat_line_does_not_pay():
    assert not hasattr(amc.tasks, "on_player_profit"), (
        "amc.tasks must not pay depot subsidies from the restock chat line — "
        "the resupply ramp is the only depot payout"
    )


def test_restock_chat_line_still_records_the_row():
    """The dashboard reads PlayerRestockDepotLog; the row is not the payout."""
    import inspect
    import re

    source = inspect.getsource(amc.tasks.process_log_event)
    branch = source.split("case PlayerRestockedDepotLogEvent", 1)[1].split("\n        case ", 1)[0]

    assert "PlayerRestockDepotLog.objects.acreate" in branch
    assert not re.search(r"on_player_profit|create_task", branch), (
        "the restock branch must not schedule a payment"
    )
