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
        # size per alert, % of equity, by traders in AT the first alert (not counting later re-alerts)
        self.pct_3 = float(cfg.get("position_pct_3_traders", cfg.get("position_pct", 3))) / 100
        self.pct_4 = float(cfg.get("position_pct_4plus_traders", cfg.get("position_pct", 3))) / 100
        # size scales with the traders' learned score (avg vs a typical 0.85), within these bounds
        self.score_sizing = bool(cfg.get("score_sizing", True))
        self.min_avg_score = float(cfg.get("min_avg_score", 0))          # skip alerts below this
        self.tp_x = float(cfg.get("take_profit_x", 2.0))
        self.tp_sell = float(cfg.get("take_profit_sell_pct", 75)) / 100  # rest = moonbag
        self.sl = 1 - float(cfg.get("stop_loss_pct", 50)) / 100          # before the take profit
        self.trail = float(cfg.get("moonbag_trailing_pct", 50)) / 100    # moonbag: exit -X% from its peak
        self.ts_min = float(cfg.get("time_stop_minutes", 0)) * 60        # 0 = off
        self.ts_x = float(cfg.get("time_stop_min_x", 1.2))               # ...unless it touched this by then
        self.max_hold = float(cfg.get("max_hold_hours", 24)) * 3600
        self.fee = float(cfg.get("fee_pct", 1.5)) / 100                  # fees + slippage, per side
        self.backfill_days = float(cfg.get("backfill_days", 7))
        f = cfg.get("filters") or {}
        self.skip_mint_freeze = bool(f.get("skip_mint_or_freeze_authority", True))
        self.skip_creator_rugged = bool(f.get("skip_creator_rugged_before", True))
        self.max_rug_score = float(f.get("max_rugcheck_score", 101))     # RugCheck 0-100, higher = riskier
        self.max_top10 = float(f.get("max_top10_pct", 101))              # top 10 holders % (pool excluded)
        self.max_dev_pct = float(f.get("max_dev_pct", 101))
        self.max_dev_mints = float(f.get("max_dev_launches", 10 ** 9))  # serial launchers farm rugs


def simulate(path: list, rules: PaperRules, final: bool) -> dict:
    """
    One trade on 5m candles relative to the entry price: path = [[t, o, h, l, c], ...] with t in
    seconds since the alert and prices as multiples of the entry.
    Before the TP: stop loss, and the time stop (no +X% within N minutes -> sell at that candle's close).
    At TP sell part; the rest is a moonbag with a trailing stop; whatever is left closes at max_hold.
    Within one candle we don't know if high or low came first: SL wins ties, and the moonbag's
    trailing stop uses the peak of previous candles.
    Returns {"fills": [[t, fraction, exit_x, reason]], "open": fraction, "mark": x}.
    """
    fills, remaining, tp_done, peak, touched = [], 1.0, False, 0.0, False
    mark = 1.0
    for t, o, h, l, c in path:
        if t > rules.max_hold:
            break
        if t < 0:
            # the alert's own candle started before the alert: its high/low may be from before we
            # could buy (a pre-alert pump would fake a TP / disable the time stop). Only its close counts.
            o = h = l = c
        mark = c
        if not tp_done:
            if l <= rules.sl:
                fill = min(rules.sl, o)
                if c < fill:  # crash candle (rug): the price blew through the stop, assume a worse fill
                    fill = (fill + c) / 2
                fills.append([t, remaining, fill, "SL"])
                remaining = 0.0
                break
            if h >= rules.tp_x:
                fills.append([t, rules.tp_sell, rules.tp_x, "TP"])
                remaining -= rules.tp_sell
                tp_done, peak = True, h
                continue
            touched = touched or h >= rules.ts_x
            if rules.ts_min and not touched and t + 300 >= rules.ts_min:
                fills.append([t + 300, remaining, c, "TIMESTOP"])
                remaining = 0.0
                break
            continue
        stop = peak * (1 - rules.trail)
        if l <= stop:
            fills.append([t, remaining, min(stop, o), "MOON"])
            remaining = 0.0
            break
        peak = max(peak, h)
    if remaining > 1e-9 and final and path:
        fills.append([path[-1][0], remaining, mark, "TIME"])
        remaining = 0.0
    return {"fills": fills, "open": round(remaining, 6), "mark": mark}


def skip_reason(trade: dict, rules: PaperRules, avg_score) -> str | None:
    risk = trade.get("risk") or {}
    if rules.skip_mint_freeze and (risk.get("mint") is False or risk.get("freeze") is False):
        return "mint/freeze authority"
    if rules.skip_creator_rugged and risk.get("creator_rugged"):
        return "creator rugged before"
    if risk.get("rug_score") is not None and risk["rug_score"] > rules.max_rug_score:
        return "RugCheck score"
    if trade.get("th10") is not None and trade["th10"] > rules.max_top10:
        return "top holders"
    if risk.get("dev_pct") is not None and risk["dev_pct"] > rules.max_dev_pct:
        return "dev holding"
    if risk.get("dev_mints") is not None and risk["dev_mints"] > rules.max_dev_mints:
        return "serial dev"
    if avg_score is not None and avg_score < rules.min_avg_score:
        return "low trader score"
    return None


def position_pct(trade: dict, rules: PaperRules, avg_score) -> float:
    pct = rules.pct_4 if (trade.get("n0") or 0) >= 4 else rules.pct_3
    if rules.score_sizing and avg_score is not None:
        pct *= max(0.5, min(1.5, avg_score / 0.85))
    return pct


class PaperTrader:
    """
    $10K (fake) portfolio that buys every alert and exits by the rules above.
    Every /trade re-simulates the whole history from the stored candle paths with the CURRENT
    config, so changing a rule in config.json shows its effect on all past trades at once.
    Trades live in data/paper.json (volume) and outlive the 7-day learning window.
    """

    def __init__(self, cfg: dict, path: str, version: int = 1):
        self.cfg = cfg
        self.rules = PaperRules(cfg)
        self.path = path
        self.state = self._load()
        if "start_ts" not in self.state or self.state.get("v") != version:
            # new portfolio, or trades were priced with an older method: start over from the backfill
            self.state = {"start_ts": time.time() - self.rules.backfill_days * 86400, "trades": {}, "v": version}
            self._save()
        self.live = {}  # ca -> trade not final yet (or fresh and not evaluated yet)
        self.waiting = 0
        self.score_of = None  # trader group -> current learned score, set by the learner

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
        """alerts: first alert per token in the window; cache: learner results (with 'path')."""
        start = self.state["start_ts"]
        live, waiting = {}, 0
        for ca, a in alerts.items():
            if a["ts"] < start:
                continue
            r = cache.get(ca) or {}
            if r.get("v") != self.state.get("v"):
                r = {}  # priced with an older method: wait for the learner to re-evaluate it
            trade = {"ts": a["ts"], "symbol": a.get("symbol", ""), "url": a.get("url", ""),
                     "n0": len(a.get("traders0") or a.get("traders") or []),
                     "traders0": a.get("traders0") or a.get("traders") or [],
                     "th10": a.get("th10"), "risk": a.get("risk") or r.get("risk") or {}}
            if "path" in r:
                trade["path"], trade["final"] = r["path"], bool(r.get("final"))
            if r.get("final") and "path" in r:
                self.state["trades"][ca] = trade
            elif "path" in r or time.time() - a["ts"] < 2 * 3600:
                live[ca] = trade  # fresh alerts count as open at entry price until their first check
            else:
                waiting += 1  # older alert the learner hasn't priced yet (catch-up after a restart)
        self.live = live
        self.waiting = waiting
        self._save()

    def _avg_score(self, trade):
        if not self.score_of or not trade.get("traders0"):
            return None
        scores = [s for s in (self.score_of(g) for g in trade["traders0"]) if s is not None]
        return sum(scores) / len(scores) if scores else None

    # ---------------- portfolio replay ----------------

    def replay(self, rules: PaperRules | None = None) -> dict:
        rules = rules or self.rules
        trades = {**self.state["trades"], **self.live}
        events, skipped, sims = [], {}, {}
        for ca, t in trades.items():
            avg = self._avg_score(t)
            reason = skip_reason(t, rules, avg)
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            sim = simulate(t.get("path") or [], rules, t.get("final", False))
            sims[ca] = sim
            events.append((t["ts"], 0, ca, position_pct(t, rules, avg)))
            for f in sim["fills"]:
                events.append((t["ts"] + max(f[0], 0), 1, ca, f))
        events.sort(key=lambda e: (e[0], e[1]))

        cash = rules.start_balance
        pos = {}  # ca -> {"cost": $, "left": fraction, "realized": $}
        peak_eq, max_dd, no_cash = cash, 0.0, 0
        for ts, kind, ca, x in events:
            if kind == 0:
                equity_at_cost = cash + sum(p["cost"] * p["left"] for p in pos.values())
                size = min(cash, equity_at_cost * x)
                if size < 1:
                    no_cash += 1
                    continue
                cash -= size
                pos[ca] = {"cost": size, "left": 1.0, "realized": 0.0, "ts": ts}
            elif ca in pos:
                p = pos[ca]
                frac = min(x[1], p["left"])
                proceeds = p["cost"] / (1 + rules.fee) * frac * x[2] * (1 - rules.fee)
                cash += proceeds
                p["realized"] += proceeds
                p["left"] -= frac
                p.setdefault("exits", []).append(x[3])
            eq = cash + sum(p["cost"] * p["left"] for p in pos.values())
            peak_eq = max(peak_eq, eq)
            max_dd = max(max_dd, (peak_eq - eq) / peak_eq if peak_eq else 0)

        open_value, rows = 0.0, []
        for ca, p in pos.items():
            t = trades[ca]
            mark = sims[ca]["mark"]
            value = p["cost"] / (1 + rules.fee) * p["left"] * mark * (1 - rules.fee) if p["left"] > 1e-9 else 0.0
            open_value += value
            pnl = p["realized"] + value - p["cost"]
            rows.append({"ca": ca, "symbol": t.get("symbol") or ca[:6] + "…", "url": t.get("url", ""), "ts": p["ts"],
                         "cost": p["cost"], "pnl": pnl, "pct": pnl / p["cost"], "open": p["left"] > 1e-9,
                         "value": value, "exits": p.get("exits", []), "n0": t.get("n0", 0)})
        return {"cash": cash, "open_value": open_value, "equity": cash + open_value, "rows": rows,
                "max_dd": max_dd, "skipped": skipped, "no_cash": no_cash, "start_ts": self.state["start_ts"]}

    # ---------------- /backtest ----------------

    def variants(self) -> list:
        """(label, rules): the old rules, each improvement alone on top of them, and the current config."""
        old = {**self.cfg, "position_pct_3_traders": 3, "position_pct_4plus_traders": 3, "score_sizing": False,
               "time_stop_minutes": 0, "min_avg_score": 0,
               "filters": {"skip_mint_or_freeze_authority": False, "skip_creator_rugged_before": False}}
        cur_f = self.cfg.get("filters") or {}
        return [
            ("Old rules (3% every alert, hold)", PaperRules(old)),
            ("+ size by traders 1% / 3%", PaperRules({**old, "position_pct_3_traders": 1})),
            ("+ time stop 20m", PaperRules({**old, "time_stop_minutes": 20})),
            ("+ size by trader score", PaperRules({**old, "score_sizing": True})),
            ("+ anti-rug filters", PaperRules({**old, "filters": cur_f})),
            ("★ Current config (all)", self.rules),
        ]

    def backtest_embed(self) -> discord.Embed:
        embed = discord.Embed(title="🧪 Poton backtest · same alerts, different rules", color=0x5865F2)
        start = self.rules.start_balance
        lines = []
        for label, rules in self.variants():
            rep = self.replay(rules)
            closed = [x for x in rep["rows"] if not x["open"]]
            wins = [x for x in closed if x["pnl"] > 0]
            gw = sum(x["pnl"] for x in wins)
            gl = -sum(x["pnl"] for x in closed if x["pnl"] <= 0)
            pnl = rep["equity"] - start
            pf = f"{gw / gl:.2f}" if gl > 0 else "∞"
            wr = f"{len(wins) / len(closed):.0%}" if closed else "–"
            lines.append(f"**{label}**\n`{'+' if pnl >= 0 else ''}{pnl / start:.1%}` (${rep['equity']:,.0f}) · "
                         f"WR `{wr}` · PF `{pf}` · DD `{rep['max_dd']:.0%}` · trades `{len(rep['rows'])}`")
        embed.description = "\n".join(lines)
        if self.waiting:
            embed.description += f"\n\n⏳ `{self.waiting}` older alerts still being priced — results will move as they join"
        embed.set_footer(text="Replayed on the stored 5m candles of every alert since the paper start · "
                              "edit config.json → paper to change the ★ rules")
        return embed

    # ---------------- /trade ----------------

    def trade_embed(self) -> discord.Embed:
        r = self.rules
        rep = self.replay()
        rows = rep["rows"]
        start = r.start_balance
        pnl = rep["equity"] - start
        embed = discord.Embed(title="🤖 Poton paper trading", color=0x2ECC71 if pnl >= 0 else 0xE74C3C)
        closed = [x for x in rows if not x["open"]]
        opened = [x for x in rows if x["open"]]
        wins = [x for x in closed if x["pnl"] > 0]
        losses = [x for x in closed if x["pnl"] <= 0]

        def count(reason):
            return sum(1 for x in rows if reason in x["exits"])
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
            (f"📊 Trades `{len(rows)}` · closed `{len(closed)}` · **WR `{len(wins) / len(closed):.0%}`** · PF `{pf}`"
             if closed else f"📊 Trades `{len(rows)}` (none closed yet)"),
            f"🎯 TP 2x `{count('TP')}` · ⏱️ Time stop `{count('TIMESTOP')}` · 🛑 Stop loss `{count('SL')}`",
        ]
        if wins and losses:
            lines.append(f"📈 Avg win `+{sum(x['pct'] for x in wins) / len(wins):.0%}` · "
                         f"📉 avg loss `{sum(x['pct'] for x in losses) / len(losses):.0%}`")
        for label, cond in (("3 traders", lambda x: x["n0"] <= 3), ("4+ traders", lambda x: x["n0"] >= 4)):
            g = [x for x in closed if cond(x)]
            if g:
                lines.append(f"👥 {label}: `{len(g)}` trades · WR `{sum(x['pnl'] > 0 for x in g) / len(g):.0%}` · "
                             f"PnL `{'+' if sum(x['pnl'] for x in g) >= 0 else '-'}${abs(sum(x['pnl'] for x in g)):,.0f}`")
        if rep["skipped"]:
            lines.append("🛡️ Skipped: " + " · ".join(f"{k} `{v}`" for k, v in sorted(rep["skipped"].items(), key=lambda kv: -kv[1])))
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
        ts = (f" · time stop: out at {r.ts_min / 60:g}m if no +{r.ts_x - 1:.0%}" if r.ts_min else "")
        embed.set_footer(text=(
            f"Fake money · size {r.pct_3:.0%} (3 traders) / {r.pct_4:.0%} (4+), scaled by trader score · "
            f"sells {r.tp_sell:.0%} at {r.tp_x:g}x, {1 - r.tp_sell:.0%} moonbag (trailing -{r.trail:.0%}) · "
            f"stop -{1 - r.sl:.0%}{ts} · {r.fee:.1%} fees+slippage per side"))
        return embed
