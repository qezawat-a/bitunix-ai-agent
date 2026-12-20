"""Pullback-continuation entry path in the signal gate."""
from bitunix_agent.engine.signal import aggregate


def tf(direction, conf, ext=None, stoch=None):
    v = {"direction": direction, "confidence": float(conf), "agree": int(conf // 20), "strategies": {}}
    if stoch is not None:
        v["strategies"] = {"stoch_rsi": stoch}
    if ext is not None:
        v["extension_atr"] = ext
    return v


def run(per_tf):
    return aggregate(per_tf, min_conf=70, tf_min_conf=60, tf_agree=3, min_strategies=2, max_extension_atr=2.0)


def test_pullback_entry_passes_when_bias_tf_trends_and_entry_turns():
    # what the live report showed: 15m LONG, 5m SHORT on the pullback, 1m turning LONG
    out = run({"1m": tf("LONG", 60, ext=0.4, stoch=1), "5m": tf("SHORT", 40, ext=-0.7),
               "15m": tf("LONG", 80, ext=1.3)})
    assert out["pass"] is True
    assert out["direction"] == "LONG"
    assert out["entry"] == "pullback_continuation"
    assert out["strict_reasons"]


def test_pullback_entry_blocks_an_extended_entry_tf():
    out = run({"1m": tf("LONG", 80, ext=1.6, stoch=1), "5m": tf("SHORT", 40, ext=-0.5),
               "15m": tf("LONG", 80, ext=1.0)})
    assert out["pass"] is False


def test_pullback_entry_needs_the_entry_stoch_turn():
    out = run({"1m": tf("LONG", 80, ext=0.2, stoch=-1), "5m": tf("SHORT", 40, ext=-0.5),
               "15m": tf("LONG", 80, ext=1.0)})
    assert out["pass"] is False


def test_pullback_entry_blocks_a_strong_middle_tf_against():
    out = run({"1m": tf("LONG", 80, ext=0.2, stoch=1), "5m": tf("SHORT", 80, ext=-0.5),
               "15m": tf("LONG", 80, ext=1.0)})
    assert out["pass"] is False


def test_pullback_entry_needs_extension_data():
    # hand-made summaries without extension data keep the strict behavior
    out = run({"1m": tf("LONG", 40), "5m": tf("LONG", 60), "15m": tf("LONG", 100)})
    assert out["pass"] is False


def test_pullback_entry_works_short_too():
    out = run({"1m": tf("SHORT", 60, ext=0.3, stoch=-1), "5m": tf("LONG", 40, ext=0.8),
               "15m": tf("SHORT", 80, ext=-1.2)})
    assert out["pass"] is True and out["direction"] == "SHORT"


def test_strict_pass_is_not_labelled_pullback():
    out = run({"1m": tf("LONG", 100, ext=0.1, stoch=1), "5m": tf("LONG", 100, ext=0.2),
               "15m": tf("LONG", 100, ext=0.3)})
    assert out["pass"] is True and out["entry"] == "strict"
