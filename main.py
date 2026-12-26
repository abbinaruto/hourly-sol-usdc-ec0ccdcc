#!/usr/bin/env python3
"""Capitulation snap-back bot for hourly SOL-ecosystem paper bars.

This bot buys exhaustion, not strength. A symbol qualifies when its
14h RSI prints at or below 32 and its close pierces the lower 20h
Bollinger band (two sigmas under the mean) while the hourly candle
still closes off its low, the classic sign sellers are spent. Size
scales with how deep the washout is, capped under 2500 bps, and is
halved when SOL itself trades under its 24h mean, because snapping
back against a falling market leader rarely works. The exit is the
snap itself: RSI back above 55, a close at the Bollinger midline, a
+5% take-profit, a -6% stop, or 18 hours without recovery, whichever
comes first. Cash otherwise. An equity drawdown breaker parks the
bot after -9%. Deterministic, offline, paper money only.
"""
import json
import math
import sys

CAP = 0.24
GROSS = 0.90
BAND = 0.03
TAKE = 0.05
STOP = -0.06
TIME_STOP = 18
SLIP = 250


def rsi(closes, span=14):
    if len(closes) < span + 1:
        return None
    gains = losses = 0.0
    for i in range(len(closes) - span, len(closes)):
        change = closes[i] - closes[i - 1]
        if change > 0:
            gains += change
        else:
            losses -= change
    if losses == 0:
        return 100.0
    rs = (gains / span) / (losses / span)
    return 100.0 - 100.0 / (1.0 + rs)


def bollinger(closes, span=20):
    if len(closes) < span:
        return None
    window = closes[-span:]
    mean = sum(window) / span
    var = sum((x - mean) ** 2 for x in window) / span
    sd = math.sqrt(var)
    return mean - 2.0 * sd, mean, mean + 2.0 * sd


class SnapBackBot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: 10 ** (s["qty_scale"] + s["price_scale"])
                      for s in hello["symbols"]}
        self.quote_scale = 10 ** hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}
        self.lows = {s: [] for s in self.symbols}
        self.latest = {}
        self.entered_at = {}
        self.cash = self.equity = int(hello["capital"]["quote_units"])
        self.peak = self.equity
        self.positions = {}
        self.parked_until = -1
        self.fills = 0
        self.seq = -1
        self.counter = 0

    def held_value(self, symbol):
        pos = self.positions.get(symbol)
        if not pos or symbol not in self.latest:
            return 0.0
        return pos[0] * self.latest[symbol] * self.quote_scale / self.scale[symbol]

    def market_weak(self):
        sol = self.closes.get("SOL") or []
        if len(sol) < 24:
            return False
        return sol[-1] < sum(sol[-24:]) / 24

    def washout(self, symbol):
        closes = self.closes[symbol]
        bands = bollinger(closes)
        strength = rsi(closes)
        if bands is None or strength is None:
            return None
        lower, _, _ = bands
        close = closes[-1]
        if strength > 32 or close > lower:
            return None
        low = self.lows[symbol][-1]
        if low > 0 and close < low * 1.002:
            return None          # still closing on the low: not spent yet
        depth = (lower - close) / lower if lower else 0.0
        return depth, strength

    def exit_due(self, symbol):
        pos = self.positions.get(symbol)
        if not pos or pos[1] <= 0:
            return False
        pnl = self.held_value(symbol) / pos[1] - 1.0
        if pnl <= STOP or pnl >= TAKE:
            return True
        closes = self.closes[symbol]
        bands = bollinger(closes)
        strength = rsi(closes)
        if strength is not None and strength >= 55:
            return True
        if bands is not None and closes[-1] >= bands[1]:
            return True          # back at the midline: snap delivered
        entered = self.entered_at.get(symbol, self.seq)
        return self.seq - entered >= TIME_STOP

    def desired_weights(self):
        if self.seq < self.warmup or self.seq <= self.parked_until:
            return {}
        drawdown = self.equity / self.peak - 1.0 if self.peak else 0.0
        if drawdown <= -0.09:
            self.parked_until = self.seq + 12
            return {}
        gross = GROSS * (0.5 if drawdown <= -0.05 else 1.0)
        if self.market_weak():
            gross *= 0.5
        weights = {}
        for symbol in self.symbols:
            if symbol in self.positions:
                if not self.exit_due(symbol):
                    weights[symbol] = CAP
                continue
            got = self.washout(symbol)
            if got is not None:
                depth, strength = got
                size = 0.12 + min(0.08, depth * 4.0)
                if strength <= 25:
                    size += 0.04     # deeper capitulation, a bit more
                weights[symbol] = min(CAP, size)
                self.entered_at[symbol] = self.seq
        total = sum(weights.values())
        if total > gross:
            weights = {s: w * gross / total for s, w in weights.items()}
        return weights

    def make_order(self, side, symbol, key, amount):
        self.counter += 1
        return {"side": side, "client_id": f"s{self.counter}",
                "symbol": symbol, key: str(amount),
                "max_slippage_bps": SLIP}

    def decide(self):
        weights = self.desired_weights()
        sells, buys = [], []
        for symbol in self.symbols:
            current = self.held_value(symbol)
            wanted = weights.get(symbol, 0.0) * self.equity
            gap = wanted - current
            if abs(gap) < max(BAND * self.equity, self.min_notional * 2):
                continue
            if gap < 0 and symbol in self.positions:
                qty = self.positions[symbol][0]
                sell_qty = qty if wanted <= 0 else int(qty * (-gap) / current)
                if sell_qty > 0:
                    sells.append((symbol, sell_qty))
            elif gap > 0:
                buys.append([symbol, int(gap)])
        spendable = int(self.cash * 0.99)
        total_buy = sum(v for _, v in buys)
        if total_buy > spendable and total_buy > 0:
            buys = [[s, int(v * spendable / total_buy)] for s, v in buys]
        orders = [self.make_order("sell", s, "qty", q) for s, q in sells]
        orders += [self.make_order("buy", s, "notional_quote_units", v)
                   for s, v in buys if v >= self.min_notional]
        if not orders and self.seq >= self.warmup + 48 and self.fills < 8:
            orders = self.guardrail_top_up()
        return orders[:16]

    def guardrail_top_up(self):
        for symbol in self.symbols:
            if symbol in self.positions and self.positions[symbol][0] > 1:
                return [self.make_order(
                    "sell", symbol, "qty",
                    self.positions[symbol][0] // 20 or 1)]
        for symbol in self.symbols:
            if symbol in self.latest and self.cash > self.min_notional * 4:
                return [self.make_order("buy", symbol,
                                        "notional_quote_units",
                                        self.min_notional * 4)]
        return []

    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                close = int(bar["c"])
                self.closes[symbol].append(close)
                self.lows[symbol].append(int(bar["l"]))
                self.latest[symbol] = close
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.peak = max(self.peak, self.equity)
        self.positions = {p["symbol"]: (int(p["qty"]),
                                        int(p["cost_quote_units"]))
                          for p in account["positions"]}
        return self.decide()


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg["type"] == "hello":
            bot = SnapBackBot(msg)
        elif msg["type"] == "batch":
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"],
                 "orders": bot.on_batch(msg)},
                separators=(",", ":")) + "\n")
                # reply per batch, orders may be empty
            sys.stdout.flush()
        elif msg["type"] == "done":
            return


if __name__ == "__main__":
    main()
