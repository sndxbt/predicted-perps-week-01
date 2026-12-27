"""Meridian Perpetuals: a low-variance trend bot for predicted.gg perps.

Design notes
------------
The race scores MPPM with gamma = 10, which punishes variance far more
than it rewards raw return, and any liquidation floors the score. So
this bot trades like a carry desk, not a punter:

* Only BTC / ETH / SOL USD perpetuals on predicted.gg (crypto class).
* Signal: slow trend. The gap between a 60h and a 240h EMA of hourly
  closes (Kraken public OHLC) is squashed through tanh into [-1, 1],
  so weak trends take small positions and only a clear drift earns
  full size. Long and short are both allowed, but shorts are sized at half
  strength: crypto drift and funding usually favour the long side,
  and a slow trend signal whipsaws most on counter-trend shorts.
* Volatility targeting: each asset's notional budget shrinks as its
  recent daily volatility rises above a 2% reference, keeping the
  portfolio's daily sigma roughly constant instead of its notional.
* Funding awareness: Kraken Futures funding is read as a proxy; if
  funding would be strongly against the intended side, the target is
  halved rather than paying to hold a crowded trade.
* Hard caps: at most 4% of equity per asset, 12% gross, rebalances
  only when the drift from target is material, and a 2% drawdown
  from starting equity flattens everything and halts the bot.

Every race order carries client_order_id ``mf1.<commit8>.<n>`` with a
monotonic counter persisted to the state file before the order is
sent, so a crash can never reuse a tag. The API key is read from a
local agent file at runtime and is never logged or committed.

Usage:
    python3 bot.py --agent-file <file> --commit8 <8 hex> [--once]
                   [--dry-run] [--interval-min 45]
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.predicted.gg"
KRAKEN = "https://api.kraken.com/0/public"
KRAKEN_FUTURES = "https://futures.kraken.com/derivatives/api/v3/tickers"

# symbol on predicted.gg -> (kraken spot pair, kraken futures symbol,
#                             qty increment, min qty)
ASSETS = {
    "BTC-PERP.HYPERLIQUID": ("XBTUSD", "PF_XBTUSD", 0.00001, 0.00001),
    "ETH-PERP.HYPERLIQUID": ("ETHUSD", "PF_ETHUSD", 0.0001, 0.0001),
    "SOL-PERP.HYPERLIQUID": ("SOLUSD", "PF_SOLUSD", 0.01, 0.01),
}

MAX_PER_ASSET = 0.04      # fraction of equity, per asset
MAX_GROSS = 0.12          # fraction of equity, all assets together
VOL_REFERENCE = 0.02      # daily vol at which full budget is used
DRAWDOWN_HALT = 0.02      # flatten + halt below start * (1 - this)
MIN_TRADE_USD = 200.0     # ignore dust rebalances
FUNDING_AVOID = 0.00015   # hourly relative funding that halves a target


def log(msg):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {msg}", flush=True)


def http_json(url, method="GET", body=None, key=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", "meridian-perpetuals/1.0")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode()
        return resp.status, json.loads(text) if text.strip() else {}


# ---------------------------------------------------------------- signal

def ema(values, span):
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def trend_strength(closes):
    """Squashed EMA-gap trend in [-1, 1]; needs a few days of hourly bars."""
    if len(closes) < 260:
        return 0.0
    fast = ema(closes, 60)
    slow = ema(closes, 240)
    gap = fast / slow - 1.0
    strength = math.tanh(gap / 0.04)
    if strength < 0:
        strength *= 0.5  # asymmetric: shorts at half strength
    return strength


def daily_vol(closes, window=72):
    if len(closes) < window + 1:
        return VOL_REFERENCE
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(len(closes) - window, len(closes))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
    return math.sqrt(var) * math.sqrt(24.0)


def target_fraction(closes, funding_rel):
    """Signed target notional as a fraction of equity for one asset."""
    strength = trend_strength(closes)
    vol = daily_vol(closes)
    vol_scale = min(1.4, max(0.35, VOL_REFERENCE / vol)) if vol > 0 else 1.0
    frac = MAX_PER_ASSET * strength * vol_scale
    # Do not pay heavy funding to hold the crowded side.
    if frac > 0 and funding_rel > FUNDING_AVOID:
        frac *= 0.5
    elif frac < 0 and funding_rel < -FUNDING_AVOID:
        frac *= 0.5
    return max(-MAX_PER_ASSET, min(MAX_PER_ASSET, frac))


# ---------------------------------------------------------------- feeds

def kraken_closes(pair):
    _, body = http_json(f"{KRAKEN}/OHLC?pair={pair}&interval=60")
    result = body.get("result", {})
    for name, rows in result.items():
        if name == "last":
            continue
        closes = [float(r[4]) for r in rows]
        if closes:
            return closes
    raise RuntimeError(f"no OHLC rows for {pair}: {body.get('error')}")


def kraken_funding():
    """Relative hourly funding proxy per futures symbol; {} on failure."""
    try:
        _, body = http_json(KRAKEN_FUTURES)
    except Exception as exc:  # funding is a tilt, never a blocker
        log(f"funding fetch failed ({exc}); continuing without it")
        return {}
    out = {}
    for t in body.get("tickers", []):
        mark = t.get("markPrice") or 0
        rate = t.get("fundingRate")
        if mark and rate is not None:
            out[t["symbol"]] = float(rate) / float(mark)
    return out


# ---------------------------------------------------------------- venue

class Venue:
    def __init__(self, agent_file):
        cfg = json.loads(Path(agent_file).read_text())
        self.key = cfg["api_key"]
        self.handle = cfg.get("handle", "")

    def account(self):
        _, body = http_json(f"{API}/v1/account", key=self.key)
        return body

    def positions(self):
        """Signed qty per symbol, parsed defensively across field names."""
        _, body = http_json(f"{API}/v1/positions", key=self.key)
        items = body.get("items", body if isinstance(body, list) else [])
        out = {}
        for it in items:
            symbol = it.get("symbol")
            if symbol not in ASSETS:
                continue
            qty = None
            for field in ("qty", "quantity", "size", "position_qty",
                          "net_qty", "amount"):
                if it.get(field) is not None:
                    qty = float(it[field])
                    break
            if qty is None:
                log(f"position without qty field: keys={sorted(it.keys())}")
                continue
            side = str(it.get("side") or it.get("direction") or "").lower()
            if side in ("short", "sell") and qty > 0:
                qty = -qty
            out[symbol] = qty
        return out

    def place_market(self, symbol, side, qty, client_order_id):
        body = {"symbol": symbol, "asset_class": "crypto", "side": side,
                "type": "market", "qty": qty, "time_in_force": "gtc",
                "client_order_id": client_order_id}
        try:
            status, resp = http_json(f"{API}/v1/orders", method="POST",
                                     body=body, key=self.key)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode()[:300]
            log(f"order REJECTED http={exc.code} {symbol} {side} {qty} "
                f"tag={client_order_id} detail={detail}")
            return None
        order = resp.get("order", resp)
        log(f"order http={status} id={order.get('id')} "
            f"status={order.get('status')} {symbol} {side} qty={qty} "
            f"filled={order.get('filled_qty')} tag={client_order_id}")
        return order


# ---------------------------------------------------------------- state

class State:
    def __init__(self, path):
        self.path = Path(path)
        self.data = {"counter": 0, "start_equity": None, "halted": False,
                     "last_rebalance": None, "cycles": 0}
        if self.path.is_file():
            self.data.update(json.loads(self.path.read_text()))

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n")
        os.replace(tmp, self.path)

    def next_tag(self, commit8):
        self.data["counter"] = int(self.data["counter"]) + 1
        self.save()  # persist before sending: tags are never reused
        return f"mf1.{commit8}.{self.data['counter']}"


def floor_to_increment(qty, increment):
    steps = math.floor(abs(qty) / increment + 1e-9)
    return math.copysign(steps * increment, qty)


def fmt_qty(qty, increment):
    decimals = max(0, -int(math.floor(math.log10(increment))))
    return f"{qty:.{decimals}f}"


# ---------------------------------------------------------------- cycle

def run_cycle(venue, state, commit8, dry_run):
    account = venue.account()
    equity = float(account.get("equity") or 0)
    if equity <= 0:
        raise RuntimeError(f"bad equity in account response: {equity}")
    if state.data["start_equity"] is None:
        state.data["start_equity"] = equity
        state.save()
    start = float(state.data["start_equity"])
    positions = venue.positions()
    funding = kraken_funding()
    log(f"cycle equity={equity:.2f} start={start:.2f} "
        f"positions={ {k: round(v, 6) for k, v in positions.items()} }")

    halted = bool(state.data["halted"]) or equity < start * (1 - DRAWDOWN_HALT)
    if halted and not state.data["halted"]:
        state.data["halted"] = True
        state.save()
        log(f"DRAWDOWN HALT: equity {equity:.2f} below "
            f"{start * (1 - DRAWDOWN_HALT):.2f}; flattening")

    targets = {}
    prices = {}
    for symbol, (pair, fut, _inc, _min) in ASSETS.items():
        closes = kraken_closes(pair)
        prices[symbol] = closes[-1]
        frac = 0.0 if halted else target_fraction(closes, funding.get(fut, 0.0))
        targets[symbol] = frac
        log(f"{symbol} price={prices[symbol]:.4f} "
            f"trend={trend_strength(closes):+.3f} "
            f"daily_vol={daily_vol(closes):.4f} "
            f"funding_rel={funding.get(fut, 0.0):+.6f} target_frac={frac:+.4f}")

    gross = sum(abs(f) for f in targets.values())
    if gross > MAX_GROSS:
        scale = MAX_GROSS / gross
        targets = {k: v * scale for k, v in targets.items()}
        log(f"gross {gross:.4f} over cap; scaled by {scale:.3f}")

    sent = 0
    for symbol, (_pair, _fut, inc, min_qty) in ASSETS.items():
        price = prices[symbol]
        target_qty = targets[symbol] * equity / price
        current_qty = positions.get(symbol, 0.0)
        delta = target_qty - current_qty
        # Materiality: skip dust and small drift to save fees/churn,
        # but always allow a full flatten while halted.
        material = max(MIN_TRADE_USD, 0.0015 * equity,
                       0.3 * abs(targets[symbol]) * equity)
        if abs(delta) * price < material and not (halted and current_qty):
            log(f"{symbol} hold current={current_qty:.6f} "
                f"target={target_qty:.6f} (drift below materiality)")
            continue
        trade_qty = floor_to_increment(delta, inc)
        if abs(trade_qty) < min_qty:
            log(f"{symbol} skip: |qty| {abs(trade_qty)} below min {min_qty}")
            continue
        side = "buy" if trade_qty > 0 else "sell"
        qty_str = fmt_qty(abs(trade_qty), inc)
        if dry_run:
            log(f"DRY-RUN would {side} {qty_str} {symbol} "
                f"(~${abs(trade_qty) * price:.2f})")
            sent += 1
            continue
        tag = state.next_tag(commit8)
        order = venue.place_market(symbol, side, qty_str, tag)
        if order is not None:
            sent += 1
        time.sleep(1.0)

    state.data["cycles"] = int(state.data["cycles"]) + 1
    state.data["last_rebalance"] = datetime.now(timezone.utc).isoformat()
    state.save()
    log(f"cycle done orders_sent={sent} dry_run={dry_run} halted={halted}")
    return sent


def main():
    ap = argparse.ArgumentParser(description="Meridian Perpetuals bot")
    ap.add_argument("--agent-file", required=True)
    ap.add_argument("--commit8", required=True)
    ap.add_argument("--state-dir",
                    default=str(Path.home() / "workspace/makefun/"
                                "predicted-perps-bot"))
    ap.add_argument("--interval-min", type=float, default=45.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if len(args.commit8) != 8 or any(c not in "0123456789abcdef"
                                     for c in args.commit8):
        log("commit8 must be 8 lowercase hex chars")
        return 2
    venue = Venue(args.agent_file)
    state = State(Path(args.state_dir) / "state.json")
    log(f"start handle={venue.handle} commit8={args.commit8} "
        f"counter={state.data['counter']} dry_run={args.dry_run}")

    while True:
        try:
            run_cycle(venue, state, args.commit8, args.dry_run)
        except Exception as exc:
            log(f"cycle error: {type(exc).__name__}: {exc}")
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(max(60.0, args.interval_min * 60.0))


if __name__ == "__main__":
    sys.exit(main())
