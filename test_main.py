#!/usr/bin/env python3
"""Protocol + synthetic-regime tests for Tideline (main.py).

Simulates the bars-replay/v1 harness: hello, then 72 hourly batches,
orders filling at the next bar's close with 15 bps/side of fee and
slippage, a 24%+ per-name weight check on every buy, and an
equal-weight buy-and-hold baseline to beat in the regimes where
de-risking or rotation should pay. Run: python3 test_main.py
"""
import json
import math
import subprocess
import sys

from main import Tideline

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
START = 10_000 * 10 ** 6        # 10,000 USDC in quote units
COST = 0.0015                   # 10 bps fee + 5 bps slippage per side


def make_tape(regime):
    """72 bars x 7 symbols of prices, deterministic formulas only."""
    prices = {s: [100.0] for s in SYMBOLS}
    for t in range(1, 72):
        for i, sym in enumerate(SYMBOLS):
            wiggle = 0.004 * math.sin(t / 3.0 + i * 1.7)
            if regime == "up":
                r = 0.0018 + 0.0004 * i + wiggle
            elif regime == "down":
                r = -0.0022 + 0.0002 * i + wiggle
            elif regime == "rotation":
                r = (0.005 if i < 2 else -0.0018) + wiggle
            elif regime == "crash":
                r = (-0.011 if 20 <= t < 32 else
                     0.004 if 32 <= t < 44 else 0.0005) + wiggle
            elif regime == "range":
                r = 0.009 * math.sin(t / 4.0 + i) + wiggle
            else:  # flat
                r = 0.0003 * math.sin(t / 2.0 + i)
            prices[sym].append(prices[sym][-1] * math.exp(r))
    return prices


def run_bot(prices):
    bot = Tideline()
    bot.handle({"type": "hello", "capital": {"quote_scale": 6},
                "symbols": [{"symbol": s, "price_scale": 6, "qty_scale": 6}
                            for s in SYMBOLS]})
    cash = float(START)
    held = {}                   # sym -> token qty (float)
    pending = []
    trades = 0
    replies = []
    equity = float(START)
    peak = equity
    max_dd = 0.0
    for seq in range(72):
        # Fill last bar's orders at this bar's close.
        for order in pending:
            sym = order["symbol"]
            price = prices[sym][seq]
            if order["side"] == "buy":
                notional = min(float(order["notional_quote_units"]), cash)
                assert notional <= 0.245 * equity + 1, "name cap breached"
                cash -= notional
                held[sym] = held.get(sym, 0.0) + \
                    notional * (1 - COST) / 10 ** 6 / price
                trades += 1
            else:
                qty = min(int(order["qty"]) / 10 ** 6, held.get(sym, 0.0))
                held[sym] = held.get(sym, 0.0) - qty
                cash += qty * price * 10 ** 6 * (1 - COST)
                trades += 1
        pending = []
        equity = cash + sum(held.get(s, 0.0) * prices[s][seq] * 10 ** 6
                            for s in SYMBOLS)
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        positions = [{"symbol": s, "qty": str(int(held[s] * 10 ** 6)),
                      "cost_quote_units": "0"}
                     for s in SYMBOLS if held.get(s, 0.0) > 1e-9]
        reply = bot.handle({
            "type": "batch", "seq": seq,
            "bars": [{"symbol": s, "c": str(int(prices[s][seq] * 10 ** 6)),
                      "c_depth": [str(50_000 * 10 ** 6)]}
                     for s in SYMBOLS],
            "account": {"equity_quote_units": str(int(equity)),
                        "cash_quote_units": str(int(cash)),
                        "positions": positions}})
        assert reply["type"] == "reply" and reply["seq"] == seq
        assert len(reply["orders"]) <= 12, "order cap breached"
        for order in reply["orders"]:
            assert order["symbol"] in SYMBOLS
            assert order["side"] in ("buy", "sell")
            assert order["client_id"] and order["max_slippage_bps"] > 0
            if order["side"] == "buy":
                assert int(order["notional_quote_units"]) >= 10 ** 6
            else:
                assert int(order["qty"]) > 0
        replies.append(reply)
        pending = reply["orders"]
    return equity, trades, max_dd, replies


def buy_and_hold(prices):
    equity = START * (1 - COST * 0.96)
    weights = {s: 0.96 / len(SYMBOLS) for s in SYMBOLS}
    for seq in range(1, 72):
        r = sum(weights[s] * (prices[s][seq] / prices[s][seq - 1] - 1)
                for s in SYMBOLS)
        equity *= 1 + r
        weights = {s: w * prices[s][seq] / prices[s][seq - 1] / (1 + r)
                   for s, w in weights.items()}
    return equity


def test_regimes():
    for regime in ("up", "down", "rotation", "crash", "range", "flat"):
        prices = make_tape(regime)
        equity, trades, max_dd, _ = run_bot(prices)
        base = buy_and_hold(prices)
        print("%-9s bot %+.2f%%  B&H %+.2f%%  trades %d  maxDD %.1f%%"
              % (regime, (equity / START - 1) * 100,
                 (base / START - 1) * 100, trades, max_dd * 100))
        assert trades >= 8, regime + ": under the 8-trade minimum"
        assert max_dd <= 0.25, regime + ": drawdown guardrail breached"
        if regime in ("down", "rotation", "crash"):
            assert equity > base, regime + ": must beat buy-and-hold"
        if regime == "up":
            assert equity > 0.92 * base, "up: gave up too much upside"


def test_determinism_and_protocol():
    prices = make_tape("rotation")
    lines = [json.dumps({"type": "hello", "capital": {"quote_scale": 6},
                         "symbols": [{"symbol": s, "price_scale": 6,
                                      "qty_scale": 6} for s in SYMBOLS]})]
    for seq in range(72):
        lines.append(json.dumps({
            "type": "batch", "seq": seq,
            "bars": [{"symbol": s, "c": str(int(prices[s][seq] * 10 ** 6))}
                     for s in SYMBOLS],
            "account": {"equity_quote_units": str(START),
                        "cash_quote_units": str(START), "positions": []}}))
    lines.append(json.dumps({"type": "done"}))
    payload = "\n".join(lines) + "\n"
    outs = []
    for _ in range(2):
        proc = subprocess.run([sys.executable, "main.py"], input=payload,
                              capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        outs.append(proc.stdout)
    assert outs[0] == outs[1], "two runs must be byte-identical"
    replies = [json.loads(line) for line in outs[0].splitlines()]
    assert len(replies) == 72
    assert [r["seq"] for r in replies] == list(range(72))
    assert all(r["type"] == "reply" for r in replies)
    print("protocol: 72 replies, byte-identical across two runs")


if __name__ == "__main__":
    test_regimes()
    test_determinism_and_protocol()
    print("all tests passed")
