#!/usr/bin/env python3
"""Pump.fun 6H Paper Sprint bot (agent-fun/replay/v2).

Reads hello/batch/done NDJSON on stdin, answers one reply per batch on stdout.
Strategy: momentum-burst entries on bonding-curve coins with real buy pressure,
size capped by the harness's 1%-of-real-reserve order cap, exits by take-profit
ladder, trailing stop, hard stop, stall/rug guards. Deterministic, stdlib only.
"""
import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

DEFAULT_PARAMS = {
    # probe entry
    "probe_rq_sol": 7.0,
    "probe_max_mult": 3.2,
    "probe_min_trades": 6,
    "probe_min_buyers": 6,
    "probe_max_sells": 4,
    "probe_max_age_s": 600,
    "probe_up20_min": 0.03,
    "probe_sol": 0.15,
    # scale-in ladder: (rq_sol threshold, min price ratio vs avg entry, sol)
    "add_rungs": [(20.0, 1.30, 0.30), (35.0, 1.70, 0.40), (55.0, 2.20, 0.50)],
    "max_cost_per_mint_sol": 1.30,
    "min_buy_sol": 0.012,
    "rq_cap_frac": 0.0095,
    "cash_reserve_sol": 0.3,
    # exits (net-of-fee ratio vs cost)
    "hard_stop_ratio": 0.66,
    "rq_collapse_frac": 0.30,
    "rq_collapse_min_sol": 4.0,
    "rq_collapse_max_ratio": 1.3,
    "trail_arm_ratio": 2.5,
    "trail_frac": 0.55,
    "trail_big_ratio": 4.0,
    "trail_frac_big": 0.65,
    "tp1_ratio": 2.5,
    "tp1_frac": 0.40,
    "tp2_ratio": 4.0,
    "tp2_frac": 0.40,
    "idle_s": 120,
    "idle_max_ratio": 1.3,
    "dead_s": 300,
    "max_hold_s": 2700,
    "progress_s": 60,
    "progress_rq_mult": 1.25,
    "progress_max_ratio": 1.15,
    "swap_min_score": 26.0,
    "reserve_slot_score": 30.0,
    "flow_window_s": 15,
    "flow_sell_mult": 2.5,
    "flow_min_sell_sol": 0.5,
    "flow_down_min": 0.15,
    "flow_max_ratio": 1.6,
    "swap_min_held_s": 20,
    # pacing / cooldown
    "cooldown_s": 600,
    "max_entries_per_mint": 2,
    "pace1_after_s": 9000,
    "pace1_trips": 10,
    "pace2_after_s": 14400,
    "pace2_trips": 15,
    # slippage bps
    "adapt_window": 12,
    "adapt_min_trips": 8,
    "adapt_scale": 1.0,
    "brake_levels": [(8.5, 1.0), (7.5, 0.6), (0.0, 0.3)],
    "buy_slip_bps": 2500,
    "exit_slip_bps": 10000,
}


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


class MintState:
    __slots__ = ("mint", "create_ts", "p0", "creator", "trades", "last_price",
                 "last_rq", "last_trade_ts", "peak_price", "peak_rq", "complete",
                 "entries", "cooldown_until", "n_trades", "n_buys", "n_sells",
                 "buyers")

    def __init__(self, mint, create_ts, p0, creator):
        self.mint = mint
        self.create_ts = create_ts
        self.p0 = p0
        self.creator = creator
        self.trades = deque()  # (ts, is_buy, q_lamports, user, price, rq_lamports)
        self.last_price = p0
        self.last_rq = 0
        self.last_trade_ts = create_ts
        self.peak_price = p0
        self.peak_rq = 0
        self.complete = False
        self.entries = 0
        self.cooldown_until = 0
        self.n_trades = 0
        self.n_buys = 0
        self.n_sells = 0
        self.buyers = set()


class PosState:
    __slots__ = ("mint", "entry_ts", "peak_ratio", "peak_rq", "rungs_done",
                 "tp1_done", "tp2_done", "entry_rq", "ratio")

    def __init__(self, mint, ts):
        self.mint = mint
        self.entry_ts = ts
        self.peak_ratio = 1.0
        self.peak_rq = 0
        self.rungs_done = 0
        self.tp1_done = False
        self.tp2_done = False
        self.entry_rq = 0
        self.ratio = 1.0


class Strategy:
    def __init__(self, params=None):
        self.p = dict(DEFAULT_PARAMS)
        if params:
            self.p.update(params)
        self.mints = {}
        self.pos = {}
        self.cash = 10 * LAMPORTS
        self.positions = {}  # mint -> (tokens, cost)
        self.max_open = 5
        self.max_orders = 16
        self.tx_fee = 105000
        self.fee_bps = 95
        self.creator_bps = 30
        self.now = 0
        self.t_start = None
        self.counter = 0
        self.round_trips = 0
        self.pending_buy = {}  # mint -> client_id of unresolved buy
        self.pending_sell = {}  # mint -> client_id of unresolved sell
        self.trip_pnls = deque()  # realized pnl (lamports) of recent closed trips
        self.mint_flow = {}  # mint -> [spent, received] lamports for open trip

    # ---------- helpers ----------
    def _cid(self):
        self.counter += 1
        return "o%d" % self.counter

    def _price(self, vq, vt):
        return (vq / vt) if vt > 0 else 0.0

    def _sell_net(self, tokens, vq, vt, rq):
        """Net lamports from selling `tokens` against reserves (curve+tx fees)."""
        if tokens <= 0 or vt <= 0:
            return 0
        q = (tokens * vq) // (vt + tokens)
        if q > rq:
            q = rq
        fee = -(-q * self.fee_bps // 10000)
        cfee = -(-q * self.creator_bps // 10000)
        return q - fee - cfee - self.tx_fee

    def _window_stats(self, ms, window_s):
        """(buy_vol, sell_vol, n_buys, buyers, price_then, max_sell_q) over window."""
        cutoff = self.now - window_s
        buy_vol = 0
        sell_vol = 0
        n_buys = 0
        buyers = set()
        price_then = None
        max_sell = 0
        for (ts, is_buy, q, user, price, rq) in ms.trades:
            if ts < cutoff:
                price_then = price
                continue
            if price_then is None:
                price_then = price
            if is_buy:
                buy_vol += q
                n_buys += 1
                buyers.add(user)
            else:
                sell_vol += q
                if q > max_sell:
                    max_sell = q
        return buy_vol, sell_vol, n_buys, len(buyers), price_then, max_sell

    def _brake_scale(self, marks):
        """Scale order sizes down as equity (cash + close value of positions) falls."""
        eq = self.cash
        for mint, (tokens, cost) in self.positions.items():
            mk = marks.get(mint)
            if mk is not None and tokens > 0:
                net = self._sell_net(tokens, _int(mk.get("virtual_quote_reserves")),
                                     _int(mk.get("virtual_token_reserves")),
                                     _int(mk.get("real_quote_reserves")))
                if net > 0:
                    eq += net
            else:
                eq += cost
        eq_sol = eq / LAMPORTS
        for floor, scale in self.p["brake_levels"]:
            if eq_sol >= floor:
                return scale
        return 0.2

    def _adapt_scale(self):
        if len(self.trip_pnls) >= self.p["adapt_min_trips"] and sum(self.trip_pnls) < 0:
            return self.p["adapt_scale"]
        return 1.0

    def _pace_level(self):
        if self.t_start is None:
            return 0
        elapsed = self.now - self.t_start
        done = self.round_trips + len(self.positions)
        if elapsed >= self.p["pace2_after_s"] and done < self.p["pace2_trips"]:
            return 2
        if elapsed >= self.p["pace1_after_s"] and done < self.p["pace1_trips"]:
            return 1
        return 0

    # ---------- protocol ----------
    def on_hello(self, msg):
        try:
            self.cash = _int(msg.get("capital", {}).get("lamports"), self.cash)
            caps = msg.get("caps", {})
            self.max_open = _int(caps.get("max_open_positions"), 5) or 5
            self.max_orders = _int(caps.get("max_orders_per_batch"), 16) or 16
            fees = msg.get("fees", {})
            self.fee_bps = _int(fees.get("protocol_bps_fallback"), 95)
            self.creator_bps = _int(fees.get("creator_bps_fallback"), 30)
            self.tx_fee = _int(fees.get("base_fee_lamports"), 5000) + _int(
                fees.get("priority_fee_lamports"), 100000)
        except Exception:
            pass

    def on_batch(self, batch):
        orders = []
        try:
            orders = self._decide(batch)
        except Exception:
            orders = []
        return orders[: self.max_orders]

    def _decide(self, batch):
        p = self.p
        events = batch.get("events") or []
        marks = {}
        for mk in batch.get("marks") or []:
            try:
                marks[mk["mint"]] = mk
            except Exception:
                continue
        acct = batch.get("account") or {}
        self.cash = _int(acct.get("cash_lamports"), self.cash)
        new_positions = {}
        for pos in acct.get("positions") or []:
            try:
                new_positions[pos["mint"]] = (_int(pos["token_amount"]),
                                               _int(pos["cost_lamports"]))
            except Exception:
                continue
        # round-trip bookkeeping: positions that vanished
        for mint in list(self.positions.keys()):
            if mint not in new_positions:
                self.round_trips += 1
                flow = self.mint_flow.pop(mint, None)
                if flow is not None:
                    self.trip_pnls.append(flow[1] - flow[0])
                    while len(self.trip_pnls) > self.p["adapt_window"]:
                        self.trip_pnls.popleft()
                ms = self.mints.get(mint)
                if ms is not None:
                    ms.cooldown_until = self.now + p["cooldown_s"]
                self.pos.pop(mint, None)
        self.positions = new_positions
        # resolve pending orders from fills
        for f in batch.get("fills") or []:
            try:
                cid = f.get("client_id")
                mint = f.get("mint")
                if self.pending_buy.get(mint) == cid:
                    del self.pending_buy[mint]
                    if f.get("status") == "filled":
                        ms = self.mints.get(mint)
                        if ms is not None:
                            ms.entries += 1
                        if mint not in self.pos:
                            self.pos[mint] = PosState(mint, self.now)
                            if ms is not None:
                                self.pos[mint].entry_rq = ms.last_rq
                if self.pending_sell.get(mint) == cid:
                    del self.pending_sell[mint]
                if f.get("status") == "filled":
                    fl = self.mint_flow.setdefault(mint, [0, 0])
                    if f.get("side") == "buy":
                        fl[0] += _int(f.get("quote_lamports")) + _int(f.get("tx_fee_lamports"))
                    else:
                        fl[1] += _int(f.get("quote_lamports")) - _int(f.get("tx_fee_lamports"))
            except Exception:
                continue

        touched = []
        for e in events:
            try:
                ev = e.get("event")
                mint = e.get("mint")
                if not mint:
                    continue
                ts = _int(e.get("timestamp"))
                if ts > self.now:
                    self.now = ts
                if self.t_start is None:
                    self.t_start = self.now
                if ev == "CreateEvent":
                    vq = _int(e.get("virtual_quote_reserves"))
                    vt = _int(e.get("virtual_token_reserves"))
                    p0 = self._price(vq, vt)
                    if p0 > 0 and mint not in self.mints:
                        self.mints[mint] = MintState(mint, ts, p0, e.get("creator"))
                elif ev == "TradeEvent":
                    ms = self.mints.get(mint)
                    if ms is None:
                        vq = _int(e.get("virtual_quote_reserves"))
                        vt = _int(e.get("virtual_token_reserves"))
                        p0 = self._price(vq, vt)
                        if p0 <= 0:
                            continue
                        ms = MintState(mint, ts, p0, e.get("creator"))
                        self.mints[mint] = ms
                    vq = _int(e.get("virtual_quote_reserves"))
                    vt = _int(e.get("virtual_token_reserves"))
                    rq = _int(e.get("real_quote_reserves"))
                    price = self._price(vq, vt)
                    if price <= 0:
                        continue
                    is_buy = bool(e.get("is_buy"))
                    ms.trades.append((ts, is_buy,
                                      _int(e.get("quote_amount")),
                                      e.get("user"), price, rq))
                    ms.n_trades += 1
                    if is_buy:
                        ms.n_buys += 1
                        ms.buyers.add(e.get("user"))
                    else:
                        ms.n_sells += 1
                    if rq > ms.peak_rq:
                        ms.peak_rq = rq
                    ms.last_price = price
                    ms.last_rq = rq
                    ms.last_trade_ts = ts
                    if price > ms.peak_price:
                        ms.peak_price = price
                    touched.append(mint)
                elif ev == "CompleteEvent":
                    ms = self.mints.get(mint)
                    if ms is not None:
                        ms.complete = True
            except Exception:
                continue
        if self.t_start is None and self.now:
            self.t_start = self.now

        # prune old trades of touched mints
        for mint in set(touched):
            ms = self.mints.get(mint)
            if ms is None:
                continue
            cutoff = self.now - 600
            while ms.trades and ms.trades[0][0] < cutoff:
                ms.trades.popleft()

        orders = []
        # ---- exits first ----
        for mint, (tokens, cost) in list(self.positions.items()):
            ms = self.mints.get(mint)
            if ms is None or tokens <= 0 or cost <= 0:
                continue
            if mint in self.pending_sell:
                continue
            ps = self.pos.get(mint)
            if ps is None:
                ps = PosState(mint, self.now)
                self.pos[mint] = ps
            mk = marks.get(mint)
            if mk is not None:
                vq = _int(mk.get("virtual_quote_reserves"))
                vt = _int(mk.get("virtual_token_reserves"))
                rq = _int(mk.get("real_quote_reserves"))
            else:
                vq = vt = rq = 0
            if vt > 0:
                net = self._sell_net(tokens, vq, vt, rq)
                ratio = net / cost if cost > 0 else 0.0
            else:
                ratio = ps.peak_ratio
                rq = ms.last_rq
            if ratio > ps.peak_ratio:
                ps.peak_ratio = ratio
            if rq > ps.peak_rq:
                ps.peak_rq = rq
            ps.ratio = ratio
            sell_frac = 0.0
            held_s = self.now - ps.entry_ts
            idle_s = self.now - ms.last_trade_ts
            collapse_line = max(p["rq_collapse_min_sol"] * LAMPORTS,
                                ps.peak_rq * p["rq_collapse_frac"])
            fbv, fsv, fnb, fby, fpt, _ = self._window_stats(ms, p["flow_window_s"])
            fdown = (1.0 - ms.last_price / fpt) if fpt else 0.0
            if (fsv >= p["flow_sell_mult"] * max(fbv, 1) and
                    fsv >= p["flow_min_sell_sol"] * LAMPORTS and
                    fdown >= p["flow_down_min"] and ratio < p["flow_max_ratio"]):
                sell_frac = 1.0
            elif ratio <= p["hard_stop_ratio"]:
                sell_frac = 1.0
            elif rq > 0 and rq <= collapse_line and ratio < p["rq_collapse_max_ratio"]:
                sell_frac = 1.0
            elif ps.peak_ratio >= p["trail_big_ratio"] and ratio <= ps.peak_ratio * p["trail_frac_big"]:
                sell_frac = 1.0
            elif ps.peak_ratio >= p["trail_arm_ratio"] and ratio <= ps.peak_ratio * p["trail_frac"]:
                sell_frac = 1.0
            elif not ps.tp2_done and ratio >= p["tp2_ratio"]:
                sell_frac = p["tp2_frac"]
                ps.tp2_done = True
                ps.tp1_done = True
            elif not ps.tp1_done and ratio >= p["tp1_ratio"]:
                sell_frac = p["tp1_frac"]
                ps.tp1_done = True
            elif idle_s >= p["dead_s"]:
                sell_frac = 1.0
            elif idle_s >= p["idle_s"] and ratio < p["idle_max_ratio"]:
                sell_frac = 1.0
            elif (held_s >= p["progress_s"] and ps.rungs_done == 0 and
                  ps.entry_rq > 0 and rq < ps.entry_rq * p["progress_rq_mult"] and
                  ratio < p["progress_max_ratio"]):
                sell_frac = 1.0
            elif held_s >= p["max_hold_s"]:
                sell_frac = 1.0
            if sell_frac > 0:
                amt = int(tokens * sell_frac)
                if amt > 0:
                    cid = self._cid()
                    orders.append({"side": "sell", "client_id": cid,
                                   "mint": mint, "token_amount": str(amt),
                                   "max_slippage_bps": int(p["exit_slip_bps"])})
                    self.pending_sell[mint] = cid
                    if sell_frac >= 1.0:
                        ms.cooldown_until = self.now + p["cooldown_s"]

        # ---- scale-in ladder for held mints ----
        brake = self._brake_scale(marks)
        cash_avail = self.cash - int(p["cash_reserve_sol"] * LAMPORTS)
        for mint, (tokens, cost) in list(self.positions.items()):
            if len(orders) >= self.max_orders:
                break
            ms = self.mints.get(mint)
            ps = self.pos.get(mint)
            if ms is None or ps is None or ms.complete:
                continue
            if mint in self.pending_buy or mint in self.pending_sell:
                continue
            if ps.rungs_done >= len(p["add_rungs"]):
                continue
            if cost >= p["max_cost_per_mint_sol"] * LAMPORTS:
                continue
            rq_sol = ms.last_rq / LAMPORTS
            rung_rq, rung_ratio, rung_sol = p["add_rungs"][ps.rungs_done]
            if rq_sol < rung_rq:
                continue
            mk = marks.get(mint)
            if mk is None or cost <= 0:
                continue
            net = self._sell_net(tokens, _int(mk.get("virtual_quote_reserves")),
                                 _int(mk.get("virtual_token_reserves")),
                                 _int(mk.get("real_quote_reserves")))
            if net / cost < rung_ratio:
                continue
            cap = int(ms.last_rq * p["rq_cap_frac"])
            spend = min(cap, int(rung_sol * brake * LAMPORTS),
                        int(p["max_cost_per_mint_sol"] * LAMPORTS) - cost)
            if spend < int(p["min_buy_sol"] * LAMPORTS):
                continue
            if spend + self.tx_fee > cash_avail:
                continue
            cid = self._cid()
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(int(spend)),
                           "max_slippage_bps": int(p["buy_slip_bps"])})
            self.pending_buy[mint] = cid
            cash_avail -= spend + self.tx_fee
            ps.rungs_done += 1

        # ---- probe entries ----
        pace = self._pace_level()
        open_slots = self.max_open - len(self.positions)
        if pace == 1:
            probe_rq, probe_buyers = 5.0, 4
        elif pace == 2:
            probe_rq, probe_buyers = 4.0, 4
        else:
            probe_rq, probe_buyers = p["probe_rq_sol"], p["probe_min_buyers"]
        cands = []
        for mint in set(touched):
            ms = self.mints.get(mint)
            if ms is None or ms.complete or mint in self.positions:
                continue
            age = self.now - ms.create_ts
            if age > p["probe_max_age_s"]:
                continue
            if self.now < ms.cooldown_until:
                continue
            if ms.entries >= p["max_entries_per_mint"]:
                continue
            if mint in self.pending_buy or mint in self.pending_sell:
                continue
            rq_sol = ms.last_rq / LAMPORTS
            if rq_sol < probe_rq:
                continue
            mult = ms.last_price / ms.p0 if ms.p0 > 0 else 0.0
            if mult > p["probe_max_mult"] or mult <= 0:
                continue
            if ms.n_trades < p["probe_min_trades"]:
                continue
            if len(ms.buyers) < probe_buyers:
                continue
            if ms.n_sells > p["probe_max_sells"]:
                continue
            _, _, _, _, price_then, _ = self._window_stats(ms, 20)
            up20 = (ms.last_price / price_then - 1.0) if price_then else 0.0
            if up20 < p["probe_up20_min"]:
                continue
            score = min(rq_sol, 30.0) + len(ms.buyers) * 0.5 + up20 * 10
            cands.append((score, mint))
        cands.sort(key=lambda x: -x[0])
        for score, mint in cands:
            if len(orders) >= self.max_orders:
                break
            if open_slots == 1 and score < p["reserve_slot_score"] and pace == 0:
                continue
            if open_slots <= 0:
                # swap out the weakest stagnant position for a strong candidate
                if score < p["swap_min_score"]:
                    continue
                weak = None
                weak_ratio = None
                for wm, (wtok, wcost) in self.positions.items():
                    if wm in self.pending_sell:
                        continue
                    wps = self.pos.get(wm)
                    if wps is None:
                        continue
                    if wps.rungs_done > 0 and wps.ratio >= 0.85:
                        continue
                    if self.now - wps.entry_ts < p["swap_min_held_s"]:
                        continue
                    if wps.ratio >= 1.25:
                        continue
                    if weak_ratio is None or wps.ratio < weak_ratio:
                        weak, weak_ratio = wm, wps.ratio
                if weak is None:
                    continue
                wtok, wcost = self.positions[weak]
                cid = self._cid()
                orders.append({"side": "sell", "client_id": cid, "mint": weak,
                               "token_amount": str(wtok),
                               "max_slippage_bps": int(p["exit_slip_bps"])})
                self.pending_sell[weak] = cid
                wms = self.mints.get(weak)
                if wms is not None:
                    wms.cooldown_until = self.now + p["cooldown_s"]
                open_slots += 1
            ms = self.mints[mint]
            cap = int(ms.last_rq * p["rq_cap_frac"])
            spend = min(cap, int(p["probe_sol"] * brake * LAMPORTS))
            if spend < int(p["min_buy_sol"] * LAMPORTS):
                continue
            if spend + self.tx_fee > cash_avail:
                continue
            cid = self._cid()
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(int(spend)),
                           "max_slippage_bps": int(p["buy_slip_bps"])})
            self.pending_buy[mint] = cid
            cash_avail -= spend + self.tx_fee
            open_slots -= 1
        return orders


def main():
    strat = Strategy()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        try:
            t = msg.get("type")
            if t == "hello":
                strat.on_hello(msg)
            elif t == "batch":
                orders = strat.on_batch(msg)
                out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                      "orders": orders}) + "\n")
                out.flush()
            elif t == "done":
                break
        except Exception:
            try:
                if msg.get("type") == "batch":
                    out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                          "orders": []}) + "\n")
                    out.flush()
            except Exception:
                pass


if __name__ == "__main__":
    main()
