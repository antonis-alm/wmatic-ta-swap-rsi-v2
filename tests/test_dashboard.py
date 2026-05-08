import json
from pathlib import Path

from dashboard import ui


def test_render_custom_dashboard_uses_rsi_template_config() -> None:
    captured: dict[str, object] = {}

    def fake_get_rsi_config(*, period: int, overbought: float, oversold: float):
        captured["rsi_args"] = {
            "period": period,
            "overbought": overbought,
            "oversold": oversold,
        }
        return {"kind": "rsi-config"}

    def fake_render_ta_dashboard(strategy_id, strategy_config, session_state, config):
        captured["render_args"] = {
            "strategy_id": strategy_id,
            "strategy_config": strategy_config,
            "session_state": session_state,
            "config": config,
        }

    ui.get_rsi_config = fake_get_rsi_config
    ui.render_ta_dashboard = fake_render_ta_dashboard

    strategy_config = {"rsi_period": 21, "rsi_upper": 60, "rsi_lower": 40, "base_token": "WMATIC"}
    session_state = {"rsi": 52}

    ui.render_custom_dashboard("strat-1", strategy_config, api_client=object(), session_state=session_state)

    assert captured["rsi_args"] == {"period": 21, "overbought": 60.0, "oversold": 40.0}
    assert captured["render_args"] == {
        "strategy_id": "strat-1",
        "strategy_config": strategy_config,
        "session_state": session_state,
        "config": {"kind": "rsi-config"},
    }


def test_render_custom_dashboard_uses_defaults_when_missing_config() -> None:
    captured: dict[str, object] = {}

    def fake_get_rsi_config(*, period: int, overbought: float, oversold: float):
        captured["rsi_args"] = (period, overbought, oversold)
        return "cfg"

    def fake_render_ta_dashboard(strategy_id, strategy_config, session_state, config):
        captured["render_config"] = config

    ui.get_rsi_config = fake_get_rsi_config
    ui.render_ta_dashboard = fake_render_ta_dashboard

    ui.render_custom_dashboard("strat-2", {}, api_client=None, session_state={})

    assert captured["rsi_args"] == (14, 70.0, 30.0)
    assert captured["render_config"] == "cfg"


def test_dashboard_metadata() -> None:
    metadata = json.loads(Path("dashboard/metadata.json").read_text())

    assert metadata["display_name"] == "WMATIC TA Swap RSI v2"
    assert metadata["icon"] == "📈"
    assert "WMATIC/USDC" in metadata["description"]
