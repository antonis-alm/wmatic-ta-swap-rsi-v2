from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from almanak.framework.market import MarketSnapshot, RSIData, TokenBalance
from almanak.framework.teardown import TeardownMode
from strategy import RegimeState, WMATICTASwapRSIV2Strategy


BASE_CONFIG = {
    "chain": "polygon",
    "protocol": "uniswap_v3",
    "base_token": "WMATIC",
    "quote_token": "USDC",
    "pool_fee_tier": 500,
    "rsi_timeframe": "5m",
    "rsi_period": 14,
    "rsi_lower": 45,
    "rsi_upper": 55,
    "flipper_mode": True,
    "allocation_pct": "0.95",
    "min_notional_usd": "25",
    "max_slippage_bps": 30,
    "max_price_impact_bps": 50,
    "max_gas_ratio": "0.05",
    "min_pool_tvl_usd": "0",
    "position_detection_min_usd": "10",
    "cooldown_candles": 1,
    "candle_close_grace_sec": 30,
    "max_trades_per_day": None,
    "max_consecutive_failures": 3,
    "force_action": "",
}


def _make_strategy(**overrides) -> WMATICTASwapRSIV2Strategy:
    config = {**BASE_CONFIG, **overrides}
    return WMATICTASwapRSIV2Strategy(
        config=config,
        chain="polygon",
        wallet_address="0x" + "1" * 40,
    )


def _attach_risk_services(
    market: MarketSnapshot,
    *,
    slippage_bps: int = 10,
    price_impact_bps: int = 10,
    recommended_max_size: Decimal = Decimal("1_000_000"),
    trade_worthwhile: bool = True,
    tvl_usd: Decimal = Decimal("1_000_000"),
) -> None:
    market.pool_price_by_pair = lambda *args, **kwargs: SimpleNamespace(pool_address="0xpool")
    market.pool_analytics = lambda *args, **kwargs: SimpleNamespace(tvl_usd=tvl_usd)
    market.estimate_slippage = lambda *args, **kwargs: SimpleNamespace(
        effective_slippage_bps=slippage_bps,
        price_impact_bps=price_impact_bps,
        recommended_max_size=recommended_max_size,
    )
    market.is_trade_worthwhile = lambda *args, **kwargs: trade_worthwhile
    market.estimate_swap_gas_cost_usd = lambda *args, **kwargs: Decimal("0.05")


def _make_market(
    *,
    ts: datetime,
    rsi_value: Decimal,
    wmatic_balance: Decimal,
    wmatic_usd: Decimal,
    usdc_balance: Decimal,
    usdc_usd: Decimal,
    wmatic_price: Decimal = Decimal("1.00"),
    usdc_price: Decimal = Decimal("1.00"),
) -> MarketSnapshot:
    market = MarketSnapshot(chain="polygon", wallet_address="0x" + "2" * 40, timestamp=ts)
    market.set_price("WMATIC", wmatic_price)
    market.set_price("USDC", usdc_price)
    market.set_balance("WMATIC", TokenBalance(symbol="WMATIC", balance=wmatic_balance, balance_usd=wmatic_usd))
    market.set_balance("USDC", TokenBalance(symbol="USDC", balance=usdc_balance, balance_usd=usdc_usd))
    market.set_rsi("WMATIC", RSIData(value=rsi_value, period=14), timeframe="5m")
    _attach_risk_services(market)
    return market


def _intent_type(intent) -> str:
    return getattr(intent.intent_type, "value", str(intent.intent_type))


def test_cross_above_upper_flips_to_wmatic() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("54")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("5"),
        wmatic_usd=Decimal("5"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )

    intent = strategy.decide(market)

    assert _intent_type(intent) == "SWAP"
    assert intent.from_token == "USDC"
    assert intent.to_token == "WMATIC"


def test_cross_below_lower_flips_to_usdc() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("46")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("44"),
        wmatic_balance=Decimal("100"),
        wmatic_usd=Decimal("100"),
        usdc_balance=Decimal("5"),
        usdc_usd=Decimal("5"),
    )

    intent = strategy.decide(market)

    assert _intent_type(intent) == "SWAP"
    assert intent.from_token == "WMATIC"
    assert intent.to_token == "USDC"


def test_neutral_band_holds() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("50")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("50"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_flipper_requires_cross() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("57")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("58"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_already_in_target_position_holds() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("54")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("100"),
        wmatic_usd=Decimal("100"),
        usdc_balance=Decimal("1"),
        usdc_usd=Decimal("1"),
    )

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_unconfirmed_candle_holds() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("54")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 6, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_cooldown_blocks_flip() -> None:
    strategy = _make_strategy(cooldown_candles=2)
    strategy._last_rsi = Decimal("54")
    strategy._last_flip_candle_index = (int(datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC).timestamp()) // 300) - 1
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_daily_trade_cap_blocks() -> None:
    strategy = _make_strategy(max_trades_per_day=1)
    strategy._last_rsi = Decimal("54")
    strategy._trade_day_utc = "2026-01-01"
    strategy._trades_today = 1
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_failure_stop_blocks() -> None:
    strategy = _make_strategy(max_consecutive_failures=3)
    strategy._consecutive_failed_swaps = 3
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_slippage_gate_blocks_trade() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("54")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )
    _attach_risk_services(market, slippage_bps=80)

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_price_impact_gate_blocks_trade() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("54")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )
    _attach_risk_services(market, price_impact_bps=120)

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_gas_gate_blocks_trade() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("54")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("56"),
        wmatic_balance=Decimal("1"),
        wmatic_usd=Decimal("1"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )
    _attach_risk_services(market, trade_worthwhile=False)

    intent = strategy.decide(market)
    assert _intent_type(intent) == "HOLD"


def test_force_action_paths() -> None:
    buy_strategy = _make_strategy(force_action="flip_to_wmatic")
    sell_strategy = _make_strategy(force_action="flip_to_usdc")
    market = _make_market(
        ts=datetime(2026, 1, 1, 0, 6, 0, tzinfo=UTC),
        rsi_value=Decimal("50"),
        wmatic_balance=Decimal("100"),
        wmatic_usd=Decimal("100"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )

    buy_intent = buy_strategy.decide(market)
    sell_intent = sell_strategy.decide(market)

    assert _intent_type(buy_intent) == "SWAP"
    assert buy_intent.from_token == "USDC"
    assert _intent_type(sell_intent) == "SWAP"
    assert sell_intent.from_token == "WMATIC"


def test_on_intent_executed_updates_failure_counter_and_position() -> None:
    strategy = _make_strategy()
    intent = strategy._forced_intent(
        _make_market(
            ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
            rsi_value=Decimal("50"),
            wmatic_balance=Decimal("100"),
            wmatic_usd=Decimal("100"),
            usdc_balance=Decimal("100"),
            usdc_usd=Decimal("100"),
        )
    ) if strategy.force_action else SimpleNamespace(
        intent_type=SimpleNamespace(value="SWAP"),
        from_token="USDC",
        to_token="WMATIC",
    )

    strategy.on_intent_executed(intent, success=False, result=SimpleNamespace(tx_hash="0xabc"))
    assert strategy._consecutive_failed_swaps == 1

    strategy.on_intent_executed(intent, success=True, result=SimpleNamespace(tx_hash="0xdef"))
    assert strategy._consecutive_failed_swaps == 0
    assert strategy._position_state == RegimeState.LONG_WMATIC


def test_persistence_roundtrip() -> None:
    strategy = _make_strategy()
    strategy._last_rsi = Decimal("52.5")
    strategy._last_processed_candle_close_ts = 123
    strategy._last_flip_candle_index = 120
    strategy._signal_state = RegimeState.LONG_WMATIC
    strategy._position_state = RegimeState.LONG_WMATIC
    strategy._trades_today = 2
    strategy._trade_day_utc = "2026-01-01"
    strategy._consecutive_failed_swaps = 1
    strategy._last_swap_tx_hash = "0xdead"

    state = strategy.get_persistent_state()
    fresh = _make_strategy()
    fresh.load_persistent_state(state)

    assert fresh.get_persistent_state() == state


def test_teardown_emits_unwind_swap_when_holding_wmatic() -> None:
    strategy = _make_strategy()
    teardown_market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("50"),
        wmatic_balance=Decimal("50"),
        wmatic_usd=Decimal("50"),
        usdc_balance=Decimal("1"),
        usdc_usd=Decimal("1"),
    )
    strategy.create_market_snapshot = lambda: teardown_market

    summary = strategy.get_open_positions()
    intents_soft = strategy.generate_teardown_intents(mode=TeardownMode.SOFT)
    intents_hard = strategy.generate_teardown_intents(mode=TeardownMode.HARD)

    assert len(summary.positions) == 1
    assert len(intents_soft) == 1
    assert intents_soft[0].amount == "all"
    assert intents_hard[0].max_slippage >= intents_soft[0].max_slippage


def test_teardown_empty_when_no_wmatic_position() -> None:
    strategy = _make_strategy()
    teardown_market = _make_market(
        ts=datetime(2026, 1, 1, 0, 5, 0, tzinfo=UTC),
        rsi_value=Decimal("50"),
        wmatic_balance=Decimal("0"),
        wmatic_usd=Decimal("0"),
        usdc_balance=Decimal("100"),
        usdc_usd=Decimal("100"),
    )
    strategy.create_market_snapshot = lambda: teardown_market

    summary = strategy.get_open_positions()
    intents = strategy.generate_teardown_intents(mode=TeardownMode.SOFT)

    assert summary.positions == []
    assert intents == []
