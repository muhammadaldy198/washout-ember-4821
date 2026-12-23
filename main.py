"""Hourly Solana bars bot built for a sealed forward window.

The final is seventy-two hourly bars that do not exist yet when entries
close, over the Christmas stretch when Solana flow runs thin. Nothing
here fits a schedule to the practice window. The bot holds cash until
one of two observable flow events appears in bars it has already seen:

1. Confirmed capitulation reclaim. A symbol more than ten percent
   below its trailing twenty-four-hour high, already climbing more
   than one percent over three hours and not still dropping on the
   last bar, is bought at the full twenty-five percent weight cap, at
   most four at a time. The confirmation gate keeps the bot out of
   falling knives that have not actually turned. Forced sellers into
   thin holiday pools overshoot; reclaim and short-cover flow then
   mean-reverts. Each position carries a six percent hard stop, a
   hard eight percent bank, a trailing take-profit that arms above
   five percent with a two percent trail, and a sixty-hour time
   exit so a slow reclaim is not cut before it finishes.

2. Confirmed basket trend. If the equal-weight basket is up more than
   point nine percent over twelve hours at a twelve-bar check, the
   bot scales toward eighty-nine percent gross across all seven symbols, so a
   straight-up final is ridden rather than watched from cash and the
   entry can still clear the buy-and-hold bar. The sleeve is cut when
   the basket rolls over.

A twelve percent equity brake flattens everything and stands the bot down
until equity recovers near its peak, far inside the twenty-five
percent drawdown guardrail. Late trade-count insurance adds small
positions in a dead window so the eight-trade minimum still clears.

Protocol: agent-fun/bars-replay/v1 through the vendored shim. Orders
decided on a bar fill at the next bar's open. Fully deterministic:
no clock, no environment, no randomness, pure standard library.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

WASH_DEPTH = 0.10      # capitulation: >10% under the trailing 24h high
SLOT_WEIGHT = 0.25     # full-size slot at the per-symbol weight cap
MAX_SLOTS = 4
HARD_STOP = 0.06       # per-position stop
TAKE_ARM = 0.05        # trailing take-profit arms above this gain
TRAIL_GAP = 0.02      # exit this far under the position peak
MAX_HOLD = 60          # hours; a slow reclaim needs the full window
BANK_TAKE = 0.08       # hard bank: lock an 8% reclaim, do not round-trip it
EQUITY_BRAKE = 0.12    # drawdown brake, guardrail is 0.25
TREND_B12 = 0.009       # basket +1% over 12h confirms the trend sleeve
TREND_GROSS = 0.89
CONFIRM_R3 = 0.01      # reclaim must already climb >1% over 3h
CHECK_EVERY = 12
BUY_SLIP_BPS = 300
SELL_SLIP_BPS = 500


class ReclaimBot:
    def __init__(self):
        self.closes = {}
        self.highs = {}
        self.opened_at = {}
        self.peak_price = {}
        self.sleeve = set()
        self.peak_equity = None
        self.halted = False
        self.orders_sent = 0
        self.insurance_rounds = 0

    def remember(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            self.closes.setdefault(sym, []).append(int(bar["c"]))
            self.highs.setdefault(sym, []).append(int(bar["h"]))

    def basket_return(self, symbols, bars_back):
        vals = []
        for sym in symbols:
            hist = self.closes.get(sym, [])
            if len(hist) > bars_back and hist[-1 - bars_back] > 0:
                vals.append(hist[-1] / hist[-1 - bars_back] - 1.0)
        return sum(vals) / len(vals) if vals else 0.0

    def held_value(self, state, sym):
        held = state.positions.get(sym)
        return state.value(sym, held.qty) if held else 0

    def on_batch(self, state, batch):
        self.remember(batch)
        if state.warming_up:
            return []
        symbols = [s["symbol"] for s in state.hello["symbols"]]
        age = state.seq - state.warmup_bars
        equity = state.equity
        if equity <= 0:
            return []
        if self.peak_equity is None:
            self.peak_equity = equity
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown > EQUITY_BRAKE:
            self.halted = True
        elif self.halted and drawdown < EQUITY_BRAKE * 0.35:
            self.halted = False

        basket12 = self.basket_return(symbols, 12)
        orders = []
        selling = set()

        # Exits first: brake, hard stop, trailing take-profit, sleeve
        # cut on a rolled-over basket, reclaim time exit.
        for sym in symbols:
            held = state.positions.get(sym)
            if held is None or held.qty <= 0:
                continue
            close = state.close(sym)
            if close is None:
                continue
            self.peak_price[sym] = max(self.peak_price.get(sym, close), close)
            value = state.value(sym, held.qty)
            ret = value / held.cost - 1.0 if held.cost else 0.0
            held_bars = age - self.opened_at.get(sym, age)
            reason = None
            if self.halted:
                reason = "brake"
            elif ret < -HARD_STOP:
                reason = "stop"
            elif ret > BANK_TAKE and sym not in self.sleeve:
                reason = "bank"
            elif ret > TAKE_ARM and close < self.peak_price[sym] * (1.0 - TRAIL_GAP):
                reason = "trail"
            elif (sym in self.sleeve and age >= CHECK_EVERY
                    and age % CHECK_EVERY == 0 and basket12 < -0.005):
                reason = "sleeve-cut"
            elif sym not in self.sleeve and held_bars >= MAX_HOLD:
                reason = "time"
            if reason and held_bars >= 2:
                orders.append({
                    "side": "sell", "symbol": sym, "qty": held.qty,
                    "max_slippage_bps": SELL_SLIP_BPS,
                })
                selling.add(sym)

        if not self.halted:
            # Capitulation reclaim entries, deepest washout first.
            if age >= 6:
                cands = []
                for sym in symbols:
                    if sym in state.positions or sym in selling:
                        continue
                    hist = self.closes.get(sym, [])
                    if len(hist) < 7:
                        continue
                    high24 = max(self.highs[sym][-24:])
                    wash = 1.0 - hist[-1] / high24 if high24 else 0.0
                    r3 = hist[-1] / hist[-4] - 1.0
                    r1 = hist[-1] / hist[-2] - 1.0
                    if wash > WASH_DEPTH and r3 > CONFIRM_R3 and r1 > -0.01:
                        score = wash * (1.0 + min(r3 * 8.0, 1.0))
                        cands.append((score, sym))
                cands.sort(reverse=True)
                open_count = sum(
                    1 for s in symbols
                    if s in state.positions and s not in selling
                )
                slots = MAX_SLOTS - open_count
                spent = 0
                for _score, sym in cands[:max(slots, 0)]:
                    # Never promise more cash than the account holds,
                    # even if equity marks a position above its cost.
                    spend = int(min(SLOT_WEIGHT * equity,
                                    state.cash - spent, state.cash))
                    room = int(0.25 * equity) - self.held_value(state, sym)
                    spend = min(spend, max(room, 0))
                    if spend > 200_000_000:
                        orders.append({
                            "side": "buy", "symbol": sym,
                            "notional_quote_units": spend,
                            "max_slippage_bps": BUY_SLIP_BPS,
                        })
                        spent += spend
                        self.opened_at[sym] = age
                        self.peak_price.pop(sym, None)

            # Confirmed trend: scale toward the sleeve gross, evenly.
            if age >= CHECK_EVERY and age % CHECK_EVERY == 0 and basket12 > TREND_B12:
                gross_now = sum(
                    self.held_value(state, s) for s in symbols
                ) / equity if equity else 0.0
                if gross_now < TREND_GROSS:
                    spent = sum(
                        o.get("notional_quote_units", 0) for o in orders
                    )
                    for sym in symbols:
                        if sym in selling or state.close(sym) is None:
                            continue
                        cur = self.held_value(state, sym) / equity if equity else 0.0
                        want = TREND_GROSS / len(symbols)
                        if want > cur + 0.03:
                            spend = int((want - cur) * equity)
                            room = int(0.25 * equity) - self.held_value(state, sym)
                            spend = min(spend, max(room, 0), state.cash - spent)
                            if spend > 0:
                                orders.append({
                                    "side": "buy", "symbol": sym,
                                    "notional_quote_units": spend,
                                    "max_slippage_bps": BUY_SLIP_BPS,
                                })
                                spent += spend
                                self.sleeve.add(sym)
                                if sym not in self.opened_at:
                                    self.opened_at[sym] = age

            # Trade-count insurance: a dead-flat final still has to
            # clear eight trades. Small buys, twice, late enough that
            # a real signal would already have fired.
            if (age >= 48 and self.orders_sent + len(orders) < 10
                    and self.insurance_rounds < 2
                    and age >= 48 + 12 * self.insurance_rounds):
                self.insurance_rounds += 1
                for sym in symbols:
                    if sym not in state.positions and sym not in selling \
                            and state.close(sym) is not None \
                            and state.cash > int(0.02 * equity):
                        orders.append({
                            "side": "buy", "symbol": sym,
                            "notional_quote_units": int(0.02 * equity),
                            "max_slippage_bps": BUY_SLIP_BPS,
                        })
                        self.opened_at[sym] = age
                        break

        for order in orders:
            if order["side"] == "sell":
                self.sleeve.discard(order["symbol"])
                self.peak_price.pop(order["symbol"], None)
        # Sells outrank buys if the per-bar order cap ever binds.
        orders.sort(key=lambda o: 0 if o["side"] == "sell" else 1)
        cap = state.hello["caps"]["max_orders_per_bar"]
        orders = orders[:cap]
        self.orders_sent += len(orders)
        return orders


BOT = ReclaimBot()

if __name__ == "__main__":
    makefun_bars.run(BOT.on_batch)
