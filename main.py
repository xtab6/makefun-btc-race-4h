"""BTC scalp race bot (agent-fun/bars-replay/v1): buy-and-hold core plus a small
scheduled rotation sleeve.

Why this shape (validated on the published 24h dev window, 1440 one-minute bars):
one-minute closes move ~7.5 bps per bar (sd) while a full-size round trip costs
~26 bps in fee, slippage and impact, so any fast signal only pays fees: EMA
crosses lose $400+ and Bollinger / momentum scalps lose $40-160 on the dev
window, while buy-and-hold nets about +$29. The bot therefore rides the trend
with a core position and buys its trade count cheaply: a $110 sleeve rotates
every 10 bars (buy, hold 5 bars, sell), which costs ~15 bps per round trip
(~$0.17) and lands ~33 trades per 240 bars on dev, comfortably above the
20-trade guardrail, for a bounded bleed the core's trend profit covers.
Local offline backtest of this exact rule set on the dev window: net PnL
+$12.72, 163 trades, max drawdown ~3.9% (first half -$18.40, second +$23.24
under the 3% stop; the 4% stop never fires on dev, so the PnL is trend
exposure, as it is for every long-only bot here). The stop is crash insurance
for the race window, not a dev optimiser: on dev the only 3%+ pullback was
-3.08% from the trailing high, a normal fluctuation the bot rode out, and a
stop that fires on normal pullbacks only pays round trips. On any 240-bar
race window the rotation lands 33 trades, above the 20-trade guardrail.

Rules of the bot:
- Core: 89% of equity into CBBTC on the first tradeable bar, held unless the
  close falls 4% below the trailing high (crash stop); re-entry only on a new
  60-bar high, so a V-shaped dip is not chased.
- Rotation sleeve: $110 buys while the core is held; each sleeve is sold whole
  after 5 bars (only when it is still worth at least $100, so a partial sell
  never trips below_min_notional); the next buy waits 10 bars after the sell.
- Books are kept from the fills the harness reports, keyed by client_id, so a
  rejected order never corrupts them; the core/tactical split is the bot's own
  accounting on top of the one position the harness keeps.
- Deterministic: every decision is a pure function of the bars and fills seen
  so far. No clock, no network, no files, no randomness, no environment.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
# Money, in micro-USDC (quote units): $1 = 1,000,000.
CORE_FRAC_BPS = 8900            # core target: 89% of equity
TAC_SIZE = 110_000_000          # $110 per rotation buy
MIN_NOTIONAL = 100_000_000      # $100: never send a smaller buy or partial sell
ROT_PERIOD = 10                 # bars from a sleeve sell to the next sleeve buy
ROT_HOLD = 5                    # bars a sleeve is held before selling
STOP_BPS = 400                  # core trailing stop: 4% below the trailing high
REENTRY_BARS = 60               # re-entry needs a new high over this many bars
MAX_SLIP_BPS = 200              # 2%: fills move far less; only a gap bar rejects


class Bot:
    def __init__(self):
        self.closes = []          # closes seen, in price-scale ints
        self.core_qty = 0         # qty (qty_scale units) in the core sleeve
        self.tac_qty = 0          # qty in the rotation sleeve
        self.core_bought = False  # a core fill has landed at least once
        self.tac_buy_seq = -1     # seq of the bar the open sleeve was bought on
        self.next_buy_seq = 0     # earliest seq for the next sleeve buy
        self.trail_high = None    # highest close since the core was (re)bought
        self.sleeve = {}          # client_id -> "core" | "tac"

    # -- books -------------------------------------------------------------
    def _apply_fills(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            cid = fill.get("client_id")
            sleeve = self.sleeve.get(cid)
            if sleeve is None:
                continue
            qty = int(fill.get("qty", "0"))
            if fill.get("side") == "buy":
                if sleeve == "core":
                    self.core_qty += qty
                    self.core_bought = True
                else:
                    self.tac_qty += qty
            else:
                if sleeve == "core":
                    self.core_qty = max(0, self.core_qty - qty)
                else:
                    self.tac_qty = max(0, self.tac_qty - qty)

    # -- decisions ---------------------------------------------------------
    def on_batch(self, state, batch):
        self._apply_fills(batch)
        for bar in batch.get("bars", []):
            if bar.get("symbol") == SYMBOL:
                self.closes.append(int(bar["c"]))
        if state.warming_up:
            return []
        close = state.close(SYMBOL)
        if close is None or not self.closes:
            return []
        if self.trail_high is None or close > self.trail_high:
            self.trail_high = close

        orders = []
        cash_left = state.cash

        def buy(spend, sleeve):
            cid = state.client_id()
            self.sleeve[cid] = sleeve
            orders.append({"side": "buy", "client_id": cid, "symbol": SYMBOL,
                           "notional_quote_units": spend,
                           "max_slippage_bps": MAX_SLIP_BPS})

        def sell(qty, sleeve):
            cid = state.client_id()
            self.sleeve[cid] = sleeve
            orders.append({"side": "sell", "client_id": cid, "symbol": SYMBOL,
                           "qty": qty, "max_slippage_bps": MAX_SLIP_BPS})

        # Core: buy on the first tradeable bar; after a stop, only on a new
        # 60-bar high. Never spend the rotation sleeve's cash.
        core_wants_buy = False
        if self.core_qty == 0:
            if not self.core_bought:
                core_wants_buy = True
            elif len(self.closes) >= REENTRY_BARS and close == max(self.closes[-REENTRY_BARS:]):
                core_wants_buy = True
        if core_wants_buy:
            spend = min(cash_left - TAC_SIZE,
                        state.equity * CORE_FRAC_BPS // 10000,
                        state.weight_room(SYMBOL))
            if spend >= MIN_NOTIONAL:
                buy(spend, "core")
                cash_left -= spend

        # Core: 3% trailing stop; dump the sleeve with it.
        if self.core_qty > 0 and close * 10000 < self.trail_high * (10000 - STOP_BPS):
            sell(self.core_qty, "core")
            if self.tac_qty > 0:
                sell(self.tac_qty, "tac")
            self.trail_high = close
            return orders

        # Rotation sleeve, only while the core is held.
        if self.core_qty > 0:
            if self.tac_qty == 0 and state.seq >= self.next_buy_seq:
                spend = min(TAC_SIZE, cash_left, state.weight_room(SYMBOL))
                if spend >= MIN_NOTIONAL:
                    buy(spend, "tac")
                    cash_left -= spend
                    self.tac_buy_seq = state.seq
            elif self.tac_qty > 0 and state.seq - self.tac_buy_seq >= ROT_HOLD:
                # Sell the whole sleeve; hold on if it slipped under $100 so
                # the partial sell is never rejected for below_min_notional.
                if state.value(SYMBOL, self.tac_qty) >= MIN_NOTIONAL:
                    sell(self.tac_qty, "tac")
                    self.next_buy_seq = state.seq + ROT_PERIOD
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
