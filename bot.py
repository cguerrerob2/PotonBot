import asyncio
import json
import os
import re
import sys
import time

import aiohttp
from dotenv import load_dotenv

from src.tracker import BuyTracker
from src.state import State
from src.solana_monitor import SolanaMonitor
from src.evm_monitor import EvmMonitor
from src.discord_bot import PotonBot
from src.dexscreener import fetch_token_info, fetch_sol_price
from src.solana_extras import get_top_holders, get_pump_info, get_risk, summarize_holders
from src.logutil import log as _log
from src.traders import annotate_traders
from src.learning import EVAL_VERSION, ScoreLearner
from src.paper import PaperTrader

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SOL_RPC = "https://api.mainnet-beta.solana.com"
DEFAULT_SCORE = 0.3
ALERT_FLAGS = ("alertsOnToast", "alertsOnFeed", "alertsOnBubble")


def normalize_rpc(url: str) -> tuple[str, str | None]:
    """Returns (rpc_url, warning). Accepts full URLs or bare Helius API keys."""
    u = (url or "").strip()
    if not u:
        return DEFAULT_SOL_RPC, "SOLANA_RPC_URL empty — using public RPC (heavy rate limits, get a free Helius key)"
    if u.startswith("http://") or u.startswith("https://"):
        return u, None
    # Bare Helius API key (UUID) without URL
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", u):
        return f"https://mainnet.helius-rpc.com/?api-key={u}", "SOLANA_RPC_URL was a bare Helius key — auto-built full URL"
    return DEFAULT_SOL_RPC, f"SOLANA_RPC_URL '{u[:30]}' is not a valid URL — using public RPC (slow!)"


def mask_key(url: str) -> str:
    """Hide API keys before a URL goes to logs or Discord."""
    return re.sub(r"(api-key=)[^&]+", r"\1***", url)


async def check_rpc_health(rpc_url: str) -> bool:
    """Quick getSlot call to verify the RPC works before starting monitors."""
    try:
        payload = {"jsonrpc": "2.0", "id": 1, "method": "getSlot", "params": []}
        async with aiohttp.ClientSession() as s:
            async with s.post(rpc_url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return False
                data = await r.json()
                return "result" in data
    except Exception:
        return False


def setup_file_logging():
    """Tee: everything printed also goes to logs/bot.log (simple rotation)."""
    logs_dir = os.path.join(BASE_DIR, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    log_path = os.path.join(logs_dir, "bot.log")
    mode = "a"
    if os.path.exists(log_path) and os.path.getsize(log_path) > 5 * 1024 * 1024:
        mode = "w"  # reset log if it grows past 5 MB
    logfile = open(log_path, mode, encoding="utf-8", buffering=1)

    class Tee:
        def __init__(self, *streams):
            self.streams = [s for s in streams if s is not None]

        def write(self, s):
            for st in self.streams:
                try:
                    st.write(s)
                except Exception:
                    pass
            return len(s)

        def flush(self):
            for st in self.streams:
                try:
                    st.flush()
                except Exception:
                    pass

    for stream in (sys.__stdout__, sys.__stderr__):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows console chokes on emojis
        except Exception:
            pass
    sys.stdout = Tee(sys.__stdout__, logfile)
    sys.stderr = Tee(sys.__stderr__, logfile)


def log(msg: str):
    _log("MAIN", msg)


def live_price(info: dict, buys: list, sol_price, supply) -> dict:
    """
    Price/FDV/MCap from the buys that just triggered the alert (SOL paid / tokens received,
    latest buy). Dexscreener & co. lag minutes on fast new coins (cards showed 17K while the
    coin traded at 40K+), so the on-chain fill wins whenever they disagree by more than 15%.
    """
    latest = max((b for b in buys if b.get("last_price_sol")), key=lambda b: b.get("price_time", 0), default=None)
    if not latest or not sol_price:
        return info
    price = latest["last_price_sol"] * float(sol_price)
    try:
        old_price, old_fdv = float(info.get("price_usd") or 0), float(info.get("fdv") or 0)
    except (TypeError, ValueError):
        old_price, old_fdv = 0.0, 0.0
    if old_price and abs(price / old_price - 1) <= 0.15:
        return info
    if not supply and old_price and old_fdv:
        supply = old_fdv / old_price  # the API's own supply, consistent even when its price is stale
    if not supply:
        return info
    fdv = price * supply
    try:
        mcap_share = float(info.get("mcap") or 0) / old_fdv if old_fdv else 1.0
    except (TypeError, ValueError):
        mcap_share = 1.0
    log(f"Live price for {info.get('symbol') or '?'}: API {old_price:.10g} -> on-chain {price:.10g} "
        f"(FDV {old_fdv:,.0f} -> {fdv:,.0f})")
    return {**info, "price_usd": price, "fdv": fdv, "mcap": fdv * (mcap_share or 1.0), "live_price": True}


def load_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_wallets(path: str) -> list:
    """Accepts the tracker export as-is ('name' + alert flags) or the old format ('rename')."""
    wallets = []
    for w in load_json(path):
        addr = (w.get("address") or "").strip()
        if not addr:
            continue
        wallets.append({
            **w,
            "address": addr,
            "rename": (w.get("rename") or w.get("name") or addr[:6]).strip(),
            "emoji": (w.get("emoji") or "").strip(),
            "score": float(w.get("score", DEFAULT_SCORE)),
            # every alert switched off in the tracker = muted wallet
            "muted": all(w.get(k) is False for k in ALERT_FLAGS),
        })
    return wallets


async def main():
    load_dotenv(os.path.join(BASE_DIR, ".env"))

    token = os.getenv("DISCORD_TOKEN", "").strip()
    channel_id = os.getenv("DISCORD_CHANNEL_ID", "").strip()
    ping_user = os.getenv("DISCORD_PING_USER_ID", "").strip()
    etherscan_key = os.getenv("ETHERSCAN_API_KEY", "").strip()
    sol_rpc_env = os.getenv("SOLANA_RPC_URL", "").strip()
    sol_ws_env = os.getenv("SOLANA_WS_URL", "").strip() or None

    if not token or not channel_id:
        log("Missing DISCORD_TOKEN or DISCORD_CHANNEL_ID.")
        log("Fill them in .env (locally) or set them as Variables in Railway.")
        sys.exit(1)

    cfg = load_json(os.path.join(BASE_DIR, "config.json"))
    wallets = load_wallets(os.path.join(BASE_DIR, "wallets.json"))
    muted = [w for w in wallets if w["muted"]]
    if muted and cfg.get("skip_muted_wallets", True):
        wallets = [w for w in wallets if not w["muted"]]
        log(f"Skipping {len(muted)} muted wallets (all alerts off in wallets.json)")
    wallets = annotate_traders(wallets)

    # Classify wallets: 0x... -> EVM, everything else -> Solana
    sol_wallets = [w for w in wallets if not w["address"].startswith("0x")]
    evm_wallets = [w for w in wallets if w["address"].startswith("0x")]
    log(f"Wallets loaded: {len(sol_wallets)} SOL, {len(evm_wallets)} EVM")

    # ---- Discord ----
    bot = PotonBot(token, int(channel_id), ping_user)
    await bot.start()

    # ---- Tracker + alerts ----
    sol_rpc, rpc_warning = normalize_rpc(sol_rpc_env)
    if rpc_warning:
        log(f"WARNING: {rpc_warning}")

    # Health check: if the RPC doesn't respond, warn loudly (and on Discord)
    rpc_ok = await check_rpc_health(sol_rpc)
    if not rpc_ok:
        log("FATAL: Solana RPC is NOT reachable. The SOL monitor cannot work. Fix SOLANA_RPC_URL!")
        await bot.send_rpc_warning(mask_key(sol_rpc))
    else:
        log(f"Solana RPC OK: {mask_key(sol_rpc)}")

    async def on_alert(chain, token_addr, count, score_sum, buys):
        # Dashboard data in parallel
        info, sol_price, holders, pump, risk = await asyncio.gather(
            fetch_token_info(chain, token_addr),
            fetch_sol_price() if chain == "SOL" else asyncio.sleep(0, result=None),
            get_top_holders(sol_rpc, token_addr) if chain == "SOL" else asyncio.sleep(0, result={}),
            get_pump_info(token_addr) if chain == "SOL" else asyncio.sleep(0, result={}),
            get_risk(token_addr) if chain == "SOL" else asyncio.sleep(0, result={}),
        )
        if chain == "SOL":
            info = live_price(info or {}, buys, sol_price, (holders or {}).get("supply"))

        # --- Filtro anti "contratos genericos": solo coins frescas de launchpad ---
        max_age_h = float(cfg.get("max_token_age_hours", 48))
        max_fdv = float(cfg.get("max_fdv_usd", 0))
        if info:
            created = info.get("created_ms")
            if created:
                age_h = (time.time() - float(created) / 1000) / 3600
                if age_h > max_age_h:
                    log(f"Alert skipped ${info.get('symbol','?')} ({chain}) {token_addr[:8]}...: too old ({age_h:.0f}h > {max_age_h:.0f}h) — not a fresh launch")
                    return
            fdv = info.get("fdv")
            if max_fdv and fdv and float(fdv) > max_fdv:
                log(f"Alert skipped ${info.get('symbol','?')} ({chain}) {token_addr[:8]}...: FDV {float(fdv):,.0f} > {max_fdv:,.0f} — established token")
                return
        else:
            log(f"Note: no Dexscreener data for {token_addr[:8]}... ({chain}) — fresh/unknown, alerting anyway")

        # --- Filtro anti-dust: min $ por buy ---
        min_buy_usd = float(cfg.get("min_buy_usd", 50))
        token_price = (info or {}).get("price_usd")
        for b in buys:
            if b.get("usd") is not None:
                continue  # paid in stables: exact USD already known
            usd = None
            if chain == "SOL" and b.get("sol_spent") and sol_price:
                usd = float(b["sol_spent"]) * float(sol_price)
            elif token_price and b.get("amount"):
                try:
                    usd = float(b["amount"]) * float(token_price)
                except (TypeError, ValueError):
                    usd = None
            if usd is not None:
                b["usd"] = usd
        qualified = [b for b in buys if b.get("usd") is None or b["usd"] >= min_buy_usd]
        q_count = len(qualified)
        q_score = sum(float(b.get("score", 0.3)) for b in qualified)
        still_hits = q_count >= tracker.threshold or (
            q_count >= tracker.min_wallets_score and q_score >= tracker.score_threshold)
        if not still_hits:
            log(f"Alert skipped {token_addr[:8]}... ({chain}): only {q_count} wallets with >= ${min_buy_usd:.0f} buys (score {q_score:.2f}) — dust filtered")
            return
        buys, count, score_sum = qualified, q_count, q_score

        # Exclude the pool/pair from top holders
        pair_addr = (info or {}).get("pair_address")
        if chain == "SOL" and pair_addr and holders.get("all"):
            holders = {**summarize_holders(holders["all"], {pair_addr}), "supply": holders.get("supply")}
        extra = {"holders": holders, "pump": pump, "sol_price": sol_price, "risk": risk}
        await bot.send_alert(chain, token_addr, count, score_sum, buys, info, extra)

    tracker = BuyTracker(
        threshold=cfg.get("threshold", 5),
        window_sec=int(cfg.get("window_minutes", 30) * 60),
        cooldown_sec=int(cfg.get("alert_cooldown_minutes", 10) * 60),
        realert_extra=int(cfg.get("realert_extra_wallets", 2)),
        min_wallets_score=int(cfg.get("min_wallets_score", 2)),
        score_threshold=float(cfg.get("score_threshold", 1.76)),
        on_alert=on_alert,
    )

    state = State(os.path.join(BASE_DIR, "data", "state.json"))

    await bot.send_startup(
        n_sol=len(sol_wallets),
        n_evm=len(evm_wallets) if (evm_wallets and etherscan_key) else 0,
        threshold=cfg.get("threshold", 5),
        score_threshold=cfg.get("score_threshold", 2.5),
        window_min=cfg.get("window_minutes", 30),
        rpc_ok=rpc_ok,
    )
    # ---- Monitors ----
    tasks = []
    if sol_wallets:
        sol = SolanaMonitor(sol_rpc, sol_wallets, tracker, state, cfg.get("solana", {}), ws_url=sol_ws_env)
        tasks.append(asyncio.create_task(sol.run()))

    if evm_wallets and cfg.get("evm", {}).get("enabled", True):
        if etherscan_key:
            evm = EvmMonitor(etherscan_key, evm_wallets, tracker, state, cfg.get("evm", {}))
            tasks.append(asyncio.create_task(evm.run()))
        else:
            log("EVM wallets found but ETHERSCAN_API_KEY is missing — EVM monitor disabled.")

    if not tasks:
        log("No active monitors. Check wallets.json.")
        sys.exit(1)

    learn_cfg = cfg.get("learning", {})
    if learn_cfg.get("enabled", True):
        paper = None
        if cfg.get("paper", {}).get("enabled", True):
            paper = PaperTrader(cfg.get("paper", {}), os.path.join(BASE_DIR, "data", "paper.json"), EVAL_VERSION)
            bot.trade_provider = paper.trade_embed
            bot.backtest_provider = paper.backtest_embed
        learner = ScoreLearner(bot, wallets, learn_cfg, os.path.join(BASE_DIR, "data", "learning.json"), paper=paper)
        bot.stats_provider = learner.stats_embed
        tasks.append(asyncio.create_task(learner.run()))

    log("Poton is watching. Ctrl+C to stop.")
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    setup_file_logging()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("Bot stopped.")
    except Exception as e:
        log(f"FATAL ERROR: {type(e).__name__}: {e}")
        sys.exit(1)  # non-zero so Railway's restart-on-failure brings the bot back
