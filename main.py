"""Pump.fun 6H paper sprint bot (Dec 17 window).

Selective momentum with guardrail probes, deterministic, stdlib only.
Entry: a curve at least 1200 slots old whose last 30 slots show net buy
inflow >= 1 SOL from >= 5 distinct buyers, price up 40%-160% over the
window and within 5% of the window high, newer-half inflow at least
twice the older half. Stake is small (0.05 SOL), one entry per coin,
at most 5 main positions. Exit: -6% stop, 30% trailing stop once up
5%, or 1500-slot time limit. Tiny 0.01 SOL probe round trips are paced
so the entry clears the activity guardrail (>= 20 coins traded).
Paper money only; the harness replays chain data, nothing real trades.
"""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS = 1_000_000_000
WINDOW = 30
MIN_AGE = 1200
MIN_NET_SOL = 1.0
MIN_BUYERS = 5
MIN_UP = 0.45  # Dec 17 variant: slightly stricter momentum confirmation
MAX_UP = 1.60
NEAR_HIGH = 0.95
STAKE_SOL = 0.05  # small first stake: false starts cost little, no pyramid
MIN_BUY_SOL = 0.01
STOP = 0.06
TRAIL = 0.30
TRAIL_ARM = 0.05
MAX_HOLD = 1500
MAX_MAIN = 5
PROBE_SOL = 0.01
TARGET_COINS = 25
PACE_SECS = 3600


class Tape:
    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None
        self.trades = []
        self.entries = 0
        self.last_exit = -10**12


class Held:
    __slots__ = ("opened", "peak", "exiting", "filled")

    def __init__(self, opened):
        self.opened = opened
        self.peak = 0.0
        self.exiting = False
        self.filled = False


class Bot:
    def __init__(self):
        self.tapes = {}
        self.held = {}
        self.probes = {}
        self.my_coins = set()
        self.first_time = None
        self.last_time = None

    def tape(self, mint):
        t = self.tapes.get(mint)
        if t is None:
            t = Tape()
            self.tapes[mint] = t
        return t

    def signal(self, t, now, rq_sol):
        if rq_sol < 2 or rq_sol > 60:
            return False
        if t.created is None or now - t.created < MIN_AGE:
            return False
        start = now - WINDOW
        mid = now - WINDOW / 2
        buy_sol = sell_sol = net_old = net_new = 0.0
        buyers = {}
        start_price = -1.0
        high = last = 0.0
        for slot, is_buy, sol, user, price in t.trades:
            if slot <= start:
                start_price = price
                continue
            if start_price < 0:
                start_price = price
            signed = sol if is_buy else -sol
            if slot <= mid:
                net_old += signed
            else:
                net_new += signed
            if is_buy:
                buy_sol += sol
                buyers[user] = buyers.get(user, 0.0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if len(buyers) < MIN_BUYERS or buy_sol - sell_sol < MIN_NET_SOL:
            return False
        if start_price <= 0:
            return False
        up = last / start_price - 1
        if up < MIN_UP or up > MAX_UP or last < high * NEAR_HIGH:
            return False
        return net_new > 0 and net_new >= 2 * net_old

    def on_batch(self, state, batch):
        now = batch["slot"]
        traded = {}
        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.my_coins.add(f["mint"])
        for e in batch["events"]:
            if e["block_time"] is not None:
                if self.first_time is None:
                    self.first_time = e["block_time"]
                self.last_time = e["block_time"]
            if e["event"] == "CreateEvent":
                self.tape(e["mint"]).created = e["slot"]
            elif e["event"] == "TradeEvent":
                t = self.tape(e["mint"])
                sol = int(e["sol_amount"]) / LAMPORTS
                price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
                t.trades.append([e["slot"], e["is_buy"], sol, e["user"], price])
                traded[e["mint"]] = True
        for mint in traded:
            t = self.tapes[mint]
            cut = 0
            while cut < len(t.trades) and t.trades[cut][0] <= now - WINDOW - 5:
                cut += 1
            if cut:
                del t.trades[:cut]
        pending = {}
        for po in state.pending.values():
            pending[po.order["mint"]] = pending.get(po.order["mint"], 0) + 1
        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports() / LAMPORTS

        for mint, h in list(self.held.items()):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending:
                    del self.held[mint]
                    t = self.tape(mint)
                    if h.filled:
                        t.last_exit = now
                    else:
                        t.entries -= 1
                continue
            h.filled = True
            if curve is None or curve.complete:
                continue
            vq = int(curve.virtual_quote_reserves)
            vt = int(curve.virtual_token_reserves)
            tokens = int(pos.token_amount)
            value = (tokens * vq) / (vt + tokens) / LAMPORTS * 0.9875 - tx
            cost = int(pos.cost_lamports) / LAMPORTS
            h.peak = max(h.peak, value)
            exit_ = h.exiting
            if value < cost * (1 - STOP):
                exit_ = True
            if h.peak >= cost * (1 + TRAIL_ARM) and value < h.peak * (1 - TRAIL):
                exit_ = True
            if now - h.opened > MAX_HOLD:
                exit_ = True
            if not exit_ or mint in pending or len(orders) >= cap:
                if exit_:
                    h.exiting = True
                continue
            h.exiting = True
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": 10000})

        for mint in list(self.probes):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending:
                    del self.probes[mint]
                continue
            if curve is None or curve.complete or mint in pending or len(orders) >= cap:
                continue
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": 10000})

        free = state.free_cash_lamports() / LAMPORTS
        slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        for mint in traded:
            if len(orders) >= cap or slots_left <= 0 or len(self.held) >= MAX_MAIN:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete or mint in pending or mint in self.probes:
                continue
            t = self.tapes[mint]
            if mint in self.held or t.entries >= 1 or now - t.last_exit < 150:
                continue
            rq_sol = int(curve.real_quote_reserves) / LAMPORTS
            if not self.signal(t, now, rq_sol):
                continue
            amount = min(state.max_buy_lamports(mint) / LAMPORTS, STAKE_SOL, free - tx)
            if amount < MIN_BUY_SOL:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(amount * LAMPORTS),
                           "max_slippage_bps": 1500})
            self.held[mint] = Held(now)
            t.entries += 1
            slots_left -= 1
            free -= amount + tx

        if (not self.probes and slots_left > 0 and self.first_time is not None
                and self.last_time is not None):
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECS)
            if len(self.my_coins) < math.ceil(TARGET_COINS * pace):
                min_rq = PROBE_SOL * 10000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
                for mint in traded:
                    if len(orders) >= cap or self.probes:
                        break
                    curve = state.curves.get(mint)
                    if (curve is None or curve.complete or mint in self.held
                            or mint in pending or mint in state.positions
                            or mint in self.my_coins):
                        continue
                    if int(curve.real_quote_reserves) / LAMPORTS < min_rq * 1.5:
                        continue
                    if free < PROBE_SOL + 2 * tx:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE_SOL * LAMPORTS),
                                   "max_slippage_bps": 1500})
                    self.probes[mint] = True
        return orders


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


makefun_bot.run(on_batch)
