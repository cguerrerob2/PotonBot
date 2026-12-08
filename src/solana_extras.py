import asyncio

import aiohttp

from .logutil import log

# System/program accounts that are never real holders
KNOWN_NON_HOLDERS = {
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",  # pump.fun program
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",  # PumpSwap AMM
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM v4
}


async def _rpc(session: aiohttp.ClientSession, rpc_url: str, method: str, params: list):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        async with session.post(rpc_url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            return data.get("result")
    except Exception:
        return None


def summarize_holders(holders: list, exclude: set | None = None) -> dict:
    holders = [(a, p) for a, p in holders if a not in (exclude or set())]
    if not holders:
        return {}
    return {"all": holders, "top5": holders[:5], "sum10": sum(p for _, p in holders[:10])}


async def get_top_holders(rpc_url: str, mint: str, exclude: set | None = None) -> dict:
    """
    Top token holders via RPC, by OWNER wallet (token accounts resolved to their owner,
    so a pool's vault shows up as the pool address and can be excluded).
    Returns {"all": [(owner, pct)...], "top5": [...], "sum10": pct} or {} on failure.
    """
    exclude = (exclude or set()) | KNOWN_NON_HOLDERS
    try:
        async with aiohttp.ClientSession() as session:
            supply_res, largest_res = await asyncio.gather(
                _rpc(session, rpc_url, "getTokenSupply", [mint]),
                _rpc(session, rpc_url, "getTokenLargestAccounts", [mint]),
            )
        if not supply_res:
            return {}
        total = float((supply_res.get("value") or {}).get("uiAmountString") or 0)
        if total <= 0 or not largest_res:
            return {"supply": total} if total > 0 else {}
        accounts = largest_res.get("value") or []
        owners = {}
        if accounts:
            async with aiohttp.ClientSession() as session:
                parsed = await _rpc(session, rpc_url, "getMultipleAccounts",
                                    [[a.get("address") for a in accounts], {"encoding": "jsonParsed"}])
            for acc, info in zip(accounts, (parsed or {}).get("value") or []):
                owner = ((((info or {}).get("data") or {}).get("parsed") or {}).get("info") or {}).get("owner")
                if owner:
                    owners[acc.get("address")] = owner
        holders = []
        for acc in accounts:
            addr = owners.get(acc.get("address"), acc.get("address"))
            if addr in exclude:
                continue
            try:
                amt = float(acc.get("uiAmountString") or 0)
            except (TypeError, ValueError):
                continue
            if amt > 0:
                holders.append((addr, amt / total * 100))
        return {**summarize_holders(holders), "supply": total}
    except Exception as e:
        log("EXTRA", f"get_top_holders failed: {e}")
        return {}


async def get_pump_info(mint: str) -> dict:
    """
    pump.fun info: curve progress, creator, migration status.
    Returns {} if it's not a pump token or the API doesn't respond.
    """
    urls = [
        f"https://frontend-api-v3.pump.fun/coins/{mint}",
        f"https://frontend-api.pump.fun/coins/{mint}",
    ]
    async with aiohttp.ClientSession() as session:
        for url in urls:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                    if not isinstance(data, dict) or "mint" not in data:
                        continue
                    out = {
                        "complete": bool(data.get("complete")),
                        "creator": data.get("creator") or "",
                    }
                    # Approximate curve progress from virtual reserves
                    try:
                        vsol = float(data.get("virtual_sol_reserves") or 0) / 1e9
                        if vsol > 30:
                            out["progress"] = min(100.0, (vsol - 30) / (85 - 30) * 100)
                    except (TypeError, ValueError):
                        pass
                    return out
            except Exception:
                continue
    return {}


async def get_risk(mint: str) -> dict:
    """
    Anti-rug snapshot at alert time: Jupiter audit (authorities, dev holding, dev's launch count)
    + RugCheck summary (risk score 0-100, creator's rug history). {} if both fail.
    """
    async def fetch(session, url):
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                return await resp.json() if resp.status == 200 else None
        except Exception:
            return None

    async with aiohttp.ClientSession(headers={"Accept": "application/json"}) as session:
        jup, rug = await asyncio.gather(
            fetch(session, f"https://lite-api.jup.ag/tokens/v2/search?query={mint}"),
            fetch(session, f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"),
        )
    out = {}
    token = next((t for t in jup or [] if isinstance(t, dict) and t.get("id") == mint), None)
    audit = (token or {}).get("audit") or {}
    if "mintAuthorityDisabled" in audit:
        out["mint"] = bool(audit["mintAuthorityDisabled"])
    if "freezeAuthorityDisabled" in audit:
        out["freeze"] = bool(audit["freezeAuthorityDisabled"])
    if audit.get("devBalancePercentage") is not None:
        out["dev_pct"] = float(audit["devBalancePercentage"])
    if audit.get("devMints") is not None:
        out["dev_mints"] = int(audit["devMints"])
    if isinstance(rug, dict):
        if rug.get("score_normalised") is not None:
            out["rug_score"] = int(rug["score_normalised"])
        if rug.get("lpLockedPct") is not None:
            out["lp_locked"] = float(rug["lpLockedPct"])
        names = {(r.get("name") or "").lower() for r in rug.get("risks") or []}
        out["creator_rugged"] = any("creator history of rugged" in n for n in names)
    return out
