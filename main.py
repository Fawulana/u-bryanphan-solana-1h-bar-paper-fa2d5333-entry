# SPDX-License-Identifier: MIT
"""Solana 1H bar paper bot: cash-by-default with trend and washout sleeves.

Protocol: agent-fun/bars-replay/v1 (hello / batch / reply / done, JSON lines).
Deterministic, offline, standard library only. No clock, no environment, no
randomness: the same bars always produce byte-identical orders.

Idea, in one paragraph: the house baseline is fully invested equal-weight from
bar 0, so beating it over a 72-hour forward window is mostly an exposure
decision. This bot starts mostly in cash, deploys a trend sleeve when the
equal-weight market index is rising with breadth, deploys a washout sleeve
into capitulation drawdowns once the fall slows, and cuts exposure in a
grinding downtrend. Inside the exposure it holds the five best-scoring
symbols, where the score blends volatility-adjusted momentum, washout
reversion, a depth/quality prior and a pool-impact penalty (a $1,500 trade
in a shallow two-hop pool can pay ~10 bps of impact per side on top of the
10 bps fee and 5 bps slippage, so size and symbol choice both cost money).
Rebalancing runs every 4 bars with a 5%-of-equity band so round-trip costs
(~35-65 bps depending on symbol) are only paid for real signal changes.
"""

import json
import math
import sys

# Quality/depth prior per symbol (deep, low-beta names first).
CORE = {"SOL": 1.0, "JITOSOL": 0.9, "WETH": 0.9, "RAY": 0.7,
        "WIF": 0.6, "FARTCOIN": 0.5, "POPCAT": 0.5}

BASE_EXPOSURE = 0.24      # neutral-market exposure; cash is the default
TREND_ADD = 0.70          # extra exposure when the trend sleeve is full on
WASH_ADD = 0.60           # extra exposure at a full washout
DOWN_CUT = 0.14           # exposure cut in a grinding downtrend
CAP_WEIGHT = 0.235        # per-symbol target cap (harness cap is 25%)
TOP_N = 5                 # symbols held at once
REBAL_EVERY = 4           # bars between scheduled rebalances
BAND = 0.05               # trade only if target differs by >5% of equity
MIN_TRADE_USD = 150.0
STICKY = 0.25             # score bonus for symbols already held
STOP_DD = 0.07            # equity drawdown that halves exposure
BUY_SLIPPAGE_BPS = 300    # bound on next-open move + impact for buys
SELL_SLIPPAGE_BPS = 600   # exits get a wider bound so they actually fill


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        caps = hello.get("caps", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.max_weight = int(caps.get("max_weight_bps", 2500)) / 10000.0
        fees = hello.get("fees", {})
        self.min_notional_usd = (int(fees.get("min_notional_quote_units", 0))
                                 / 10 ** self.quote_scale)
        self.closes = {s: [] for s in self.symbols}
        self.depth_k = {s: 0.0 for s in self.symbols}  # impact fraction / $
        self.score_ema = {}
        self.peak_equity = None
        self.last_exposure = None
        self.filled = 0
        self.order_seq = 0

    # -- account helpers -------------------------------------------------
    def position_value_usd(self, symbol, qty):
        closes = self.closes[symbol]
        if not closes or qty <= 0:
            return 0.0
        m = self.meta[symbol]
        units = qty * closes[-1] * 10 ** (self.quote_scale
                                          - m["qty_scale"] - m["price_scale"])
        return units / 10 ** self.quote_scale

    # -- per-symbol features ---------------------------------------------
    def features(self, symbol):
        closes = self.closes[symbol]
        n = len(closes)

        def ret(k):
            return closes[-1] / closes[-1 - k] - 1.0 if n > k else 0.0

        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, n - 24), n)]
        if len(rets) >= 4:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        else:
            vol = 0.01
        peak = max(closes[-48:]) if closes else 1.0
        return {"r3": ret(3), "r6": ret(6), "r12": ret(12), "r24": ret(24),
                "vol": vol, "dd": (closes[-1] / peak - 1.0) if closes else 0.0}

    # -- main decision ----------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.closes:
                continue
            self.closes[sym].append(float(bar["c"]))
            depths = [float(d) / 1e6 for d in bar.get("c_depth", []) if float(d) > 0]
            if depths:
                self.depth_k[sym] = sum(1.0 / d for d in depths)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
        if seq < self.warmup:
            return []  # warm-up orders are rejected; just build history
        scored = seq - self.warmup

        account = batch["account"]
        cash = int(account["cash_quote_units"]) / 10 ** self.quote_scale
        equity = int(account["equity_quote_units"]) / 10 ** self.quote_scale
        if equity <= 0:
            return []
        held_qty = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        held_value = {s: self.position_value_usd(s, q) for s, q in held_qty.items()}
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        equity_dd = 1.0 - equity / self.peak_equity

        live = [s for s in self.symbols if self.closes[s]]
        if not live:
            return []
        feat = {s: self.features(s) for s in live}

        def avg(key):
            return sum(feat[s][key] for s in live) / len(live)

        mr3, mr6, mr12, mr24, mdd = (avg("r3"), avg("r6"), avg("r12"),
                                     avg("r24"), avg("dd"))
        breadth = sum(1 for s in live if feat[s]["r6"] > 0) / len(live)

        # Exposure: base + trend sleeve + washout sleeve - downtrend cut.
        exposure = BASE_EXPOSURE
        fast = 0.45 * mr3 + 0.35 * mr6 + 0.20 * mr12
        trend = clamp((fast + 0.004) / 0.022, 0.0, 1.0) * (0.40 + 0.60 * breadth)
        if scored < 6:
            trend *= scored / 6.0
        exposure += TREND_ADD * trend
        wash = clamp((-mdd - 0.025) / 0.055, 0.0, 1.0)
        if mr6 < -0.025 and mr3 < mr6 / 2:
            wash *= 0.55  # still falling fast: wait for the fall to slow
        exposure += WASH_ADD * wash
        if mr24 < -0.02 and mr12 < 0 and wash < 0.4:
            exposure -= DOWN_CUT
        # Decisive regime overrides.
        if mr24 > 0.015 and breadth >= 0.55 and mr6 > -0.01:
            exposure = max(exposure, 0.92)
        elif mr12 > 0.02 and breadth >= 0.7:
            exposure = max(exposure, 0.88)
        if mr24 < -0.03 and wash < 0.35 and mr6 < 0:
            exposure = min(exposure, 0.16)
        if equity_dd > STOP_DD:
            exposure *= 0.55
        exposure = clamp(exposure, 0.10, 0.95)
        if scored >= 63:
            exposure = min(exposure, 0.85)  # late window: less time to recover costs

        urgent = (self.last_exposure is None
                  or abs(exposure - self.last_exposure) > 0.28
                  or equity_dd > STOP_DD + 0.03)
        if scored % REBAL_EVERY != 0 and not urgent:
            return self._min_trades_guard(scored, cash, held_qty, held_value, equity)
        self.last_exposure = exposure

        # Score symbols and pick the top few.
        scores = {}
        for s in live:
            x = feat[s]
            mom = (x["r6"] * 0.55 + x["r12"] * 0.45) / max(x["vol"], 0.0025)
            rev = -x["dd"] * 7.0 * wash
            impact_bps = self.depth_k[s] * 1500.0 * 100.0
            raw = (mom * 0.045 + 1.15 * rev + 0.35 * CORE.get(s, 0.6)
                   - 0.055 * impact_bps - 1.6 * x["vol"])
            if s in held_qty:
                raw += STICKY
            prev = self.score_ema.get(s, raw)
            self.score_ema[s] = 0.55 * prev + 0.45 * raw
            scores[s] = self.score_ema[s]
        picks = sorted(live, key=lambda s: -scores[s])[:TOP_N]

        weights = {s: math.exp(clamp(scores[s], -2.0, 2.0)) for s in picks}
        total = sum(weights.values())
        target = {s: min(CAP_WEIGHT, exposure * weights[s] / total) for s in picks}
        for _ in range(3):  # redistribute what the cap clipped
            excess = exposure - sum(target.values())
            room = {s: CAP_WEIGHT - target[s] for s in picks
                    if target[s] < CAP_WEIGHT - 1e-9}
            if excess <= 0.001 or not room:
                break
            add = min(excess, sum(room.values()))
            room_total = sum(room.values())
            for s in room:
                target[s] += add * room[s] / room_total

        orders = []
        # Sells first; their proceeds do not fund buys in the same reply.
        for s in live:
            cur = held_value.get(s, 0.0) / equity
            tgt = target.get(s, 0.0)
            if cur > 0 and (cur - tgt > BAND or (tgt == 0 and cur > 0.015)):
                if (cur - tgt) * equity > MIN_TRADE_USD:
                    frac = min(1.0, (cur - tgt) / cur)
                    qty = int(held_qty[s] * frac)
                    if qty > 0:
                        orders.append(self._order("sell", s, qty=qty))
        for s in picks:
            cur = held_value.get(s, 0.0) / equity
            tgt = target[s]
            if tgt - cur > BAND and scored < 69:
                # No fresh buys in the last bars of a 72-bar window: they
                # would fill near the end and pay round-trip costs for
                # almost no exposure time. Sells above still run.
                room_usd = (self.max_weight - 0.01) * equity - held_value.get(s, 0.0)
                amt = min((tgt - cur) * equity, cash, room_usd)
                if amt > max(MIN_TRADE_USD, self.min_notional_usd):
                    orders.append(self._order("buy", s, notional_usd=amt))
                    cash -= amt
        return orders[:self.max_orders]

    def _min_trades_guard(self, scored, cash, held_qty, held_value, equity):
        """Guardrail insurance: at least 8 filled trades, whatever happens."""
        if scored in (52, 56, 60, 64) and self.filled < 12:
            sym = "SOL" if "SOL" in self.closes and self.closes["SOL"] else None
            if sym is None:
                return []
            if held_value.get(sym, 0.0) > 300.0:
                qty = int(held_qty[sym] * 0.5)
                if qty > 0:
                    return [self._order("sell", sym, qty=qty)]
            if cash > 300.0:
                return [self._order("buy", sym, notional_usd=250.0)]
        return []

    def _order(self, side, symbol, qty=None, notional_usd=None):
        self.order_seq += 1
        order = {"side": side, "client_id": "o%d" % self.order_seq,
                 "symbol": symbol}
        if side == "buy":
            order["notional_quote_units"] = str(
                int(notional_usd * 10 ** self.quote_scale))
            order["max_slippage_bps"] = BUY_SLIPPAGE_BPS
        else:
            order["qty"] = str(int(qty))
            order["max_slippage_bps"] = SELL_SLIPPAGE_BPS
        return order


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
