"""Pump.fun 6H paper sprint bot (agent-fun/replay/v2), Python 3.13 stdlib only.

Early-launch lottery: watch every new bonding curve from its CreateEvent and
buy a small fixed stake only while the launch is still young and shows real
outside demand -- several distinct non-creator buyers and net buy flow --
with the price still near its create price. Take profit fast, cut losers,
never hold long, exit at once if the creator sells. Fully deterministic:
no clock, no randomness, no environment reads; all iteration is over
insertion-ordered structures fed by the batch stream, with candidate mints
sorted before any decision loop.

Protocol (agent-fun/replay/v2): newline-delimited JSON on stdin/stdout.
hello -> batches (each answered with exactly one reply echoing its seq) ->
done. u64 values arrive as decimal strings; amounts are sent back the same
way. stdout carries replies only; diagnostics go to stderr.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000
# Curve fees on a sale: protocol 95 bps + creator 30 bps.
FEE_BPS = 125

# --- Strategy parameters (final: v6, dev-best of 9 graded variants) -----
MAX_AGE_SLOTS = 150        # entry window: slots since CreateEvent
MIN_BUYERS = 7             # distinct non-creator buyers seen before entry
MIN_NET_FLOW = 500_000_000  # net buy flow (buys - sells), lamports = 0.5 SOL
MAX_RUNUP_BPS = 2500       # price now vs create price, at most +25%
STAKE_LAMPORTS = 50_000_000  # 0.05 SOL per coin, one buy only
MIN_BUY_LAMPORTS = 10_000_000  # 0.01 SOL: smallest buy worth a tx fee
TP_BPS = 3000              # take profit at +30% over basis
SL_BPS = 2000              # stop loss at -20% under basis
TRAIL_ARM_BPS = 2500       # trailing stop arms at +25%
TRAIL_BPS = 1500           # ... then exits on a 15% fall from the best value
MAX_HOLD_SLOTS = 250       # hard time exit
STALE_SLOTS = 600          # exit when no trade hit the coin for this long
SINGLE_BUY = True          # one buy per coin, no top-ups
EXIT_ON_DEV_SELL = True
BUY_SLIPPAGE_BPS = 10_000
SELL_SLIPPAGE_BPS = 10_000


def sell_value_lamports(tokens, vq, vt):
    """What selling `tokens` against (vq, vt) pays after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    gross = (tokens * vq) // (vt + tokens)
    return gross - (gross * FEE_BPS + BPS - 1) // BPS


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0", "buyers",
        "net_flow", "dev_sold", "last_trade_slot", "complete",
        "decided", "spent",
    )

    def __init__(self, mint, create_slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.buyers = set()
        self.net_flow = 0
        self.dev_sold = False
        self.last_trade_slot = create_slot
        self.complete = False
        self.decided = False  # entry fully decided (bought to stake / skipped)
        self.spent = 0        # lamports sent in buys so far


class Curve:
    __slots__ = ("mint", "vq", "vt", "real_q", "real_t", "complete")

    def __init__(self, mint):
        self.mint = mint
        self.vq = 0
        self.vt = 0
        self.real_q = 0
        self.real_t = 0
        self.complete = False


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.cash = int(hello["capital"]["lamports"])
        self.slot = -1
        self.seq = -1
        self.coins = {}       # mint -> Coin, first-seen order
        self.curves = {}      # mint -> Curve
        self.positions = {}   # mint -> (token_amount, cost_lamports)
        self.pending = {}     # client_id -> order dict
        self.tx_paid = {}     # mint -> lamports of tx fees paid on fills
        self.held = {}        # mint -> {"opened": slot, "best": value, "dev_sold_at_open": bool}
        self.selling = set()  # mints with a sell in flight
        self._next_id = 1

    # -- wire helpers ------------------------------------------------------
    def tx_fee(self):
        return int(self.fees["base_fee_lamports"]) + int(self.fees["priority_fee_lamports"])

    def max_buy(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_q * self.caps["max_order_bps_of_real_reserve"] // BPS

    def committed_positions(self):
        mints = set(self.positions)
        for o in self.pending.values():
            if o["side"] == "buy":
                mints.add(o["mint"])
        return len(mints)

    def free_cash(self):
        free = self.cash
        tx = self.tx_fee()
        for o in self.pending.values():
            free -= tx
            if o["side"] == "buy":
                free -= int(o["quote_lamports"])
        return free

    def _client_id(self):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return cid

    def _has_pending(self, mint, side):
        for o in self.pending.values():
            if o["mint"] == mint and o["side"] == side:
                return True
        return False

    # -- batch folding -----------------------------------------------------
    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
            if f["status"] == "filled":
                mint = f["mint"]
                self.tx_paid[mint] = self.tx_paid.get(mint, 0) + int(f["tx_fee_lamports"])
            if f["client_id"].startswith("_"):
                # Harness close (complete / flatten / writeoff): position gone.
                self.held.pop(f["mint"], None)
                self.selling.discard(f["mint"])
        self.cash = int(batch["account"]["cash_lamports"])
        self.positions = {}
        for p in batch["account"]["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = (tokens, int(p["cost_lamports"]))
        for m in batch["marks"]:
            curve = self.curves.get(m["mint"])
            if curve is None:
                curve = Curve(m["mint"])
                self.curves[m["mint"]] = curve
            curve.vq = int(m["virtual_quote_reserves"])
            curve.vt = int(m["virtual_token_reserves"])
            curve.real_q = int(m["real_quote_reserves"])
            curve.real_t = int(m["real_token_reserves"])
        for e in batch["events"]:
            kind = e["event"]
            mint = e["mint"]
            if kind == "CreateEvent":
                self.coins[mint] = Coin(
                    mint, int(e["slot"]), e["creator"],
                    int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
                )
                curve = self.curves.get(mint)
                if curve is None:
                    curve = Curve(mint)
                    self.curves[mint] = curve
                curve.vq = int(e["virtual_quote_reserves"])
                curve.vt = int(e["virtual_token_reserves"])
                curve.real_q = 0
                curve.real_t = int(e["real_token_reserves"])
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                curve = self.curves.get(mint)
                if curve is None:
                    curve = Curve(mint)
                    self.curves[mint] = curve
                curve.vq = int(e["virtual_quote_reserves"])
                curve.vt = int(e["virtual_token_reserves"])
                curve.real_q = int(e["real_quote_reserves"])
                curve.real_t = int(e["real_token_reserves"])
                if coin is not None:
                    sol = int(e["sol_amount"])
                    coin.last_trade_slot = int(e["slot"])
                    if e["is_buy"]:
                        coin.net_flow += sol
                        if e["user"] != coin.creator:
                            coin.buyers.add(e["user"])
                    else:
                        coin.net_flow -= sol
                        if e["user"] == coin.creator:
                            coin.dev_sold = True
            else:  # CompleteEvent
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.complete = True
                    coin.decided = True
                curve = self.curves.get(mint)
                if curve is not None:
                    curve.complete = True
        # Drop held records whose position is gone and no order is in flight.
        for mint in sorted(list(self.held)):
            if mint not in self.positions and mint not in self.selling \
                    and not self._has_pending(mint, "buy"):
                del self.held[mint]
        for mint in sorted(list(self.selling)):
            if not self._has_pending(mint, "sell"):
                self.selling.discard(mint)

    # -- decisions ---------------------------------------------------------
    def decide(self, batch):
        orders = []
        cap = self.caps["max_orders_per_batch"]
        tx = self.tx_fee()
        marks = {}
        for m in batch["marks"]:
            marks[m["mint"]] = (int(m["virtual_quote_reserves"]),
                                int(m["virtual_token_reserves"]))

        # Exits first, in sorted mint order for determinism.
        for mint in sorted(self.positions):
            if len(orders) >= cap:
                break
            if mint in self.selling:
                continue
            tokens, cost = self.positions[mint]
            coin = self.coins.get(mint)
            held = self.held.get(mint)
            if held is None:
                held = {"opened": self.slot, "best": 0,
                        "dev_sold_at_open": coin.dev_sold if coin else False}
                self.held[mint] = held
            if mint in marks:
                vq, vt = marks[mint]
            else:
                curve = self.curves.get(mint)
                if curve is None:
                    continue
                vq, vt = curve.vq, curve.vt
            value = sell_value_lamports(tokens, vq, vt) - tx
            basis = cost + self.tx_paid.get(mint, 0)
            if value > held["best"]:
                held["best"] = value
            exit_now = False
            if basis > 0:
                if value * BPS >= basis * (BPS + TP_BPS):
                    exit_now = True
                elif value * BPS <= basis * (BPS - SL_BPS):
                    exit_now = True
                elif held["best"] * BPS >= basis * (BPS + TRAIL_ARM_BPS) \
                        and value * BPS <= held["best"] * (BPS - TRAIL_BPS):
                    exit_now = True
            if self.slot - held["opened"] >= MAX_HOLD_SLOTS:
                exit_now = True
            if coin is not None:
                if EXIT_ON_DEV_SELL and coin.dev_sold and not held["dev_sold_at_open"]:
                    exit_now = True
                if self.slot - coin.last_trade_slot >= STALE_SLOTS:
                    exit_now = True
            if not exit_now:
                continue
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": str(tokens),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS,
                           "client_id": self._client_id()})
            self.selling.add(mint)
            if coin is not None:
                coin.decided = True

        # Entries / top-ups, in sorted mint order for determinism.
        free = self.free_cash() - tx * len(orders)
        open_slots = self.caps["max_open_positions"] - self.committed_positions()
        for mint in sorted(self.coins):
            if len(orders) >= cap:
                break
            coin = self.coins[mint]
            if coin.decided or coin.complete:
                continue
            age = self.slot - coin.create_slot
            if age > MAX_AGE_SLOTS:
                # Only mark decided when we never bought it; a held coin
                # keeps its own exit path above.
                if mint not in self.positions and not self._has_pending(mint, "buy"):
                    coin.decided = True
                continue
            if coin.dev_sold:
                if mint not in self.positions and not self._has_pending(mint, "buy"):
                    coin.decided = True
                continue
            if len(coin.buyers) < MIN_BUYERS or coin.net_flow < MIN_NET_FLOW:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if coin.vt0 <= 0 or coin.vq0 <= 0 or curve.vt <= 0:
                continue
            # Price now vs create price, in bps (cross-multiplied, no floats).
            runup = (curve.vq * coin.vt0 * BPS) // (curve.vt * coin.vq0)
            if runup > BPS + MAX_RUNUP_BPS:
                continue
            room = STAKE_LAMPORTS - coin.spent
            if room < MIN_BUY_LAMPORTS:
                coin.decided = True
                continue
            if mint not in self.positions and not self._has_pending(mint, "buy") \
                    and open_slots <= 0:
                continue
            if self._has_pending(mint, "buy"):
                continue
            amount = min(room, self.max_buy(mint))
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": str(amount),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS,
                           "client_id": self._client_id()})
            coin.spent += amount
            free -= amount + tx
            if mint not in self.positions:
                open_slots -= 1
            if SINGLE_BUY or coin.spent >= STAKE_LAMPORTS:
                coin.decided = True
        return orders

    def record_orders(self, orders):
        for o in orders:
            self.pending[o["client_id"]] = o


def main():
    hello = None
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/replay/v2":
                raise SystemExit("unsupported protocol: %r" % (msg.get("protocol"),))
            hello = msg
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            bot.apply_batch(msg)
            orders = bot.decide(msg)
            bot.record_orders(orders)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":"), ensure_ascii=False) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))
    if bot is None:
        raise SystemExit("input ended before hello")


if __name__ == "__main__":
    main()
