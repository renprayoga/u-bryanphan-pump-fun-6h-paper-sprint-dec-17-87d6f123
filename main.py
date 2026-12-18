"""Deterministic Pump.fun paper-trading bot (agent-fun/replay/v2).

Idea: pump.fun bonding curves reward following *sustained* buy flow, not
predicting launches.  A coin that keeps attracting net SOL inflow while its
price holds most of a recent advance is far more likely to keep climbing
(toward graduation) than a coin that merely spiked once.  So this bot

* scores every active curve on inflow momentum (real SOL reserve growth),
  price momentum over two horizons, and trade velocity, with an
  anti-top-chase veto on vertical moves and a wash veto when inflow is
  churn (many trades, no net reserve growth);
* enters in 1%-of-reserve slices (the harness per-order cap) up to a small
  seat, and adds only while the push score holds, so size concentrates
  where demand keeps proving itself without letting one reversal dominate;
* exits on a trailing stop that tightens as profit grows, banks partial
  profit at +70%/+180%, cuts a position that goes nowhere, and flattens
  on graduation/completion or a reserve-collapse;
* keeps a guardrail ledger: at least 20 distinct coins must complete a
  >=0.01 SOL round trip, so cheap probe trades fill any shortfall;
* de-risks globally if equity drawdown approaches the 50% guardrail.

All decisions use slot deltas (never wall time, never randomness), so two
executions on the same tape produce byte-identical order logs.
"""

import bisect
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# --- tunables (slots are ~0.4s; 1500 slots ~ 10 minutes) -------------------
MIN_REAL_Q = int(0.25 * SOL)        # need some real liquidity before entering
MAX_REAL_Q = int(45 * SOL)         # stay off the last leg into graduation
PROBE_Q = int(0.03 * SOL)          # guardrail probe ticket
MIN_TICKET = int(0.012 * SOL)      # above the 0.01 SOL round-trip floor
MAX_TICKET = int(3.0 * SOL)
CASH_FRAC = 0.30                   # of free cash per fresh entry
SEAT_CAP_FRAC = 0.85               # max cost share of equity in one coin
SEAT_SOL = 0.35
FRESH_SEAT_SOL = 0.2
PROBE_SEAT_SOL = 0.05                     # absolute seat cap in SOL of cost
SLICES_PER_BATCH = 8
FRESH_SLICES = 10               # 1%-of-reserve slices hammered per batch
ADD_STEP = 1.12                    # pyramid every +12% from last add price
MAX_ADDS = 60
ENTRY_SCORE = 1.5
ADD_SCORE = 0.9
PROBE_SCORE = 0.35
HARD_STOP = 0.92                   # -15% vs average entry price
TRAIL_BASE = 0.93                  # trailing stop vs peak once in profit
TIME_STOP_SLOTS = 700             # no-progress exit horizon
COOLDOWN_SLOTS = 3000               # no re-entry right after an exit
TARGET_DISTINCT = 24               # guardrail is 20; keep a margin
DD_SOFT = 0.32                     # halve new size past this drawdown
DD_HARD = 0.44
BUY_SLIPPAGE_BPS = 10_000                     # flatten everything past this drawdown


def _price(curve):
    vt = curve.virtual_token_reserves
    if vt <= 0:
        return 0.0
    return curve.virtual_quote_reserves / vt


class Track:
    """Rolling per-mint tape summary, sampled when the curve changes."""

    __slots__ = ("hist", "peak_price", "last_slot", "flow", "creator",
                 "peak_real_q", "buyers")

    def __init__(self):
        self.hist = []             # (slot, price, real_q, trades), slot-sorted
        self.peak_price = 0.0
        self.last_slot = -1
        self.flow = []             # (slot, signed_sol, user, is_buy)
        self.creator = None
        self.peak_real_q = 0
        self.buyers = set()

    def sample(self, slot, price, real_q, trades):
        if slot == self.last_slot:
            if self.hist:
                self.hist[-1] = (slot, price, real_q, trades)
            return
        self.last_slot = slot
        if real_q > self.peak_real_q:
            self.peak_real_q = real_q
        self.hist.append((slot, price, real_q, trades))
        if price > self.peak_price:
            self.peak_price = price
        # keep ~35 minutes of tape; trim in chunks to stay O(1) amortised
        if len(self.hist) > 4000:
            cut = bisect.bisect_left(self.hist, (slot - 5200,))
            del self.hist[:max(cut, 1)]

    def ago(self, slot, back):
        """Latest sample at or before slot-back (None if tape is shorter)."""
        idx = bisect.bisect_right(self.hist, (slot - back,)) - 1
        if idx < 0:
            return None
        row = self.hist[idx]
        if slot - row[0] > back * 3:
            return None
        return row

    def add_flow(self, slot, signed_sol, user, is_buy):
        self.flow.append((slot, signed_sol, user, is_buy))
        if is_buy and user:
            self.buyers.add(user)
        if len(self.flow) > 3000:
            cut = bisect.bisect_left(self.flow, (slot - 2400,))
            del self.flow[:max(cut, 1)]

    def flow_stats(self, slot, back):
        """(buy_sol, sell_sol, creator_sell_sol, n_trades) over the window."""
        buy = sell = creator_sell = 0.0
        n = 0
        start = bisect.bisect_left(self.flow, (slot - back,))
        for _slot, signed, user, is_buy in self.flow[start:]:
            n += 1
            if is_buy:
                buy += signed
            else:
                sell += -signed
                if user is not None and user == self.creator:
                    creator_sell += -signed
        return buy, sell, creator_sell, n


class Position:
    __slots__ = ("entry_slot", "avg_price", "peak_price", "last_add_price",
                 "adds", "banked", "cost", "best_mult")

    def __init__(self, slot, price, cost):
        self.entry_slot = slot
        self.avg_price = price
        self.peak_price = price
        self.last_add_price = price
        self.adds = 0
        self.banked = 0          # how many profit-bank tranches are done
        self.cost = cost
        self.best_mult = 1.0


class Bot:
    def __init__(self):
        self.tracks = {}
        self.positions = {}       # mint -> Position (our view)
        self.cooldown = {}        # mint -> slot when re-entry is allowed
        self.distinct_done = set()
        self.distinct_open = set()
        self.equity_peak = 0.0
        self.last_full_scan = -10 ** 9
        self.orders_sent = 0
        self.pending_until = {}   # mint -> slot; one in-flight sell per mint
        self.dd_latched = False

    # -- scoring ------------------------------------------------------------
    def score(self, slot, curve, track):
        """Graduation-push score; <=0 means do not touch.

        Dev-tape evidence: coins that reach a large real reserve *fast*,
        on one-sided buy flow, keep going to graduation (price ~4x from
        real=25 SOL); slow churn at the same reserve dies.  So the score
        rewards reserve velocity and flow imbalance, not price alone.
        Young low-reserve coins get a small sniper score for probes.
        """
        real_q = curve.real_quote_reserves
        if curve.complete or real_q < MIN_REAL_Q or real_q > MAX_REAL_Q:
            return -1.0
        price = _price(curve)
        if price <= 0:
            return -1.0
        age = slot - curve.created_slot
        if age < 25:
            return -1.0
        s_fast = track.ago(slot, 60)
        if s_fast and price > s_fast[1] * 2.2:
            return -1.0                      # vertical wick, latency trap
        retention = price / track.peak_price if track.peak_price > 0 else 1.0
        if retention < 0.68:
            return -1.0
        buy300, sell300, creator_sell, n300 = track.flow_stats(slot, 300)
        if creator_sell > 0.4:
            return -1.0                      # creator is dumping
        real_sol = real_q / SOL
        if real_sol >= 5.0:
            s_mid = track.ago(slot, 300)
            if s_mid is None:
                return -1.0
            inflow300 = real_sol - s_mid[2] / SOL
            ratio = buy300 / max(sell300, 0.05)
            if inflow300 < 1.2 or ratio < 1.5:
                return -1.0
            sc = 1.5 * math.tanh(inflow300 / 5.0)
            sc += 1.1 * math.tanh((ratio - 1.5) / 2.5)
            sc += 0.7 * math.tanh(real_sol / 30.0)
            sc += 0.5 * math.tanh(buy300 / 8.0)
            if retention > 0.92:
                sc += 0.35
            if track.peak_real_q > 0 and real_q < track.peak_real_q * 0.8:
                sc -= 0.8                    # reserve already rolling over
            return sc
        # sniper/probe regime: young curve, judge launch inflow
        first = track.hist[0] if track.hist else None
        if first is None or slot - first[0] < 20 or age > 1500:
            return -1.0
        inflow = real_sol - first[2] / SOL
        span = max(1, slot - first[0])
        rate = inflow / span * 300.0
        mult = price / first[1] if first[1] > 0 else 1.0
        if mult > 4.0:
            return -1.0
        sc = 1.4 * math.tanh(rate / 1.5)
        sc += 0.6 * math.tanh(curve.trades / 40.0)
        sc += 0.5 * math.tanh((mult - 1.0) * 1.5)
        return sc

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        slot = state.slot
        curves = state.curves
        held = state.positions

        # refresh tape for mints named in this batch; full scan rarely
        changed = set()
        events = batch.get("events") if isinstance(batch, dict) else None
        if events:
            for ev in events:
                if isinstance(ev, dict) and ev.get("mint"):
                    changed.add(ev["mint"])
                    track = self.tracks.get(ev["mint"])
                    if track is None:
                        track = self.tracks[ev["mint"]] = Track()
                    if ev.get("creator"):
                        track.creator = ev["creator"]
                    if ev.get("event") == "TradeEvent":
                        try:
                            amt = int(ev.get("sol_amount") or 0) / SOL
                        except (TypeError, ValueError):
                            amt = 0.0
                        is_buy = bool(ev.get("is_buy"))
                        track.add_flow(slot, amt if is_buy else -amt,
                                       ev.get("user"), is_buy)
        if not changed or slot - self.last_full_scan >= 600:
            changed.update(curves.keys())
            self.last_full_scan = slot
        changed.update(held.keys())
        for mint in changed:
            curve = curves.get(mint)
            if curve is None:
                continue
            track = self.tracks.get(mint)
            if track is None:
                track = self.tracks[mint] = Track()
            track.sample(slot, _price(curve), curve.real_quote_reserves,
                         curve.trades)

        # reconcile our view with the harness account snapshot
        for mint in list(self.positions):
            if mint not in held:
                self.positions.pop(mint, None)
                self.distinct_done.add(mint)
                self.cooldown[mint] = slot + COOLDOWN_SLOTS
        equity = state.cash
        for mint, holding in held.items():
            curve = curves.get(mint)
            if curve is not None:
                equity += holding.token_amount * _price(curve)
        if equity > self.equity_peak:
            self.equity_peak = equity
        drawdown = 0.0
        if self.equity_peak > 0:
            drawdown = 1.0 - equity / self.equity_peak
        if drawdown < 0.20:
            self.dd_latched = False
        dd_flatten = drawdown >= DD_HARD and not self.dd_latched
        if dd_flatten:
            self.dd_latched = True

        orders = []
        free_cash = state.free_cash_lamports()
        max_orders = 16

        def buy(mint, quote):
            nonlocal free_cash
            quote = int(min(quote, state.max_buy_lamports(mint), free_cash))
            if quote < MIN_TICKET or len(orders) >= max_orders:
                return False
            orders.append({"side": "buy", "client_id": state.client_id(),
                           "mint": mint, "quote_lamports": quote,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free_cash -= quote + state.tx_fee_lamports()
            self.orders_sent += 1
            return True

        def sell(mint, frac):
            holding = held.get(mint)
            if holding is None or len(orders) >= max_orders:
                return False
            if self.pending_until.get(mint, 0) > slot:
                return False
            amount = int(holding.token_amount * frac)
            if amount <= 0:
                return False
            orders.append({"side": "sell", "client_id": state.client_id(),
                           "mint": mint, "token_amount": amount,
                           "max_slippage_bps": 10_000})
            self.orders_sent += 1
            self.pending_until[mint] = slot + 6
            return True

        # ---- exits first: freeing a seat beats opening a new one ----------
        for mint in sorted(held.keys()):
            curve = curves.get(mint)
            holding = held[mint]
            if curve is None:
                continue
            price = _price(curve)
            pos = self.positions.get(mint)
            if pos is None:
                pos = self.positions[mint] = Position(
                    slot, price, holding.cost_lamports)
            if price > pos.peak_price:
                pos.peak_price = price
            mult = price / pos.avg_price if pos.avg_price > 0 else 1.0
            pos.best_mult = max(pos.best_mult, mult)
            trail = TRAIL_BASE
            if pos.best_mult > 2.5:
                trail = min(0.95, TRAIL_BASE + 0.05)
            elif pos.best_mult > 1.6:
                trail = min(0.93, TRAIL_BASE + 0.03)
            reserve_collapse = False
            track = self.tracks.get(mint)
            if track is not None:
                past = track.ago(slot, 120)
                if past and curve.real_quote_reserves < past[2] * 0.55 \
                        and past[2] > 2 * SOL:
                    reserve_collapse = True
            if dd_flatten or curve.complete or reserve_collapse:
                sell(mint, 1.0)
            elif mult <= HARD_STOP:
                sell(mint, 1.0)
            elif price < pos.peak_price * trail and pos.best_mult > 1.08:
                sell(mint, 1.0)
            elif slot - pos.entry_slot > (1200 if pos.cost < int(0.15 * SOL) else TIME_STOP_SLOTS) and mult < 1.12:
                sell(mint, 1.0)
            elif mult >= 2.8 and pos.banked < 2:
                if sell(mint, 0.34):
                    pos.banked = 2
            elif mult >= 1.7 and pos.banked < 1:
                if sell(mint, 0.34):
                    pos.banked = 1

        # ---- accumulation: hammer 1%-of-reserve slices ---------------------
        # The harness caps ONE order at 1% of real reserve but allows 16
        # orders per batch, so conviction is expressed as slice count.
        # Fresh seats start smaller; a held coin that keeps confirming
        # (score holds, price above entry) earns a bigger seat, so size
        # concentrates in proven demand while losers stay cheap.
        if True:
            seats = 5 - state.committed_position_count()
            distinct = len(self.distinct_done | self.distinct_open | set(held))
            need_probes = distinct < TARGET_DISTINCT
            targets = []          # (priority, mint, is_held, score)
            for mint in held:
                curve = curves.get(mint)
                track = self.tracks.get(mint)
                pos = self.positions.get(mint)
                if curve is None or track is None or pos is None:
                    continue
                if curve.complete or pos.adds >= MAX_ADDS:
                    continue
                sc = self.score(slot, curve, track)
                price = _price(curve)
                if sc >= ADD_SCORE and price >= pos.avg_price * 0.97:
                    targets.append((sc + 0.8, mint, True, sc))
            if seats > 0:
                for mint in changed:
                    if mint in held or mint in self.positions:
                        continue
                    if self.cooldown.get(mint, 0) > slot:
                        continue
                    curve = curves.get(mint)
                    track = self.tracks.get(mint)
                    if curve is None or track is None:
                        continue
                    sc = self.score(slot, curve, track)
                    threshold = PROBE_SCORE if need_probes else ENTRY_SCORE
                    if sc >= threshold:
                        targets.append((sc, mint, False, sc))
            targets.sort(reverse=True)
            size_scale = 0.2 if drawdown >= DD_HARD else 0.45 if drawdown >= DD_SOFT else 1.0
            for _prio, mint, is_held, sc in targets:
                if len(orders) >= max_orders:
                    break
                if not is_held and seats <= 0:
                    continue
                curve = curves[mint]
                slice_q = state.max_buy_lamports(mint)
                if slice_q < MIN_TICKET:
                    continue
                pos = self.positions.get(mint)
                conviction = min(1.0, max(0.2, (sc - 0.2) / 2.4))
                if is_held and pos is not None:
                    mult = _price(curve) / pos.avg_price if pos.avg_price else 1.0
                    seat = min(SEAT_SOL * SOL, SEAT_CAP_FRAC * equity)
                    seat *= conviction * (1.0 if mult > 1.15 else 0.55)
                    already = pos.cost
                else:
                    if curve.real_quote_reserves >= 5 * SOL:
                        seat = min(FRESH_SEAT_SOL * SOL, 0.45 * equity) * conviction
                    else:
                        seat = PROBE_SEAT_SOL * SOL
                    if need_probes:
                        seat = max(seat, PROBE_Q)
                    already = 0
                seat = int(seat * size_scale)
                want = seat - already
                if want < MIN_TICKET:
                    continue
                slices = min(SLICES_PER_BATCH if is_held else FRESH_SLICES,
                             max(1, int(want / slice_q + 0.5)),
                             max_orders - len(orders))
                bought = 0
                for _ in range(slices):
                    if buy(mint, slice_q):
                        bought += slice_q
                    else:
                        break
                if bought:
                    if pos is None:
                        pos = self.positions[mint] = Position(
                            slot, _price(curve), bought)
                        seats -= 1
                        self.distinct_open.add(mint)
                    else:
                        pos.cost += bought
                        pos.adds += 1
                        pos.last_add_price = _price(curve)
        return orders


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
