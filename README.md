# PotonBot (Poton)

Multichain Discord bot that watches a list of tracked wallets in **real time** and pings you (only you, only on buys) when **3+ traders ape the same coin** within a time window — with a full token dashboard (MCap, FDV, volume, 5m stats, top holders, dev, links).

## Features

- **Solana, realtime**: WebSocket `accountSubscribe` per wallet (no polling) -> buys detected ~1-2s after the block. Only real buys count: the wallet must sign a DEX tx, pay SOL/stables and gain a coin (sells, airdrops and transfers are ignored)
- Runs on the **free Helius plan**: RPC calls are only spent when a wallet actually transacts (see the hourly `HEALTH` log line)
- **EVM multichain (ETH / BASE / BSC)**: monitors any `0x...` wallet via Etherscan V2 (one API key for all chains)
- **Alert dashboard** (Rick-style): `CA @you` + embed with FDV/MCap, 24h volume, 5m buys/sells, top holders, pump.fun curve %, dev, and quick links (DEX · AXI · PHO · GMGN · EXP · X)
- **Self-learning scores**: every 30 min Poton re-reads its own alerts in Discord (last 7 days), measures how far each token went after the alert (GeckoTerminal 5m candles) and re-weights every trader's score vs the average alert (`learning` in `config.json`)
- **`/stats`** (or `@Poton stats`): win rate (2x+), 1.5x/3x/5x/10x rates, avg/median peak, best/worst coins, WR by number of traders, best/worst traders with their score change
- **`/trade`**: $10K paper-trading portfolio replayed on every alert's 5m candles: size by traders at the alert (1% / 3%) and trader score, 75% out at 2x + 25% moonbag, stop loss, time stop (out at 30m without +20%), anti-rug filters (mint/freeze authority, creator rug history, RugCheck score, serial devs) — all in `config.json` → `paper`
- **`/backtest`**: the same alerts under the old rules, each improvement alone, and the current config
- Cards carry a 🛡️ risk line (Jupiter audit + RugCheck) and price/MCap from the triggering on-chain buy
- Configurable threshold, time window and cooldown in `config.json`
- Tracked wallets in `wallets.json`: paste your tracker export as-is (`address`, `name`, `emoji`, alert flags); optional `score`. Wallets with every alert flag off are skipped (`skip_muted_wallets` in `config.json`)

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env   # fill in your values
python bot.py
```

Required env vars: `DISCORD_TOKEN`, `DISCORD_CHANNEL_ID`, `DISCORD_PING_USER_ID`.
Recommended: `SOLANA_RPC_URL` (free [Helius](https://helius.dev) key — the public RPC is heavily rate-limited). The WebSocket URL is derived from it (`https://` -> `wss://`); override with `SOLANA_WS_URL` if needed.
Optional: `ETHERSCAN_API_KEY` (only if you track EVM wallets).

## Deploy on Railway

1. Push this repo to GitHub (`.env`, `data/`, `logs/` are gitignored)
2. Railway → New Project → Deploy from GitHub repo
3. Add the env vars in the **Variables** tab
4. Nixpacks builds it, the `Procfile` runs `worker: python bot.py` 24/7
