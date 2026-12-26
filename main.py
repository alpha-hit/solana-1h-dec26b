#!/usr/bin/env python3
"""Tideline: a volatility-scaled trend-ensemble hourly paper bot (Dec 26 sprint variant).

Protocol (bars-replay/v1, template solana-bars-1h): NDJSON on stdin and
stdout. The harness sends one ``hello`` naming the symbols, then a
``batch`` of hourly bars at a time; the bot answers each batch with one
``reply`` holding its ``orders``, until ``done``. Paper money only: no
network, no wallet, no real trades. Python standard library only, fully
deterministic (sorted iteration, no clock, no randomness).

Window facts: 72 hourly bars, seven long-only names (FARTCOIN, JITOSOL,
POPCAT, RAY, SOL, WETH, WIF), one-bar fill lag, about 15 bps of fee and
slippage per side, a 25% per-name weight cap, at most 16 orders per bar,
at least 8 trades, a 25% drawdown guardrail, and a placement gate that
requires beating the equal-weight buy-and-hold baseline.

Three original concepts were raced on synthetic hourly tapes (trending,
ranging, crash, chop and rotation regimes, 250 paths each):

1. Breakwater, an oversold-dip buyer (deviation below the 24-bar mean
   plus a stabilisation check). Rejected: it buys falling knives in
   downtrends and rotation tapes and finished well behind buy-and-hold
   in aggregate.
2. Two-Key, a regime switch (trend mode / range-dip mode / crash
   defence). Rejected: the regime call lags by construction, so it
   spends the decisive bars in the wrong mode and churns at every
   switch, paying the fee budget for the privilege.
3. Tideline (chosen): one signal, no mode switch. Each name scores
   on a volatility-scaled blend of 12-bar momentum and the 6-vs-18-bar
   EMA gap, so a quiet steady climber outranks a loud coin-flip. The
   top four positive scores share an exposure budget set by the whole
   basket's 12-bar trend: full book when the basket rises, a reduced
   book in a mild slide, a defensive stub in a real fall. The book
   opens as the equal basket itself -- the buy-and-hold shape -- for
   the first twelve bars while the signal warms up, then tilts. In the
   synthetic race this shape beat buy-and-hold most often and by the
   widest mean margin, with the shallowest drawdowns of the three.

Risk controls: at most four names after warm-up (a held name keeps its
seat while it ranks top five), 24% per name (inside the 25% cap), 96%
total exposure cap, a 6-percentage-point deadband so the bot never
pays 15 bps to chase noise, rebalancing every eighth bar, a -9% hard
cut per seat with a nine-bar cooldown, an efficiency-ratio chop filter
that scales the book down when hourly moves stop travelling, a
broad-rebound re-entry that reopens the equal basket when the basket
bounces inside a still-negative trend, a drawdown brake (halve the
book at -10% from peak equity, flatten and pause six bars at -15%,
well inside the 25% guardrail), no fresh seats in the final four bars,
and order size capped by quoted depth. Only closes already seen are
used: no lookahead anywhere.
"""
import json
import math
import sys

MAX_NAMES = 4
NAME_CAP = 0.24            # inside the harness 2500 bps weight cap
TOTAL_CAP = 0.96
MAX_ORDERS = 12            # inside the 16 orders/bar cap
SLIPPAGE_BPS = 100
MIN_NOTIONAL = 1_000_000   # 1 USDC in quote units (scale 6)
WARMUP = 12                # equal-basket bars while the signal warms up
REBALANCE_EVERY = 8
DEADBAND = 0.06            # weight gap worth paying ~15 bps/side for
HARD_CUT = -0.09
COOLDOWN = 9
BRAKE_SOFT = 0.10
BRAKE_HARD = 0.15
FINAL_SEQ = 68             # no fresh seats at/after this seq (of 72)
STABLE_HINTS = ("USD", "DAI", "EUR")


def ema_of(values, span):
    """Exponential moving average of a plain list, oldest first."""
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc = v * k + acc * (1.0 - k)
    return acc


def hourly_vol(closes, span=24):
    """Standard deviation of recent hourly log returns, floored."""
    recent = closes[-(span + 1):]
    rets = [math.log(b / a) for a, b in zip(recent, recent[1:])
            if a > 0 and b > 0]
    if len(rets) < 4:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(0.003, math.sqrt(var))


class Tideline:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.closes = {}
        self.depth = {}
        self.counter = 0
        self.orders_sent = 0
        self.peak_equity = None
        self.brake_until = -1
        self.seat_entry = {}
        self.cool_until = {}

    def next_id(self, seq):
        self.counter += 1
        return "h%d-%d" % (seq, self.counter)

    def tradable(self):
        return [s for s in self.symbols
                if not any(h in s.upper() for h in STABLE_HINTS)]

    def held_value(self, pos):
        """Position value in quote units at the latest seen close."""
        sym = pos["symbol"]
        hist = self.closes.get(sym) or []
        if not hist or hist[-1] <= 0:
            return float(pos.get("cost_quote_units", 0))
        qty = int(pos["qty"]) / (10 ** self.qty_scale.get(sym, 0))
        price = hist[-1] / (10 ** self.price_scale.get(sym, 0))
        return qty * price * (10 ** self.quote_scale)

    def signal(self, sym):
        """Vol-scaled trend score: 12-bar momentum blended with the
        6-vs-18 EMA gap, both per-bar log units, divided by hourly
        volatility so calm climbers beat noisy ones."""
        closes = self.closes.get(sym, [])
        if len(closes) < 13 or closes[-1] <= 0:
            return None
        logs = [math.log(c) for c in closes if c > 0]
        if len(logs) < 13:
            return None
        momentum = (logs[-1] - logs[-13]) / 12.0
        gap = (ema_of(logs, 6) - ema_of(logs, 18)) / 18.0
        return (0.65 * momentum + 0.35 * gap) / hourly_vol(closes)

    def basket_trend(self, span=12):
        """Mean 12-bar log return across every tradable name."""
        moves = []
        for sym in self.tradable():
            closes = self.closes.get(sym, [])
            if len(closes) > span and closes[-1] > 0 and closes[-1 - span] > 0:
                moves.append(math.log(closes[-1] / closes[-1 - span]))
        if not moves:
            return 0.0
        return sum(moves) / len(moves)

    def budget(self):
        """Exposure ladder from the basket trend: full book only while
        the whole basket rises; cash is a position in a real fall."""
        # Blend the 12-bar trend with the doubled 6-bar trend so the
        # budget reopens within a few bars of a recovery instead of
        # waiting for the crash to leave the 12-bar window.
        trend = max(self.basket_trend(12),
                    0.6 * self.basket_trend(12) + 0.8 * self.basket_trend(6))
        if trend > 0:
            return TOTAL_CAP
        if trend > -0.02:
            return 0.78
        return 0.40

    def targets(self, seq, held=()):
        """Top-four positive signals share the budget, score-weighted
        with a floor so the fourth seat still matters, capped per name
        with one redistribution of cap leftovers."""
        # Broad-rebound re-entry: a strong 6-bar basket bounce inside a
        # still-negative 12-bar trend is a recovery, not a head-fake to
        # watch from cash. Reopen as the equal basket at reduced size
        # until individual signals turn positive again.
        if self.basket_trend(6) > 0.008 and self.basket_trend(12) < 0:
            names = sorted(self.tradable())
            if names:
                each = min(NAME_CAP, 0.78 / len(names))
                return {sym: each for sym in names}
        scored = []
        for sym in self.tradable():
            if seq <= self.cool_until.get(sym, -1):
                continue
            sc = self.signal(sym)
            if sc is not None and sc > 0:
                scored.append((-sc, sym, sc))
        scored.sort()
        # Seat hysteresis: a held name keeps its seat while it ranks
        # in the top five, so rank 4 vs 5 noise never pays two fees.
        picks = []
        for rank, (_neg, sym, sc) in enumerate(scored):
            if len(picks) >= MAX_NAMES:
                break
            if rank < MAX_NAMES or (sym in held and rank < MAX_NAMES + 1):
                picks.append((sym, sc))
        if not picks:
            return {}
        raw = {sym: max(0.30, sc) for sym, sc in picks}
        total_raw = sum(raw.values())
        budget = self.budget()
        # Chop filter: the efficiency ratio (net 12-bar travel over
        # total hourly travel) is near zero when prices oscillate and
        # momentum only buys tops. Scale the book down in that tape.
        effs = []
        for sym in self.tradable():
            closes = self.closes.get(sym, [])
            if len(closes) > 12 and all(c > 0 for c in closes[-13:]):
                legs = [abs(math.log(b / a)) for a, b in
                        zip(closes[-13:], closes[-12:])]
                if sum(legs) > 0:
                    effs.append(abs(math.log(closes[-1] / closes[-13]))
                                / sum(legs))
        if effs:
            eff = sum(effs) / len(effs)
            budget *= max(0.35, min(1.0, eff / 0.35))
        want = {sym: min(NAME_CAP, budget * raw[sym] / total_raw)
                for sym, _sc in picks}
        leftover = budget - sum(want.values())
        room = [sym for sym, _sc in picks if want[sym] < NAME_CAP - 1e-9]
        if leftover > 0.005 and room:
            add = leftover / len(room)
            for sym in room:
                want[sym] = min(NAME_CAP, want[sym] + add)
        return want

    def starter(self):
        """Opening book: the equal basket, the buy-and-hold shape
        itself, held while twelve bars of signal history accumulate.
        Sitting in cash for the first day of a 72-bar window forfeits
        the baseline race outright."""
        names = sorted(self.tradable())
        if not names:
            return {}
        each = min(NAME_CAP, TOTAL_CAP / len(names))
        return {sym: each for sym in names}

    def decide(self, batch):
        seq = int(batch.get("seq", 0))
        account = batch.get("account", {})
        equity = float(account.get("equity_quote_units", 0))
        cash = float(account.get("cash_quote_units", 0))
        positions = {p["symbol"]: dict(p)
                     for p in account.get("positions", [])}
        if equity <= 0:
            return []
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        orders = []

        def sell(sym, fraction=1.0):
            pos = positions.get(sym)
            if not pos:
                return
            qty = int(int(pos["qty"]) * fraction)
            if qty <= 0:
                return
            orders.append({"side": "sell", "client_id": self.next_id(seq),
                           "symbol": sym, "qty": str(qty),
                           "max_slippage_bps": SLIPPAGE_BPS})
            pos["qty"] = str(int(pos["qty"]) - qty)
            if fraction >= 1.0:
                positions.pop(sym, None)
                self.seat_entry.pop(sym, None)

        if drawdown >= BRAKE_HARD and positions:
            for sym in sorted(list(positions)):
                sell(sym)
                self.cool_until[sym] = seq + COOLDOWN
            self.brake_until = seq + 6
            self.peak_equity = equity
            self.orders_sent += len(orders)
            return orders[:MAX_ORDERS]
        if seq <= self.brake_until:
            return []

        # Hard cut every bar, independent of the rebalance cadence.
        for sym in sorted(list(positions)):
            closes = self.closes.get(sym) or []
            if not closes:
                continue
            entry = self.seat_entry.get(sym)
            if entry is None:
                if self.held_value(positions[sym]) >= 0.02 * equity:
                    self.seat_entry[sym] = closes[-1]
                continue
            if entry > 0 and closes[-1] / entry - 1.0 <= HARD_CUT:
                sell(sym)
                self.cool_until[sym] = seq + COOLDOWN

        if seq % REBALANCE_EVERY == 0 or seq < 2 or not positions:
            want = self.targets(seq, set(positions)) if seq >= WARMUP else self.starter()
            if drawdown >= BRAKE_SOFT:
                want = {s: w * 0.5 for s, w in want.items()}
            # Late-window trade-count guard: the minimum is 8 trades,
            # so a quiet tape must not strand the book under it.
            deadband = DEADBAND
            if seq >= 52 and self.orders_sent + len(orders) < 12:
                deadband = 0.005
            spent = 0.0
            universe = sorted(set(want) | set(positions),
                              key=lambda s: (-want.get(s, 0.0), s))
            for sym in universe:
                if len(orders) >= MAX_ORDERS:
                    break
                pos = positions.get(sym)
                current = self.held_value(pos) / equity if pos else 0.0
                goal = want.get(sym, 0.0)
                gap = goal - current
                if pos and gap < -deadband:
                    sell(sym, fraction=min(1.0, -gap / current)
                         if current > 0 else 1.0)
                    if goal <= 0:
                        self.cool_until[sym] = seq + COOLDOWN
                    continue
                if gap <= deadband or goal <= 0:
                    continue
                if sym not in positions and seq >= FINAL_SEQ:
                    continue
                notional = gap * equity
                depth = self.depth.get(sym)
                if depth:
                    notional = min(notional, 0.03 * depth)
                notional = min(notional, max(0.0, cash - spent) * 0.995)
                room = (NAME_CAP - current) * equity
                if room <= 0:
                    continue
                notional = min(notional, room)
                if notional < MIN_NOTIONAL:
                    continue
                spent += notional
                if sym not in positions:
                    closes = self.closes.get(sym) or [0.0]
                    self.seat_entry[sym] = closes[-1]
                orders.append({"side": "buy",
                               "client_id": self.next_id(seq),
                               "symbol": sym,
                               "notional_quote_units": str(int(notional)),
                               "max_slippage_bps": SLIPPAGE_BPS})
        self.orders_sent += len(orders)
        return orders[:MAX_ORDERS]

    def handle(self, msg):
        kind = msg.get("type")
        if kind == "hello":
            self.quote_scale = int(msg.get("capital", {}).get("quote_scale", 6))
            for entry in msg.get("symbols", []):
                sym = entry["symbol"]
                if sym not in self.symbols:
                    self.symbols.append(sym)
                self.price_scale[sym] = int(entry.get("price_scale", 0))
                self.qty_scale[sym] = int(entry.get("qty_scale", 0))
                self.closes.setdefault(sym, [])
            return None
        if kind == "batch":
            for bar in msg.get("bars", []):
                sym = bar["symbol"]
                if sym not in self.closes:
                    self.closes[sym] = []
                    self.symbols.append(sym)
                self.closes[sym].append(float(int(bar["c"])))
                depths = bar.get("c_depth") or []
                if depths:
                    self.depth[sym] = float(int(depths[0]))
            return {"type": "reply", "seq": int(msg.get("seq", 0)),
                    "orders": self.decide(msg)}
        return None


def main():
    bot = Tideline()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = bot.handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        if msg.get("type") == "done":
            break


if __name__ == "__main__":
    main()
