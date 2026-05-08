import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from almanak.framework.intents import Intent
from almanak.framework.market import (
    BalanceUnavailableError,
    GasUnavailableError,
    MarketSnapshot,
    OHLCVUnavailableError,
    PoolAnalyticsUnavailableError,
    PoolPriceUnavailableError,
    PriceUnavailableError,
    RSIUnavailableError,
    SlippageEstimateUnavailableError,
)
from almanak.framework.strategies import IntentStrategy, almanak_strategy
from almanak.framework.teardown import PositionInfo, PositionType, TeardownMode, TeardownPositionSummary

logger = logging.getLogger(__name__)


class RegimeState(StrEnum):
    LONG_WMATIC = "LONG_WMATIC"
    LONG_USDC = "LONG_USDC"
    NEUTRAL = "NEUTRAL"


@almanak_strategy(
    name="w_m_a_t_i_c_t_a_swap_r_s_i_v2",
    description="WMATIC/USDC Uniswap V3 RSI regime flipper on Polygon",
    version="2.0.0",
    author="Almanak",
    tags=["rsi", "momentum", "swap", "uniswap_v3", "polygon", "wmatic", "usdc"],
    supported_chains=["polygon"],
    supported_protocols=["uniswap_v3"],
    intent_types=["SWAP", "HOLD"],
    default_chain="polygon",
)
class WMATICTASwapRSIV2Strategy(IntentStrategy):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.runtime_chain = str(self.get_config("chain", self.chain or "polygon"))
        self.protocol = str(self.get_config("protocol", "uniswap_v3"))
        self.base_token = str(self.get_config("base_token", "WMATIC"))
        self.quote_token = str(self.get_config("quote_token", "USDC"))

        self.rsi_period = int(self.get_config("rsi_period", 14))
        self.rsi_timeframe = str(self.get_config("rsi_timeframe", self.get_config("data_granularity", "5m")))
        self.rsi_lower = Decimal(str(self.get_config("rsi_lower", "45")))
        self.rsi_upper = Decimal(str(self.get_config("rsi_upper", "55")))
        self.flipper_mode = bool(self.get_config("flipper_mode", True))

        self.pool_fee_tier = int(self.get_config("pool_fee_tier", 500))
        self.pool_address = str(self.get_config("pool_address", "") or "")

        self.allocation_pct = Decimal(str(self.get_config("allocation_pct", "0.95")))
        self.min_notional_usd = Decimal(str(self.get_config("min_notional_usd", "25")))
        self.max_slippage_bps = int(self.get_config("max_slippage_bps", 30))
        self.max_price_impact_bps = int(self.get_config("max_price_impact_bps", 50))
        self.max_gas_ratio = Decimal(str(self.get_config("max_gas_ratio", "0.05")))
        self.min_pool_tvl_usd = Decimal(str(self.get_config("min_pool_tvl_usd", "0")))
        self.position_detection_min_usd = Decimal(str(self.get_config("position_detection_min_usd", "10")))

        self.cooldown_candles = int(self.get_config("cooldown_candles", 1))
        self.candle_close_grace_sec = int(self.get_config("candle_close_grace_sec", 30))
        max_trades_per_day = self.get_config("max_trades_per_day", None)
        self.max_trades_per_day = int(max_trades_per_day) if max_trades_per_day not in (None, "") else None
        self.max_consecutive_failures = int(self.get_config("max_consecutive_failures", 3))

        self.force_action = str(self.get_config("force_action", "") or "").strip().lower()

        self._last_rsi: Decimal | None = None
        self._last_processed_candle_close_ts: int | None = None
        self._last_flip_candle_index: int | None = None
        self._signal_state: RegimeState = RegimeState.NEUTRAL
        self._position_state: RegimeState = RegimeState.LONG_USDC
        self._trades_today: int = 0
        self._trade_day_utc: str | None = None
        self._consecutive_failed_swaps: int = 0
        self._last_swap_tx_hash: str | None = None

    @property
    def _timeframe_seconds(self) -> int:
        if self.rsi_timeframe.endswith("m"):
            return int(self.rsi_timeframe[:-1]) * 60
        if self.rsi_timeframe.endswith("h"):
            return int(self.rsi_timeframe[:-1]) * 3600
        raise ValueError(f"Unsupported rsi_timeframe={self.rsi_timeframe!r}")

    def _is_confirmed_candle_close(self, ts: datetime) -> tuple[bool, int]:
        timeframe_seconds = self._timeframe_seconds
        ts_unix = int(ts.timestamp())
        candle_close_ts = (ts_unix // timeframe_seconds) * timeframe_seconds
        is_on_boundary = (ts_unix % timeframe_seconds) <= self.candle_close_grace_sec
        return is_on_boundary, candle_close_ts

    def _derive_signal_state(self, rsi_value: Decimal) -> RegimeState:
        if self.flipper_mode:
            if self._last_rsi is None:
                return RegimeState.NEUTRAL
            if self._last_rsi <= self.rsi_upper and rsi_value > self.rsi_upper:
                return RegimeState.LONG_WMATIC
            if self._last_rsi >= self.rsi_lower and rsi_value < self.rsi_lower:
                return RegimeState.LONG_USDC
            return RegimeState.NEUTRAL

        if rsi_value > self.rsi_upper:
            return RegimeState.LONG_WMATIC
        if rsi_value < self.rsi_lower:
            return RegimeState.LONG_USDC
        return RegimeState.NEUTRAL

    def _derive_position_state(self, wmatic_usd: Decimal, usdc_usd: Decimal) -> RegimeState:
        if wmatic_usd >= self.position_detection_min_usd and wmatic_usd > usdc_usd:
            return RegimeState.LONG_WMATIC
        return RegimeState.LONG_USDC

    def _compute_oracle_expected_out(
        self,
        amount_in: Decimal,
        from_price_usd: Decimal,
        to_price_usd: Decimal,
    ) -> Decimal:
        if to_price_usd <= 0:
            raise ValueError("to_price_usd must be > 0")
        return (amount_in * from_price_usd) / to_price_usd

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        if self.force_action == "flip_to_wmatic":
            quote_balance = market.balance(self.quote_token, chain=self.runtime_chain)
            amount_in = quote_balance.balance * self.allocation_pct
            return Intent.swap(
                from_token=self.quote_token,
                to_token=self.base_token,
                amount=amount_in,
                max_slippage=Decimal(self.max_slippage_bps) / Decimal("10000"),
                max_price_impact=Decimal(self.max_price_impact_bps) / Decimal("10000"),
                protocol=self.protocol,
                chain=self.runtime_chain,
            )
        if self.force_action == "flip_to_usdc":
            base_balance = market.balance(self.base_token, chain=self.runtime_chain)
            amount_in = base_balance.balance * self.allocation_pct
            return Intent.swap(
                from_token=self.base_token,
                to_token=self.quote_token,
                amount=amount_in,
                max_slippage=Decimal(self.max_slippage_bps) / Decimal("10000"),
                max_price_impact=Decimal(self.max_price_impact_bps) / Decimal("10000"),
                protocol=self.protocol,
                chain=self.runtime_chain,
            )
        raise ValueError(f"Unknown force_action: {self.force_action!r}")

    def decide(self, market: MarketSnapshot) -> Intent:
        if self.force_action:
            return self._forced_intent(market)

        if self._consecutive_failed_swaps >= self.max_consecutive_failures:
            return Intent.hold(
                reason=(
                    "failure stop active "
                    f"({self._consecutive_failed_swaps}/{self.max_consecutive_failures})"
                )
            )

        now = market.timestamp
        is_confirmed_close, candle_close_ts = self._is_confirmed_candle_close(now)
        candle_index = candle_close_ts // self._timeframe_seconds

        if not is_confirmed_close:
            return Intent.hold(reason="waiting for confirmed 5m candle close")

        if self._last_processed_candle_close_ts == candle_close_ts:
            return Intent.hold(reason="candle already processed")

        try:
            rsi_data = market.rsi(self.base_token, period=self.rsi_period, timeframe=self.rsi_timeframe)
            base_balance = market.balance(self.base_token, chain=self.runtime_chain)
            quote_balance = market.balance(self.quote_token, chain=self.runtime_chain)
            base_price = market.price(self.base_token, chain=self.runtime_chain)
            quote_price = market.price(self.quote_token, chain=self.runtime_chain)
        except (
            RSIUnavailableError,
            BalanceUnavailableError,
            PriceUnavailableError,
            OHLCVUnavailableError,
            ValueError,
        ) as exc:
            return Intent.hold(reason=f"market data unavailable: {exc}")

        rsi_value = Decimal(str(rsi_data.value))
        signal_state = self._derive_signal_state(rsi_value)
        position_state = self._derive_position_state(base_balance.balance_usd, quote_balance.balance_usd)

        self._signal_state = signal_state
        self._position_state = position_state

        if signal_state == RegimeState.NEUTRAL:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            self._log_decision(
                market=market,
                rsi_value=rsi_value,
                signal_state=signal_state,
                position_state=position_state,
                action="HOLD",
                reason="neutral band",
            )
            return Intent.hold(reason="neutral RSI band")

        if signal_state == position_state:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            self._log_decision(
                market=market,
                rsi_value=rsi_value,
                signal_state=signal_state,
                position_state=position_state,
                action="HOLD",
                reason="already in target regime",
            )
            return Intent.hold(reason="already in target regime")

        if self._last_flip_candle_index is not None:
            candles_since_flip = candle_index - self._last_flip_candle_index
            if candles_since_flip < self.cooldown_candles:
                self._last_rsi = rsi_value
                self._last_processed_candle_close_ts = candle_close_ts
                return Intent.hold(reason=f"cooldown active ({candles_since_flip}/{self.cooldown_candles})")

        self._reset_daily_counter_if_needed(now.date())
        if self.max_trades_per_day is not None and self._trades_today >= self.max_trades_per_day:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(reason="daily trade cap reached")

        if signal_state == RegimeState.LONG_WMATIC:
            from_token = self.quote_token
            to_token = self.base_token
            from_balance = quote_balance
            from_price = quote_price
            to_price = base_price
            target_state = RegimeState.LONG_WMATIC
        else:
            from_token = self.base_token
            to_token = self.quote_token
            from_balance = base_balance
            from_price = base_price
            to_price = quote_price
            target_state = RegimeState.LONG_USDC

        amount_in = from_balance.balance * self.allocation_pct
        notional_usd = amount_in * from_price
        if amount_in <= 0 or notional_usd < self.min_notional_usd:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(reason=f"trade blocked: notional ${notional_usd:.2f} < min ${self.min_notional_usd}")

        try:
            pool_price = market.pool_price_by_pair(
                self.base_token,
                self.quote_token,
                chain=self.runtime_chain,
                protocol=self.protocol,
                fee_tier=self.pool_fee_tier,
            )
            analytics = market.pool_analytics(pool_price.pool_address, chain=self.runtime_chain, protocol=self.protocol)
            slippage = market.estimate_slippage(
                token_in=from_token,
                token_out=to_token,
                amount=amount_in,
                chain=self.runtime_chain,
                protocol=self.protocol,
            )
            gas_ok = market.is_trade_worthwhile(
                amount_usd=notional_usd,
                chain=self.runtime_chain,
                max_gas_ratio=self.max_gas_ratio,
            )
            estimated_gas_usd = market.estimate_swap_gas_cost_usd(chain=self.runtime_chain)
        except (
            PoolPriceUnavailableError,
            PoolAnalyticsUnavailableError,
            SlippageEstimateUnavailableError,
            GasUnavailableError,
            ValueError,
        ) as exc:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(reason=f"sanity checks unavailable: {exc}")

        if self.min_pool_tvl_usd > 0 and analytics.tvl_usd < self.min_pool_tvl_usd:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(reason=f"pool TVL ${analytics.tvl_usd} below minimum ${self.min_pool_tvl_usd}")

        if slippage.effective_slippage_bps > self.max_slippage_bps:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(
                reason=(
                    "slippage too high "
                    f"({slippage.effective_slippage_bps}bps > {self.max_slippage_bps}bps)"
                )
            )

        if slippage.price_impact_bps > self.max_price_impact_bps:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(
                reason=(
                    "price impact too high "
                    f"({slippage.price_impact_bps}bps > {self.max_price_impact_bps}bps)"
                )
            )

        if amount_in > slippage.recommended_max_size:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(
                reason=(
                    "trade size above recommended max "
                    f"({amount_in} > {slippage.recommended_max_size})"
                )
            )

        if not gas_ok:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(
                reason=(
                    "gas cost unreasonable "
                    f"(${estimated_gas_usd:.4f} vs notional ${notional_usd:.2f})"
                )
            )

        expected_out = self._compute_oracle_expected_out(amount_in, from_price, to_price)
        min_acceptable_out = expected_out * (Decimal("1") - (Decimal(self.max_slippage_bps) / Decimal("10000")))
        if min_acceptable_out <= 0:
            self._last_rsi = rsi_value
            self._last_processed_candle_close_ts = candle_close_ts
            return Intent.hold(reason="estimated output below minimum acceptable")

        self._last_rsi = rsi_value
        self._last_processed_candle_close_ts = candle_close_ts
        self._last_flip_candle_index = candle_index

        self._log_decision(
            market=market,
            rsi_value=rsi_value,
            signal_state=signal_state,
            position_state=position_state,
            action="SWAP",
            reason=f"flip to {target_state.value}",
            trade_details={
                "from_token": from_token,
                "to_token": to_token,
                "amount_in": str(amount_in),
                "notional_usd": str(notional_usd),
                "expected_out": str(expected_out),
                "min_acceptable_out": str(min_acceptable_out),
                "slippage_bps": slippage.effective_slippage_bps,
                "price_impact_bps": slippage.price_impact_bps,
                "estimated_gas_usd": str(estimated_gas_usd),
                "pool_address": pool_price.pool_address,
            },
        )

        return Intent.swap(
            from_token=from_token,
            to_token=to_token,
            amount=amount_in,
            max_slippage=Decimal(self.max_slippage_bps) / Decimal("10000"),
            max_price_impact=Decimal(self.max_price_impact_bps) / Decimal("10000"),
            protocol=self.protocol,
            chain=self.runtime_chain,
        )

    def _reset_daily_counter_if_needed(self, today: date) -> None:
        day_key = today.isoformat()
        if self._trade_day_utc != day_key:
            self._trade_day_utc = day_key
            self._trades_today = 0

    def _log_decision(
        self,
        *,
        market: MarketSnapshot,
        rsi_value: Decimal,
        signal_state: RegimeState,
        position_state: RegimeState,
        action: str,
        reason: str,
        trade_details: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "strategy": self.STRATEGY_NAME,
            "chain": self.chain,
            "timestamp": market.timestamp.isoformat(),
            "rsi": str(rsi_value),
            "bands": {"lower": str(self.rsi_lower), "upper": str(self.rsi_upper)},
            "signal_state": signal_state.value,
            "position_state": position_state.value,
            "action": action,
            "reason": reason,
            "trades_today": self._trades_today,
            "failure_count": self._consecutive_failed_swaps,
        }
        if trade_details:
            payload["trade"] = trade_details
        logger.info("decision=%s", payload)

    def on_intent_executed(self, intent, success: bool, result) -> None:
        intent_type = getattr(getattr(intent, "intent_type", None), "value", str(getattr(intent, "intent_type", "")))
        if intent_type != "SWAP":
            return

        if success:
            self._consecutive_failed_swaps = 0
            self._trades_today += 1
            from_token = str(getattr(intent, "from_token", ""))
            to_token = str(getattr(intent, "to_token", ""))
            if to_token == self.base_token and from_token == self.quote_token:
                self._position_state = RegimeState.LONG_WMATIC
            elif to_token == self.quote_token and from_token == self.base_token:
                self._position_state = RegimeState.LONG_USDC
            self._last_swap_tx_hash = str(getattr(result, "tx_hash", "") or "") or None
            logger.info(
                "swap_executed success tx_hash=%s position_state=%s",
                self._last_swap_tx_hash,
                self._position_state.value,
            )
            return

        self._consecutive_failed_swaps += 1
        logger.warning(
            "swap_failed consecutive_failures=%s max=%s",
            self._consecutive_failed_swaps,
            self.max_consecutive_failures,
        )

    def get_persistent_state(self) -> dict[str, Any]:
        return {
            "last_rsi": str(self._last_rsi) if self._last_rsi is not None else None,
            "last_processed_candle_close_ts": self._last_processed_candle_close_ts,
            "last_flip_candle_index": self._last_flip_candle_index,
            "signal_state": self._signal_state.value,
            "position_state": self._position_state.value,
            "trades_today": self._trades_today,
            "trade_day_utc": self._trade_day_utc,
            "consecutive_failed_swaps": self._consecutive_failed_swaps,
            "last_swap_tx_hash": self._last_swap_tx_hash,
        }

    def load_persistent_state(self, state: dict[str, Any] | None) -> None:
        if not state:
            return
        last_rsi = state.get("last_rsi")
        self._last_rsi = Decimal(str(last_rsi)) if last_rsi not in (None, "") else None
        self._last_processed_candle_close_ts = state.get("last_processed_candle_close_ts")
        self._last_flip_candle_index = state.get("last_flip_candle_index")
        self._signal_state = RegimeState(state.get("signal_state", RegimeState.NEUTRAL.value))
        self._position_state = RegimeState(state.get("position_state", RegimeState.LONG_USDC.value))
        self._trades_today = int(state.get("trades_today", 0))
        self._trade_day_utc = state.get("trade_day_utc")
        self._consecutive_failed_swaps = int(state.get("consecutive_failed_swaps", 0))
        self._last_swap_tx_hash = state.get("last_swap_tx_hash")

    def get_status(self) -> dict[str, Any]:
        return {
            "strategy": self.STRATEGY_NAME,
            "chain": self.chain,
            "protocol": self.protocol,
            "pair": f"{self.base_token}/{self.quote_token}",
            "signal_state": self._signal_state.value,
            "position_state": self._position_state.value,
            "rsi_period": self.rsi_period,
            "rsi_timeframe": self.rsi_timeframe,
            "rsi_lower": str(self.rsi_lower),
            "rsi_upper": str(self.rsi_upper),
            "trades_today": self._trades_today,
            "trade_day_utc": self._trade_day_utc,
            "consecutive_failed_swaps": self._consecutive_failed_swaps,
            "last_swap_tx_hash": self._last_swap_tx_hash,
        }

    def get_open_positions(self) -> TeardownPositionSummary:
        snapshot = self.create_market_snapshot()
        try:
            base_balance = snapshot.balance(self.base_token, chain=self.runtime_chain)
        except (BalanceUnavailableError, ValueError):
            return TeardownPositionSummary.empty(self.strategy_id or self.STRATEGY_NAME)

        if base_balance.balance <= 0 or base_balance.balance_usd < self.position_detection_min_usd:
            return TeardownPositionSummary.empty(self.strategy_id or self.STRATEGY_NAME)

        return TeardownPositionSummary(
            strategy_id=self.strategy_id or self.STRATEGY_NAME,
            timestamp=datetime.now(UTC),
            positions=[
                PositionInfo(
                    position_type=PositionType.TOKEN,
                    position_id=f"{self.base_token.lower()}_inventory",
                    chain=self.runtime_chain,
                    protocol=self.protocol,
                    value_usd=base_balance.balance_usd,
                    details={
                        "asset": self.base_token,
                        "balance": str(base_balance.balance),
                        "target_exit_token": self.quote_token,
                    },
                )
            ],
        )

    def generate_teardown_intents(self, mode: TeardownMode, market: MarketSnapshot | None = None) -> list[Intent]:
        snapshot = market or self.create_market_snapshot()
        try:
            base_balance = snapshot.balance(self.base_token, chain=self.runtime_chain)
        except (BalanceUnavailableError, ValueError):
            return []
        if base_balance.balance <= 0 or base_balance.balance_usd < self.position_detection_min_usd:
            return []

        max_slippage = Decimal("0.03") if mode == TeardownMode.HARD else Decimal(self.max_slippage_bps) / Decimal("10000")
        return [
            Intent.swap(
                from_token=self.base_token,
                to_token=self.quote_token,
                amount="all",
                max_slippage=max_slippage,
                protocol=self.protocol,
                chain=self.runtime_chain,
            )
        ]
