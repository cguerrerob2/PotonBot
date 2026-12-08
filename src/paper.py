import json
import os
import tempfile
import time

import discord

from .logutil import log as _log


def log(msg: str):
    _log("PAPER", msg)


class PaperRules:
    def __init__(self, cfg: dict):
        self.start_balance = float(cfg.get("start_balance", 10000))
        self.position_pct = float(cfg.get("position_pct", 3)) / 100      # of current equity, per alert
        self.tp_x = float(cfg.get("take_profit_x", 2.0))
        self.tp_sell = float(cfg.get("take_profit_sell_pct", 75)) / 100  # rest = moonbag
        self.sl = 1 - float(cfg.get("stop_loss_pct", 50)) / 100          # before the take profit
        self.trail = float(cfg.get("moonbag_trailing_pct", 50)) / 100    # moonbag: exit -X% from its peak
        self.max_hold = float(cfg.get("max_hold_hours", 24)) * 3600
        self.fee = float(cfg.get("fee_pct", 1.5)) / 100                  # fees + slippage, per side
        self.backfill_days = float(cfg.get("backfill_days", 7))


def simulate(rows: list, entry: float, alert_ts: float, rules: PaperRules, final: bool) -> dict:
    """
    Replays one trade on 5m candles [ts, o, h, l, c, v] (oldest first, from the alert on).
    Rules: buy at the alert price; before the TP a stop loss; at TP sell part, the rest is a
    moonbag with a trailing stop; whatever is left closes at max_hold.
    If a candle touches both SL and TP we assume the SL happened first (conservative).
    Returns {"fills": [[ts, fraction_of_position, exit_x, reason]], "open": fraction, "mark": x}
    with exit_x relative to the entry price (before fees).
    """
    fills, remaining, tp_done, peak = [], 1.0, False, 0.0
    mark = 1.0
    for ts, o, h, l, c, v in rows:
        if ts - alert_ts > rules.max_hold:
            break
        hi, lo, close = h / entry, l / entry, c / entry
        mark = close
        if not tp_done:
            if lo <= rules.sl:
                fills.append([ts, remaining, min(rules.sl, o / entry), "SL"])
                remaining = 0.0
                break
            if hi >= rules.tp_x:
                fills.append([ts, rules.tp_sell, rules.tp_x, "TP"])
                remaining -= rules.tp_sell
                tp_done, peak = True, hi
            continue
        # stop from the peak of previous candles (within one candle we don't know if high or low came first)
        stop = peak * (1 - rules.trail)
        if lo <= stop and remaining > 1e-9:
            fills.append([ts, remaining, min(stop, o / entry), "MOON"])
            remaining = 0.0
            break
        peak = max(peak, hi)
    if remaining > 1e-9 and final and rows:
        fills.append([rows[-1][0], remaining, mark, "TIME"])
        remaining = 0.0
    return {"fills": fills, "open": round(remaining, 6), "mark": mark}


class PaperTrader:
    """
    $10K (fake) portfolio that buys every alert with a % of equity and exits by the rules above.
    Trades are replayed from scratch each time /trade is asked, so changing the rules in
    config.json re-runs the whole history. Finished trades are kept in data/paper.json (volume),
    so the history outlives the 7-day learning window.
    """

    def __init__(self, cfg: dict, path: str, version: int = 1):
        self.rules = PaperRules(cfg)
        self.path = path
        self.state = self._load()
        if "start_ts" not in self.state or self.state.get("v") != version:
            # new portfolio, or trades were priced with an older method: start over from the backfill
            self.state = {"start_ts": time.time() - self.rules.backfill_days * 86400, "trades": {}, "v": version}
            self._save()
        self.live = {}  # ca -> trade from the learner cache (not final yet / not evaluated yet)
        self.waiting = 0

    def _load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.path)
        except Exception as e:
            log(f"Could not save: {e}")

    # ---------------- fed by the learner ----------------

    def update(self, alerts: dict, cache: dict):
        """alerts: first alert per token in the window; cache: learner results (with 'rows')."""
        start = self.state["start_ts"]
        live, waiting = {}, 0
        for ca, a in alerts.items():
            if a["ts"] < start:
                continue
            r = cache.get(ca) or {}
            if r.get("v") != self.state.get("v"):
                r = {}  # priced with an older method: wait for the learner to re-evaluate it
            trade = {"ts": a["ts"], "symbol": a.get("symbol", ""), "url": a.get("url", "")}
            if "sim" in r:
                trade["sim"] = r["sim"]
            if r.get("final") and "sim" in r:
                self.state["trades"][ca] = trade
            elif "sim" in r or time.time() - a["ts"] < 2 * 3600:
                live[ca] = trade  # fresh alerts count as open at entry price until their first check
            else:
                waiting += 1  # older alert the learner hasn't priced yet (catch-up after a restart)
        self.live = live
        self.waiting = waiting
        self._save()

    # ---------------- portfolio replay ----------------

    def replay(self) -> dict:
        rules = self.rules
        trades = {**self.state["trades"], **self.live}
        events = []
        for ca, t in trades.items():
            events.append((t["ts"], 0, ca, None))
            for f in (t.get("sim") or {}).get("fills", []):
                events.append((max(f[0], t["ts"]), 1, ca, f))
        events.sort(key=lambda e: (e[0], e[1]))

        cash = rules.start_balance
        pos = {}  # ca -> {"cost": $, "left": fraction, "realized": $}
        peak_eq, max_dd, skipped = cash, 0.0, 0
        for ts, kind, ca, f in events:
            if kind == 0:
                equity_at_cost = cash + sum(p["cost"] * p["left"] for p in pos.values())
                size = min(cash, equity_at_cost * rules.position_pct)
                if size < 1:
                    skipped += 1
                    continue
                cash -= size
                pos[ca] = {"cost": size, "left": 1.0, "realized": 0.0, "ts": ts}
            elif ca in pos:
                p = pos[ca]
                frac = min(f[1], p["left"])
                gross = p["cost"] / (1 + rules.fee) * frac * f[2]
                proceeds = gross * (1 - rules.fee)
                cash += proceeds
                p["realized"] += proceeds
                p["left"] -= frac
                p.setdefault("exits", []).append(f[3])
            eq = cash + sum(p["cost"] * p["left"] for p in pos.values())
            peak_eq = max(peak_eq, eq)
            max_dd = max(max_dd, (peak_eq - eq) / peak_eq if peak_eq else 0)

        open_value, rows = 0.0, []
        for ca, p in pos.items():
            t = trades[ca]
            mark = (t.get("sim") or {}).get("mark", 1.0)
            value = p["cost"] / (1 + rules.fee) * p["left"] * mark * (1 - rules.fee) if p["left"] > 1e-9 else 0.0
            open_value += value
            pnl = p["realized"] + value - p["cost"]
            rows.append({"ca": ca, "symbol": t.get("symbol") or ca[:6] + "…", "url": t.get("url", ""), "ts": p["ts"],
                         "cost": p["cost"], "pnl": pnl, "pct": pnl / p["cost"], "open": p["left"] > 1e-9,
                         "value": value, "exits": p.get("exits", [])})
        equity = cash + open_value
        return {"cash": cash, "open_value": open_value, "equity": equity, "rows": rows,
                "max_dd": max_dd, "skipped": skipped, "start_ts": self.state["start_ts"]}

    # ---------------- /trade ----------------

    def trade_embed(self) -> discord.Embed:
        r = self.rules
        rep = self.replay()
        rows = rep["rows"]
        start = r.start_balance
        pnl = rep["equity"] - start
        color = 0x2ECC71 if pnl >= 0 else 0xE74C3C
        embed = discord.Embed(title="🤖 Poton paper trading", color=color)
        closed = [x for x in rows if not x["open"]]
        opened = [x for x in rows if x["open"]]
        wins = [x for x in closed if x["pnl"] > 0]
        losses = [x for x in closed if x["pnl"] <= 0]
        tp_hits = sum(1 for x in rows if "TP" in x["exits"])
        sl_hits = sum(1 for x in rows if "SL" in x["exits"])
        gross_win = sum(x["pnl"] for x in wins)
        gross_loss = -sum(x["pnl"] for x in losses)
        pf = f"{gross_win / gross_loss:.2f}" if gross_loss > 0 else "∞"
        days = max((time.time() - rep["start_ts"]) / 86400, 0.01)

        lines = [
            f"💼 **Equity: `${rep['equity']:,.2f}`** ({'+' if pnl >= 0 else ''}{pnl / start:.1%} · "
            f"{'+' if pnl >= 0 else '-'}${abs(pnl):,.2f})",
            f"💵 Cash `${rep['cash']:,.2f}` · 📦 In positions `${rep['open_value']:,.2f}` ({len(opened)} open)",
            f"🏁 Started with `${start:,.0f}` · {days:.1f} days · max drawdown `{rep['max_dd']:.1%}`",
            "",
            f"📊 Trades: `{len(rows)}` · closed `{len(closed)}` · "
            f"**WR `{len(wins) / len(closed):.0%}`**" if closed else f"📊 Trades: `{len(rows)}` (none closed yet)",
            f"🎯 Hit 2x (TP) `{tp_hits}` · 🛑 Stop loss `{sl_hits}` · profit factor `{pf}`",
        ]
        if wins and losses:
            lines.append(f"📈 Avg win `+{sum(x['pct'] for x in wins) / len(wins):.0%}` · "
                         f"📉 avg loss `{sum(x['pct'] for x in losses) / len(losses):.0%}`")
        if self.waiting:
            lines.append(f"⏳ `{self.waiting}` older alerts still being priced — they join the history as they're evaluated")
        embed.description = "\n".join(lines)

        def line(x):
            name = f"[${x['symbol']}]({x['url']})" if x.get("url") else f"${x['symbol']}"
            sign = "+" if x["pnl"] >= 0 else "-"
            return f"{name} `{sign}${abs(x['pnl']):,.0f}` ({x['pct']:+.0%})"

        if rows:
            ranked = sorted(rows, key=lambda x: x["pnl"])
            embed.add_field(name="🏆 Best trades", value="\n".join(line(x) for x in ranked[::-1][:5]), inline=True)
            embed.add_field(name="💀 Worst trades", value="\n".join(line(x) for x in ranked[:5]), inline=True)
        if opened:
            recent = sorted(opened, key=lambda x: x["ts"], reverse=True)[:6]
            embed.add_field(name=f"📦 Open positions ({len(opened)})", value="\n".join(line(x) for x in recent), inline=False)
        embed.set_footer(text=(
            f"Fake money · buys {r.position_pct:.0%} of equity per alert · sells {r.tp_sell:.0%} at {r.tp_x:g}x, "
            f"{1 - r.tp_sell:.0%} moonbag (trailing -{r.trail:.0%}) · stop -{1 - r.sl:.0%} · "
            f"{r.fee:.1%} fees+slippage per side · closes after {r.max_hold / 3600:g}h"))
        return embed
