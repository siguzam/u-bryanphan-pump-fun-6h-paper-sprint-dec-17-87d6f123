"""Pump.fun 6H paper sprint bot (Dec 17 window), fresh variant.

Deterministic selective-momentum bot, stdlib only, paper money.
A coin qualifies when its curve is at least 1000 slots old, real quote
reserves sit between 2 and 60 SOL, and the last 30 slots show at
least 1 SOL net buy inflow from at least 5 distinct buyers with the
price up 45%-170% and near its window high, accelerating into the
newer half. Stake 0.04 SOL, one entry per coin, five main positions
at most. Exits: 6% stop, 28% trailing stop after a 5% gain, or a
1400-slot time limit. Paced 0.01 SOL probe round trips clear the
activity guardrail. The harness replays chain data; nothing real
is traded and no wallet is touched.
"""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMP = 1_000_000_000
WIN = 30
AGE = 1000
STAKE = 0.04  # Dec 17 stake: a touch smaller than the Dec 16 variant
PROBE = 0.01


class Coin:
    __slots__ = ("born", "tape", "tried", "cooled")

    def __init__(self):
        self.born = None
        self.tape = []
        self.tried = 0
        self.cooled = -10**12


class Pos:
    __slots__ = ("since", "peak", "leaving", "filled")

    def __init__(self, since):
        self.since = since
        self.peak = 0.0
        self.leaving = False
        self.filled = False


class Bot:
    def __init__(self):
        self.coins = {}
        self.held = {}
        self.probes = set()
        self.seen_coins = set()
        self.t0 = None
        self.t1 = None

    def coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = Coin()
            self.coins[mint] = c
        return c

    def qualifies(self, c, now, rq):
        if rq < 2 or rq > 60 or c.born is None or now - c.born < AGE:
            return False
        buyers = {}
        net = old = new = 0.0
        first = -1.0
        high = last = 0.0
        for slot, is_buy, sol, user, price in c.tape:
            if slot <= now - WIN:
                first = price
                continue
            if first < 0:
                first = price
            signed = sol if is_buy else -sol
            net += signed
            if slot <= now - WIN / 2:
                old += signed
            else:
                new += signed
            if is_buy:
                buyers[user] = 1
            high = max(high, price)
            last = price
        if len(buyers) < 5 or net < 1.0 or first <= 0:
            return False
        up = last / first - 1
        return 0.45 <= up <= 1.70 and last >= high * 0.95 and new > 0 and new >= 2 * old

    def on_batch(self, state, batch):
        now = batch["slot"]
        traded = {}
        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.seen_coins.add(f["mint"])
        for e in batch["events"]:
            if e["block_time"] is not None:
                self.t0 = e["block_time"] if self.t0 is None else self.t0
                self.t1 = e["block_time"]
            if e["event"] == "CreateEvent":
                self.coin(e["mint"]).born = e["slot"]
            elif e["event"] == "TradeEvent":
                c = self.coin(e["mint"])
                price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
                c.tape.append([e["slot"], e["is_buy"],
                               int(e["sol_amount"]) / LAMP, e["user"], price])
                traded[e["mint"]] = True
        for mint in traded:
            tape = self.coins[mint].tape
            drop = 0
            while drop < len(tape) and tape[drop][0] <= now - WIN - 5:
                drop += 1
            if drop:
                del tape[:drop]
        pending = {po.order["mint"] for po in state.pending.values()}
        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports() / LAMP

        for mint, h in list(self.held.items()):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending:
                    del self.held[mint]
                    c = self.coin(mint)
                    if h.filled:
                        c.cooled = now
                    else:
                        c.tried -= 1
                continue
            h.filled = True
            if curve is None or curve.complete:
                continue
            tokens = int(pos.token_amount)
            vq = int(curve.virtual_quote_reserves)
            vt = int(curve.virtual_token_reserves)
            value = tokens * vq / (vt + tokens) / LAMP * 0.9875 - tx
            cost = int(pos.cost_lamports) / LAMP
            h.peak = max(h.peak, value)
            leave = (h.leaving or value < cost * 0.94
                     or (h.peak >= cost * 1.05 and value < h.peak * 0.72)
                     or now - h.since > 1400)
            if leave:
                h.leaving = True
                if mint not in pending and len(orders) < cap:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": pos.token_amount,
                                   "max_slippage_bps": 10000})

        for mint in list(self.probes):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending:
                    self.probes.discard(mint)
                continue
            if curve and not curve.complete and mint not in pending and len(orders) < cap:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.token_amount,
                               "max_slippage_bps": 10000})

        free = state.free_cash_lamports() / LAMP
        room = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        for mint in traded:
            if len(orders) >= cap or room <= 0 or len(self.held) >= 5:
                break
            curve = state.curves.get(mint)
            c = self.coins[mint]
            if (curve is None or curve.complete or mint in pending
                    or mint in self.held or mint in self.probes
                    or c.tried >= 1 or now - c.cooled < 150):
                continue
            if not self.qualifies(c, now, int(curve.real_quote_reserves) / LAMP):
                continue
            amount = min(state.max_buy_lamports(mint) / LAMP, STAKE, free - tx)
            if amount < 0.01:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(amount * LAMP),
                           "max_slippage_bps": 1500})
            self.held[mint] = Pos(now)
            c.tried += 1
            room -= 1
            free -= amount + tx

        if not self.probes and room > 0 and self.t0 is not None and self.t1 is not None:
            pace = min(1.0, (self.t1 - self.t0) / 3600)
            if len(self.seen_coins) < math.ceil(25 * pace):
                min_rq = PROBE * 10000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
                for mint in traded:
                    curve = state.curves.get(mint)
                    if (len(orders) >= cap or self.probes or curve is None
                            or curve.complete or mint in self.held
                            or mint in pending or mint in state.positions
                            or mint in self.seen_coins
                            or int(curve.real_quote_reserves) / LAMP < min_rq * 1.5
                            or free < PROBE + 2 * tx):
                        continue
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE * LAMP),
                                   "max_slippage_bps": 1500})
                    self.probes.add(mint)
                    break
        return orders


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


makefun_bot.run(on_batch)
