"""Tests for trade-role classification, two-sided trade weighting and storage urgency."""

from types import SimpleNamespace

from amc.jobs import (
    calculate_storage_urgency,
    calculate_trade_weight,
    template_trade_roles,
)
from amc.models import DeliveryPoint
from amc.models import DeliveryPoint as DP
from amc.trade_roles import trade_role_for_guid


def test_trade_role_for_guid_maps_all_14_points():
    from amc.trade_roles import BOTH_GUIDS, EXPORT_GUIDS, IMPORT_GUIDS

    assert len(IMPORT_GUIDS) == 2
    assert len(EXPORT_GUIDS) == 8
    assert len(BOTH_GUIDS) == 4
    for guid in IMPORT_GUIDS:
        assert trade_role_for_guid(guid) == "IM"
    for guid in EXPORT_GUIDS:
        assert trade_role_for_guid(guid) == "EX"
    for guid in BOTH_GUIDS:
        assert trade_role_for_guid(guid) == "BO"


def test_trade_role_for_guid_is_case_insensitive_and_defaults_to_none():
    assert trade_role_for_guid("9456D1A04F860D2733DFE6A0D5392985") == "IM"
    assert trade_role_for_guid("fd89d273000000000000000000000000") == "NONE"
    assert trade_role_for_guid("not-a-guid") == "NONE"


def test_trade_role_choices_are_stable():
    assert DeliveryPoint.TradeRole.IMPORT == "IM"
    assert DeliveryPoint.TradeRole.EXPORT == "EX"
    assert DeliveryPoint.TradeRole.BOTH == "BO"
    assert DeliveryPoint.TradeRole.NONE == "NONE"


def _mgr(roles):
    points = [SimpleNamespace(trade_role=r) for r in roles]
    return SimpleNamespace(all=lambda: points)


def _tpl(src_role, dst_role):
    return SimpleNamespace(
        source_points=_mgr([src_role]),
        destination_points=_mgr([dst_role]),
    )


def _cfg(**over):
    base = dict(
        trade_priority_enabled=True,
        trade_boost_multiplier=2.0,
        trade_suppress_multiplier=0.5,
        trade_target_balance=0.0,
        trade_pressure_scale=500.0,
        storage_urgency_weight=1.0,
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_deficit_boosts_exports_and_suppresses_imports():
    assert calculate_trade_weight(
        _tpl(DP.TradeRole.NONE, DP.TradeRole.EXPORT), {"balance": -500}, _cfg()
    ) == 2.0
    assert calculate_trade_weight(
        _tpl(DP.TradeRole.IMPORT, DP.TradeRole.NONE), {"balance": -500}, _cfg()
    ) == 0.5


def test_surplus_boosts_imports_and_suppresses_exports():
    assert calculate_trade_weight(
        _tpl(DP.TradeRole.IMPORT, DP.TradeRole.NONE), {"balance": 500}, _cfg()
    ) == 2.0
    assert calculate_trade_weight(
        _tpl(DP.TradeRole.NONE, DP.TradeRole.EXPORT), {"balance": 500}, _cfg()
    ) == 0.5


def test_on_target_is_neutral_for_both():
    assert calculate_trade_weight(
        _tpl(DP.TradeRole.NONE, DP.TradeRole.EXPORT), {"balance": 0}, _cfg()
    ) == 1.0
    assert calculate_trade_weight(
        _tpl(DP.TradeRole.IMPORT, DP.TradeRole.NONE), {"balance": 0}, _cfg()
    ) == 1.0


def test_neutral_and_mixed_templates_unchanged():
    for bal in (-500, 0, 500):
        assert calculate_trade_weight(
            _tpl(DP.TradeRole.NONE, DP.TradeRole.NONE), {"balance": bal}, _cfg()
        ) == 1.0
        assert calculate_trade_weight(
            _tpl(DP.TradeRole.IMPORT, DP.TradeRole.EXPORT), {"balance": bal}, _cfg()
        ) == 1.0
        assert calculate_trade_weight(
            _tpl(DP.TradeRole.BOTH, DP.TradeRole.BOTH), {"balance": bal}, _cfg()
        ) == 1.0


def test_disabled_or_missing_snapshot_is_noop():
    assert calculate_trade_weight(
        _tpl(DP.TradeRole.NONE, DP.TradeRole.EXPORT),
        {"balance": -500},
        _cfg(trade_priority_enabled=False),
    ) == 1.0
    assert calculate_trade_weight(
        _tpl(DP.TradeRole.NONE, DP.TradeRole.EXPORT), None, _cfg()
    ) == 1.0


def test_storage_urgency_rewards_full_sources_and_empty_destinations():
    # 100% full source → unbounded export sink
    assert calculate_storage_urgency(100, 100, 0, 0, max_bonus=1.0) == 2.0
    # Unbounded import source → 0% empty destination
    assert calculate_storage_urgency(0, 0, 0, 100, max_bonus=1.0) == 2.0
    # Half-full source and destination
    assert calculate_storage_urgency(50, 100, 50, 100, max_bonus=1.0) == 1.5
    # Unbounded to unbounded (no storage pressure)
    assert calculate_storage_urgency(0, 0, 0, 0, max_bonus=1.0) == 1.0
    # Disabled (max_bonus=0)
    assert calculate_storage_urgency(100, 100, 0, 100, max_bonus=0.0) == 1.0


def test_template_trade_roles_reads_multiple_points():
    # A template with one import source and one BOTH destination is mixed → no bias.
    tpl = SimpleNamespace(
        source_points=_mgr([DP.TradeRole.IMPORT, DP.TradeRole.NONE]),
        destination_points=_mgr([DP.TradeRole.BOTH]),
    )
    is_import, is_export = template_trade_roles(tpl)
    assert is_import is True
    assert is_export is True
