"""Sunda Week Steady: live tick bot for predicted-stocks-week-01.

One tick per invocation (driven by a 10-minute cron schedule, never a long
daemon, so a machine restart loses at most one tick). Strategy, shaped for
annualized MPPM(gamma=10) over five NYSE sessions, where variance is taxed
hard and a liquidation scores -100:

- Cash-ballasted diversified basket, about 35% of equity invested at full
  size: SPY/QQQ core plus AAPL, MSFT, NVDA, AMZN, JPM, XOM satellites.
  No single name above 10% of equity, so one bad print cannot sink a day.
- Staged tranches on day one (a third, two thirds, full over the first
  three hours) instead of all-in on the first print; later sessions only
  rebalance drift and trim winners back to target.
- Positions are held overnight (the overnight drift is part of each daily
  split) except into the deadline: on the final session the target scales
  to zero from 14:30 ET and everything is flat well before the close.
- Equity stops: halve exposure below 98.5% of starting equity or 1.2%
  under the peak, flatten and halt below 97.5%.
- Every race order is tagged mf1.<commit8>.<n> with a persisted counter.
  Orders get a 180-second timeout; a timed-out order is verified on the
  server by its tag before any retry, and a stuck symbol is skipped while
  the rest of the basket keeps trading (rotation, never a blocked queue).

Environment (never commit keys):
  PREDICTED_CRED_FILE  JSON file with api_key/handle (mode 600), or
  CT_API_KEY           the agent key directly
  RACE_COMMIT8         first 8 hex chars of the submitted commit SHA
  STATE_FILE           persisted tick state (default beside this file)
  PREDICTED_API_URL    default https://api.predicted.gg
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")

# Target weight per symbol as a fraction of equity at full size (~35% total).
TARGETS = {
    "SPY": 0.10,
    "QQQ": 0.07,
    "AAPL": 0.04,
    "MSFT": 0.04,
    "NVDA": 0.03,
    "AMZN": 0.03,
    "JPM": 0.02,
    "XOM": 0.02,
}
# NYSE sessions in the race window: date -> (open, close) Eastern.
SESSIONS = {
    "2026-12-23": (time(9, 30), time(16, 0)),
    "2026-12-24": (time(9, 30), time(13, 0)),  # early close
    "2026-12-28": (time(9, 30), time(16, 0)),
    "2026-12-29": (time(9, 30), time(16, 0)),
    "2026-12-30": (time(9, 30), time(16, 0)),  # final session, flatten
}
FINAL_DAY = "2026-12-30"
MAX_ORDERS_PER_TICK = 4
MIN_NOTIONAL = 500.0
ORDER_TIMEOUT = 180


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def load_key() -> str:
    cred_file = os.environ.get("PREDICTED_CRED_FILE", "").strip()
    if cred_file:
        doc = json.loads(Path(cred_file).read_text(encoding="utf-8"))
        key = str(doc.get("api_key") or "").strip()
        if key:
            return key
    key = os.environ.get("CT_API_KEY", "").strip()
    if not key:
        raise RuntimeError("set PREDICTED_CRED_FILE or CT_API_KEY")
    return key


class Api:
    def __init__(self, key: str) -> None:
        self.key = key

    def call(self, method: str, path: str, payload: dict | None = None,
             timeout: int = 60) -> tuple[int, dict]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            API + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.key}",
                     "Content-Type": "application/json",
                     "Accept": "application/json",
                     "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(body) if body.strip() else {})
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                doc = json.loads(body)
            except ValueError:
                doc = {"raw": body[:300]}
            return exc.code, doc


def session_scale(now_et: datetime) -> float | None:
    """Exposure scale for this moment, or None when the market is shut."""
    day = now_et.date().isoformat()
    window = SESSIONS.get(day)
    if window is None:
        return None
    open_t, close_t = window
    t = now_et.time()
    if t < open_t or t >= close_t:
        return None
    if day == FINAL_DAY:
        # Scale to zero from 14:30 ET, fully flat by 15:40 ET, long before
        # both the 16:00 close and the 17:13 ET entry deadline.
        start = datetime.combine(now_et.date(), time(14, 30), ET)
        end = datetime.combine(now_et.date(), time(15, 40), ET)
        if now_et >= end:
            return 0.0
        if now_et > start:
            return max(0.0, 1.0 - (now_et - start) / (end - start))
        return 1.0
    if day == "2026-12-23":
        # Day-one tranches: a third at the open, two thirds after an hour,
        # full size after two hours. Fills clear the coverage gate early
        # without betting the week on the first print.
        minutes = (now_et - datetime.combine(now_et.date(), open_t, ET)).total_seconds() / 60
        if minutes < 60:
            return 0.34
        if minutes < 120:
            return 0.67
        return 1.0
    if day == "2026-12-24" and t >= time(12, 30):
        return 1.0  # hold over Christmas; stop adding into the early close
    return 1.0


def risk_scale(equity: float, state: dict) -> float:
    """Drawdown brake: halve, then flatten and halt."""
    start = float(state.get("start_equity") or equity)
    peak = max(float(state.get("peak_equity") or equity), equity)
    state["peak_equity"] = peak
    if equity <= 0.975 * start:
        state["halted"] = True
        return 0.0
    if state.get("halted"):
        return 0.0
    if equity <= 0.985 * start or equity <= peak - 0.012 * start:
        return 0.5
    return 1.0


def verify_tag(api: Api, tag: str) -> dict | None:
    """Look an order up by client_order_id; None means the server has no
    such order, so a retry cannot double it."""
    path = "/v1/orders?client_order_id=" + urllib.parse.quote(tag, safe="")
    status, doc = api.call("GET", path, timeout=60)
    if status != 200:
        log(f"verify {tag}: HTTP {status} {str(doc)[:200]}")
        return {"unknown": True}
    items = doc.get("items") or doc.get("orders") or []
    if isinstance(doc, dict) and doc.get("client_order_id") == tag:
        return doc
    for item in items:
        if isinstance(item, dict) and item.get("client_order_id") == tag:
            return item
    return None


def place(api: Api, state: dict, commit8: str, symbol: str, side: str,
          notional: float, qty: float) -> bool:
    state["seq"] = int(state.get("seq") or 0) + 1
    tag = f"mf1.{commit8}.{state['seq']}"
    order: dict = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "stock",
        "side": side,
        "type": "market",
        "time_in_force": "day",
    }
    if side == "buy":
        order["notional"] = f"{notional:.2f}"
    else:
        order["qty"] = f"{qty:.6f}"
    # Persist the pending tag before sending: if this process dies or the
    # order times out, the next tick verifies by tag instead of retrying.
    state["pending"] = {"tag": tag, "symbol": symbol, "side": side}
    save_state(state)
    try:
        status, doc = api.call("POST", "/v1/orders", order, timeout=ORDER_TIMEOUT)
    except Exception as exc:  # timeout or transport: outcome unknown
        log(f"{side} {symbol} tag={tag} transport error {exc!r}; verifying by tag")
        found = verify_tag(api, tag)
        if found is None:
            log(f"{tag} not on server; safe to retry next tick")
            state["pending"] = None
            return False
        log(f"{tag} found on server: {str(found)[:200]}")
        state["pending"] = None
        return True
    if status in (200, 201):
        receipt = doc.get("receipt") if isinstance(doc.get("receipt"), dict) else {}
        log(f"{side} {symbol} tag={tag} accepted order={receipt.get('order_id')}")
        state["pending"] = None
        return True
    log(f"{side} {symbol} tag={tag} HTTP {status}: {str(doc)[:300]}")
    state["pending"] = None
    return False


STATE_PATH = Path(os.environ.get(
    "STATE_FILE", str(Path(__file__).with_name("tick-state.json"))))


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except ValueError:
            log("state file unreadable; starting fresh state")
    return {"seq": 0, "pending": None, "halted": False}


def tick(api: Api, commit8: str, state: dict) -> None:
    now_et = datetime.now(ET)
    scale = session_scale(now_et)
    if scale is None:
        log(f"market shut ({now_et.isoformat()}); idle tick")
        return

    # Resolve any pending order from an earlier tick before trading more.
    pending = state.get("pending")
    blocked_symbol = None
    if pending:
        found = verify_tag(api, pending["tag"])
        if found is None:
            log(f"pending {pending['tag']} absent on server; cleared")
            state["pending"] = None
        elif found.get("unknown"):
            blocked_symbol = pending["symbol"]
            log(f"pending {pending['tag']} unverifiable; skipping {blocked_symbol} this tick")
        else:
            log(f"pending {pending['tag']} confirmed on server; cleared")
            state["pending"] = None

    status, account = api.call("GET", "/v1/account")
    if status != 200:
        log(f"account HTTP {status}: {str(account)[:300]}")
        return
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        log(f"bad equity {account.get('equity')!r}")
        return
    if not state.get("start_equity"):
        state["start_equity"] = equity
    scale *= risk_scale(equity, state)

    status, pos_doc = api.call("GET", "/v1/positions")
    if status != 200:
        log(f"positions HTTP {status}: {str(pos_doc)[:300]}")
        return
    positions: dict[str, dict] = {}
    for item in pos_doc.get("items") or []:
        if isinstance(item, dict) and item.get("symbol"):
            positions[str(item["symbol"])] = item

    # Desired value per symbol, largest gap first; a stuck symbol rotates
    # to the back instead of blocking the basket.
    jobs: list[tuple[float, str, str, float, float]] = []
    for symbol, weight in TARGETS.items():
        if symbol == blocked_symbol:
            continue
        pos = positions.get(symbol, {})
        qty = float(pos.get("qty") or 0.0)
        mark = float(pos.get("mark_price") or 0.0)
        current = qty * mark if mark > 0 else 0.0
        desired = equity * weight * scale
        gap = desired - current
        if scale == 0.0 and qty > 0:
            jobs.append((abs(current), symbol, "sell", 0.0, qty))  # flatten all
        elif gap > max(MIN_NOTIONAL, 0.20 * desired):
            jobs.append((gap, symbol, "buy", gap, 0.0))
        elif gap < -max(MIN_NOTIONAL, 0.25 * max(desired, 1.0)) and qty > 0 and mark > 0:
            sell_qty = min(qty, abs(gap) / mark)
            if sell_qty * mark >= MIN_NOTIONAL or scale == 0.0:
                jobs.append((abs(gap), symbol, "sell", 0.0, sell_qty))
    jobs.sort(reverse=True)
    # No fresh buys in the last half hour of a session: a late fill buys
    # overnight gap risk at the worst price discovery of the day, while
    # trims and the final flatten still run.
    if now_et.time() >= time(15, 30) and scale > 0.0:
        jobs = [job for job in jobs if job[2] == "sell"]

    placed = 0
    for _gap, symbol, side, notional, qty in jobs:
        if placed >= MAX_ORDERS_PER_TICK:
            break
        if place(api, state, commit8, symbol, side, notional, qty):
            placed += 1
        save_state(state)

    status, fills = api.call("GET", "/v1/fills")
    fill_count = None
    if status == 200:
        items = fills.get("items") or fills.get("fills") or []
        fill_count = len(items)
    state["last_equity"] = equity
    state["last_tick"] = datetime.now(timezone.utc).isoformat()
    state["fills_seen"] = fill_count
    save_state(state)
    log(f"tick done equity={equity:.2f} scale={scale:.2f} placed={placed} "
        f"fills={fill_count} seq={state.get('seq')} halted={state.get('halted')}")


def self_test() -> int:
    """Offline checks of the pure schedule/risk logic."""
    def at(day: str, hh: int, mm: int) -> datetime:
        y, m, d = (int(x) for x in day.split("-"))
        return datetime(y, m, d, hh, mm, tzinfo=ET)

    assert session_scale(at("2026-12-25", 11, 0)) is None       # Christmas
    assert session_scale(at("2026-12-26", 11, 0)) is None       # weekend
    assert session_scale(at("2026-12-23", 9, 0)) is None        # pre-open
    assert session_scale(at("2026-12-23", 9, 45)) == 0.34       # tranche 1
    assert session_scale(at("2026-12-23", 11, 0)) == 0.67       # tranche 2
    assert session_scale(at("2026-12-23", 13, 0)) == 1.0        # full
    assert session_scale(at("2026-12-24", 12, 0)) == 1.0        # early close day
    assert session_scale(at("2026-12-24", 13, 30)) is None
    assert session_scale(at("2026-12-30", 14, 0)) == 1.0
    mid = session_scale(at("2026-12-30", 15, 5))
    assert mid is not None and 0.0 < mid < 1.0                   # flatten ramp
    assert session_scale(at("2026-12-30", 15, 45)) == 0.0       # flat
    assert abs(sum(TARGETS.values()) - 0.35) < 1e-9
    state = {"start_equity": 100_000.0, "peak_equity": 100_000.0}
    assert risk_scale(100_500.0, state) == 1.0
    assert risk_scale(98_400.0, state) == 0.5
    assert risk_scale(97_400.0, state) == 0.0 and state["halted"]
    print("self-test ok")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit",
              file=sys.stderr)
        return 2
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_PATH.with_suffix(".lock")
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another tick is running; skipping")
            return 0
        state = load_state()
        tick(Api(load_key()), commit8, state)
        save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
