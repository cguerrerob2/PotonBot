import asyncio
import json
import math
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone

import aiohttp
import discord

from .logutil import log as _log
from .solana_extras import get_risk
from .tracker import trader_group

GT_API = "https://api.geckoterminal.com/api/v2"
CA_RE = re.compile(r"`([1-9A-HJ-NP-Za-km-z]{32,44})`")
TRADER_RE = re.compile(r"\*\*(.+?)\*\*(?: ×\d+)? ?⭐ ?`[\d.]+`")
PRICE_RE = re.compile(r"USD: `([\d.]+)`")
TH_RE = re.compile(r"TH: .*`\[(\d+)%\]`")
TITLE_RE = re.compile(r"💊 \*\*(.+?) \[.*?\] - (.+?)/")


# bump when the way an alert is measured changes: older cached results get re-evaluated
EVAL_VERSION = 3


def log(msg: str):
    _log("LEARN", msg)


def parse_alert(message) -> dict | None:
    """Pull CA, entry price and the traders listed out of one of Poton's alert messages."""
    if not message.embeds:
        return None
    emb = message.embeds[0]
    desc = emb.description or ""
    text = desc + "\n" + "\n".join(f.value or "" for f in emb.fields)
    match = CA_RE.search(desc) or CA_RE.search(text)
    ca = match.group(1) if match else None
    if not ca:  # old card: CA is the first word of the message
        first = (message.content or "").split(" ")[0]
        ca = first if 32 <= len(first) <= 44 else None
    if not ca:
        return None
    price = PRICE_RE.search(desc)
    title = TITLE_RE.search(message.content or "")
    names = [re.sub(r"^\W+", "", n).strip() for n in TRADER_RE.findall(text)]
    th = TH_RE.search(desc)
    return {
        "th10": int(th.group(1)) if th else None,
        "risk": parse_risk(desc),
        "ca": ca,
        "ts": message.created_at.timestamp(),
        "entry": float(price.group(1)) if price else None,
        "symbol": title.group(2) if title and title.group(2) != "?" else "",
        "traders": sorted({trader_group(n) for n in names if n}),
        "url": message.jump_url,
    }


def parse_risk(desc: str) -> dict:
    """The card's 🛡️ line (see PotonBot.build_embed) back into flags."""
    out = {}
    m = re.search(r"Mint (✅|❌)", desc)
    if m:
        out["mint"] = m.group(1) == "✅"
    m = re.search(r"Freeze (✅|❌)", desc)
    if m:
        out["freeze"] = m.group(1) == "✅"
    m = re.search(r"RugCheck `(\d+)`", desc)
    if m:
        out["rug_score"] = int(m.group(1))
    m = re.search(r"Dev `([\d.]+)%`", desc)
    if m:
        out["dev_pct"] = float(m.group(1))
    m = re.search(r"Serial dev `(\d+)`", desc)
    if m:
        out["dev_mints"] = int(m.group(1))
    if "Creator rugged before" in desc:
        out["creator_rugged"] = True
    return out


def outcome(peak_x: float) -> float:
    """0..1 grade of an alert by the best close reached after it (24h window)."""
    if peak_x >= 3:
        return 1.0
    if peak_x >= 2:
        return 0.8
    if peak_x >= 1.5:
        return 0.5
    if peak_x >= 1.2:
        return 0.25
    return 0.0


class ScoreLearner:
    """
    Learns from Poton's own alert history in Discord: for each alerted token it measures how far
    the price went after the alert (GeckoTerminal candles) and re-weights every trader's score by
    how their alerts did compared to the average alert.
    Stateless across deploys: the history lives in the Discord channel, results are re-derived;
    data/learning.json only caches finished evaluations to save API calls.
    """

    def __init__(self, bot, wallets: list, cfg: dict, cache_path: str, paper=None):
        self.bot = bot
        self.wallets = wallets
        self.window_days = float(cfg.get("window_days", 7))
        self.interval = int(cfg.get("interval_minutes", 30)) * 60
        self.per_cycle = int(cfg.get("evals_per_cycle", 80))
        self.prior = float(cfg.get("prior_alerts", 6))      # shrinkage: how many alerts until we trust the data
        self.avg_score = float(cfg.get("avg_trader_score", 0.85))  # score of a trader whose alerts do average
        self.min_alerts_listed = int(cfg.get("min_alerts_listed", 5))
        self.cache_path = cache_path
        self.paper = paper  # PaperTrader: simulated on the same candles
        if paper:
            paper.score_of = self.trader_score
        self.cache = self._load()
        self._last_gt = 0.0
        for w in wallets:
            w.setdefault("base_score", float(w.get("score", 0.3)))
        self.groups = {}
        for w in wallets:
            self.groups.setdefault(trader_group(w.get("trader_name") or w["rename"]), []).append(w)
        self.report = []  # last computed per-trader stats (for the summary command/log)
        self.window_alerts = 0  # distinct tokens alerted in the window (from the last history read)

    # ---------------- persistence ----------------

    def _load(self) -> dict:
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.cache_path), suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.cache, f)
            os.replace(tmp, self.cache_path)
        except Exception as e:
            log(f"Could not save cache: {e}")

    # ---------------- main loop ----------------

    async def run(self):
        await asyncio.sleep(60)  # let the monitors connect first
        while True:
            backlog = 0
            try:
                backlog = await self.cycle()
            except Exception as e:
                log(f"Cycle error: {type(e).__name__}: {e}")
            await asyncio.sleep(60 if backlog else self.interval)

    async def cycle(self):
        alerts = await self._read_history()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                         headers={"Accept": "application/json"}) as session:
            # unfinished tokens (< 24h) are re-checked every 2h until their result is final
            # alerts under 1h old are too fresh to judge
            def stale(r):
                return r.get("v") != EVAL_VERSION or (
                    not r.get("final") and time.time() - r.get("checked", 0) > 2 * 3600)
            pending = [a for a in alerts.values()
                       if time.time() - a["ts"] >= 3600 and stale(self.cache.get(a["ca"], {}))]
            if pending:
                log(f"{len(alerts)} alerts in the last {self.window_days:g} days · "
                    f"{sum('peak' in r for r in self.cache.values())} evaluated · "
                    f"checking {min(len(pending), self.per_cycle)} of {len(pending)} pending now")
            done = 0
            for a in sorted(pending, key=lambda a: a["ts"]):
                if done >= self.per_cycle:
                    break
                res = await self._evaluate(session, a)
                done += 1
                # cards from before the 🛡️ line: take a snapshot now (authorities and the creator's
                # rug history rarely change after launch; Jupiter/RugCheck, not GeckoTerminal)
                risk = a.get("risk") or self.cache.get(a["ca"], {}).get("risk") or await get_risk(a["ca"])
                # no price data yet -> entry without "peak": skipped by the scoring, retried in 2h
                self.cache[a["ca"]] = {**(res or {}), "v": EVAL_VERSION, "ts": a["ts"], "traders": a["traders"],
                                       "traders0": a.get("traders0") or a["traders"], "risk": risk,
                                       "checked": time.time(), "symbol": a.get("symbol", ""), "url": a.get("url", "")}
        # keep traders up to date for cached tokens (re-alerts add traders), drop expired
        horizon = time.time() - self.window_days * 86400
        for ca, a in alerts.items():
            if ca in self.cache:
                self.cache[ca]["traders"] = a["traders"]
        self.cache = {ca: r for ca, r in self.cache.items() if r.get("ts", 0) >= horizon}
        self._save()
        if self.paper:
            self.paper.update(alerts, self.cache)
        self.window_alerts = len(alerts)
        self._apply()
        return max(0, len(pending) - done)

    async def _read_history(self) -> dict:
        """First alert per token within the window (traders merged across re-alerts)."""
        channel = self.bot._channel
        after = datetime.now(timezone.utc) - timedelta(days=self.window_days)
        alerts = {}
        async for m in channel.history(limit=None, after=after, oldest_first=True):
            if m.author.id != self.bot.client.user.id:
                continue
            a = parse_alert(m)
            if not a:
                continue
            if a["ca"] in alerts:
                merged = set(alerts[a["ca"]]["traders"]) | set(a["traders"])
                alerts[a["ca"]]["traders"] = sorted(merged)
            else:
                a["traders0"] = list(a["traders"])  # who was in AT the first alert
                alerts[a["ca"]] = a
        return alerts

    # ---------------- price outcome ----------------

    async def _gt(self, session, path):
        for attempt in range(3):
            wait = 2.2 - (time.time() - self._last_gt)  # free tier ~30 req/min
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_gt = time.time()
            try:
                async with session.get(GT_API + path) as r:
                    if r.status == 429:
                        await asyncio.sleep(20 * (attempt + 1))
                        continue
                    if r.status != 200:
                        return None
                    return await r.json()
            except Exception:
                await asyncio.sleep(3)
        return None

    async def _evaluate(self, session, a) -> dict | None:
        end = min(a["ts"] + 86400, time.time())
        pools = ((await self._gt(session, f"/networks/solana/tokens/{a['ca']}/pools?page=1")) or {}).get("data") or []
        pools.sort(key=lambda p: float(((p.get("attributes") or {}).get("volume_usd") or {}).get("h24") or 0),
                   reverse=True)
        rows = []
        for p in pools[:2]:
            addr = (p.get("attributes") or {}).get("address")
            if not addr:
                continue
            data = await self._gt(session, f"/networks/solana/pools/{addr}/ohlcv/minute?aggregate=5&limit=1000"
                                           f"&before_timestamp={int(end)}&currency=usd&token={a['ca']}")
            for c in (((data or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []:
                if c[0] + 300 >= a["ts"]:
                    rows.append(c)
        if not rows:
            # no market data at all: dead/rugged token, judge it as a miss once it's old enough
            final = time.time() - a["ts"] > 6 * 3600
            res = {"peak": 0.0, "wick": 0.0, "last": 0.0, "low": 0.0, "final": final}
            if final:
                res["path"] = [[6 * 3600, 0.0, 0.0, 0.0, 0.0]]
            return res
        rows.sort()
        entry = a["entry"] or rows[0][1]
        # cards used to show a lagging API price, often far below where the coin really traded:
        # if it's under the low of the alert's own candle, judge from that candle's close instead
        if entry < rows[0][3] * 0.95:
            entry = rows[0][4]
        if not entry:
            return None
        peak = max(c[4] for c in rows) / entry  # best 5m close: a price you could actually sell at
        last = rows[-1][4] / entry
        final = time.time() - a["ts"] >= 86400 or (last < 0.3 and peak < 1.2)
        res = {"peak": round(peak, 3), "wick": round(max(c[2] for c in rows) / entry, 3),
               "last": round(last, 3), "low": round(min(c[3] for c in rows) / entry, 3), "final": final}
        # 5m candles relative to the entry, t = seconds since the alert: the paper trader re-simulates
        # any rule set on these (4 significant digits keep data/*.json small)
        res["path"] = [[int(c[0] - a["ts"]), *(float(f"{v / entry:.4g}") for v in c[1:5])]
                       for c in rows if c[0] - a["ts"] <= 86400]
        return res

    # ---------------- score update ----------------

    def _apply(self):
        graded = {ca: outcome(r["peak"]) for ca, r in self.cache.items() if "peak" in r}
        if len(graded) < 10:
            log(f"{len(graded)} alerts evaluated so far — waiting for at least 10 before adjusting scores")
            return
        avg = sum(graded.values()) / len(graded)
        per = {}
        for ca, grade in graded.items():
            for g in self.cache[ca].get("traders") or []:
                per.setdefault(g, []).append((grade, self.cache[ca]["peak"]))
        prev = {r["trader"]: r["score"] for r in self.report}
        self.report = []
        changed = 0
        for g, ws in self.groups.items():
            results = per.get(g, [])
            n = len(results)
            mean = sum(r[0] for r in results) / n if n else avg
            rel = mean / avg if avg > 0 else 1.0
            # what this trader's alerts say: an average trader earns avg_score, 2x better maxes out
            earned = max(0.05, min(1.0, self.avg_score * rel))
            for w in ws:
                # wallets.json score is only the starting belief: the more alerts, the more the results weigh
                new = round((self.prior * w["base_score"] + n * earned) / (self.prior + n), 3)
                if abs(new - float(w.get("score", 0))) >= 0.005:
                    changed += 1
                w["score"] = new
            if n:
                name = ws[0].get("trader_name") or ws[0]["rename"]
                score = max(w["score"] for w in ws)  # a trader counts with its best wallet's score (see tracker)
                self.report.append({
                    "trader": name, "alerts": n, "wins_2x": sum(1 for r in results if r[1] >= 2),
                    "avg_peak": math.exp(sum(math.log(max(r[1], 0.01)) for r in results) / n),
                    "rel": rel, "score": score, "base": max(w["base_score"] for w in ws),
                    "prev": prev.get(name, score),
                })
        self.report.sort(key=lambda r: r["score"] - r["base"])
        hit = sum(1 for r in self.cache.values() if r.get("peak", 0) >= 2) / max(len(graded), 1)
        log(f"Scores updated from {len(graded)} alerts (2x+ rate {hit:.0%}, avg grade {avg:.2f}); "
            f"{changed} wallet scores changed")
        for r in self.report[:5]:
            log(f"  ↓ {r['trader']}: {r['wins_2x']}/{r['alerts']} alerts 2x+ → score {r['base']:.2f} → {r['score']:.2f}")
        for r in self.report[-5:]:
            log(f"  ↑ {r['trader']}: {r['wins_2x']}/{r['alerts']} alerts 2x+ → score {r['base']:.2f} → {r['score']:.2f}")

    def trader_score(self, group: str):
        ws = self.groups.get(group)
        return max(float(w.get("score", 0.3)) for w in ws) if ws else None

    # ---------------- /stats ----------------

    def stats_embed(self) -> discord.Embed:
        rows = [r for r in self.cache.values() if "peak" in r]
        embed = discord.Embed(title=f"📈 Poton stats · last {self.window_days:g} days", color=0xB5E36B)
        if not rows:
            embed.description = "Still evaluating alerts — results show up after the first learning cycle (~10 min)."
            return embed
        n = len(rows)
        peaks = sorted(r["peak"] for r in rows)

        def rate(cond):
            k = sum(1 for r in rows if cond(r))
            return f"`{k}` ({k / n:.0%})"

        median = peaks[n // 2] if n % 2 else (peaks[n // 2 - 1] + peaks[n // 2]) / 2
        geo = math.exp(sum(math.log(max(p, 0.01)) for p in peaks) / n)
        pending = sum(1 for r in rows if not r.get("final"))
        catching_up = self.window_alerts - n
        lines = ([f"⏳ Evaluated `{n}` of `{self.window_alerts}` alerts so far — still catching up "
                  f"(~30 every few minutes; tokens under 1h old wait)"] if catching_up > 5 else []) + [
            f"🎯 **WR (2x+): {sum(1 for p in peaks if p >= 2) / n:.0%}** of `{n}` alerts"
            + (f" · `{pending}` still running (<24h)" if pending else ""),
            f"📊 1.5x+ {rate(lambda r: r['peak'] >= 1.5)} · 3x+ {rate(lambda r: r['peak'] >= 3)} · "
            f"5x+ {rate(lambda r: r['peak'] >= 5)} · 10x+ {rate(lambda r: r['peak'] >= 10)}",
            f"📈 Peak after alert: avg `{sum(peaks) / n:.2f}x` · median `{median:.2f}x` · geo `{geo:.2f}x`",
            f"💀 Never went up (<1.2x) {rate(lambda r: r['peak'] < 1.2)} · dumped -80% {rate(lambda r: r.get('low', 1) < 0.2)}",
            f"⏳ Still above alert price now {rate(lambda r: r['last'] >= 1)}",
        ]
        by = {}
        for r in rows:
            k = min(len(r.get("traders0") or r.get("traders") or []), 5)  # at the first alert: no lookahead
            by.setdefault(k, []).append(r["peak"])
        parts = [f"{k}{'+' if k == 5 else ''} → `{sum(p >= 2 for p in v) / len(v):.0%}` ({len(v)})"
                 for k, v in sorted(by.items()) if k]
        if parts:
            lines.append("👥 WR by traders in at the alert: " + " · ".join(parts))
        embed.description = "\n".join(lines)

        def coin(r):
            ca = next(ca for ca, x in self.cache.items() if x is r)
            name = f"${r['symbol']}" if r.get("symbol") else f"{ca[:6]}…"
            return f"[{name}](https://dexscreener.com/solana/{ca}) `{r['peak']:.2f}x`"
        ranked = sorted(rows, key=lambda r: r["peak"])
        embed.add_field(name="🏆 Best", value="\n".join(coin(r) for r in ranked[::-1][:5]), inline=True)
        embed.add_field(name="🗑️ Worst", value="\n".join(coin(r) for r in ranked[:5]), inline=True)

        rep_rows = [r for r in self.report if r["alerts"] >= self.min_alerts_listed]
        if rep_rows:
            def trader(r):
                trend = r["score"] - r["prev"]
                arrow = f" ({'▲' if trend > 0 else '▼'}{abs(trend):.2f})" if abs(trend) >= 0.005 else ""
                return (f"**{r['trader']}** 2x `{r['wins_2x']}/{r['alerts']}` · avg peak `{r['avg_peak']:.1f}x` · "
                        f"⭐`{r['base']:.2f}→{r['score']:.2f}`{arrow}")
            # ranked by how their alerts did vs the average alert, the same thing that moves the score
            best = sorted(rep_rows, key=lambda r: r["rel"], reverse=True)
            embed.add_field(name=f"🧠 Top traders (≥{self.min_alerts_listed} alerts)",
                            value="\n".join(trader(r) for r in best[:6]), inline=False)
            embed.add_field(name="📉 Worst traders", value="\n".join(trader(r) for r in best[::-1][:6]), inline=False)
        embed.set_footer(text="WR = alerts whose price reached 2x the alert price (best 5m close, 24h) · "
                              "score = starting score blended with these results (more alerts → results weigh more)")
        return embed
