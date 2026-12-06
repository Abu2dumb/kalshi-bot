# =====================================================================
#  Kalshi 15-minute crypto bot
#  - ENGINE (top half): plain Python, runs in a background thread on the
#    server, so alerts / exits / logging keep working with the page closed.
#  - UI (bottom half): sliders + dashboard. Sliders are saved to the database
#    and the engine reads the saved values every cycle.
# =====================================================================
import math, time, os, json, base64, uuid, sqlite3, threading, zlib, hashlib
from datetime import datetime, timezone, timedelta
import requests
from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

# ---------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------
def clean_val(v):
    """Strip spaces and one pair of surrounding quotes (a secret pasted as "value" would otherwise break)."""
    v = (v or "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1].strip()
    return v


def env(name, default=""):
    return clean_val(os.environ.get(name, default))


BASE = os.environ.get("KALSHI_BASE_URL", "https://api.elections.kalshi.com/trade-api/v2")
API_PREFIX = "/trade-api/v2"
DB_PATH = os.path.join(os.environ.get("DB_DIR", "/data"), "trades.db")

# series ticker, Coinbase product, TradingView symbol
# KXXRP15M is confirmed. KXDOGE15M is my best guess; if DOGE says "No open market",
# check the real series ticker on kalshi.com and fix it here.
ASSETS = {
    "BTC":  ("KXBTC15M",  "BTC-USD",  "COINBASE:BTCUSD"),
    "ETH":  ("KXETH15M",  "ETH-USD",  "COINBASE:ETHUSD"),
    "SOL":  ("KXSOL15M",  "SOL-USD",  "COINBASE:SOLUSD"),
    "XRP":  ("KXXRP15M",  "XRP-USD",  "COINBASE:XRPUSD"),
    "DOGE": ("KXDOGE15M", "DOGE-USD", "COINBASE:DOGEUSD"),
}

MIN_PRICE = 0.12          # never buy contracts cheaper than 12% (lottery tickets)
SCALP_MAX_PRICE = 0.92    # never buy anything above this
MAX_SECS = 680            # don't enter too early
TICK_SECONDS = 5          # engine cycle
LOG_WINDOW = (60, 300)    # a market is logged when it has between these many seconds left

DEFAULTS = {
    "auto_trade": True, "auto_on_boot": True,
    # entry
    "min_edge": 2, "min_secs_left": 91, "safe_max_price": 85,
    "scalp_on": False, "scalp_tp": 6, "scalp_sl": 6,
    # sizing
    "bankroll": 20.0, "kelly": 0.15, "max_stake_pct": 5,
    "bet_min": 1.0, "bet_max": 3.0, "fixed_bet": False, "max_contracts": 3,
    "daily_loss_cap": 3.0,
    # safety / model
    "pause_on_losses": True, "follow_kalshi": True, "never_against": 74,
    "shrink": 70, "max_edge": 8, "proven_min": 40, "auto_trust": True,
    "max_spread": 5, "max_disagree": 25,
    # three brains
    "brains_needed": 2, "w_math": 50, "w_chart": 25, "w_flow": 25,
    # scale-in
    "max_entries": 2, "add_min_gain": 5,
    # data sources
    "src_kraken": True, "src_binance": True, "src_tv": True, "src_coinglass": True, "max_src_gap": 0.4,
    # exits
    "take_profit": 20, "stop_loss": -10, "force_close": 40,
    "flip_exit": 31, "profit_lock": 45, "min_hold": 20,
    "trail_on": True, "trail_start": 10, "trail_back": 6,
    "manage_manual": False, "manual_alerts": True,
    # assets / display
    "assets": ["BTC", "ETH", "SOL"], "show_tv": False,
    # discord
    "discord_on": True, "discord_webhook": "", "owner_webhook": "",
    # public "calls only" feed (independent of the automated trader's edge / stop-loss settings)
    "calls_on": True, "call_every": 15, "call_conf": 60, "call_brains": 2, "call_min_secs": 90,
    "call_max_price": 85, "call_tp": 15, "call_sl": 10, "call_board": True,
    "call_grace": 60, "tz_hours": -5, "call_show_close": True,
    "call_msg_hold": False, "call_msg_wait": False, "call_details": False,
    "alert_buy": True, "alert_scalp": True, "alert_wait": True,
    "alert_hold": True, "alert_cash": True, "alert_cut": True, "hold_every": 180,
    "alert_result": True, "record_footer": True,
    "ping_everyone": False, "ping_important_only": True,
}

# ---------------------------------------------------------------------
# Database (one connection per code generation, guarded by a lock)
# ---------------------------------------------------------------------
_conn = None
_lock = threading.RLock()


def _init_schema(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker TEXT, asset TEXT, side TEXT,
        entry_price REAL, exit_price REAL, count INTEGER,
        pnl REAL, status TEXT, created_at TEXT, closed_at TEXT);
    CREATE TABLE IF NOT EXISTS signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker TEXT UNIQUE, asset TEXT,
        model_up REAL, adj_up REAL, mid REAL,
        side TEXT, cost REAL, edge REAL, would_trade INTEGER,
        secs REAL, logged_at TEXT, result TEXT,
        b_math REAL, b_chart REAL, b_flow REAL);
    CREATE TABLE IF NOT EXISTS blocked (ticker TEXT PRIMARY KEY, reason TEXT, at TEXT);
    CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS alerts (k TEXT PRIMARY KEY, at REAL);
    CREATE TABLE IF NOT EXISTS held (
        ticker TEXT PRIMARY KEY, asset TEXT, side TEXT, count INTEGER,
        entry REAL, mode TEXT, last_pnl REAL, last_cur REAL,
        opened_at REAL, seen INTEGER, exit_reason TEXT, attempts INTEGER, peak REAL, manual INTEGER);
    CREATE TABLE IF NOT EXISTS snap (k TEXT PRIMARY KEY, v TEXT, at REAL);
    CREATE TABLE IF NOT EXISTS calls (
        ticker TEXT PRIMARY KEY, side TEXT, price REAL, asset TEXT,
        made_at TEXT, result TEXT, announced INTEGER,
        peak REAL, state TEXT, exit_price REAL, exit_kind TEXT, conf REAL, kmid REAL);
    CREATE TABLE IF NOT EXISTS elog (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, src TEXT, msg TEXT);
    """)
    for table, col, typ in (("signals", "b_math", "REAL"), ("signals", "b_chart", "REAL"),
                            ("signals", "b_flow", "REAL"), ("held", "peak", "REAL"),
                            ("calls", "peak", "REAL"), ("calls", "state", "TEXT"),
                            ("calls", "exit_price", "REAL"), ("calls", "exit_kind", "TEXT"),
                            ("calls", "conf", "REAL"), ("calls", "kmid", "REAL"),
                            ("held", "manual", "INTEGER")):
        have = [r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()]
        if col not in have:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    c.commit()


def dbq(sql, args=(), commit=False):
    global _conn
    with _lock:
        if _conn is None:
            os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
            _conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
            try:
                _conn.execute("PRAGMA journal_mode=WAL")
            except Exception:
                pass
            _init_schema(_conn)
        cur = _conn.execute(sql, args)
        rows = cur.fetchall() if cur.description else []
        if commit:
            _conn.commit()
        return rows


def elog(src, err):
    """Keep the last ~100 errors so problems are visible on the page."""
    try:
        dbq("INSERT INTO elog (at, src, msg) VALUES (?,?,?)",
            (time.time(), src, str(err)[:300]), commit=True)
        dbq("DELETE FROM elog WHERE id < (SELECT MAX(id) FROM elog) - 100", commit=True)
    except Exception:
        pass


def meta_get(k, default=None):
    rows = dbq("SELECT v FROM meta WHERE k=?", (k,))
    return rows[0][0] if rows else default


def meta_set(k, v):
    dbq("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (k, str(v)), commit=True)


def put_snap(k, obj):
    dbq("INSERT OR REPLACE INTO snap (k, v, at) VALUES (?,?,?)",
        (k, json.dumps(obj), time.time()), commit=True)


def get_snap(k):
    rows = dbq("SELECT v, at FROM snap WHERE k=?", (k,))
    if not rows:
        return None, None
    try:
        return json.loads(rows[0][0]), rows[0][1]
    except Exception:
        return None, None


def get_settings():
    S = dict(DEFAULTS)
    raw = meta_get("settings")
    if raw:
        try:
            S.update(json.loads(raw))
        except Exception:
            pass
    return S


def save_settings(S):
    new = json.dumps(S, sort_keys=True)
    if meta_get("settings") != new:
        meta_set("settings", new)


# ---------------------------------------------------------------------
# Persistence without a Fly volume (Upstash Redis over HTTPS) + engine lock
# ---------------------------------------------------------------------
MACHINE_ID = os.environ.get("FLY_MACHINE_ID", "local")
ENGINE_ID = f"{MACHINE_ID}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
STATE_KEY = os.environ.get("STATE_KEY", "kalshi_bot_state_v1")
LOCK_KEY = STATE_KEY + ":engine_lock"
STATE_TABLES = ["trades", "signals", "blocked", "meta", "alerts", "held", "calls"]
VOLATILE_META = {"last_tick", "engine_started", "balance", "resolve_note", "last_backup",
                 "engine_owner", "engine_hb", "remote_error", "last_order"}
_remote_ready = False
_last_push_hash, _last_push_at = None, 0.0


def remote_on():
    return bool(env("UPSTASH_REDIS_REST_URL") and env("UPSTASH_REDIS_REST_TOKEN"))


def remote_cmd(cmd):
    r = requests.post(env("UPSTASH_REDIS_REST_URL").rstrip("/"), json=cmd,
                      headers={"Authorization": "Bearer " + env("UPSTASH_REDIS_REST_TOKEN")},
                      timeout=10)
    if r.status_code >= 400:
        raise RuntimeError(f"Upstash {r.status_code}: {r.text[:150]}")
    data = r.json()
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(data["error"])
    return data.get("result") if isinstance(data, dict) else data


def dump_state():
    out = {}
    for t in STATE_TABLES:
        cols = [r[1] for r in dbq(f"PRAGMA table_info({t})")]
        rows = dbq(f"SELECT {','.join(cols)} FROM {t}")
        if t == "meta":
            rows = [r for r in rows if r[0] not in VOLATILE_META]
        out[t] = {"cols": cols, "rows": rows}
    return json.dumps(out, separators=(",", ":"), sort_keys=True)


def load_state(blob):
    data = json.loads(zlib.decompress(base64.b64decode(blob)).decode())
    for t in STATE_TABLES:
        if t not in data:
            continue
        cols = data[t]["cols"]
        dbq(f"DELETE FROM {t}")
        for row in data[t]["rows"]:
            dbq(f"INSERT OR REPLACE INTO {t} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                tuple(row))
    dbq("SELECT 1", commit=True)


def remote_pull():
    """Load the latest saved state from Upstash. Marks the remote as safe to write to."""
    global _remote_ready
    blob = remote_cmd(["GET", STATE_KEY])
    if blob:
        load_state(blob)
    _remote_ready = True


def remote_sync_start():
    """Used by the page at startup: restore saved settings into an empty database."""
    global _remote_ready
    if not remote_on() or _remote_ready:
        return
    try:
        fresh = not (dbq("SELECT 1 FROM meta WHERE k='settings'") or dbq("SELECT 1 FROM trades LIMIT 1")
                     or dbq("SELECT 1 FROM signals LIMIT 1"))
        if fresh:
            remote_pull()
        else:
            _remote_ready = True
    except Exception as e:
        elog("restore", e)


def maybe_push_backup(force=False):
    """Save everything to Upstash whenever it changes (at most every 30s).
    Never pushes before the remote state is known, so a failed restore cannot wipe the backup."""
    global _last_push_hash, _last_push_at
    if not remote_on() or not _remote_ready:
        return
    now = time.time()
    if not force and now - _last_push_at < 60:
        return
    _last_push_at = now
    state = dump_state()
    h = hashlib.md5(state.encode()).hexdigest()
    if h == _last_push_hash:
        return
    blob = base64.b64encode(zlib.compress(state.encode(), 9)).decode()
    if len(blob) > 900_000:
        elog("backup", "saved state is too large to back up")
        return
    remote_cmd(["SET", STATE_KEY, blob])
    _last_push_hash = h
    meta_set("last_backup", now)


_pulled_once, _remote_checked_at, _remote_ok = False, 0.0, True


def claim_engine():
    """Only one engine may run.
    - On one machine: a lock in the local database decides between the engine process and the page's thread.
    - Across machines (when Upstash is set): a lock keyed by machine id, refreshed once a minute, so Upstash
      usage stays far below the free plan's 500K commands a month."""
    global _pulled_once, _remote_checked_at, _remote_ok
    now = time.time()
    owner, hb = meta_get("engine_owner"), float(meta_get("engine_hb", 0) or 0)
    if owner and owner != ENGINE_ID and now - hb < 30:
        return False
    meta_set("engine_owner", ENGINE_ID)
    meta_set("engine_hb", now)
    if not remote_on():
        return True
    if now - _remote_checked_at >= 60:
        _remote_checked_at = now
        try:
            cur = remote_cmd(["GET", LOCK_KEY])
            if cur is None:
                _remote_ok = remote_cmd(["SET", LOCK_KEY, MACHINE_ID, "NX", "EX", 150]) == "OK"
            elif cur == MACHINE_ID:
                remote_cmd(["SET", LOCK_KEY, MACHINE_ID, "EX", 150])
                _remote_ok = True
            else:
                _remote_ok = False                  # another Fly machine owns the engine
            if _remote_ok and not _pulled_once:
                remote_pull()                       # start from the latest saved state
                _pulled_once = True
            if meta_get("remote_error"):
                meta_set("remote_error", "")
        except Exception as e:
            elog("lock", e)
            meta_set("remote_error", str(e)[:200])
            _remote_ok = True                       # Upstash broken: keep running, just no backups
    return _remote_ok


# ---------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------
_cache = {}


def cached(key, ttl, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (now, val)
    return val


def block_ticker(ticker, reason):
    verb = "INSERT OR REPLACE" if reason == "closed" else "INSERT OR IGNORE"   # 'closed' always wins
    dbq(f"{verb} INTO blocked (ticker, reason, at) VALUES (?,?,?)",
        (ticker, reason, datetime.now(timezone.utc).isoformat()), commit=True)


def is_blocked(ticker):
    return bool(dbq("SELECT 1 FROM blocked WHERE ticker=?", (ticker,)))


def entries_made(ticker):
    return int(meta_get(f"ent|{ticker}", 0) or 0)


def entry_block(ticker, S):
    """Why this market can't be entered right now (None = allowed).
    Closed markets are locked for good. A market we are in may get ONE more entry
    (up to max_entries) only while the position is clearly winning, never to average down."""
    rows = dbq("SELECT reason FROM blocked WHERE ticker=?", (ticker,))
    if not rows:
        return None
    if rows[0][0] == "closed":
        return "already closed this market (no buying back in)"
    n = entries_made(ticker)
    if n == 0:
        return "you already hold this market"          # manual position: never add to it
    if n >= int(S["max_entries"]):
        return f"already entered {n}x (max {S['max_entries']} per market)"
    h = dbq("SELECT seen, last_pnl FROM held WHERE ticker=?", (ticker,))
    if not h or not h[0][0]:
        return "waiting for the first order to fill"
    if (h[0][1] or 0) < S["add_min_gain"] / 100.0:
        return f"only adds to a position that is up {S['add_min_gain']}%+"
    return None


def should_alert(key, cooldown):
    now = time.time()
    rows = dbq("SELECT at FROM alerts WHERE k=?", (key,))
    if rows and now - rows[0][0] < cooldown:
        return False
    dbq("INSERT OR REPLACE INTO alerts (k, at) VALUES (?,?)", (key, now), commit=True)
    return True


def fee_pc(p, n=1):
    """Kalshi taker fee per contract: 0.07*C*P*(1-P) rounded UP to the next cent per order."""
    n = max(1, int(n))
    return math.ceil(0.07 * n * p * (1 - p) * 100 - 1e-9) / 100.0 / n


def cdf(x):
    """Student-t (5 degrees of freedom) rescaled to unit variance. Exact closed form, no scipy needed."""
    th = math.atan(x * math.sqrt(5.0 / 3.0) / math.sqrt(5.0))
    c = math.cos(th)
    return 0.5 + (th + math.sin(th) * c * (1 + (2.0 / 3.0) * c * c)) / math.pi


def ema(values, n):
    if not values:
        return [0]
    k = 2 / (n + 1)
    out = [values[0]]
    for x in values[1:]:
        out.append(x * k + out[-1] * (1 - k))
    return out


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return 50.0
    gains = [max(b - a, 0) for a, b in zip(closes, closes[1:])][-n:]
    losses = [max(a - b, 0) for a, b in zip(closes, closes[1:])][-n:]
    ag = sum(gains) / n if gains else 0
    al = sum(losses) / n if losses else 1e-9
    return 100 - 100 / (1 + ag / al)


def sigma_ps(closes):
    if len(closes) < 30:
        return 0.001
    rets = [math.log(b / a) for a, b in zip(closes[-61:], closes[-60:])]
    var = rets[0] ** 2
    for r in rets[1:]:
        var = 0.94 * var + 0.06 * r * r
    slow = math.sqrt(sum(r * r for r in rets) / len(rets))
    return max((0.55 * math.sqrt(var) + 0.45 * slow) / math.sqrt(60), 1e-7)


def settle_stat(spot, secs, ticks, close_ts):
    """Kalshi settles on the average of the final 60 seconds vs the market's target
    (floor_strike). Estimate that average and its uncertainty."""
    L = 60.0
    if secs > L + 25:
        return spot, secs * 0.62
    elif secs > L:
        return spot, (secs - L) + L / 3.2
    recent = [p for t, p in ticks if t >= close_ts - L]
    if recent:
        avg = sum(recent) / len(recent)
        w = secs / L
        return w * spot + (1 - w) * avg, max(secs * 0.32, 0.65)
    return spot, max(secs * 0.4, 0.65)


def dollars(m, key):
    v = m.get(f"{key}_dollars")
    if v not in (None, ""):
        return float(v)
    v = m.get(key)
    return float(v) / 100 if v not in (None, "") else None


def parse_ts(s):
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def asset_from_ticker(ticker):
    return next((a for a, v in ASSETS.items() if ticker.startswith(v[0])), None)


def fmt_secs(s):
    s = int(max(0, s))
    return f"{s // 60}:{s % 60:02d}"


# ---------------------------------------------------------------------
# Kalshi API
# ---------------------------------------------------------------------
_key = None


def _private_key():
    global _key
    if _key is None:
        pem = env("KALSHI_PRIVATE_KEY_PEM").replace("\\n", "\n")
        _key = serialization.load_pem_private_key(pem.encode(), password=None)
    return _key


def _sign(msg):
    k = _private_key()
    if isinstance(k, rsa.RSAPrivateKey):
        return k.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                       salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    return k.sign(msg)


def kalshi_headers(method, path):
    ts = str(int(time.time() * 1000))
    msg = f"{ts}{method}{path.split('?')[0]}".encode()
    return {
        "KALSHI-ACCESS-KEY": env("KALSHI_KEY_ID"),
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(_sign(msg)).decode(),
        "Content-Type": "application/json",
    }


def kget(path, params=None):
    r = requests.get(BASE + path, params=params,
                     headers=kalshi_headers("GET", API_PREFIX + path), timeout=8)
    r.raise_for_status()
    return r.json()


def get_open_market(series):
    def f():
        ms = kget("/markets", {"series_ticker": series, "status": "open", "limit": 8}).get("markets", [])
        now = time.time()
        open_ms = [m for m in ms if parse_ts(m["close_time"]) > now]
        return min(open_ms, key=lambda m: m["close_time"]) if open_ms else None
    return cached(("mk", series), 4, f)


def get_market(ticker, fresh=False):
    def f():
        return kget(f"/markets/{ticker}").get("market", {}) or {}
    if fresh:
        return f()
    return cached(("mt", ticker), 4, f)


def fetch_balance():
    raw = cached("bal", 15, lambda: kget("/portfolio/balance"))
    if raw.get("balance") is not None:
        return float(raw["balance"]) / 100.0
    return float(raw.get("balance_dollars", 0) or 0)


def fetch_balance_fresh():
    raw = kget("/portfolio/balance")
    if raw.get("balance") is not None:
        return float(raw["balance"]) / 100.0
    return float(raw.get("balance_dollars", 0) or 0)


def fetch_positions():
    """Open positions. Kalshi returns position_fp: positive = YES contracts, negative = NO."""
    data = cached("pos", 4, lambda: kget("/portfolio/positions",
                                         {"count_filter": "position", "limit": 200}))
    out = []
    for p in data.get("market_positions", []) or []:
        q = p.get("position_fp", p.get("position"))
        try:
            q = float(q)
        except (TypeError, ValueError):
            q = 0.0
        if abs(q) < 0.5:
            continue
        n = int(round(abs(q)))
        try:
            expo = float(p.get("market_exposure_dollars") or 0)
        except (TypeError, ValueError):
            expo = 0.0
        out.append({"ticker": p.get("ticker"), "side": "yes" if q > 0 else "no",
                    "count": n, "entry": (expo / n) if (n and expo > 0) else None})
    return out


def place_order(ticker, side, count, price, tif, reduce_only=False):
    """V2 order. side 'bid' = buy YES, 'ask' = sell YES (selling YES == buying NO at 1-price)."""
    path = "/portfolio/events/orders"
    body = {
        "ticker": ticker, "side": side, "count": f"{count:.2f}", "price": f"{price:.4f}",
        "time_in_force": tif, "self_trade_prevention_type": "taker_at_cross",
        "client_order_id": str(uuid.uuid4()),
    }
    if reduce_only:
        body["reduce_only"] = True
    r = requests.post(BASE + path, json=body,
                      headers=kalshi_headers("POST", API_PREFIX + path), timeout=12)
    try:                                              # keep the last order + Kalshi's exact answer so it is visible on the page
        meta_set("last_order", json.dumps({"at": time.time(), "ticker": ticker, "side": side, "count": body["count"],
                                           "price": body["price"], "tif": tif, "reduce_only": bool(reduce_only),
                                           "status": r.status_code, "body": r.text[:600]}))
    except Exception:
        pass
    if r.status_code not in (200, 201):
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    return r.json()


def enter_order(ticker, side, n, ya, yb):
    """Buy with an immediate-or-cancel order so nothing is left resting."""
    if side == "yes":
        if ya is None or ya >= 0.99:
            raise ValueError("no usable ask to buy into")
        return place_order(ticker, "bid", n, min(0.99, round(ya + 0.01, 4)), "immediate_or_cancel")
    if yb is None or yb <= 0.01:
        raise ValueError("no usable bid to sell into")
    return place_order(ticker, "ask", n, max(0.01, round(yb - 0.01, 4)), "immediate_or_cancel")


def close_order(ticker, side, n, yb, ya, slip):
    """Sell by crossing the book, reduce-only so it can never flip the position."""
    if side == "yes":
        if yb is None:
            raise ValueError("no yes_bid to sell into")
        return place_order(ticker, "ask", n, max(0.01, round(yb - slip, 4)),
                           "immediate_or_cancel", reduce_only=True)
    if ya is None:
        raise ValueError("no yes_ask to buy back")
    return place_order(ticker, "bid", n, min(0.99, round(ya + slip, 4)),
                       "immediate_or_cancel", reduce_only=True)


# ---------------------------------------------------------------------
# Market data. Prices: Coinbase + Kraken + Binance. Flow: Binance spot/futures (+ CoinGlass if you
# have a key). Technical rating: TradingView's public scanner (unofficial, may stop working).
# Every source is optional: a failing source is skipped and shown on the page, never fatal.
# ---------------------------------------------------------------------
KRAKEN = {"BTC": "XBTUSD", "ETH": "ETHUSD", "SOL": "SOLUSD", "XRP": "XRPUSD", "DOGE": "XDGUSD"}
BINANCE = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT", "XRP": "XRPUSDT", "DOGE": "DOGEUSDT"}
BINANCE_HOSTS = ["https://api.binance.com", "https://api.binance.us"]   # .com is blocked in the US
UA = {"User-Agent": "Mozilla/5.0 (compatible; kalshi-bot)"}
_bn_host = None
_src_state = {}
_prem = {}


def soft_ok(name):
    _src_state.setdefault(name, {})["ok_at"] = time.time()


def soft_fail(name, e):
    st_ = _src_state.setdefault(name, {})
    st_["err"], st_["err_at"] = str(e)[:140], time.time()
    if time.time() - st_.get("logged", 0) > 600:           # log each source's trouble at most every 10 min
        st_["logged"] = time.time()
        elog(name, e)


def http_json(url, params=None, headers=None, timeout=6, method="GET", body=None):
    r = requests.request(method, url, params=params, headers=headers or UA, json=body, timeout=timeout)
    r.raise_for_status()
    return r.json()


def binance_get(path, params):
    global _bn_host
    order = ([_bn_host] if _bn_host else []) + [h for h in BINANCE_HOSTS if h != _bn_host]
    last = None
    for h in order:
        try:
            data = http_json(h + path, params)
            _bn_host = h
            return data
        except Exception as e:
            last = e
    raise last


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def src_prices(asset, product, S):
    """Latest price from each enabled exchange."""
    out = {}
    try:
        out["Coinbase"] = cached(("px", "cb", asset), 4, lambda: float(
            http_json(f"https://api.exchange.coinbase.com/products/{product}/ticker", timeout=5)["price"]))
        soft_ok("Coinbase")
    except Exception as e:
        soft_fail("Coinbase", e)
    if S.get("src_kraken") and asset in KRAKEN:
        def kr():
            r = http_json("https://api.kraken.com/0/public/Ticker", {"pair": KRAKEN[asset]}, timeout=5)["result"]
            return float(list(r.values())[0]["c"][0])
        try:
            out["Kraken"] = cached(("px", "kr", asset), 4, kr)
            soft_ok("Kraken")
        except Exception as e:
            soft_fail("Kraken", e)
    if S.get("src_binance") and asset in BINANCE:
        try:
            out["Binance"] = cached(("px", "bn", asset), 4, lambda: float(
                binance_get("/api/v3/ticker/price", {"symbol": BINANCE[asset]})["price"]))
            soft_ok("Binance")
        except Exception as e:
            soft_fail("Binance", e)
    return out


def get_candles(asset, product, S):
    """1-minute closes + volumes + start time of the newest candle. Coinbase first, Binance as backup."""
    def cb():
        r = http_json(f"https://api.exchange.coinbase.com/products/{product}/candles", {"granularity": 60}, timeout=7)
        c = list(reversed(r[:120]))
        return [x[4] for x in c], [x[5] for x in c], c[-1][0]
    try:
        return cached(("ohlc", "cb", asset), 20, cb)
    except Exception as e:
        soft_fail("Coinbase candles", e)
    if S.get("src_binance") and asset in BINANCE:
        def bn():
            k = binance_get("/api/v3/klines", {"symbol": BINANCE[asset], "interval": "1m", "limit": 120})
            return [float(x[4]) for x in k], [float(x[5]) for x in k], k[-1][0] / 1000.0
        return cached(("ohlc", "bn", asset), 20, bn)
    raise RuntimeError("no candle source available")


def coinglass_funding(asset):
    """Average perpetual funding rate across exchanges (needs a paid COINGLASS_API_KEY). Untested schema:
    anything unexpected just disables this source."""
    key = env("COINGLASS_API_KEY")
    if not key:
        return None

    def f():
        j = http_json("https://open-api-v4.coinglass.com/api/futures/fundingRate/exchange-list",
                      {"symbol": asset}, headers={"CG-API-KEY": key, "accept": "application/json"}, timeout=8)
        vals = []

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k == "funding_rate" and isinstance(v, (int, float)):
                        vals.append(float(v))
                    else:
                        walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(j.get("data"))
        if not vals:
            raise RuntimeError("no funding_rate in response: " + str(j)[:100])
        return sum(vals) / len(vals) / 100.0              # CoinGlass reports percent; use a fraction
    try:
        v = cached(("cg", asset), 120, f)
        soft_ok("CoinGlass")
        return v
    except Exception as e:
        soft_fail("CoinGlass", e)
        return None


def flow_data(asset, S):
    """Order-flow style inputs. Any missing piece stays None."""
    d = {"taker": None, "funding": None, "basis": None, "cg": None}
    if S.get("src_binance") and asset in BINANCE:
        try:
            k = cached(("bnk", asset), 20, lambda: binance_get(
                "/api/v3/klines", {"symbol": BINANCE[asset], "interval": "1m", "limit": 12}))
            last5 = k[-6:-1]                                  # five finished candles
            vol = sum(float(x[5]) for x in last5)
            if vol > 0:
                d["taker"] = sum(float(x[9]) for x in last5) / vol   # share of volume that was aggressive buying
            soft_ok("Binance flow")
        except Exception as e:
            soft_fail("Binance flow", e)
        try:
            pi = cached(("bnf", asset), 60, lambda: http_json(
                "https://fapi.binance.com/fapi/v1/premiumIndex", {"symbol": BINANCE[asset]}))
            d["funding"] = float(pi["lastFundingRate"])
            idx, mk = float(pi["indexPrice"]), float(pi["markPrice"])
            if idx > 0:
                d["basis"] = mk / idx - 1
            soft_ok("Binance futures")
        except Exception as e:
            soft_fail("Binance futures", e)
    if S.get("src_coinglass"):
        d["cg"] = coinglass_funding(asset)
    return d


def tv_ratings(S, symbols):
    """TradingView technical rating (-1 strong sell .. +1 strong buy) from its public scanner endpoint."""
    if not S.get("src_tv") or not symbols:
        return {}

    def f():
        body = {"symbols": {"tickers": list(symbols), "query": {"types": []}},
                "columns": ["Recommend.All|1", "Recommend.All|5", "Recommend.All|15"]}
        j = http_json("https://scanner.tradingview.com/crypto/scan", method="POST", body=body, timeout=8)
        out = {}
        for row in j.get("data", []):
            vals = row.get("d") or []
            if len(vals) == 3 and all(isinstance(v, (int, float)) for v in vals):
                out[row["s"]] = 0.3 * vals[0] + 0.4 * vals[1] + 0.3 * vals[2]
        if not out:
            raise RuntimeError("TradingView returned no ratings")
        return out
    try:
        v = cached(("tv", tuple(sorted(symbols))), 15, f)
        soft_ok("TradingView")
        return v
    except Exception as e:
        soft_fail("TradingView", e)
        return {}


def source_summary(S):
    now, out = time.time(), {}
    for name, st_ in _src_state.items():
        ok, er = st_.get("ok_at", 0), st_.get("err_at", 0)
        out[name] = {"ok": bool(ok) and now - ok < 120 and ok >= er - 1,
                     "ago": (now - ok) if ok else None, "err": st_.get("err") if er > ok else None}
    return out


# ---------------------------------------------------------------------
# Technicals + chart patterns (Brain 2 inputs)
# ---------------------------------------------------------------------
def technicals(closes):
    if len(closes) < 30:
        return {}, 50.0
    e9, e21 = ema(closes, 9)[-1], ema(closes, 21)[-1]
    macd = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    hist = macd[-1] - ema(macd, 9)[-1]
    r = rsi(closes)
    mom = closes[-1] / closes[-6] - 1
    c5 = closes[::-1][::5][::-1]
    htf = (1 if ema(c5, 9)[-1] > ema(c5, 21)[-1] else -1) if len(c5) >= 22 else 0
    votes = {"EMA": 1 if e9 > e21 else -1, "RSI": 1 if r > 55 else -1 if r < 45 else 0,
             "MACD": 1 if hist > 0 else -1, "MOM": 1 if mom > 0 else -1, "5M": htf}
    return votes, r


def vol_ratio(vols):
    prev = vols[-22:-2]
    m = sum(prev) / len(prev) if prev else 0
    return vols[-2] / m if (m > 0 and len(vols) >= 3) else 1.0


def _pivots(c, k=3):
    hi, lo = [], []
    for i in range(k, len(c) - k):
        w = c[i - k:i + k + 1]
        if c[i] == max(w) and c[i] != c[i - 1]:
            hi.append((i, c[i]))
        if c[i] == min(w) and c[i] != c[i - 1]:
            lo.append((i, c[i]))
    return hi, lo


def _slope(p):
    n = len(p)
    mx = sum(x for x, _ in p) / n
    my = sum(y for _, y in p) / n
    d = sum((x - mx) ** 2 for x, _ in p) or 1
    return sum((x - mx) * (y - my) for x, y in p) / d


def _p(name, bias, conf, target=None, inv=None):
    return dict(name=name, bias=bias, state="CONFIRMED" if conf else "FORMING",
                adj=bias * (0.06 if conf else 0.025), target=target, inv=inv)


NONE_PAT = dict(name="None", bias=0, state="", adj=0.0, target=None, inv=None)


def _find(c):
    w = c[-45:]
    n = len(w)
    last = w[-1]
    rng = max(w) - min(w)
    if n < 30 or rng <= 0 or rng / last < 0.0008:
        return NONE_PAT
    hi, lo = _pivots(w)
    near = lambda i: n - 1 - i <= 15
    if len(hi) >= 3 and near(hi[-1][0]):
        (a, av), (b, bv), (d, dv) = hi[-3:]
        if bv > av and bv > dv and abs(av - dv) <= 0.2 * rng:
            neck = (min(w[a:b + 1]) + min(w[b:d + 1])) / 2
            return _p("Head & Shoulders", -1, last < neck, neck - (bv - neck), dv)
    if len(lo) >= 3 and near(lo[-1][0]):
        (a, av), (b, bv), (d, dv) = lo[-3:]
        if bv < av and bv < dv and abs(av - dv) <= 0.2 * rng:
            neck = (max(w[a:b + 1]) + max(w[b:d + 1])) / 2
            return _p("Inverse Head & Shoulders", 1, last > neck, neck + (neck - bv), dv)
    if len(hi) >= 2 and near(hi[-1][0]):
        (a, av), (d, dv) = hi[-2:]
        tr = min(w[a:d + 1])
        if d - a >= 5 and abs(av - dv) <= 0.12 * rng and min(av, dv) - tr >= 0.25 * rng:
            return _p("Double Top (M)", -1, last < tr, tr - (min(av, dv) - tr), max(av, dv))
    if len(lo) >= 2 and near(lo[-1][0]):
        (a, av), (d, dv) = lo[-2:]
        pk = max(w[a:d + 1])
        if d - a >= 5 and abs(av - dv) <= 0.12 * rng and pk - max(av, dv) >= 0.25 * rng:
            return _p("Double Bottom (W)", 1, last > pk, pk + (pk - max(av, dv)), min(av, dv))
    fl, po = w[-11:-1], w[-26:-11]
    pm, fr = po[-1] - po[0], max(fl) - min(fl)
    if abs(pm) / po[0] >= 0.0015 and fr <= 0.5 * abs(pm):
        if pm > 0 and fl[-1] - fl[0] <= 0.15 * pm:
            return _p("Bull Flag", 1, last > max(fl), max(fl) + pm, min(fl))
        if pm < 0 and fl[-1] - fl[0] >= 0.15 * pm:
            return _p("Bear Flag", -1, last < min(fl), min(fl) + pm, max(fl))
    if len(hi) >= 2 and len(lo) >= 2:
        H, L = hi[-3:], lo[-3:]
        fh, fl_ = _slope(H) * n / rng, _slope(L) * n / rng
        up_ = H[-1][1] + _slope(H) * (n - 1 - H[-1][0])
        dn_ = L[-1][1] + _slope(L) * (n - 1 - L[-1][0])
        ht = max(v for _, v in H) - min(v for _, v in L)
        flat = lambda f: abs(f) <= 0.2
        if flat(fh) and fl_ > 0.2:
            name, b = "Ascending Triangle", 1
        elif fh < -0.2 and flat(fl_):
            name, b = "Descending Triangle", -1
        elif fh < -0.2 and fl_ > 0.2:
            name, b = "Symmetrical Triangle", 0
        elif fh > 0.2 and fl_ > fh:
            name, b = "Rising Wedge", -1
        elif fl_ < -0.2 and fh < fl_:
            name, b = "Falling Wedge", 1
        elif flat(fh) and flat(fl_):
            name, b = "Rectangle", 0
        else:
            return NONE_PAT
        if last > up_:
            return _p(name + " breakout", 1, True, up_ + ht, dn_)
        if last < dn_:
            return _p(name + " breakdown", -1, True, dn_ - ht, up_)
        return _p(name, b, False, up_ + ht if b > 0 else dn_ - ht if b < 0 else None,
                  dn_ if b > 0 else up_ if b < 0 else None)
    return NONE_PAT


def find_pattern(c):
    try:
        return _find(c)
    except Exception:
        return NONE_PAT


# ---------------------------------------------------------------------
# The three brains
#   1 MATH : distance to target, volatility, time left, 60-second settlement averaging
#   2 CHART: EMA/RSI/MACD/momentum votes, chart patterns (volume-checked), TradingView rating
#   3 FLOW : Binance taker buying, Binance-vs-others price lead, funding/basis (+CoinGlass funding)
# ---------------------------------------------------------------------
def brain_chart(votes, pat, vr, tv):
    s = (sum(votes.values()) / len(votes)) if votes else 0.0
    adj = pat["adj"]
    if pat["state"] == "CONFIRMED":
        adj *= 1.3 if vr >= 1.3 else 0.5 if vr < 0.8 else 1.0
    score = 0.7 * s + 0.3 * tv if tv is not None else s
    return clamp(0.5 + 0.22 * score + adj, 0.03, 0.97)


def bn_lead_bps(asset, px):
    """How far Binance is above/below the other exchanges, relative to its own recent average."""
    others = [v for k, v in px.items() if k != "Binance"]
    if "Binance" not in px or not others:
        return None
    ref = sum(others) / len(others)
    cur = (px["Binance"] / ref - 1) * 1e4
    h = _prem.setdefault(asset, [])
    base = sum(h) / len(h) if len(h) >= 10 else None
    h.append(cur)
    del h[:-120]
    return None if base is None else cur - base


def brain_flow(f, lead):
    sc, n = 0.0, 0
    if f["taker"] is not None:
        sc += clamp((f["taker"] - 0.5) * 6, -1, 1) * 0.45
        n += 1
    if lead is not None:
        sc += clamp(lead / 8.0, -1, 1) * 0.30
        n += 1
    fr = f["funding"] if f["funding"] is not None else f["cg"]
    if fr is not None:
        sc += clamp(-fr / 0.0005, -1, 1) * 0.15          # very positive funding = crowded longs: fade
        n += 1
    if f["basis"] is not None:
        sc += clamp(f["basis"] / 0.001, -1, 1) * 0.10
        n += 1
    return None if n == 0 else clamp(0.5 + 0.12 * sc, 0.35, 0.65)


def vote_of(p):
    return 0 if p is None else (1 if p >= 0.53 else -1 if p <= 0.47 else 0)


def next_window(c, nm, secs):
    """Display-only lean for the NEXT 15-minute window. Not used for trading."""
    try:
        r = rsi(c)
        e9, e21 = ema(c, 9)[-1], ema(c, 21)[-1]
        macd = [a - b for a, b in zip(ema(c, 12), ema(c, 26))]
        sg = ema(macd, 9)
        parts = {"Trend": 1 if e9 > e21 else -1, "15m": 1 if c[-1] > c[-16] else -1,
                 "5m": 1 if c[-1] > c[-6] else -1,
                 "MACD": 1 if (macd[-1] - sg[-1]) > (macd[-6] - sg[-6]) else -1}
        fade = -1 if r > 75 else 1 if r < 25 else 0
        score = clamp((sum(parts.values()) + 2 * fade) / 6, -1, 1)
        a = abs(score)
        label = "NEUTRAL" if a < 0.15 else "STRONGER LEAN" if a >= 0.7 else "LEAN" if a >= 0.4 else "WEAK LEAN"
        return dict(p=0.5 + 0.08 * score, label=label, parts=parts, fade=fade, neutral=a < 0.15,
                    k=nm, listed=nm is not None, opens=secs)
    except Exception:
        return None


# ---------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------
_ticks = {}


def bot_proven(S):
    rows = dbq("SELECT model_up, mid, result FROM signals WHERE result IS NOT NULL")
    n = len(rows)
    if n < S["proven_min"]:
        return False, n
    bm = sum((r[0] - (1.0 if r[2] == "yes" else 0.0)) ** 2 for r in rows) / n
    bk = sum((r[1] - (1.0 if r[2] == "yes" else 0.0)) ** 2 for r in rows) / n
    return bm < bk, n


def losing_streak():
    reset_id = int(meta_get("pause_reset_id", 0) or 0)
    rows = dbq("SELECT pnl FROM trades WHERE id > ? ORDER BY id DESC LIMIT 3", (reset_id,))
    return len(rows) == 3 and all((r[0] or 0) < 0 for r in rows)


def daily_pnl_usd():
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    rows = dbq("SELECT COALESCE(SUM(pnl*entry_price*count),0) FROM trades WHERE closed_at >= ?", (start,))
    return float(rows[0][0] or 0.0)


_hist = {}


def get_open_markets(series):
    """Open markets for a series, soonest-closing first (cached a few seconds)."""
    def f():
        ms = kget("/markets", {"series_ticker": series, "status": "open", "limit": 20}).get("markets", [])
        now = time.time()
        return sorted([m for m in ms if parse_ts(m["close_time"]) > now], key=lambda m: m["close_time"])
    return cached(("mks", series), 4, f)


def skill_scores():
    """(model error, Kalshi error, n) over settled signals, or None if there are none."""
    rows = dbq("SELECT model_up, mid, result FROM signals WHERE result IS NOT NULL")
    n = len(rows)
    if n == 0:
        return None
    bm = sum((r[0] - (1.0 if r[2] == "yes" else 0.0)) ** 2 for r in rows) / n
    bk = sum((r[1] - (1.0 if r[2] == "yes" else 0.0)) ** 2 for r in rows) / n
    return bm, bk, n


def analyse(asset, S, tv=None):
    series, product, tvsym = ASSETS[asset]
    mkts = get_open_markets(series)
    if not mkts:
        return {"asset": asset, "err": "No open market right now"}
    m = mkts[0]
    if m.get("floor_strike") is None:
        return {"asset": asset, "err": "Market has no target price"}
    strike, ticker, close_ts = float(m["floor_strike"]), m["ticker"], parse_ts(m["close_time"])

    try:
        allc, vols, last_ts = get_candles(asset, product, S)
    except Exception as e:
        return {"asset": asset, "err": f"Price history unavailable: {str(e)[:60]}"}
    now = time.time()
    if now - last_ts > 180:
        return {"asset": asset, "err": "Price data is stale. Waiting for fresh candles."}
    px = src_prices(asset, product, S)
    if not px:
        return {"asset": asset, "err": "No exchange price available"}
    vals = sorted(px.values())
    spot = vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2
    if len(vals) >= 2 and (vals[-1] / vals[0] - 1) * 100 > S["max_src_gap"]:
        return {"asset": asset, "err": f"Exchanges disagree by more than {S['max_src_gap']}%. No calls until they agree."}
    closed = allc[:-1]
    if len(closed) < 30:
        return {"asset": asset, "err": "Not enough price history yet"}
    pct = (spot / strike - 1) * 100
    if abs(pct) > 2.5:
        return {"asset": asset, "err": f"Data mismatch: price is {pct:+.1f}% from Kalshi's target. No calls until they match."}

    tb = _ticks.setdefault(asset, [])
    tb.append((now, spot))
    del tb[:-450]
    secs = max(close_ts - now, 1)

    # ---- the three brains ----
    sig = sigma_ps(closed)
    mu, vf = settle_stat(spot, secs, tb, close_ts)
    z = math.log(mu / strike) / math.sqrt(sig * sig * vf + 0.00018 ** 2)
    votes, rsi_v = technicals(closed)
    pat, vr = find_pattern(closed), vol_ratio(vols)
    fd = flow_data(asset, S)
    brains = {"math": cdf(z),
              "chart": brain_chart(votes, pat, vr, (tv or {}).get(tvsym)),
              "flow": brain_flow(fd, bn_lead_bps(asset, px))}
    wts = {"math": S["w_math"], "chart": S["w_chart"], "flow": S["w_flow"]}
    avail = {k: v for k, v in brains.items() if v is not None and wts[k] > 0}
    tot = sum(wts[k] for k in avail)
    up = sum(wts[k] * v for k, v in avail.items()) / tot if tot > 0 else brains["math"]
    up = clamp(up, 0.035, 0.965)

    # ---- blend with Kalshi's own price ----
    ya, yb = dollars(m, "yes_ask"), dollars(m, "yes_bid")
    if ya is not None and yb is not None:
        mid = (ya + yb) / 2
    else:
        mid = ya if ya is not None else (yb if yb is not None else 0.5)
    model_w = 1 - S["shrink"] / 100.0
    sk = skill_scores()
    if S["auto_trust"] and sk and sk[2] >= S["proven_min"]:
        model_w = clamp(0.5 + 10 * (sk[1] - sk[0]), 0.2, 0.8)   # trust the model more only if it has earned it
    adj = model_w * up + (1 - model_w) * mid

    cost_yes = ya if ya is not None else mid
    cost_no = (1 - yb) if yb is not None else (1 - mid)
    n_est = max(1, int(S["max_contracts"]))
    edge_yes = adj - cost_yes - fee_pc(cost_yes, n_est)
    edge_no = (1 - adj) - cost_no - fee_pc(cost_no, n_est)
    best = max(edge_yes, edge_no)
    side = "yes" if edge_yes > edge_no else "no"
    cost = cost_yes if side == "yes" else cost_no
    ds = 1 if side == "yes" else -1

    # ---- gates ----
    why = []
    min_secs = max(S["min_secs_left"], S["force_close"] + 15)
    if best < S["min_edge"] / 100.0:
        why.append(f"edge {best * 100:.1f}% is under the {S['min_edge']}% minimum")
    if best > S["max_edge"] / 100.0:
        why.append("edge looks too big to be real")
    if secs < min_secs:
        why.append("too close to expiry")
    if secs > MAX_SECS:
        why.append("too early in the window")
    if cost < MIN_PRICE:
        why.append("price too low (lottery ticket)")
    spread = (ya - yb) if (ya is not None and yb is not None) else 1.0
    if spread > S["max_spread"] / 100.0:
        why.append(f"spread {spread * 100:.0f}% is too wide for a clean fill")
    if abs(up - mid) > S["max_disagree"] / 100.0:
        why.append(f"model and Kalshi disagree by {abs(up - mid) * 100:.0f}%: staying out")

    bvotes = {k: vote_of(v) for k, v in brains.items()}
    need = min(int(S["brains_needed"]), len(avail))
    agree_n = sum(1 for k in avail if bvotes[k] == ds)
    if len(avail) and agree_n < need:
        why.append(f"only {agree_n} of {len(avail)} brains agree (need {need})")

    mode = None
    if cost <= S["safe_max_price"] / 100.0:
        mode = "SAFE"
    elif S["scalp_on"] and cost <= SCALP_MAX_PRICE:
        mode = "SCALP"
    else:
        why.append("price above SAFE max" + ("" if S["scalp_on"] else " (scalps off)"))

    favored = "yes" if mid >= 0.5 else "no"
    conf_k = max(mid, 1 - mid)
    if side != favored and conf_k >= S["never_against"] / 100.0:
        why.append(f"Kalshi is {conf_k * 100:.0f}% sure the other way")
    proven, n_settled = bot_proven(S)
    if S["follow_kalshi"] and not proven and side != favored:
        if n_settled >= S["proven_min"]:
            why.append(f"Kalshi's prices have been more accurate than the model over {n_settled} markets, "
                       "so only trading with Kalshi")
        else:
            why.append(f"bot unproven ({n_settled}/{S['proven_min']} settled), only trading with Kalshi")
    blk = entry_block(ticker, S)
    if blk:
        why.append(blk)
    if S["pause_on_losses"] and losing_streak():
        why.append("paused after 3 losses in a row")
    if daily_pnl_usd() <= -abs(S["daily_loss_cap"]):
        why.append("daily loss cap reached")

    should_trade = (not why) and mode is not None
    ps = adj if side == "yes" else 1 - adj
    if should_trade and mode == "SAFE":
        plan = (f"Buy {side.upper()} up to {(ps - S['min_edge'] / 100.0 - fee_pc(ps, n_est)) * 100:.0f}% · "
                f"cash out at +{S['take_profit']}% · cut losses at {S['stop_loss']}%")
    elif should_trade:
        plan = f"Scalp · sell at {(cost + S['scalp_tp'] / 100) * 100:.0f}% · cut at {(cost - S['scalp_sl'] / 100) * 100:.0f}%"
    elif why:
        plan = why[0]
        if abs(z) >= 0.8 and cost > S["safe_max_price"] / 100.0:
            lvl = strike * math.exp(ds * 0.6 * sig * math.sqrt(vf))
            plan = (f"Trend is {side.upper()} but it costs {cost * 100:.0f}%. Wait for a pullback toward "
                    f"${lvl:,.4f} (target ${strike:,.4f}) or a price of {S['safe_max_price']}% or less.")
    else:
        plan = "Setup isn't strong enough yet."

    conf = clamp(abs(adj - 0.5) * 100 + (agree_n / max(len(avail), 1)) * 40, 0, 100)
    if why:
        conf = min(conf, 45)

    h = _hist.setdefault(ticker, [])
    mn = int(now // 60)
    if not h or h[-1][0] != mn:
        h.append([mn, adj])
    else:
        h[-1][1] = adj
    del h[:-15]
    if len(_hist) > 40:
        for k in list(_hist)[:-20]:
            _hist.pop(k, None)

    nxt = None
    if len(allc) >= 30:
        nm = mkts[1] if len(mkts) > 1 else None
        nk = None
        if nm:
            nyb, nya = dollars(nm, "yes_bid"), dollars(nm, "yes_ask")
            nk = (nyb + nya) / 2 if (nyb is not None and nya is not None) else None
        nxt = next_window(allc, nk, secs)

    srcs = list(px) + [k for k, v in (("Binance flow", fd["taker"]), ("Binance futures", fd["funding"]),
                                      ("CoinGlass", fd["cg"]), ("TradingView", (tv or {}).get(tvsym)))
                       if v is not None]
    return {
        "asset": asset, "ticker": ticker, "spot": spot, "strike": strike, "close_ts": close_ts,
        "secs": secs, "pct": pct, "chg5": (spot / allc[-6] - 1) * 100,
        "up": up, "adj": adj, "mid": mid, "edge": best, "side": side, "cost": cost, "mode": mode,
        "why": why, "should_trade": should_trade, "yes_ask": ya, "yes_bid": yb, "plan": plan,
        "brains": brains, "bvotes": bvotes, "agree_n": agree_n, "avail_n": len(avail), "need": need,
        "votes": votes, "rsi": rsi_v, "vr": vr, "pat": pat, "nxt": nxt, "conf": conf, "z": z,
        "closes": allc[-15:], "hist": [x[1] for x in h], "srcs": srcs,
        "model_w": model_w,
    }


def size_for(S, d, bal):
    """Fractional Kelly, then clamped into your min/max bet and max contracts."""
    c = d["cost"]
    p = d["adj"] if d["side"] == "yes" else 1 - d["adj"]
    f = max((p - c - fee_pc(c, 1)) / (1 - c), 0) if c < 1 else 0
    cash_cap = max(bal or 0, 0) * 0.9
    if S["fixed_bet"]:
        wanted = S["bet_max"]
    else:
        wanted = min(S["kelly"] * f * S["bankroll"], S["max_stake_pct"] / 100.0 * S["bankroll"])
    stake = min(max(wanted, S["bet_min"]), S["bet_max"], cash_cap)
    n = int(stake // c) if c > 0 else 0
    if n == 0 and 0 < c <= min(S["bet_max"], cash_cap):
        n = 1
    n = max(0, min(int(S["max_contracts"]), n))
    return n, n * c


# ---------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------
def webhook_url(S, channel="public"):
    """public = the calls-only channel for your server, owner = your private channel with all the detail."""
    if channel == "owner":
        return env("DISCORD_OWNER_WEBHOOK_URL") or clean_val(S.get("owner_webhook") or "")
    return env("DISCORD_WEBHOOK_URL") or clean_val(S.get("discord_webhook") or "")


def discord_fail_reason(S, channel):
    """Plain-English reason a Discord test failed, from the setting and Discord's own answer."""
    if not S.get("discord_on", True):
        return "The 'Send Discord messages' switch is OFF. Turn it on."
    if not webhook_url(S, channel):
        return ("No webhook is set for this channel. Add the "
                + ("DISCORD_OWNER_WEBHOOK_URL secret or paste it in the box above." if channel == "owner"
                   else "DISCORD_WEBHOOK_URL secret or paste it in the box above."))
    rows = dbq("SELECT msg FROM elog WHERE src='discord' ORDER BY id DESC LIMIT 1")
    why = rows[0][0] if rows else "no answer from Discord"
    if "404" in why or "Unknown Webhook" in why:
        why += " → that webhook was deleted or the URL is wrong. Make a new one in Discord and replace the secret."
    elif "401" in why:
        why += " → the webhook token in the URL is wrong. Copy the full URL again."
    return "Discord said: " + why


def send_discord(S, text, important=False, channel="owner"):
    """channel='public' is the calls feed (can @everyone and shows the record footer);
    channel='owner' is your private channel (never pings). important=True for BUY / SCALP / CASH OUT / CUT LOSSES."""
    url = webhook_url(S, channel)
    if not url or not S.get("discord_on", True):
        return False
    public = channel == "public"
    ping = public and bool(S.get("ping_everyone")) and (important or not S.get("ping_important_only", True))
    body = text[:1700]
    if public and S.get("record_footer", True):
        try:
            body += "\n" + record_line()
        except Exception:
            pass
    try:
        r = requests.post(url, json={"content": ("@everyone " + body) if ping else body,
                                     "username": "Kalshi Bot",
                                     "allowed_mentions": {"parse": ["everyone"] if ping else []}}, timeout=6)
        if r.status_code not in (200, 204):
            elog("discord", f"{r.status_code}: {r.text[:120]}")
            return False
        return True
    except Exception as e:
        elog("discord", e)
        return False


def board_update(S, lines):
    """One 'Live calls' message that is EDITED in place every cycle (no spam, no new notification)."""
    url = webhook_url(S, "public")
    if not url or not S.get("discord_on", True):
        return False
    body = "**Live calls**\n" + "\n".join(lines) + f"\n_updated {datetime.now(timezone.utc).strftime('%H:%M:%S')} UTC_"
    if S.get("record_footer", True):
        body += "\n" + record_line()
    payload = {"content": body, "allowed_mentions": {"parse": []}}
    base = url.split("?")[0]
    try:
        mid = meta_get("board_msg_id")
        if mid:
            r = requests.patch(f"{base}/messages/{mid}", json=payload, timeout=6)
            if r.status_code == 200:
                return True
            if r.status_code != 404:
                elog("discord board", f"{r.status_code}: {r.text[:100]}")
                return False
            meta_set("board_msg_id", "")             # the message was deleted: post a fresh one below
        r = requests.post(url, params={"wait": "true"}, json=dict(payload, username="Kalshi Bot"), timeout=6)
        if r.status_code in (200, 204):
            try:
                meta_set("board_msg_id", r.json().get("id", ""))
            except Exception:
                pass
            return True
        elog("discord board", f"{r.status_code}: {r.text[:100]}")
        return False
    except Exception as e:
        elog("discord board", e)
        return False


def arrow(side):
    return "⬆️" if side == "yes" else "⬇️"


def dir_word(side):
    return "UP" if side == "yes" else "DOWN"


def side_label(side):
    return f"{arrow(side)} {dir_word(side)} (Kalshi {side.upper()})"


def call_record():
    """(correct, total) over every BUY/SCALP call whose market has settled."""
    r = dbq("SELECT COUNT(*), COALESCE(SUM(CASE WHEN side = result THEN 1 ELSE 0 END), 0) "
            "FROM calls WHERE result IS NOT NULL")[0]
    return int(r[1]), int(r[0])


def best_mix(min_rows=50):
    """Search brain weights and how much to trust the model vs Kalshi, on settled markets.
    Fitted to past data, so treat the result as a hint, not a promise."""
    rows = dbq("SELECT b_math, b_chart, b_flow, mid, result FROM signals "
               "WHERE result IS NOT NULL AND b_math IS NOT NULL AND mid IS NOT NULL")
    if len(rows) < min_rows:
        return None
    ys = [1.0 if r[4] == "yes" else 0.0 for r in rows]
    kal = sum((r[3] - y) ** 2 for r, y in zip(rows, ys)) / len(rows)
    steps = [i / 4 for i in range(5)]
    combos = [(a, b, round(1 - a - b, 2)) for a in steps for b in steps if a + b <= 1.0001]
    best = None
    for wm, wc, wf in combos:
        mdl = []
        for r in rows:
            parts = [(wm, r[0]), (wc, r[1]), (wf, r[2])]
            tot = sum(w for w, v in parts if v is not None and w > 0)
            mdl.append(sum(w * v for w, v in parts if v is not None and w > 0) / tot if tot > 0 else r[0])
        for ti in range(11):
            t = ti / 10
            err = sum((t * m + (1 - t) * r[3] - y) ** 2 for m, r, y in zip(mdl, rows, ys)) / len(rows)
            if best is None or err < best["err"] - 1e-12:
                best = {"w_math": round(wm * 100), "w_chart": round(wc * 100), "w_flow": round(wf * 100),
                        "trust": round(t * 100), "err": err}
    best["kalshi"] = kal
    best["n"] = len(rows)
    return best


def call_stats():
    """Honest scorecard for the calls. Accuracy alone is not profit: what matters is the price paid."""
    rows = dbq("SELECT side, price, result, conf, kmid FROM calls WHERE result IS NOT NULL")
    n = len(rows)
    if not n:
        return None
    wins = sum(1 for r in rows if r[0] == r[2])
    pnl = sum(((1 - r[1]) if r[0] == r[2] else -r[1]) - fee_pc(r[1], 1) for r in rows)
    kal = [r for r in rows if r[4] is not None]
    kal_right = sum(1 for r in kal if (r[4] >= 0.5) == (r[2] == "yes"))
    dis = [r for r in kal if (r[4] >= 0.5) != (r[0] == "yes")]       # the bot picked the side Kalshi did NOT favor
    buckets = []
    for lo, hi, label in ((0.0, 0.60, "under 60%"), (0.60, 0.65, "60-65%"), (0.65, 0.70, "65-70%"),
                          (0.70, 0.80, "70-80%"), (0.80, 1.01, "80%+")):
        b = [r for r in rows if r[3] is not None and lo <= r[3] < hi]
        if b:
            w = sum(1 for r in b if r[0] == r[2])
            buckets.append({"bot's confidence": label, "calls": len(b), "right": w,
                            "hit rate %": round(w / len(b) * 100), "avg price paid %": round(sum(r[1] for r in b) / len(b) * 100)})
    return {"n": n, "wins": wins, "avg_price": sum(r[1] for r in rows) / n,
            "breakeven": sum(r[1] + fee_pc(r[1], 1) for r in rows) / n, "pnl": pnl,
            "kal_n": len(kal), "kal_right": kal_right,
            "dis_n": len(dis), "dis_right": sum(1 for r in dis if r[0] == r[2]), "buckets": buckets}


def record_line():
    ok, n = call_record()
    return f"🎯 Record: {ok}/{n}"


def msg_buy(S, d, n, add=False):
    auto = S["auto_trade"]
    head = "➕ **ADD to winner:" if add else "**BUY"
    return (f"{arrow(d['side'])} {head} {dir_word(d['side'])} · {d['asset']}** (Kalshi {d['side'].upper()}) "
            f"at **{d['cost'] * 100:.0f}%**\n"
            f"🧠 Brains: {d.get('agree_n', '?')}/{d.get('avail_n', '?')} agree\n"
            f"Model {d['adj'] * 100:.0f}% vs Kalshi {d['mid'] * 100:.0f}% · edge {d['edge'] * 100:.1f}% · "
            f"{fmt_secs(d['secs'])} left\n"
            f"Suggested size: {n} contract(s) (~${n * d['cost']:.2f})\n"
            f"Plan: cash out at +{S['take_profit']}% · cut losses at {S['stop_loss']}%\n"
            + ("🤖 Auto-trade is placing this order." if auto else "👤 Alert only: place it yourself on Kalshi."))


def msg_scalp(S, d, n):
    c = d["cost"] * 100
    return (f"{arrow(d['side'])} **SCALP {dir_word(d['side'])} · {d['asset']}** (Kalshi {d['side'].upper()})\n"
            f"Buy at **{c:.0f}%** → sell at **{c + S['scalp_tp']:.0f}%** · "
            f"cut losses at **{c - S['scalp_sl']:.0f}%**\n"
            f"Edge {d['edge'] * 100:.1f}% · {fmt_secs(d['secs'])} left · ~{n} contract(s)\n"
            + ("🤖 Auto-trade is placing this order." if S["auto_trade"] else "👤 Alert only."))


def msg_wait(S, d):
    reason = "; ".join(d["why"]) if d["why"] else "no edge"
    return (f"✋ **WAIT · {d['asset']}**: {reason}\n"
            f"Model {d['adj'] * 100:.0f}% vs Kalshi {d['mid'] * 100:.0f}% · {fmt_secs(d['secs'])} left")


REASONS = {
    "TP": "take-profit target hit", "LOCK": "model now says it ends against you, lock the profit",
    "TIME": "market is about to close", "SL": "stop-loss hit",
    "FLIP": "model flipped against your side", "SCALP-TP": "scalp target hit",
    "SCALP-SL": "scalp stop hit",
    "TRAIL": "trailing stop: price fell back from its high, lock the gain",
}


def exit_kind(status, pnl):
    if status in ("TP", "LOCK", "SCALP-TP", "TRAIL"):
        return "CASH"
    if status in ("SL", "FLIP", "SCALP-SL"):
        return "CUT"
    return "CASH" if pnl >= 0 else "CUT"


def msg_exit(S, kind, pos):
    head = "💲 **CASH OUT" if kind == "CASH" else "⚠️ **CUT LOSSES"
    if pos.get("manual") and not S.get("manage_manual"):
        tail = "👤 Your own trade: the bot will NOT sell it. Sell it yourself if you want to."
    else:
        tail = ("🤖 Selling automatically." if S["auto_trade"]
                else "👤 Alert only: sell it yourself on Kalshi.")
    return (f"{head} {pos['side'].upper()} · {pos['asset']}** at ~{pos['current'] * 100:.0f}% "
            f"({pos['pnl'] * 100:+.1f}%)\n"
            f"Reason: {REASONS.get(pos['status'], pos['status'])} · {fmt_secs(pos['secs_left'])} left\n{tail}")


def msg_result(call, result, details=False):
    """Big 🤝 for a winning call, big 🤬 for a losing one (a line starting with '# ' is a big heading)."""
    won = call["side"] == result
    extra = (f" · {arrow(call['side'])} {dir_word(call['side'])} at {call['price'] * 100:.0f}%, "
             f"settled {result.upper()}") if details else ""
    return f"# {'🤝' if won else '🤬'}\n**{'WIN' if won else 'LOSS'} · {call['asset']}**{extra}"


CALL_LABEL = {"UP": ("⬆️", "UP"), "DOWN": ("⬇️", "DOWN"), "WAIT": ("✋", "WAIT"), "HOLD": ("✋", "HOLD"),
              "CASH": ("💲", "CASH OUT"), "CUT": ("⚠️", "CUT LOSSES")}
CALL_KALSHI_LOCK = 0.75          # never call against Kalshi when it is at least this sure
CLOSED_NOTE = " (call closed: no new call this market)"


def fmt_close(S, close_ts):
    """Closing time of the 15-minute market in the server's time zone (tz_hours from UTC)."""
    dt = datetime.fromtimestamp(close_ts, timezone.utc) + timedelta(hours=float(S.get("tz_hours", -5)))
    return dt.strftime("%I:%M %p").lstrip("0")


def call_line(asset, state, extra="", p=None, close=None):
    """p = the bot's chance (0-1) that the market ends UP, shown as ▲72% ▼28%.
    close = when this 15-minute market ends, so nobody mixes up two different markets."""
    e, w = CALL_LABEL[state]
    pct = ""
    if p is not None:
        up = int(round(p * 100))
        pct = f" · ▲{up}% ▼{100 - up}%"
    tag = f" · ⏱ ends {close}" if close else ""
    return f"{e} **{asset} · {w}**{extra}{pct}{tag}"


def msg_hold(S, pos):
    wc = ""
    if pos.get("my_prob") is not None:
        flip = (1 - pos["my_prob"]) * 100
        wc = f" · win chance {pos['my_prob'] * 100:.0f}% · flip chance {flip:.0f}%" + (" ⚠️ watch closely" if flip >= 30 else "")
    ent = f" (bought at {pos['entry'] * 100:.0f}%)" if pos.get("entry") else ""
    mine = " (your trade)" if pos.get("manual") else ""
    return (f"✋ **HOLD {pos['side'].upper()} · {pos['asset']}**{mine}: {pos['pnl'] * 100:+.1f}% "
            f"at {pos['current'] * 100:.0f}%{ent}{wc} · {fmt_secs(pos['secs_left'])} left")


# ---------------------------------------------------------------------
# Positions: exits, alerts, locks, trade log
# ---------------------------------------------------------------------
HELD_COLS = ["ticker", "asset", "side", "count", "entry", "mode", "last_pnl", "last_cur",
             "opened_at", "seen", "exit_reason", "attempts", "peak", "manual"]


def held_rows():
    rows = dbq(f"SELECT {', '.join(HELD_COLS)} FROM held")
    return {r[0]: dict(zip(HELD_COLS, r)) for r in rows}


def upsert_held(row):
    dbq(f"INSERT OR REPLACE INTO held ({', '.join(HELD_COLS)}) VALUES ({', '.join('?' * len(HELD_COLS))})",
        tuple(row.get(c) for c in HELD_COLS), commit=True)


def log_trade(ticker, asset, side, entry, exit_p, count, pnl, status):
    now = datetime.now(timezone.utc).isoformat()
    dbq("INSERT INTO trades (ticker, asset, side, entry_price, exit_price, count, pnl, status, created_at, closed_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (ticker, asset, side, entry, exit_p, count, pnl, status, now, now), commit=True)


def decide_exit(S, pos, secs_left, mode, held_for, my_prob):
    pnl, diff = pos["pnl"], pos["diff"]
    have_entry = pos["entry"] is not None
    if secs_left < S["force_close"]:
        return "TIME"
    if not have_entry:
        return None
    if mode == "SCALP":
        if diff >= S["scalp_tp"] / 100.0:
            return "SCALP-TP"
        if diff <= -S["scalp_sl"] / 100.0:
            return "SCALP-SL"
        return None
    if pnl >= S["take_profit"] / 100.0:
        return "TP"
    if (S.get("trail_on") and pos.get("peak") is not None
            and pos["peak"] >= pos["entry"] + S["trail_start"] / 100.0
            and pos["peak"] - pos["current"] >= S["trail_back"] / 100.0):
        return "TRAIL"
    if pnl <= S["stop_loss"] / 100.0:
        return "SL"
    if my_prob is not None and held_for >= S["min_hold"]:
        if pnl > 0 and my_prob < S["profit_lock"] / 100.0:
            return "LOCK"
        if pnl <= 0 and my_prob < S["flip_exit"] / 100.0:
            return "FLIP"
    return None


def handle_positions(S, positions, A):
    now = time.time()
    held = held_rows()
    seen_now, snap_positions = set(), []

    for p in positions:
        t = p["ticker"]
        seen_now.add(t)
        block_ticker(t, "held")                      # never add to a market we already hold
        row = held.get(t)
        try:
            m = get_market(t)
        except Exception as e:
            elog(f"market {t}", e)
            continue
        yb, ya = dollars(m, "yes_bid"), dollars(m, "yes_ask")
        side, n = p["side"], p["count"]
        current = yb if side == "yes" else ((1 - ya) if ya is not None else None)
        if current is None:
            continue
        secs_left = max(0.0, parse_ts(m["close_time"]) - now) if m.get("close_time") else 0.0

        entry = p["entry"] or (row["entry"] if row and row["entry"] else None)
        mode = row["mode"] if row else "SAFE"
        opened = row["opened_at"] if row else now
        manual = bool(row["manual"]) if row else (entries_made(t) == 0)   # not opened by the bot
        asset = (row["asset"] if row else None) or asset_from_ticker(t) or "?"
        pnl = (current - entry) / entry if entry else 0.0
        diff = (current - entry) if entry else 0.0

        d = A.get(asset)
        my_prob = None
        if d and d.get("ticker") == t:
            my_prob = d["up"] if side == "yes" else 1 - d["up"]

        peak = max((row["peak"] if row and row["peak"] else current), current)
        pos = {"ticker": t, "asset": asset, "side": side, "count": n, "entry": entry,
               "current": current, "pnl": pnl, "diff": diff, "my_prob": my_prob,
               "flip": (1 - my_prob) if my_prob is not None else None,
               "secs_left": secs_left, "mode": mode, "status": None, "peak": peak, "manual": manual}
        status = decide_exit(S, pos, secs_left, mode, now - opened, my_prob)
        pos["status"] = status

        attempts = row["attempts"] if row else 0
        if status and S["auto_trade"] and (not manual or S.get("manage_manual")):
            try:
                close_order(t, side, n, yb, ya, min(0.20, 0.02 + 0.03 * attempts))
                attempts += 1
            except Exception as e:
                elog(f"close {t}", e)
                if should_alert(f"{t}|CLOSEFAIL", 120):
                    send_discord(S, f"⚠️ Auto-sell FAILED on `{t}`: {str(e)[:150]}. "
                                    "Sell it yourself on Kalshi.", important=True)

        upsert_held({"ticker": t, "asset": asset, "side": side, "count": n, "entry": entry or 0.0,
                     "mode": mode, "last_pnl": pnl, "last_cur": current, "opened_at": opened,
                     "seen": 1, "exit_reason": status, "attempts": attempts, "peak": peak,
                     "manual": 1 if manual else 0})

        if manual and not S.get("manual_alerts", True):
            pass                                     # alerts for hand-placed trades are switched off
        elif status:
            kind = exit_kind(status, pnl)
            if S["alert_cash" if kind == "CASH" else "alert_cut"] and should_alert(f"{t}|{kind}", 90):
                send_discord(S, msg_exit(S, kind, pos), important=True)
        elif S["alert_hold"] and should_alert(f"{t}|HOLD", S["hold_every"]):
            send_discord(S, msg_hold(S, pos))
        snap_positions.append(pos)

    # Positions that disappeared: closed by the bot, closed by you, or settled.
    for t, row in held.items():
        if t in seen_now:
            continue
        if not row["seen"]:
            if now - row["opened_at"] > 25:          # entry order never filled
                dbq("DELETE FROM held WHERE ticker=?", (t,), commit=True)
                elog("entry", f"{t}: order did not fill")
                if S["alert_buy"]:
                    send_discord(S, f"⚠️ The buy on `{t}` did not fill (price moved). No position was opened.",
                                 important=True)
            continue
        if row.get("manual"):                        # your own trade: just stop tracking it, don't log it as the bot's
            dbq("DELETE FROM held WHERE ticker=?", (t,), commit=True)
            block_ticker(t, "closed")
            continue
        entry = row["entry"] or 0.0
        try:
            mk = get_market(t, fresh=True)
        except Exception as e:
            elog(f"finalize {t}", e)
            continue                                 # can't tell what happened yet: try again next cycle
        result = mk.get("result")
        closed_ts = parse_ts(mk["close_time"]) if mk.get("close_time") else 0
        closed = bool(closed_ts) and closed_ts <= now
        if closed and result in ("yes", "no"):       # it ran to expiry: use the real settlement
            exit_p = 1.0 if row["side"] == result else 0.0
            pnl = ((exit_p - entry) / entry) if entry else 0.0
            status = "SETTLED"
        elif closed and now - closed_ts < 600:
            continue                                 # waiting for Kalshi to publish the result
        elif row["exit_reason"]:                     # sold before the market closed
            status, exit_p, pnl = row["exit_reason"], row["last_cur"], row["last_pnl"]
        else:
            status, exit_p, pnl = "MANUAL", row["last_cur"], row["last_pnl"]
        log_trade(t, row["asset"], row["side"], entry, exit_p, row["count"], pnl or 0.0, status)
        block_ticker(t, "closed")                    # never buy back into a market we left
        dbq("DELETE FROM held WHERE ticker=?", (t,), commit=True)

    put_snap("positions", snap_positions)


# ---------------------------------------------------------------------
# Signals log
# ---------------------------------------------------------------------
def log_signal(d):
    b = d.get("brains") or {}
    dbq("INSERT OR IGNORE INTO signals (ticker, asset, model_up, adj_up, mid, side, cost, edge, would_trade, secs, "
        "logged_at, b_math, b_chart, b_flow) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (d["ticker"], d["asset"], d["up"], d["adj"], d["mid"], d["side"], d["cost"],
         d["edge"], int(d["should_trade"]), d["secs"], datetime.now(timezone.utc).isoformat(),
         b.get("math"), b.get("chart"), b.get("flow")),
        commit=True)


_last_resolve = 0.0


def announce_results(S):
    """Send 🤝 / 🤬 once per settled call. Calls older than 2 hours are scored silently."""
    cut = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    for t, side, price, asset, made_at, result in dbq(
            "SELECT ticker, side, price, asset, made_at, result FROM calls "
            "WHERE result IS NOT NULL AND announced=0"):
        if S.get("alert_result", True) and made_at >= cut:
            sent_ok = send_discord(S, msg_result({"side": side, "price": price, "asset": asset}, result,
                                                 S.get("call_details", False)), channel="public")
            if not sent_ok and webhook_url(S) and S.get("discord_on", True):
                continue                              # Discord hiccup: try again next cycle
        dbq("UPDATE calls SET announced=1 WHERE ticker=?", (t,), commit=True)


def resolve_signals(S=None):
    global _last_resolve
    if time.time() - _last_resolve < 60:
        return
    _last_resolve = time.time()
    S = S or get_settings()
    rows = dbq("SELECT ticker FROM signals WHERE result IS NULL UNION "
               "SELECT ticker FROM calls WHERE result IS NULL ORDER BY 1 LIMIT 8")
    for (tk,) in rows:
        try:
            mk = get_market(tk, fresh=True)
            res = mk.get("result")
            meta_set("resolve_note", f"{tk}: status={mk.get('status')}, result={res!r}")
            if res in ("yes", "no"):
                dbq("UPDATE signals SET result=? WHERE ticker=?", (res, tk))
                dbq("UPDATE calls SET result=? WHERE ticker=?", (res, tk), commit=True)
        except Exception as e:
            meta_set("resolve_note", f"{tk}: {e}")
            elog(f"resolve {tk}", e)
    try:
        announce_results(S)
    except Exception as e:
        elog("announce", e)


# ---------------------------------------------------------------------
# One engine cycle
# ---------------------------------------------------------------------
# ---------------------------------------------------------------------
# The calls feed for your Discord server. It has its OWN settings (confidence, brains, time, price,
# cash-out and cut-loss levels) and ignores the automated trader's edge / stop-loss / bet settings.
# ---------------------------------------------------------------------
_last_call_cycle = 0.0


def caller_new(S, d):
    """(side, cost) if the bot would call UP/DOWN on this market right now, else None."""
    p = d["adj"]
    side = "yes" if p >= 0.5 else "no"
    ya, yb = d["yes_ask"], d["yes_bid"]
    cost = ya if side == "yes" else ((1 - yb) if yb is not None else None)
    if cost is None:
        return None
    ds = 1 if side == "yes" else -1
    avail = [k for k, v in d["brains"].items() if v is not None and S.get("w_" + k, 0) > 0]
    need = min(int(S["call_brains"]), len(avail))
    agree = sum(1 for k in avail if d["bvotes"].get(k) == ds)
    kal = "yes" if d["mid"] >= 0.5 else "no"
    against_kalshi = side != kal and max(d["mid"], 1 - d["mid"]) >= CALL_KALSHI_LOCK
    if (max(p, 1 - p) >= S["call_conf"] / 100.0 and S["call_min_secs"] <= d["secs"] <= MAX_SECS
            and MIN_PRICE <= cost <= S["call_max_price"] / 100.0 and agree >= need and not against_kalshi):
        return side, cost
    return None


def caller_exit(S, side, entry, peak, d, age=10 ** 6):
    """HOLD / CASH / CUT for a call we gave out. Returns (action, pnl, new_peak).
    CASH uses the price you could really sell at (bid). CUT LOSSES uses the middle price, so the normal gap
    between buy and sell price does not look like a loss, and never fires in the first `call_grace` seconds."""
    ya, yb = d["yes_ask"], d["yes_bid"]
    if side == "yes":
        bid, ask = yb, ya
    else:
        bid = (1 - ya) if ya is not None else None
        ask = (1 - yb) if yb is not None else None
    if bid is None or not entry:
        return "HOLD", 0.0, peak
    mid_side = (bid + ask) / 2 if ask is not None else bid
    peak = max(peak or bid, bid)
    pnl = (bid - entry) / entry
    pnl_mid = (mid_side - entry) / entry
    p_side = d["adj"] if side == "yes" else 1 - d["adj"]
    flip, secs = 1 - p_side, d["secs"]
    settled_in = age >= S.get("call_grace", 60)
    if bid >= 0.95 or pnl >= S["call_tp"] / 100.0:
        return "CASH", pnl, peak
    if peak >= entry + 0.10 and peak - bid >= 0.06:          # price fell back from its high
        return "CASH", pnl, peak
    if settled_in and pnl_mid <= -S["call_sl"] / 100.0:
        return "CUT", pnl, peak
    if flip >= 0.60:
        if pnl > 0:
            return "CASH", pnl, peak
        if settled_in:
            return "CUT", pnl, peak
    if flip >= 0.50 and pnl > 0:
        return "CASH", pnl, peak
    if secs < 60 and pnl > 0 and p_side < 0.85:
        return "CASH", pnl, peak
    if secs < 45 and pnl_mid <= 0 and p_side < 0.5 and bid > 0.05:
        return "CUT", pnl, peak
    return "HOLD", pnl, peak


def caller_cycle(S, A):
    if not S.get("calls_on", True):
        return
    lines, det = [], bool(S.get("call_details"))
    for asset in S["assets"]:
        d = A.get(asset)
        if d is None:
            continue
        state, extra = "WAIT", ""
        pp = None if "err" in d else d["adj"]
        cl = fmt_close(S, d["close_ts"]) if ("err" not in d and S.get("call_show_close", True)) else None
        if "err" not in d:
            t = d["ticker"]
            row = dbq("SELECT side, price, peak, state, made_at FROM calls WHERE ticker=?", (t,))
            if not row:
                pick = caller_new(S, d)
                if pick:
                    side, cost = pick
                    bid = d["yes_bid"] if side == "yes" else (1 - d["yes_ask"] if d["yes_ask"] is not None else cost)
                    dbq("INSERT OR IGNORE INTO calls (ticker, side, price, asset, made_at, result, announced, "
                        "peak, state, conf, kmid) VALUES (?,?,?,?,?,NULL,0,?,'open',?,?)",
                        (t, side, cost, asset, datetime.now(timezone.utc).isoformat(), bid,
                         max(d["adj"], 1 - d["adj"]), d["mid"]), commit=True)
                    state = "UP" if side == "yes" else "DOWN"
                    send_discord(S, call_line(asset, state, f" · {cost * 100:.0f}% · {fmt_secs(d['secs'])} left"
                                              if det else "", pp, cl), important=True, channel="public")
                elif S.get("call_msg_wait") and LOG_WINDOW[0] < d["secs"] < LOG_WINDOW[1] \
                        and should_alert(f"{t}|CALLWAIT", 10 ** 9):
                    send_discord(S, call_line(asset, "WAIT", "", pp, cl), channel="public")
            else:
                side, entry, peak, cstate, made_at = row[0]
                if cstate == "open":
                    try:
                        age = time.time() - datetime.fromisoformat(made_at).timestamp()
                    except Exception:
                        age = 10 ** 6
                    act, pnl, new_peak = caller_exit(S, side, entry, peak, d, age)
                    if act in ("CASH", "CUT"):
                        bid = d["yes_bid"] if side == "yes" else (1 - d["yes_ask"] if d["yes_ask"] is not None else None)
                        dbq("UPDATE calls SET state='closed', exit_price=?, exit_kind=?, peak=? WHERE ticker=?",
                            (bid, act, new_peak, t), commit=True)
                        send_discord(S, call_line(asset, act, f" · {pnl * 100:+.0f}%" if det else "", pp, cl),
                                     important=True, channel="public")
                        extra = CLOSED_NOTE
                    else:
                        dbq("UPDATE calls SET peak=? WHERE ticker=?", (new_peak, t), commit=True)
                        state, extra = "HOLD", f" ({arrow(side)} {dir_word(side)})"
                        if S.get("call_msg_hold") and should_alert(f"{t}|CALLHOLD", S["hold_every"]):
                            send_discord(S, call_line(asset, "HOLD", extra, pp, cl), channel="public")
                else:
                    extra = CLOSED_NOTE                      # already cashed out / cut: no new call this market
        put_snap(f"call:{asset}", {"state": state, "at": time.time()})
        lines.append(call_line(asset, state, extra, pp, cl))
    if S.get("call_board", True) and lines:
        board_update(S, lines)


def try_enter(S, d, bal):
    n, stake = size_for(S, d, bal)
    if n <= 0 or (bal or 0) < 2:
        return 0.0
    t = d["ticker"]
    n_prev = entries_made(t)
    need = n * min(0.99, d["cost"] + 0.01) + 0.05
    try:
        real_bal = fetch_balance_fresh()             # what Kalshi says right now, not the 15-second cache
    except Exception as e:
        real_bal = None
        elog(f"balance check {t}", e)
    if real_bal is not None and real_bal < need:
        msg = f"{t}: skipped. Kalshi shows ${real_bal:.2f} available, this order needs about ${need:.2f}"
        elog("entry", msg)
        if S["alert_buy"] and should_alert(f"{t}|LOWBAL", 600):
            send_discord(S, f"⚠️ Buy skipped: Kalshi shows ${real_bal:.2f} available, the order needs about ${need:.2f}.")
        return 0.0
    block_ticker(t, "entered")
    meta_set(f"ent|{t}", n_prev + 1)                 # each slot is tried once, even if the order fails
    try:
        enter_order(t, d["side"], n, d["yes_ask"], d["yes_bid"])
    except Exception as e:
        elog(f"entry {t}", f"{e} | bot saw balance ${real_bal if real_bal is not None else float('nan'):.2f}, order ~${need:.2f}")
        if S["alert_buy"]:
            hint = (" Kalshi says the balance is too low for this order. Check which account the API key belongs to "
                    "and that the money is in the main (not demo) account.") if "insufficient" in str(e).lower() else ""
            send_discord(S, f"⚠️ Buy failed on `{t}`: {str(e)[:220]}{hint}", important=True)
        return 0.0
    if n_prev == 0:                                  # brand-new position: start tracking it
        upsert_held({"ticker": t, "asset": d["asset"], "side": d["side"], "count": n, "entry": d["cost"],
                     "mode": d["mode"], "last_pnl": 0.0, "last_cur": d["cost"], "opened_at": time.time(),
                     "seen": 0, "exit_reason": None, "attempts": 0, "peak": d["cost"], "manual": 0})
    return n * d["cost"]                             # cash committed, so later assets see less balance


def prune_old():
    """Keep the database (and its Upstash backup) small."""
    cut = lambda days: (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    dbq("DELETE FROM signals WHERE logged_at < ?", (cut(30),), commit=True)
    dbq("DELETE FROM calls WHERE made_at < ?", (cut(60),), commit=True)
    old = [r[0] for r in dbq("SELECT ticker FROM blocked WHERE at < ?", (cut(3),))]
    for t in old:
        dbq("DELETE FROM meta WHERE k=?", (f"ent|{t}",))
    dbq("DELETE FROM blocked WHERE at < ?", (cut(3),))
    dbq("DELETE FROM alerts WHERE at < ?", (time.time() - 3 * 86400,), commit=True)


_last_prune = 0.0


def engine_tick():
    S = get_settings()
    try:
        bal = fetch_balance()
        meta_set("balance", bal)
    except Exception as e:
        elog("balance", e)
        bal = float(meta_get("balance", 0) or 0)

    A = {}
    tv = tv_ratings(S, [ASSETS[a][2] for a in S["assets"]])
    for asset in S["assets"]:
        try:
            d = analyse(asset, S, tv)
        except Exception as e:
            elog(f"analyse {asset}", e)
            continue
        A[asset] = d
        put_snap(f"asset:{asset}", d)
        if "err" not in d and LOG_WINDOW[0] < d["secs"] < LOG_WINDOW[1]:
            try:
                log_signal(d)
            except Exception as e:
                elog("log_signal", e)

    try:
        positions = fetch_positions()
    except Exception as e:
        elog("positions", e)
        positions = None
    if positions is not None:                        # never treat a failed fetch as "all closed"
        try:
            handle_positions(S, positions, A)
        except Exception as e:
            elog("handle_positions", e)

    for asset, d in A.items():
        if "err" in d:
            continue
        t = d["ticker"]
        try:
            if entry_block(t, S):
                continue                              # closed, held, or out of entries for this market
            if d["should_trade"]:
                n, _ = size_for(S, d, bal)
                n_prev = entries_made(t)
                kind = "SCALP" if d["mode"] == "SCALP" else "BUY"
                if S["alert_scalp" if kind == "SCALP" else "alert_buy"] and should_alert(f"{t}|{kind}{n_prev}", 10 ** 9):
                    send_discord(S, msg_scalp(S, d, n) if kind == "SCALP" else msg_buy(S, d, n, add=n_prev > 0),
                                 important=True)
                if S["auto_trade"]:
                    bal -= try_enter(S, d, bal)
            elif LOG_WINDOW[0] < d["secs"] < LOG_WINDOW[1] and S["alert_wait"] and not is_blocked(t) \
                    and should_alert(f"{t}|WAIT", 10 ** 9):
                send_discord(S, msg_wait(S, d))
        except Exception as e:
            elog(f"entry/alerts {asset}", e)

    global _last_call_cycle
    if time.time() - _last_call_cycle >= S["call_every"] - 0.5:
        _last_call_cycle = time.time()
        try:
            caller_cycle(S, A)
        except Exception as e:
            elog("calls", e)
    resolve_signals(S)
    put_snap("sources", source_summary(S))
    global _last_prune
    if time.time() - _last_prune > 3600:
        _last_prune = time.time()
        try:
            prune_old()
        except Exception as e:
            elog("prune", e)
    meta_set("last_tick", time.time())


def worker_loop():
    if not claim_engine():
        return                                      # another engine owns it: stay on standby
    time.sleep(2)
    if not claim_engine():
        return                                      # lost a start-up race
    meta_set("engine_started", time.time())
    try:
        boots = json.loads(meta_get("boots", "[]") or "[]")
    except Exception:
        boots = []
    meta_set("boots", json.dumps((boots + [time.time()])[-30:]))
    try:
        S0 = get_settings()
        if S0.get("auto_on_boot", True) and not S0.get("auto_trade"):
            S0["auto_trade"] = True
            save_settings(S0)
            send_discord(S0, "🔁 The bot restarted and switched Auto Trade back ON.", channel="owner")
    except Exception as e:
        elog("auto_on_boot", e)
    while True:
        t0 = time.time()
        if not claim_engine():
            return
        try:
            engine_tick()
        except Exception as e:
            elog("tick", e)
        meta_set("last_tick", time.time())
        try:
            maybe_push_backup()
        except Exception as e:
            elog("backup", e)
        time.sleep(max(1.0, TICK_SECONDS - (time.time() - t0)))


def engine_forever():
    """Run the engine; if another copy owns it, wait and take over if that one dies."""
    while True:
        try:
            worker_loop()
        except Exception as e:
            elog("engine", e)
        time.sleep(15)


# Started from start.sh as a separate process so the engine runs even if nobody opens the page.
if __name__ == "__main__" and os.environ.get("RUN_ENGINE_ONLY") == "1":
    engine_forever()

# ===== UI =====
import html as _html
import streamlit as st
import streamlit.components.v1 as components

st.set_page_config(page_title="Kalshi 15-Min Desk", page_icon="⚡", layout="wide")
st.markdown("""<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;600;800&family=JetBrains+Mono:wght@500;700&display=swap');
#MainMenu, footer {visibility:hidden}
.stApp {background:radial-gradient(1200px 600px at 10% -10%,#16223b 0%,#0a0e17 55%);font-family:'Inter',sans-serif}
.block-container {padding-top:1.2rem;max-width:1500px}
.top {display:flex;justify-content:space-between;align-items:center;margin-bottom:14px}
.title {font-size:1.7rem;font-weight:800;color:#e8eefc}
.sub {color:#7d8aa5;font-size:.85rem}.live {color:#22c55e;font-weight:700;font-size:.8rem;text-align:right}
.alert {background:linear-gradient(90deg,#14532d,#166534);border:1px solid #22c55e;color:#bbf7d0;border-radius:12px;padding:12px 16px;font-weight:800;margin-bottom:14px}
.alert.red {background:linear-gradient(90deg,#4a1220,#661a2c);border-color:#ef4444;color:#fecaca}
.stats {display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:18px}
.stat {background:#101728;border:1px solid #1f2a40;border-radius:14px;padding:14px 18px}
.stat .l {color:#7d8aa5;font-size:.72rem;text-transform:uppercase;letter-spacing:.08em}
.stat .v {color:#e8eefc;font-size:1.5rem;font-weight:800;font-family:'JetBrains Mono',monospace}
.stat .s {color:#5b6885;font-size:.7rem}
.card {background:linear-gradient(160deg,#131a29,#0d1320);border:1px solid #1f2a40;border-radius:16px;padding:18px;margin-bottom:16px;box-shadow:0 8px 24px rgba(0,0,0,.35)}
.hdr {display:flex;justify-content:space-between;align-items:center;margin-bottom:12px}
.sym {font-size:1.25rem;font-weight:800;color:#e8eefc}.nm {color:#7d8aa5;font-size:.8rem;margin-left:8px}
.pill {background:#1a2338;color:#9fb0d0;border-radius:999px;padding:3px 10px;font-size:.75rem;font-family:'JetBrains Mono',monospace}
.banner {border-radius:12px;padding:12px;text-align:center;font-weight:800;font-size:1.05rem}
.plan {text-align:center;color:#9fb0d0;font-size:.75rem;margin-top:6px;line-height:1.4}
.yes {background:linear-gradient(90deg,#0b3d2a,#0f5a3b);color:#4ade80;border:1px solid #166534}
.no {background:linear-gradient(90deg,#4a1220,#661a2c);color:#fb7185;border:1px solid #9f1239}
.scalp {background:linear-gradient(90deg,#2e1065,#4c1d95);color:#c4b5fd;border:1px solid #7c3aed}
.none {background:#161d2e;color:#7d8aa5;border:1px solid #232f48}
.price {font-family:'JetBrains Mono',monospace;font-size:1.8rem;font-weight:700;color:#e8eefc;margin-top:12px}
.up {color:#22c55e;font-weight:700}.dn {color:#ef4444;font-weight:700}.gold {color:#f5c542;font-weight:700}
.grid {display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:10px 0}
.k {color:#7d8aa5;font-size:.7rem;text-transform:uppercase;letter-spacing:.08em}
.val {font-family:'JetBrains Mono',monospace;font-size:1.0rem;color:#e8eefc;font-weight:600}
.bl {color:#7d8aa5;font-size:.7rem;margin:12px 0 4px;text-transform:uppercase;letter-spacing:.08em;display:flex;justify-content:space-between}
.tug {position:relative;display:flex;height:32px;border-radius:9px;overflow:hidden;font-family:'JetBrains Mono',monospace;font-weight:700;font-size:.8rem}
.tu {background:linear-gradient(90deg,#15803d,#22c55e);color:#04210f;display:flex;align-items:center;padding-left:10px}
.td {flex:1;background:linear-gradient(90deg,#dc2626,#991b1b);color:#fee2e2;display:flex;align-items:center;justify-content:flex-end;padding-right:10px}
.mid {position:absolute;left:50%;top:0;bottom:0;width:2px;background:#ffffffaa}
.cm {position:relative;height:12px;border-radius:8px;background:linear-gradient(90deg,#ef4444,#f5c542,#22c55e)}
.cm i {position:absolute;top:-4px;width:6px;height:20px;border-radius:3px;background:#fff;box-shadow:0 0 6px #000}
.chips {display:flex;gap:6px;flex-wrap:wrap;margin-top:12px}
.chip {font-size:.7rem;padding:3px 8px;border-radius:6px;background:#161d2e;font-family:'JetBrains Mono',monospace}
.cash {margin-top:10px;border-radius:12px;padding:12px;font-size:.82rem;background:#101728;border:1px solid #1f2a40;color:#9fb0d0;line-height:1.5}
.cash.go {background:#0b3d2a;border-color:#22c55e}.cash.cut {background:#4a1220;border-color:#ef4444}.cash.warn {background:#3a2a08;border-color:#92400e}
.cash .act {font-size:1.02rem;font-weight:800}
.brains {margin-top:12px;border:1px solid #232f48;border-radius:10px;padding:8px 10px}
.tb {height:4px;background:#1a2338;border-radius:4px;margin-top:14px}
.tb div {height:4px;border-radius:4px;background:linear-gradient(90deg,#f5c542,#fb923c)}
.foot {display:flex;justify-content:space-between;color:#5b6885;font-size:.72rem;margin-top:8px}
</style>""", unsafe_allow_html=True)

if not env("KALSHI_KEY_ID") or not env("KALSHI_PRIVATE_KEY_PEM"):
    st.error("Missing secrets: set KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PEM with `fly secrets set`.")
    st.stop()
try:
    _private_key()
except Exception as e:
    st.error(f"Could not read KALSHI_PRIVATE_KEY_PEM: {e}")
    st.stop()


@st.cache_resource
def start_worker():
    t = threading.Thread(target=engine_forever, daemon=True, name="kalshi-engine")
    t.start()
    return t


start_worker()
remote_sync_start()

SV = get_settings()


def _i(k):
    return int(SV[k])


# ---------------------------- sidebar ----------------------------
sb = st.sidebar
sb.title("Settings")
S = {}
S["auto_trade"] = sb.toggle("Auto Trade (OFF = alerts only)", value=bool(SV["auto_trade"]))
S["auto_on_boot"] = sb.toggle("Switch Auto Trade back ON after every restart", value=bool(SV["auto_on_boot"]))

sb.subheader("Entry rules")
S["min_edge"] = sb.slider("Minimum edge after fees (%)", 1, 15, _i("min_edge"))
S["min_secs_left"] = sb.slider("No new entries with less than (sec) left", 30, 300, _i("min_secs_left"))
S["safe_max_price"] = sb.slider("Max contract price for SAFE buys (%)", 55, 90, _i("safe_max_price"))
S["scalp_on"] = sb.toggle("Enable SCALP signals", value=bool(SV["scalp_on"]))
S["scalp_tp"] = sb.slider("Scalp profit target (%)", 3, 15, _i("scalp_tp"))
S["scalp_sl"] = sb.slider("Scalp stop loss (%)", 4, 12, _i("scalp_sl"))
S["max_entries"] = sb.slider("Max entries per market (extra ones only add to a winner)", 1, 3, _i("max_entries"))
S["add_min_gain"] = sb.slider("A winner must be up at least (%) before adding", 1, 20, _i("add_min_gain"))

sb.subheader("The 3 brains")
S["brains_needed"] = sb.slider("Brains that must agree before a trade", 1, 3, _i("brains_needed"))
S["w_math"] = sb.slider("Math brain weight (distance to target, volatility, time)", 0, 100, _i("w_math"))
S["w_chart"] = sb.slider("Chart brain weight (indicators, patterns, TradingView)", 0, 100, _i("w_chart"))
S["w_flow"] = sb.slider("Flow brain weight (Binance flow, funding, CoinGlass)", 0, 100, _i("w_flow"))

sb.subheader("Sizing")
S["bankroll"] = sb.number_input("Bankroll for stake suggestions ($)", 5.0, 10000.0, float(SV["bankroll"]), step=5.0)
S["kelly"] = sb.slider("Kelly fraction (smaller = safer)", 0.05, 0.50, float(SV["kelly"]), step=0.05)
S["max_stake_pct"] = sb.slider("Max stake per trade (% of bankroll)", 1, 10, _i("max_stake_pct"))
S["bet_min"], S["bet_max"] = sb.slider("Price per bet range: min / max ($)", 0.5, 30.0,
                                       (float(SV["bet_min"]), float(SV["bet_max"])), step=0.5)
S["fixed_bet"] = sb.toggle("Always bet the max amount (skip Kelly)", value=bool(SV["fixed_bet"]))
S["max_contracts"] = sb.slider("Max contracts per trade", 1, 8, _i("max_contracts"))
S["daily_loss_cap"] = sb.slider("Stop new entries after losing ($) today", 1.0, 50.0,
                                float(SV["daily_loss_cap"]), step=0.5)

sb.subheader("Safety and model")
S["pause_on_losses"] = sb.toggle("Pause new calls after 3 losses in a row", value=bool(SV["pause_on_losses"]))
S["follow_kalshi"] = sb.toggle("Follow Kalshi unless the bot has proven it is more accurate",
                               value=bool(SV["follow_kalshi"]))
S["never_against"] = sb.slider("Never go against Kalshi when it is this sure (%)", 60, 95, _i("never_against"))
S["shrink"] = sb.slider("Trust market over model %", 0, 100, _i("shrink"))
S["auto_trust"] = sb.toggle("Auto-tune that trust from measured accuracy", value=bool(SV["auto_trust"]))
S["max_edge"] = sb.slider("Skip if edge above (%) - likely model error", 6, 30, _i("max_edge"))
S["max_spread"] = sb.slider("Skip if Kalshi bid/ask spread is wider than (%)", 1, 15, _i("max_spread"))
S["max_disagree"] = sb.slider("Skip if model and Kalshi differ by more than (%)", 10, 50, _i("max_disagree"))
S["proven_min"] = sb.slider("Settled markets needed to count as proven", 20, 200, _i("proven_min"))

sb.subheader("Data sources")
S["src_kraken"] = sb.toggle("Kraken prices", value=bool(SV["src_kraken"]))
S["src_binance"] = sb.toggle("Binance prices + flow + futures", value=bool(SV["src_binance"]))
S["src_tv"] = sb.toggle("TradingView technical rating (unofficial)", value=bool(SV["src_tv"]))
S["src_coinglass"] = sb.toggle("CoinGlass funding (needs COINGLASS_API_KEY, paid)", value=bool(SV["src_coinglass"]))
S["max_src_gap"] = sb.slider("No calls if exchange prices differ by more than (%)", 0.1, 1.0,
                             float(SV["max_src_gap"]), step=0.1)

sb.subheader("Exits")
S["take_profit"] = sb.slider("Take Profit %", 8, 30, _i("take_profit"))
S["stop_loss"] = sb.slider("Stop Loss %", -20, -5, _i("stop_loss"))
S["force_close"] = sb.slider("Force close under (seconds)", 20, 60, _i("force_close"))
S["flip_exit"] = sb.slider("Exit if my side's win chance drops below %", 25, 50, _i("flip_exit"))
S["profit_lock"] = sb.slider("Lock profit if my side's win chance below %", 40, 60, _i("profit_lock"))
S["min_hold"] = sb.slider("Min hold before flip exit (sec)", 0, 90, _i("min_hold"))
S["trail_on"] = sb.toggle("Trailing stop", value=bool(SV["trail_on"]))
S["trail_start"] = sb.slider("Trailing stop starts after a gain of (points)", 5, 25, _i("trail_start"))
S["trail_back"] = sb.slider("Cash out if price falls back from its high by (points)", 3, 15, _i("trail_back"))
S["manage_manual"] = sb.toggle("Let the bot auto-sell trades I place by hand (OFF = it leaves them alone)",
                               value=bool(SV["manage_manual"]))

sb.subheader("Discord calls (your server: calls only)")
S["discord_on"] = sb.toggle("Send Discord messages", value=bool(SV["discord_on"]))
S["discord_webhook"] = sb.text_input("Calls channel webhook (or the DISCORD_WEBHOOK_URL secret)",
                                     value=SV["discord_webhook"], type="password")
S["calls_on"] = sb.toggle("Post calls (⬆️ UP / ⬇️ DOWN / ✋ HOLD / ✋ WAIT / 💲 CASH OUT / ⚠️ CUT LOSSES)",
                          value=bool(SV["calls_on"]))
S["call_every"] = sb.slider("Update the calls every (sec)", 10, 60, _i("call_every"), step=5)
S["call_board"] = sb.toggle("One live message that updates itself (no spam)", value=bool(SV["call_board"]))
S["call_conf"] = sb.slider("Call UP / DOWN only when the bot is at least this sure (%)", 55, 90, _i("call_conf"))
S["call_brains"] = sb.slider("Brains that must agree before a call", 1, 3, _i("call_brains"))
S["call_min_secs"] = sb.slider("No new calls with less than (sec) left", 30, 300, _i("call_min_secs"))
S["call_max_price"] = sb.slider("No call if the contract costs more than (%)", 55, 95, _i("call_max_price"))
S["call_tp"] = sb.slider("Call CASH OUT when a call is up (%)", 5, 40, _i("call_tp"))
S["call_sl"] = sb.slider("Call CUT LOSSES when a call is down (%)", 5, 40, _i("call_sl"))
S["call_grace"] = sb.slider("Never call CUT LOSSES in the first (sec) after a call", 0, 180, _i("call_grace"), step=15)
S["call_show_close"] = sb.toggle("Show when each 15-minute market ends (so nobody mixes up two markets)",
                                 value=bool(SV["call_show_close"]))
S["tz_hours"] = sb.slider("Your members' time zone (hours from UTC; Eastern = -5, or -4 in summer)", -12, 12,
                          _i("tz_hours"))
S["call_msg_hold"] = sb.toggle("Also post HOLD as its own message", value=bool(SV["call_msg_hold"]))
S["call_msg_wait"] = sb.toggle("Also post WAIT as its own message (once per market)", value=bool(SV["call_msg_wait"]))
S["call_details"] = sb.toggle("Add price / time left / result % to the calls", value=bool(SV["call_details"]))
S["ping_everyone"] = sb.toggle("@everyone on calls", value=bool(SV["ping_everyone"]))
S["ping_important_only"] = sb.toggle("...only for UP / DOWN / CASH OUT / CUT LOSSES (not HOLD / WAIT)",
                                     value=bool(SV["ping_important_only"]))
S["alert_result"] = sb.toggle("🤝 / 🤬 when a market settles", value=bool(SV["alert_result"]))
S["record_footer"] = sb.toggle("Record (x/x) at the bottom of each message", value=bool(SV["record_footer"]))
if sb.button("Send test to the calls channel"):
    if send_discord(S, "✅ Test: the calls channel is working.", important=True, channel="public"):
        sb.success("Sent. Check your calls channel.")
    else:
        sb.error("Could not send. " + discord_fail_reason(S, "public"))

sb.subheader("Private alerts (full detail, just for me)")
S["owner_webhook"] = sb.text_input("Private channel webhook (or the DISCORD_OWNER_WEBHOOK_URL secret)",
                                   value=SV["owner_webhook"], type="password")
S["manual_alerts"] = sb.toggle("Private alerts for trades I place by hand", value=bool(SV["manual_alerts"]))
S["alert_buy"] = sb.toggle("BUY alerts (with edge, brains, plan)", value=bool(SV["alert_buy"]))
S["alert_scalp"] = sb.toggle("SCALP alerts (buy at x%, sell at x%)", value=bool(SV["alert_scalp"]))
S["alert_wait"] = sb.toggle("WAIT alerts (once per market)", value=bool(SV["alert_wait"]))
S["alert_hold"] = sb.toggle("HOLD updates", value=bool(SV["alert_hold"]))
S["alert_cash"] = sb.toggle("CASH OUT alerts", value=bool(SV["alert_cash"]))
S["alert_cut"] = sb.toggle("CUT LOSSES alerts", value=bool(SV["alert_cut"]))
S["hold_every"] = sb.slider("HOLD update every (sec)", 60, 600, _i("hold_every"), step=30)
if sb.button("Send test to my private channel"):
    if send_discord(S, "✅ Test: your private channel is working.", channel="owner"):
        sb.success("Sent. Check your private channel.")
    else:
        sb.error("Could not send. " + discord_fail_reason(S, "owner"))

sb.subheader("Assets")
S["assets"] = sb.multiselect("Assets", list(ASSETS.keys()), default=[a for a in SV["assets"] if a in ASSETS])
S["show_tv"] = sb.toggle("TradingView charts", value=bool(SV["show_tv"]))
sb.markdown("---")
sb.caption("Settings are saved automatically. The engine runs on the server, so alerts, exits and logging "
           "keep going when this page is closed. A market you cash out of is locked: the bot will not buy back in.")

with sb.expander("🔧 Test Kalshi connection and orders"):
    st.caption("Use these to see exactly what Kalshi says. The test order is 1 contract at 1¢ and cancels instantly, so it costs nothing.")
    if st.button("Check balance and connection"):
        try:
            raw = kget("/portfolio/balance")
            st.success(f"Connected. Kalshi shows ${fetch_balance_fresh():.2f} available.")
            st.code(json.dumps(raw)[:300])
            st.caption(f"API host: {BASE}")
            st.caption(f"Open positions the bot sees: {len(fetch_positions())}")
        except Exception as e:
            st.error(f"Could not reach Kalshi: {str(e)[:250]}")
    if st.button("Send test order (1 contract at 1¢, cannot fill)"):
        try:
            _a = (S.get("assets") or ["BTC"])[0]
            _mk = get_open_markets(ASSETS[_a][0])
            if not _mk:
                st.warning("No open market to test on right now. Try again in a minute.")
            else:
                _res = place_order(_mk[0]["ticker"], "bid", 1, 0.01, "immediate_or_cancel")
                st.success("Kalshi accepted the order format. Answer:")
                st.code(json.dumps(_res)[:600])
        except Exception as e:
            st.error(f"Kalshi rejected it: {str(e)[:300]}")

save_settings(S)


# ---------------------------- rendering helpers ----------------------------
def esc(x):
    return _html.escape(str(x))


def px(v):
    return f"${v:,.2f}" if v >= 100 else f"${v:,.4f}"


def spark(vals, lo=None, hi=None, color="#9fb0d0", mid=None):
    if len(vals) < 2:
        return '<div class="sub">collecting data…</div>'
    lo = min(vals) if lo is None else lo
    hi = max(vals) if hi is None else hi
    if mid is not None:
        lo, hi = min(lo, mid), max(hi, mid)
    rng = (hi - lo) or 1e-9
    pts = " ".join(f"{i * 260 / (len(vals) - 1):.1f},{38 - (v - lo) / rng * 36:.1f}" for i, v in enumerate(vals))
    ml = ""
    if mid is not None:
        y = 38 - (mid - lo) / rng * 36
        ml = f'<line x1="0" x2="260" y1="{y:.1f}" y2="{y:.1f}" stroke="#f5c542" stroke-width="1" stroke-dasharray="4"/>'
    return (f'<svg viewBox="0 0 260 40" width="100%" height="40" preserveAspectRatio="none">{ml}'
            f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{pts}"/></svg>')


def chip(n, v):
    c, a = ("#22c55e", "▲") if v > 0 else ("#ef4444", "▼") if v < 0 else ("#7d8aa5", "●")
    return f'<span class="chip" style="color:{c}">{esc(n)} {a}</span>'


def pat_html(d):
    p = d.get("pat")
    if not p or p["name"] == "None":
        return '<div class="plan" style="margin-top:10px">📐 No clear chart pattern on the 1-min candles</div>'
    col = "#22c55e" if p["bias"] > 0 else "#ef4444" if p["bias"] < 0 else "#f5c542"
    arr = "▲ bullish" if p["bias"] > 0 else "▼ bearish" if p["bias"] < 0 else "● neutral"
    bits = []
    if p["target"]:
        bits.append(f'target {px(p["target"])}')
    if p["inv"] and p["bias"]:
        bits.append(f'invalid {"below" if p["bias"] > 0 else "above"} {px(p["inv"])}')
    if p["state"] == "CONFIRMED":
        bits.append(f'volume {d["vr"]:.1f}x')
    return ('<div style="margin-top:10px;border:1px solid #232f48;border-radius:10px;padding:8px 10px">'
            f'<div class="bl" style="margin:0 0 4px"><span>📐 Chart pattern</span><span style="color:{col}">{arr} · {p["state"]}</span></div>'
            f'<b>{esc(p["name"])}</b><div class="plan" style="text-align:left">{" · ".join(bits)}</div></div>')


def brains_html(d):
    names = (("math", "📐 Math"), ("chart", "📈 Chart"), ("flow", "🌊 Flow"))
    cells = []
    for key, label in names:
        p = d["brains"].get(key)
        if p is None:
            cells.append(f'<span class="chip" style="color:#7d8aa5">{label} n/a</span>')
            continue
        v = d["bvotes"].get(key, 0)
        c, a = ("#22c55e", "▲") if v > 0 else ("#ef4444", "▼") if v < 0 else ("#7d8aa5", "●")
        cells.append(f'<span class="chip" style="color:{c}">{label} {p * 100:.0f}% {a}</span>')
    return ('<div class="brains"><div class="bl" style="margin:0 0 6px"><span>🧠 The 3 brains</span>'
            f'<span>{d["agree_n"]} of {d["avail_n"]} agree · need {d["need"]}</span></div>'
            f'<div class="chips" style="margin-top:0">{"".join(cells)}</div></div>')


def nxt_html(d):
    n = d.get("nxt")
    if not n:
        return ""
    u = round(n["p"] * 100)
    up_ = n["p"] >= 0.5
    col = "#7d8aa5" if n["neutral"] else "#22c55e" if up_ else "#ef4444"
    head = "● NEUTRAL" if n["neutral"] else ("▲ UP lean" if up_ else "▼ DOWN lean")
    s = int(n["opens"])
    ch = "".join(chip(k, v) for k, v in n["parts"].items())
    if n["fade"]:
        ch += chip("RSI fade", n["fade"])
    if n["k"] is not None:
        kal = f'Kalshi next market: YES {n["k"] * 100:.0f}%'
    elif n["listed"]:
        kal = "Kalshi next market listed, no price yet"
    else:
        kal = "Kalshi hasn’t listed the next market yet"
    return "".join([
        '<div style="margin-top:12px;border:1px dashed #3b4a6b;border-radius:12px;padding:10px">',
        f'<div class="bl" style="margin:0 0 6px"><span>🔮 Next window outlook</span><span>opens in {s // 60}:{s % 60:02d}</span></div>',
        f'<div style="display:flex;justify-content:space-between;align-items:center"><b style="color:{col}">{head}</b><span class="pill">{n["label"]}</span></div>',
        f'<div class="tug" style="height:22px;margin-top:8px"><div class="tu" style="width:{u}%">▲ {u}%</div><div class="td">{100 - u}% ▼</div><div class="mid"></div></div>',
        f'<div class="chips">{ch}</div>',
        f'<div class="plan" style="text-align:left">{kal}. Display only, not a trade call.</div></div>'])


def pos_html(p):
    ent = f'{p["entry"] * 100:.0f}%' if p.get("entry") else "?"
    head = f'{p["side"].upper()} ×{p["count"]} bought {ent} · now {p["current"] * 100:.0f}% · '
    pn = f'<span class="{"up" if p["pnl"] >= 0 else "dn"}">{p["pnl"] * 100:+.1f}%</span>'
    flip = p.get("flip")
    bar = ""
    if flip is not None:
        f_ = flip * 100
        col = "#22c55e" if f_ < 30 else "#f5c542" if f_ < 45 else "#ef4444"
        bar = (f'<div class="bl" style="margin:10px 0 4px"><span>Flip chance</span><span style="color:{col}">{f_:.0f}%</span></div>'
               f'<div class="cm" style="background:linear-gradient(90deg,#22c55e,#f5c542,#ef4444)"><i style="left:calc({f_:.0f}% - 3px)"></i></div>')
    if p.get("status"):
        kind = exit_kind(p["status"], p["pnl"])
        act, cls = ("💰 CASH OUT NOW", "go") if kind == "CASH" else ("✂️ CUT LOSSES", "cut")
        why = REASONS.get(p["status"], p["status"])
    elif flip is not None and flip >= 0.30:
        act, cls, why = "⚠️ WATCH CLOSELY", "warn", f"Flip chance is {flip * 100:.0f}%. Be ready to sell."
    else:
        act, cls, why = "✋ HOLD", "", "Holding is worth more than selling right now."
    mine = ('<div class="plan" style="text-align:left">👤 Your own trade: the bot will not sell it.</div>'
            if p.get("manual") and not S.get("manage_manual") else "")
    return f'<div class="cash {cls}" style="border-width:2px"><div class="act">{act}</div>{esc(why)}<br>{head}{pn}{bar}{mine}</div>'


def card(d, now, poss):
    a = d["asset"]
    if "err" in d:
        return (f'<div class="card"><div class="hdr"><span class="sym">{a}</span><span class="pill">OFFLINE</span></div>'
                f'<div class="sub">{esc(d["err"])}</div></div>')
    secs = int(max(0, d["close_ts"] - now))
    side = d["side"]
    if d["should_trade"]:
        if d["mode"] == "SCALP":
            bc, bt = "scalp", f'⚡ SCALP {side.upper()} @ {d["cost"] * 100:.0f}%'
        else:
            bc, bt = side, f'{"▲" if side == "yes" else "▼"} SAFE BUY {side.upper()} @ {d["cost"] * 100:.0f}%'
    elif any(w.startswith(("paused", "daily loss")) for w in d["why"]):
        bc, bt = "none", "⚠ NO TRADE"
    else:
        bc, bt = "none", "WAIT · NO TRADE YET"
    u, cf = round(d["adj"] * 100), d["conf"]
    cl = "HIGH" if cf >= 70 else "MEDIUM" if cf >= 45 else "LOW"
    c1, c2 = ("up" if d["pct"] >= 0 else "dn"), ("up" if d["chg5"] >= 0 else "dn")
    chips = ("".join(chip(k, v) for k, v in d["votes"].items()) + f'<span class="chip" style="color:#9fb0d0">RSI {d["rsi"]:.0f}</span>'
             f'<span class="chip" style="color:#9fb0d0">VOL {d["vr"]:.1f}x</span>')
    ph = "".join(pos_html(p) for p in poss) or '<div class="cash">No open position · <b>nothing to cash out</b></div>'
    return "".join([
        f'<div class="card"><div class="hdr"><span><span class="sym">{a}</span><span class="nm">{esc(ASSET_NAMES.get(a, ""))}</span></span>',
        f'<span class="pill">⏱ {secs // 60}:{secs % 60:02d}</span></div>',
        f'<div class="banner {bc}">{bt}</div><div class="plan">{esc(d["plan"])}</div>',
        f'<div class="price">{px(d["spot"])}</div>',
        f'<div><span class="{c1}">{"▲" if d["pct"] >= 0 else "▼"} {d["pct"]:+.3f}% vs target</span> &nbsp; <span class="{c2}">{d["chg5"]:+.2f}% (5m)</span></div>',
        '<div class="bl"><span>Up vs Down</span><span>blend of model + Kalshi</span></div>',
        f'<div class="tug"><div class="tu" style="width:{u}%">▲ UP {u}%</div><div class="td">DOWN {100 - u}% ▼</div><div class="mid"></div></div>',
        f'<div class="bl"><span>Confidence</span><span>{cl} · {cf:.0f}%</span></div>',
        f'<div class="cm"><i style="left:calc({cf:.0f}% - 3px)"></i></div>',
        brains_html(d),
        f'<div class="chips">{chips}</div>',
        pat_html(d),
        '<div class="bl"><span>1-min price vs target</span><span>last 15 min</span></div>',
        spark(d["closes"], color="#22c55e" if d["pct"] >= 0 else "#ef4444", mid=d["strike"]),
        f'<div class="bl"><span>UP % each minute</span><span>{len(d["hist"])} min</span></div>',
        spark(d["hist"], lo=0, hi=1, color="#60a5fa", mid=0.5),
        nxt_html(d),
        f'<div class="grid"><div><div class="k">Kalshi target</div><div class="val gold">{px(d["strike"])}</div></div>',
        f'<div><div class="k">Edge after fees</div><div class="val {"up" if d["edge"] > 0 else "dn"}">{d["edge"] * 100:+.1f}%</div></div></div>',
        f'<div class="k">Kalshi says</div><div class="val">YES {d["mid"] * 100:.0f}% / NO {100 - d["mid"] * 100:.0f}%</div>',
        ph,
        f'<div class="tb"><div style="width:{min(secs / 9, 100):.0f}%"></div></div>',
        f'<div class="foot"><span>{esc(d["ticker"])}</span><span>{esc(" + ".join(d["srcs"]))}</span></div></div>'])


ASSET_NAMES = {"BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana", "XRP": "XRP", "DOGE": "Dogecoin"}


def mem_usage():
    try:
        cur = int(open("/sys/fs/cgroup/memory.current").read())
        mx = open("/sys/fs/cgroup/memory.max").read().strip()
        return cur / 1e6, (None if mx == "max" else int(mx) / 1e6)
    except Exception:
        try:
            import resource
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, None
        except Exception:
            return None, None


def health_panel(now):
    last_tick = float(meta_get("last_tick", 0) or 0)
    age = now - last_tick if last_tick else None
    if age is None:
        st.warning("The engine has not finished a cycle yet. If this stays for more than a minute, "
                   "the reason is listed here.")
        for _at, _src, _msg in dbq("SELECT at, src, msg FROM elog ORDER BY id DESC LIMIT 3"):
            st.caption(f"{_src}: {_msg}")
    elif age > 60:
        st.error(f"Engine has not run for {age:.0f}s. Check `fly logs`.")
    rerr = meta_get("remote_error")
    if remote_on() and rerr:
        st.warning(f"Upstash is not working, so nothing is being backed up: {rerr}. Check the two secrets "
                   "(name and value) and that you used the normal token, not the read-only one.")
    if remote_on():
        lb = float(meta_get("last_backup", 0) or 0)
        persist = ("☁️ Settings and logs are backed up to Upstash"
                   + (f" · last backup {now - lb:.0f}s ago" if lb else " · first backup pending"))
        try:
            owner = cached("lockowner", 300, lambda: remote_cmd(["GET", LOCK_KEY]))
            if owner and str(owner) != MACHINE_ID:
                st.warning("The engine is running on a DIFFERENT Fly machine than this page. You have more than "
                           "one machine: delete the extras in the Fly dashboard (Machines) so settings you change "
                           "here reach the engine.")
        except Exception:
            pass
    elif os.path.ismount(os.path.dirname(DB_PATH)):
        persist = "💾 Settings and logs are saved on the Fly volume"
    else:
        persist = ""
        st.warning("Nothing is saved between restarts yet: settings and logs reset when the machine restarts. "
                   "Add the UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN secrets (free Upstash database).")
    try:
        boots = [b for b in json.loads(meta_get("boots", "[]") or "[]") if now - b < 86400]
    except Exception:
        boots = []
    used, cap = mem_usage()
    memtxt = ""
    if used is not None:
        memtxt = f" · memory {used:.0f}" + (f" / {cap:.0f} MB" if cap else " MB")
        if cap and used / cap > 0.85:
            st.warning(f"Memory is almost full ({used:.0f} of {cap:.0f} MB). That is the usual cause of the machine "
                       "restarting by itself. Set `memory = \"1gb\"` in fly.toml and redeploy.")
    if len(boots) >= 4:
        st.warning(f"The engine restarted {len(boots)} times in the last 24 hours. Look at Fly's dashboard events "
                   "for out-of-memory kills or crashes (or many deploys).")
    st.caption(f"Engine {'running' if age is not None and age <= 60 else 'not running'}"
               + (f" · last cycle {age:.0f}s ago" if age is not None else "")
               + f" · {len(boots)} start(s) in 24h{memtxt} · Discord calls "
               + ("on" if webhook_url(S, "public") and S["discord_on"] else "off") + " / private "
               + ("on" if webhook_url(S, "owner") and S["discord_on"] else "off")
               + (f" · {persist}" if persist else ""))
    srcs, _ = get_snap("sources")
    if srcs:
        parts = []
        for name, v in sorted(srcs.items()):
            parts.append(f"{'🟢' if v['ok'] else '🔴'} {name}" + (f" ({v['err'][:40]})" if v.get("err") and not v["ok"] else ""))
        st.caption("Data sources: " + " · ".join(parts))
    if S["src_coinglass"] and not env("COINGLASS_API_KEY"):
        st.caption("CoinGlass is switched on but no COINGLASS_API_KEY secret is set, so it is skipped (it is a paid API).")


# ---------------------------- dashboard ----------------------------
@st.fragment(run_every=5)
def dashboard():
    now = time.time()
    health_panel(now)

    if S["auto_trade"]:
        st.warning("AUTO TRADE IS ON: the bot is placing and closing real orders with your Kalshi money, "
                   "even when this page is closed.")
    else:
        st.caption("Auto Trade is off: the bot only sends alerts and logs signals.")

    positions, _ = get_snap("positions")
    positions = positions or []
    n, wins, avg = dbq("SELECT COUNT(*), COALESCE(SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),0), "
                       "COALESCE(AVG(pnl),0) FROM trades")[0]
    bal = float(meta_get("balance", 0) or 0)
    sk = skill_scores()
    skill = f"{sk[0]:.3f} vs {sk[1]:.3f}" if sk and sk[2] >= 10 else "collecting…"
    skill_s = (f"model vs Kalshi error · n={sk[2]}" if sk and sk[2] >= 10
               else f"needs 10+ finished windows (have {sk[2] if sk else 0})")
    today = daily_pnl_usd()
    alerts = [f'{p["asset"]} {p["side"].upper()}' for p in positions if p.get("status")]
    bar = f'<div class="alert red">💰 EXIT SIGNAL: {esc(", ".join(alerts))}</div>' if alerts else ""
    nowdt = datetime.now(timezone.utc)
    st.markdown(
        f'<div class="top"><div><div class="title">⚡ Kalshi 15-Min Crypto Desk</div>'
        f'<div class="sub">3 brains · multi-exchange prices · self-check · exits and alerts run on the server</div></div>'
        f'<div class="live">● LIVE · {nowdt.strftime("%H:%M:%S")} UTC</div></div>{bar}'
        f'<div class="stats"><div class="stat"><div class="l">Balance</div><div class="v">${bal:,.2f}</div>'
        f'<div class="s">today ${today:+.2f} · cap -${S["daily_loss_cap"]:.2f}</div></div>'
        f'<div class="stat"><div class="l">Win rate (bot trades)</div><div class="v">{(wins / n * 100) if n else 0:.0f}%</div>'
        f'<div class="s">{int(wins)} W / {n - int(wins)} L · calls {call_record()[0]}/{call_record()[1]}</div></div>'
        f'<div class="stat"><div class="l">Avg result / trade</div><div class="v">{avg * 100:+.1f}%</div></div>'
        f'<div class="stat"><div class="l">Open positions</div><div class="v">{len(positions)}</div></div>'
        f'<div class="stat"><div class="l">Skill check (lower = better)</div><div class="v">{skill}</div>'
        f'<div class="s">{skill_s}</div></div></div>', unsafe_allow_html=True)
    if S["pause_on_losses"] and losing_streak():
        st.warning("Paused: the last 3 closed trades were losses. Use 'Resume trading' under Trade History.")

    assets = S["assets"]
    cols = st.columns(3)
    for i, asset in enumerate(assets):
        with cols[i % 3]:
            d, at = get_snap(f"asset:{asset}")
            if not d:
                st.markdown(f'<div class="card"><div class="sym">{asset}</div><div class="sub">Waiting for the first cycle…</div></div>',
                            unsafe_allow_html=True)
                continue
            mine = [p for p in positions if p.get("asset") == asset]
            st.markdown(card(d, now, mine), unsafe_allow_html=True)
            cs, _cat = get_snap(f"call:{asset}")
            if cs and cs.get("state") in CALL_LABEL:
                st.caption(f"Discord call right now: {CALL_LABEL[cs['state']][0]} {CALL_LABEL[cs['state']][1]}")
            if "err" not in d:
                logged = dbq("SELECT 1 FROM signals WHERE ticker=?", (d["ticker"],))
                secs = max(0, d["close_ts"] - now)
                if logged:
                    st.caption("Logged for accuracy test ✓")
                elif secs >= LOG_WINDOW[1]:
                    st.caption(f"Will be logged in {secs - LOG_WINDOW[1]:.0f}s")
                else:
                    st.caption("Not logged (engine did not see this market in its window)")
    try:
        lo = json.loads(meta_get("last_order") or "null")
    except Exception:
        lo = None
    if lo:
        with st.expander(f"Last order sent to Kalshi · {datetime.fromtimestamp(lo['at']).strftime('%H:%M:%S')} · HTTP {lo['status']}"):
            st.caption(f"{lo['ticker']} · {lo['side']} · {lo['count']} @ {lo['price']} · {lo['tif']}"
                       + (" · reduce-only" if lo.get("reduce_only") else ""))
            st.code(lo["body"])
    errs = dbq("SELECT at, src, msg FROM elog ORDER BY id DESC LIMIT 8")
    if errs:
        with st.expander(f"Recent engine errors ({len(errs)})"):
            for at, src, msg in errs:
                st.caption(f"{datetime.fromtimestamp(at).strftime('%H:%M:%S')} · {src}: {msg}")


dashboard()


def tradingview(symbol, height=440):
    components.html(f"""
    <div class="tradingview-widget-container">
      <div id="tv_{abs(hash(symbol))}"></div>
      <script src="https://s3.tradingview.com/tv.js"></script>
      <script>
        new TradingView.widget({{
          "width": "100%", "height": {height}, "symbol": "{symbol}",
          "interval": "1", "timezone": "Etc/UTC", "theme": "dark", "style": "1",
          "locale": "en", "enable_publishing": false, "hide_top_toolbar": false,
          "allow_symbol_change": false, "container_id": "tv_{abs(hash(symbol))}"
        }});
      </script>
    </div>""", height=height + 10)


def tv_gauge(symbol, height=440):
    cfg = json.dumps({"interval": "1m", "width": "100%", "height": height, "symbol": symbol,
                      "colorTheme": "dark", "isTransparent": True, "locale": "en"})
    components.html(f"""<div class="tradingview-widget-container"><div class="tradingview-widget-container__widget"></div>
<script src="https://s3.tradingview.com/external-embedding/embed-widget-technical-analysis.js" async>{cfg}</script></div>""",
                    height=height + 10)


if S["show_tv"] and S["assets"]:
    st.divider()
    st.subheader("TradingView")
    for tab, a in zip(st.tabs(S["assets"]), S["assets"]):
        with tab:
            c1, c2 = st.columns([3, 1])
            with c1:
                tradingview(ASSETS[a][2])
            with c2:
                tv_gauge(ASSETS[a][2])

st.divider()
st.subheader("Trade History")
if st.button("Resume trading after a pause"):
    meta_set("pause_reset_id", dbq("SELECT COALESCE(MAX(id),0) FROM trades")[0][0])
    st.rerun()
rows = dbq("SELECT closed_at, ticker, side, entry_price, exit_price, pnl, status FROM trades ORDER BY id DESC LIMIT 40")
if rows:
    st.dataframe([{"closed": r[0][:19].replace("T", " "), "market": r[1], "side": r[2].upper(),
                   "entry %": round((r[3] or 0) * 100, 1), "exit %": round((r[4] or 0) * 100, 1),
                   "result %": round((r[5] or 0) * 100, 1), "how": r[6]} for r in rows])
else:
    st.write("No trades yet")

st.divider()


@st.fragment(run_every=30)
def accuracy_panel():
    st.subheader("Is the model actually accurate?")
    total = dbq("SELECT COUNT(*) FROM signals")[0][0]
    settled = dbq("SELECT COUNT(*) FROM signals WHERE result IS NOT NULL")[0][0]
    need = S["proven_min"]
    proven, _ = bot_proven(S)
    st.progress(min(settled / need, 1.0), text=f"{settled} / {need} markets settled")
    c1, c2, c3 = st.columns(3)
    c1.metric("Logged", total)
    c2.metric(f"Settled (counts toward {need})", settled)
    c3.metric("Waiting to settle", total - settled)
    st.caption(f"A market is logged when it has {LOG_WINDOW[0]}-{LOG_WINDOW[1]} seconds left. The engine does "
               f"this on the server, so the page does not need to be open. "
               f"Status: {'PROVEN' if proven else 'not proven yet'}")
    last = dbq("SELECT ticker, logged_at FROM signals ORDER BY id DESC LIMIT 1")
    st.caption(f"Last market logged: {last[0][0]} at {last[0][1][:19]} UTC" if last
               else "Nothing logged yet. The first market is logged within about 15 minutes.")
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat()
    stale = dbq("SELECT COUNT(*) FROM signals WHERE result IS NULL AND logged_at < ?", (cutoff,))[0][0]
    if stale:
        st.warning(f"{stale} logged market(s) should have settled by now but Kalshi has not returned a result.")
    note = meta_get("resolve_note")
    if note:
        st.caption(f"Last settlement check: {note}")

    cs = call_stats()
    if cs:
        st.subheader("Would following the calls have made money?")
        a1, a2, a3 = st.columns(3)
        a1.metric("Calls right", f"{cs['wins']}/{cs['n']}", f"{cs['wins'] / cs['n'] * 100:.0f}% hit rate", delta_color="off")
        a2.metric("Hit rate needed to break even", f"{cs['breakeven'] * 100:.0f}%",
                  f"avg price paid {cs['avg_price'] * 100:.0f}%", delta_color="off")
        a3.metric("If you bought 1 contract on every call", f"${cs['pnl']:+.2f}", "after fees",
                  delta_color="normal" if cs["pnl"] >= 0 else "inverse")
        if cs["kal_n"]:
            st.write(f"On the same markets, simply copying Kalshi's favorite side was right "
                     f"**{cs['kal_right']}/{cs['kal_n']}** ({cs['kal_right'] / cs['kal_n'] * 100:.0f}%). "
                     + (f"When the bot disagreed with Kalshi it was right **{cs['dis_right']}/{cs['dis_n']}**."
                        if cs["dis_n"] else "The bot never disagreed with Kalshi on these calls."))
        if cs["buckets"]:
            st.caption("Does higher confidence mean more wins? If not, the confidence number is not telling you anything.")
            st.dataframe(cs["buckets"])

    rows = dbq("SELECT model_up, mid, side, cost, would_trade, result, b_math, b_chart, b_flow "
               "FROM signals WHERE result IS NOT NULL")
    if not rows:
        return
    y = lambda r: 1.0 if r[5] == "yes" else 0.0
    bm = sum((r[0] - y(r)) ** 2 for r in rows) / len(rows)
    bk = sum((r[1] - y(r)) ** 2 for r in rows) / len(rows)
    d1, d2 = st.columns(2)
    d1.metric("All 3 brains combined (error, lower=better)", f"{bm:.3f}")
    d2.metric("Kalshi price error", f"{bk:.3f}", "model beats market" if bm < bk else "market beats model",
              delta_color="normal" if bm < bk else "inverse")
    e1, e2, e3 = st.columns(3)
    for col, (label, idx) in zip((e1, e2, e3), (("Math brain", 6), ("Chart brain", 7), ("Flow brain", 8))):
        rr = [r for r in rows if r[idx] is not None]
        col.metric(label, f"{sum((r[idx] - y(r)) ** 2 for r in rr) / len(rr):.3f}" if rr else "n/a",
                   f"{len(rr)} markets" if rr else None, delta_color="off")
    bmix = best_mix()
    if bmix:
        gain = bmix["kalshi"] - bmix["err"]
        st.subheader("Best mix found in your own data")
        st.write(f"Math {bmix['w_math']}% / Chart {bmix['w_chart']}% / Flow {bmix['w_flow']}% · "
                 f"trust the model {bmix['trust']}% and Kalshi {100 - bmix['trust']}% → error **{bmix['err']:.3f}** "
                 f"vs Kalshi alone **{bmix['kalshi']:.3f}** ({bmix['n']} markets).")
        st.caption(("It beats Kalshi by a small margin, but this is fitted to past data, so expect less in real life. "
                    if gain > 0.002 else
                    "No mix of the three brains beats Kalshi's own price on these markets. ")
                   + "Set the three brain-weight sliders to these numbers if you want to try it.")
    ok_, tot_ = call_record()
    st.write(f"The bot's BUY / SCALP calls: **{ok_}/{tot_}** correct")
    hyp = [r for r in rows if r[4]]
    if hyp:
        pnl, wins = 0.0, 0
        for r in hyp:
            won = (r[2] == r[5])
            wins += won
            pnl += ((1 - r[3]) if won else -r[3]) - fee_pc(r[3], 1)
        st.write(f"Signals the bot would have traded: {len(hyp)} | win rate {wins / len(hyp) * 100:.0f}% "
                 f"| hypothetical PnL per 1 contract each: **${pnl:+.2f}**")


accuracy_panel()
st.caption("3 brains · Discord alerts · locks · Kelly · SAFE/SCALP · calibration")
