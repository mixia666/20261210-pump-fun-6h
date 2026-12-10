"""Pump.fun 6h paper-trading bot (make.fun pumpfun-replay/v2).

Strategy: buy the dip after a confirmed run-up, exit on a staged rule set.

  * Entry: a coin must first prove a real run-up (its peak price reaches at
    least +40% over its creation price), then give some of it back (price
    pulls back at least 5% from that peak) and bounce at least 5% off the
    dip low while staying at least +10% above creation. It also needs at
    least 10 trades, at least 5 SOL of buy volume with buys at least 2x
    sells, at least 2 SOL of real reserves (so the 1%-of-reserves size cap
    allows a >= 0.02 SOL buy), and to be no older than 6_000 slots. Each
    coin is bought at most once, for min(0.15 SOL, the size cap). At most
    5 open positions.
  * Exit: sell the whole position when any rule fires: take profit at +20%
    over the entry price, trailing stop (arms at +12%, sells 5% below the
    peak), stop loss at -8% under entry, trend break (price falls back
    below the creation price), or a time stop after 10_000 slots held.
    A completed curve is never sold by hand; the harness closes it.
  * Determinism: integer cross-multiplication on virtual reserves only
    (price = virtual SOL reserves / virtual token reserves), no clock,
    no environment reads, no unseeded randomness, so two runs of the
    harness produce byte-identical action logs.

Paper money only. No real funds are traded.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters ---
RUN_UP_BPS = 4000          # peak must reach creation price * 1.40
PULLBACK_BPS = 500         # price must dip >= 5% below the peak
BOUNCE_BPS = 500           # ... then bounce >= 5% off the dip low
FLOOR_BPS = 1000           # ... while staying >= creation price * 1.10
MIN_TRADES = 10
MIN_REAL_SOL = 2 * SOL     # size cap then >= 0.02 SOL
MIN_BUY_VOLUME = 5 * SOL
MIN_BUY_SELL_NUM = 2       # buys >= 2x sells (2/1)
MIN_BUY_SELL_DEN = 1
MAX_ENTRY_AGE = 6000       # slots since creation
MAX_STAKE = 3 * SOL // 20  # 0.15 SOL per coin
MIN_STAKE = SOL // 50      # 0.02 SOL, the round-trip floor

# --- exit rules ---
TAKE_PROFIT_BPS = 2000     # +20% over entry
TRAIL_ARM_BPS = 1200       # trailing stop arms at +12%
TRAIL_DROP_BPS = 500       # sell 5% below the peak once armed
STOP_LOSS_BPS = 800        # -8% under entry
MAX_HOLD = 10000           # slots

BUY_SLIP_BPS = 800
SELL_SLIP_BPS = 400


def at_least(num, den, ref_num, ref_den, bps):
    """True when num/den >= ref * (1 + bps/10000), integer math only."""
    return num * ref_den * 10000 >= ref_num * den * (10000 + bps)


def at_most(num, den, ref_num, ref_den, bps):
    """True when num/den <= ref * (1 - bps/10000), integer math only."""
    return num * ref_den * 10000 <= ref_num * den * (10000 - bps)


class MintBook:
    """Per-mint tracking, keyed by mint in first-seen order."""

    __slots__ = (
        "mint", "born_num", "born_den", "peak_num", "peak_den",
        "dip_num", "dip_den", "trades", "buys", "sells", "done",
        "entry_num", "entry_den", "entry_slot", "high_num", "high_den",
        "born_slot",
    )

    def __init__(self, mint, num, den, slot):
        self.mint = mint
        self.born_num = num
        self.born_den = den
        self.peak_num = num
        self.peak_den = den
        self.dip_num = num
        self.dip_den = den
        self.trades = 0
        self.buys = 0
        self.sells = 0
        self.done = False
        self.entry_num = 0
        self.entry_den = 1
        self.entry_slot = 0
        self.high_num = 0
        self.high_den = 1
        self.born_slot = slot


BOOK = {}  # mint -> MintBook


def _price(curve):
    return curve.virtual_quote_reserves, curve.virtual_token_reserves


def _fold_fills(state, batch):
    """Reprice entries at what filled buys actually paid."""
    for fill in batch["fills"]:
        if fill["side"] != "buy" or fill["status"] != "filled":
            continue
        book = BOOK.get(fill["mint"])
        tokens = int(fill["token_amount"])
        quote = int(fill["quote_lamports"])
        if book is not None and tokens > 0:
            book.entry_num = quote
            book.entry_den = tokens
            book.entry_slot = state.slot
            book.high_num = quote
            book.high_den = tokens


def _fold_events(state, batch):
    """Update per-mint stats from this batch's events."""
    for event in batch["events"]:
        kind = event["event"]
        mint = event["mint"]
        if kind == "CreateEvent":
            if mint not in BOOK:
                BOOK[mint] = MintBook(
                    mint,
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                    int(event["slot"]),
                )
        elif kind == "TradeEvent":
            book = BOOK.get(mint)
            if book is None:
                curve = state.curves.get(mint)
                if curve is None:
                    continue
                num, den = _price(curve)
                book = MintBook(mint, num, den, state.slot)
                BOOK[mint] = book
            book.trades += 1
            if event["is_buy"]:
                book.buys += int(event["sol_amount"])
            else:
                book.sells += int(event["sol_amount"])
            curve = state.curves.get(mint)
            if curve is not None:
                num, den = _price(curve)
                if den:
                    if num * book.peak_den > book.peak_num * den:
                        book.peak_num, book.peak_den = num, den
                        book.dip_num, book.dip_den = num, den
                    elif num * book.dip_den < book.dip_num * den:
                        book.dip_num, book.dip_den = num, den
        elif kind == "CompleteEvent":
            book = BOOK.get(mint)
            if book is not None:
                book.done = True


def _exit_reason(book, num, den, slot):
    """Name of the exit rule that fires, or None."""
    if at_least(num, den, book.entry_num, book.entry_den, TAKE_PROFIT_BPS):
        return "take-profit"
    if at_least(book.high_num, book.high_den, book.entry_num, book.entry_den,
                TRAIL_ARM_BPS) and at_most(num, den, book.high_num,
                                            book.high_den, TRAIL_DROP_BPS):
        return "trailing"
    if at_most(num, den, book.entry_num, book.entry_den, STOP_LOSS_BPS):
        return "stop-loss"
    if at_most(num, den, book.born_num, book.born_den, 0):
        return "trend-break"
    if slot - book.entry_slot > MAX_HOLD:
        return "time-stop"
    return None


def _entry_ok(book, curve, slot):
    """All entry filters for one coin; marks it done when it ages out."""
    if book.trades < MIN_TRADES:
        return False
    if curve.real_quote_reserves < MIN_REAL_SOL:
        return False
    if book.buys < MIN_BUY_VOLUME:
        return False
    if book.buys * MIN_BUY_SELL_DEN < MIN_BUY_SELL_NUM * book.sells:
        return False
    num, den = _price(curve)
    if den == 0:
        return False
    if not at_least(book.peak_num, book.peak_den,
                    book.born_num, book.born_den, RUN_UP_BPS):
        return False
    if not at_most(num, den, book.peak_num, book.peak_den, PULLBACK_BPS):
        return False
    if not at_least(num, den, book.dip_num, book.dip_den, BOUNCE_BPS):
        return False
    if not at_least(num, den, book.born_num, book.born_den, FLOOR_BPS):
        return False
    if slot - book.born_slot > MAX_ENTRY_AGE:
        book.done = True
        return False
    return True


def _maybe_sell(book, curve, holding, slot):
    """Build the sell order when an exit rule fires, else None."""
    num, den = _price(curve)
    if den == 0:
        return None
    if num * book.high_den > book.high_num * den:
        book.high_num, book.high_den = num, den
    if _exit_reason(book, num, den, slot) is None:
        return None
    return {
        "side": "sell",
        "mint": book.mint,
        "token_amount": holding.token_amount,
        "max_slippage_bps": SELL_SLIP_BPS,
    }


def on_batch(state, batch):
    orders = []
    caps = state.hello["caps"]
    fee = state.tx_fee_lamports()
    cash = state.free_cash_lamports()
    room = caps["max_open_positions"] - state.committed_position_count()

    _fold_fills(state, batch)
    _fold_events(state, batch)

    selling = {p.order["mint"] for p in state.pending.values()
               if p.order["side"] == "sell"}

    # Exits: walk held positions in insertion order.
    for mint, holding in list(state.positions.items()):
        if mint in selling or len(orders) >= caps["max_orders_per_batch"]:
            continue
        book = BOOK.get(mint)
        curve = state.curves.get(mint)
        if book is None or curve is None or curve.complete:
            continue
        order = _maybe_sell(book, curve, holding, state.slot)
        if order is not None:
            orders.append(order)
            selling.add(mint)

    # Entries: coins seen in this batch, in event order, deduplicated.
    seen = []
    for event in batch["events"]:
        if event["mint"] not in seen:
            seen.append(event["mint"])
    for mint in seen:
        if room <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        book = BOOK.get(mint)
        if book is None or book.done:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            book.done = True
            continue
        if not _entry_ok(book, curve, state.slot):
            continue
        num, den = _price(curve)
        cap = state.max_buy_lamports(mint)
        stake = cap if cap < MAX_STAKE else MAX_STAKE
        if stake < MIN_STAKE:
            continue
        if cash < stake + fee:
            continue
        book.done = True
        book.entry_num, book.entry_den = num, den
        book.entry_slot = state.slot
        book.high_num, book.high_den = num, den
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIP_BPS,
        })
        cash -= stake + fee
        room -= 1

    return orders


def on_done(state, done):
    sys.stderr.write(
        "done: batches=%d cash=%d positions=%d mints_seen=%d\n"
        % (state.seq, state.cash, len(state.positions), len(BOOK))
    )


makefun_bot.run(on_batch, on_done=on_done)
