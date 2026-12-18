import json
import math
import os
import re
import time
from pathlib import Path
from importlib.metadata import version

import pandas as pd
import pandas_market_calendars as mcal
import requests
from yahooquery import Ticker
import yfinance as yf


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
RESULTS_PATH = BASE_DIR / "results.json"
OHLCV = ["open", "high", "low", "close", "volume"]


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch_us_symbols():
    """Return listed US non-ETF symbols from Nasdaq Trader files."""
    headers = {"User-Agent": "Mozilla/5.0"}

    url1 = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
    r1 = requests.get(url1, headers=headers, timeout=30)
    r1.raise_for_status()
    df1 = pd.read_csv(pd.io.common.StringIO(r1.text), sep="|")
    df1 = df1[df1["Symbol"] != "File Creation Time"].copy()
    if "ETF" in df1.columns:
        df1 = df1[df1["ETF"].fillna("N") == "N"]
    if "Test Issue" in df1.columns:
        df1 = df1[df1["Test Issue"].fillna("N") == "N"]
    df1 = df1[["Symbol"]].copy()
    df1["listing_exchange"] = "NASDAQ"

    url2 = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
    r2 = requests.get(url2, headers=headers, timeout=30)
    r2.raise_for_status()
    df2 = pd.read_csv(pd.io.common.StringIO(r2.text), sep="|")
    df2 = df2[df2["ACT Symbol"] != "File Creation Time"].copy()
    if "ETF" in df2.columns:
        df2 = df2[df2["ETF"].fillna("N") == "N"]
    if "Test Issue" in df2.columns:
        df2 = df2[df2["Test Issue"].fillna("N") == "N"]
    df2 = df2.rename(columns={"ACT Symbol": "Symbol", "Exchange": "listing_exchange"})
    df2 = df2[["Symbol", "listing_exchange"]].copy()

    exchange_map = {
        "N": "NYSE",
        "A": "NYSE American",
        "P": "NYSE Arca",
        "Z": "Cboe BZX",
        "V": "IEX",
    }
    df2["listing_exchange"] = df2["listing_exchange"].map(exchange_map).fillna(df2["listing_exchange"])

    df = pd.concat([df1, df2], ignore_index=True)
    df = df.dropna(subset=["Symbol"])
    df["Symbol"] = df["Symbol"].astype(str).str.strip()
    df = df[~df["Symbol"].str.contains(r"[\^\$]", regex=True)]
    df = df[~df["Symbol"].str.contains(r"\.", regex=True)]
    return df.drop_duplicates(subset=["Symbol"]).reset_index(drop=True)


def normalize_number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def fetch_quote_metadata(symbols, config):
    batch_size = int(config.get("batch_size_quotes", 100))
    min_cap = float(config["market_cap_min"])
    metadata = {}

    for start in range(0, len(symbols), batch_size):
        batch = symbols[start : start + batch_size]
        try:
            q = Ticker(batch, asynchronous=True, max_workers=8)
            price_data = q.price
        except Exception as exc:
            print(f"Quote batch failed {start}-{start + len(batch)}: {exc}")
            time.sleep(1)
            continue

        if not isinstance(price_data, dict):
            continue

        for symbol in batch:
            info = price_data.get(symbol, {})
            if not isinstance(info, dict):
                continue
            market_cap = normalize_number(info.get("marketCap"))
            if market_cap is None or market_cap < min_cap:
                continue
            metadata[symbol] = {
                "market_cap": market_cap,
                "company": info.get("shortName") or info.get("longName") or symbol,
                "exchange": info.get("exchangeName") or info.get("fullExchangeName") or "",
            }
        time.sleep(0.1)

    return metadata


def latest_completed_session(now=None):
    """Use actual US exchange closes, including holidays, early closes and DST."""
    now = pd.Timestamp.now("UTC") if now is None else pd.Timestamp(now)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.tz_convert("UTC")
    local_day = now.tz_convert("America/New_York").date()
    schedule = mcal.get_calendar("NYSE").schedule(
        start_date=pd.Timestamp(local_day) - pd.Timedelta(days=30),
        end_date=local_day,
    )
    completed = schedule[schedule["market_close"] <= now]
    if completed.empty:
        raise RuntimeError("Cannot determine latest completed US trading session")
    return pd.Timestamp(completed.index[-1]).normalize().tz_localize(None)


def session_date(value):
    # Yahoo daily date objects are session labels, not UTC instants. Only
    # timezone-aware timestamps need converting to the exchange timezone.
    try:
        ts = pd.Timestamp(value)
        if pd.isna(ts):
            return pd.NaT
        if ts.tzinfo is not None:
            ts = ts.tz_convert("America/New_York").tz_localize(None)
        return ts.normalize()
    except (TypeError, ValueError):
        return pd.NaT


def normalize_history(history, sessions=None):
    """Normalize each whole bar; never invent or forward-fill market prices."""
    if not isinstance(history, pd.DataFrame):
        return pd.DataFrame()
    df = history.reset_index()
    required = ["symbol", "date", *OHLCV]
    if df.empty or not set(required).issubset(df.columns):
        return pd.DataFrame()
    df["date"] = df["date"].map(session_date)
    df = df.dropna(subset=["symbol", "date"]).copy()
    # Some chart responses contain event-only rows outside the trading calendar.
    # Drop only rows that have no OHLCV values AND are not trading sessions.
    # Do not remove malformed bars on real trading dates.
    blank = df[OHLCV].isna().all(axis=1)
    if sessions is not None:
        df = df.loc[~(blank & ~df["date"].isin(sessions))].copy()
    for col in OHLCV:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    # Duplicate daily records: prefer a completely finite record over an
    # incomplete duplicate, but never combine fields from different records.
    df["_complete"] = df[OHLCV].map(
        lambda x: pd.notna(x) and math.isfinite(x)
    ).all(axis=1)
    return (df.sort_values(["symbol", "date", "_complete"], kind="stable")
            .drop_duplicates(["symbol", "date"], keep="last")
            .drop(columns="_complete").reset_index(drop=True))


def download_history_yahooquery(batch, start_date, end_date, sessions):
    ticker = Ticker(batch, asynchronous=True, max_workers=8, timeout=30)
    history = ticker.history(start=start_date.strftime("%Y-%m-%d"),
                             end=end_date.strftime("%Y-%m-%d"),
                             interval="1d", adj_timezone=True)
    if not isinstance(history, pd.DataFrame):
        print(f"Yahooquery returned {type(history).__name__}: {str(history)[:250]}")
    return normalize_history(history, sessions)


def download_history_yfinance(batch, start_date, end_date, sessions):
    """Independent Yahoo chart client; use a whole unadjusted-OHLCV history."""
    raw = yf.download(
        tickers=batch, start=start_date.strftime("%Y-%m-%d"),
        end=end_date.strftime("%Y-%m-%d"), interval="1d",
        auto_adjust=False, actions=False, group_by="ticker",
        threads=4, ignore_tz=True, progress=False, timeout=30,
        multi_level_index=True,
    )
    if not isinstance(raw, pd.DataFrame) or raw.empty:
        return pd.DataFrame()
    frames = []
    for symbol in batch:
        if isinstance(raw.columns, pd.MultiIndex):
            if symbol not in raw.columns.get_level_values(0):
                continue
            frame = raw[symbol].copy()
        elif len(batch) == 1:
            frame = raw.copy()
        else:
            continue
        frame = frame.rename(columns=str.lower)
        if not set(OHLCV).issubset(frame.columns):
            continue
        # yfinance aligns tickers on a shared index and pads dates with NaN.
        # A partially missing row is retained; any missing interior session
        # or missing target session still fails history_problem().
        frame = frame.dropna(subset=OHLCV, how="all")
        if frame.empty:
            continue
        frame = frame[OHLCV].copy()
        frame.index.name = "date"
        frame = frame.reset_index()
        frame["symbol"] = symbol
        frames.append(frame)
    if not frames:
        return pd.DataFrame()
    return normalize_history(pd.concat(frames, ignore_index=True), sessions)


def history_start(period, target):
    """Translate the configured lookback (including 15mo) to explicit dates."""
    period = str(period).lower()
    if period == "max":
        return pd.Timestamp("1970-01-01")
    if period == "ytd":
        return pd.Timestamp(year=target.year, month=1, day=1)
    match = re.fullmatch(r"([1-9][0-9]*)(d|wk|mo|y)", period)
    if not match:
        raise ValueError(f"Unsupported history_period: {period}")
    amount, unit = match.groups()
    key = {"d": "days", "wk": "weeks", "mo": "months", "y": "years"}[unit]
    return target - pd.DateOffset(**{key: int(amount)})


def history_problem(frame, target, sessions):
    if frame.empty:
        return "missing history"
    if frame["date"].iloc[-1] != target:
        return f"latest daily bar is {frame['date'].iloc[-1].date()}, expected {target.date()}"
    # Every bar used by the unchanged calculations must be a valid daily bar.
    numeric = frame[OHLCV]
    valid = numeric.map(lambda x: pd.notna(x) and math.isfinite(x))
    bad = ~valid.all(axis=1)
    if bad.any():
        details = []
        for idx in frame.index[bad][:5]:
            fields = ",".join(valid.columns[~valid.loc[idx]].tolist())
            details.append(f"{frame.loc[idx, 'date'].date()} [{fields}]")
        return (f"missing or non-finite OHLCV: {int(bad.sum())} bad daily bars; "
                + ", ".join(details))
    if (frame[["open", "high", "low", "close"]] <= 0).any().any():
        return "non-positive price"
    if (frame["volume"] < 0).any():
        return "negative volume"
    if ((frame["high"] < frame[["open", "close", "low"]].max(axis=1)) |
            (frame["low"] > frame[["open", "close", "high"]].min(axis=1))).any():
        return "inconsistent OHLC"
    expected = sessions[sessions >= frame["date"].iloc[0]]
    if list(frame["date"]) != list(expected):
        actual = pd.DatetimeIndex(frame["date"])
        missing = expected.difference(actual).strftime("%Y-%m-%d").tolist()
        unexpected = actual.difference(expected).strftime("%Y-%m-%d").tolist()
        return ("missing or unexpected trading sessions: "
                f"missing={missing[:10]} ({len(missing)} total); "
                f"unexpected={unexpected[:10]} ({len(unexpected)} total)")
    return None


def fetch_histories(symbols, config, target_session=None):
    target = latest_completed_session() if target_session is None else pd.Timestamp(target_session)
    start_date = history_start(config.get("history_period", "15mo"), target)
    # Yahoo's end boundary is exclusive. Never include a later intraday bar.
    end_date = target + pd.Timedelta(days=1)
    sessions = mcal.get_calendar("NYSE").schedule(
        start_date=start_date, end_date=target).index.tz_localize(None)
    batch_size = max(1, int(config.get("batch_size_history", 60)))
    attempts = max(2, int(config.get("history_max_attempts", 4)))
    retry_delay = max(0.0, float(config.get("history_retry_delay_seconds", 60)))
    pending = sorted(set(symbols))
    accepted, problems = {}, {}

    for attempt in range(1, attempts + 1):
        # Alternate clients. Both use Yahoo Finance, but parse the chart
        # response independently. Never splice two sources into one ticker.
        use_fallback = attempt % 2 == 0
        source = "yfinance" if use_fallback else "yahooquery"
        download = download_history_yfinance if use_fallback else download_history_yahooquery
        current_batch_size = min(batch_size, 30) if use_fallback else batch_size
        print(f"History attempt {attempt}/{attempts} ({source}): "
              f"{len(pending)} symbols; session {target.date()}")
        for start in range(0, len(pending), current_batch_size):
            batch = pending[start:start + current_batch_size]
            try:
                df = download(batch, start_date, end_date, sessions)
                if not df.empty:
                    df = df[(df["date"] >= start_date) & (df["date"] <= target)]
                for symbol in batch:
                    frame = df[df["symbol"] == symbol].copy() if not df.empty else pd.DataFrame()
                    problem = history_problem(frame, target, sessions)
                    if problem:
                        problems[symbol] = problem
                    else:
                        accepted[symbol] = frame
                        problems.pop(symbol, None)
            except Exception as exc:
                for symbol in batch:
                    problems[symbol] = f"download/validation error: {exc}"
            time.sleep(0.1)
        pending = [s for s in pending if s not in accepted]
        if not pending:
            break
        print("Unresolved history: " + "; ".join(f"{s}: {problems[s]}" for s in pending[:20]))
        if attempt < attempts:
            time.sleep(retry_delay * attempt)
    # A current, otherwise valid stock with historical gaps cannot be screened,
    # but a small isolated gap must not block every healthy stock. Never exempt
    # stale/missing/invalid bars or the benchmark. Never fill missing prices.
    benchmark_symbol = str(config.get("benchmark_symbol", "SPY")).upper()
    excluded = {
        symbol: problems[symbol] for symbol in pending
        if symbol != benchmark_symbol
        and problems[symbol].startswith("missing or unexpected trading sessions:")
    }
    stock_count = len(set(symbols) - {benchmark_symbol})
    exclusion_limit = math.floor(stock_count * 0.01)
    if len(excluded) > exclusion_limit:
        raise RuntimeError(
            f"Historical gaps affect {len(excluded)}/{stock_count} stocks "
            f"(limit {exclusion_limit}, 1%); refusing to publish. "
            + "; ".join(f"{s}: {reason}" for s, reason in excluded.items())
        )
    pending = [s for s in pending if s not in excluded]
    if pending:
        raise RuntimeError(
            f"{len(pending)} symbols failed freshness/completeness validation for {target.date()}: "
            + "; ".join(f"{s}: {problems[s]}" for s in pending)
            + ". Refusing to publish; previous results.json is unchanged."
        )
    if excluded:
        print("Excluded from screening after retries: " + "; ".join(
            f"{s}: {reason}" for s, reason in excluded.items()))
    result = pd.concat([accepted[s] for s in sorted(accepted)], ignore_index=True) if accepted else pd.DataFrame()
    result.attrs["excluded_history_symbols"] = excluded
    return result


def pct_return_from_bars(closes: pd.Series, bars_back: int):
    if len(closes) <= bars_back:
        return None
    current = float(closes.iloc[-1])
    past = float(closes.iloc[-1 - bars_back])
    return None if past <= 0 else (current / past - 1.0) * 100.0


def percentile_rank(series: pd.Series):
    return series.rank(method="average", pct=True) * 100.0


def find_swing_points(highs: pd.Series, lows: pd.Series, window=3, lookback=90):
    """Find confirmed local highs/lows using a symmetric left/right window.

    A swing high must be the highest high within +/- window bars. A swing low uses
    the same rule on lows. The last `window` bars are not used because they do not
    yet have enough future bars to confirm a swing.
    """
    n = len(highs)
    start = max(window, n - int(lookback))
    end = n - window
    local_highs, local_lows = [], []

    for i in range(start, end):
        h_slice = highs.iloc[i - window : i + window + 1]
        l_slice = lows.iloc[i - window : i + window + 1]
        h = float(highs.iloc[i])
        l = float(lows.iloc[i])
        if h >= float(h_slice.max()):
            local_highs.append((i, h))
        if l <= float(l_slice.min()):
            local_lows.append((i, l))

    return local_highs, local_lows


def extract_contractions(local_highs, local_lows, max_count=3):
    """Pair each swing high with the next swing low before the next swing high."""
    contractions = []
    for pos, (hi_idx, hi_price) in enumerate(local_highs):
        next_hi_idx = local_highs[pos + 1][0] if pos + 1 < len(local_highs) else 10**9
        lows_after = [(idx, price) for idx, price in local_lows if hi_idx < idx < next_hi_idx]
        if not lows_after:
            continue
        low_idx, low_price = min(lows_after, key=lambda x: x[1])
        pct = (hi_price - low_price) / hi_price * 100.0
        if 2.0 <= pct <= 40.0:
            contractions.append({
                "high_idx": hi_idx,
                "high": hi_price,
                "low_idx": low_idx,
                "low": low_price,
                "pct": pct,
            })
    return contractions[-max_count:]


def detect_pivot(local_highs, current_close, n_bars, config):
    """
    Detect a stricter breakout pivot from a genuine resistance cluster.

    A valid pivot now requires:
    1. At least 2 confirmed swing-high touches.
    2. Touch prices contained within a tight resistance band.
    3. Touches separated by several trading days, so one choppy peak is not
       counted multiple times.
    4. The cluster must span a minimum number of trading days.
    5. No fallback from a single recent swing high. If no valid cluster exists,
       return None ("No Clear Pivot").
    """
    lookback = int(config.get("pivot_lookback_days", 60))
    cluster_pct = float(config.get("pivot_cluster_pct", 2.0)) / 100.0
    min_touches = int(config.get("pivot_min_touches", 2))
    min_touch_sep = int(config.get("pivot_min_touch_separation_days", 5))
    min_cluster_span = int(config.get("pivot_min_cluster_span_days", 10))

    # Recent confirmed swing highs only.
    candidates = sorted(
        [(idx, float(price)) for idx, price in local_highs if idx >= n_bars - lookback],
        key=lambda x: x[0],
    )

    if not candidates:
        return None, "No Clear Pivot: no confirmed swing highs"

    # Ignore resistance levels implausibly far away from the current price.
    candidates = [
        (idx, price)
        for idx, price in candidates
        if current_close * 0.85 <= price <= current_close * 1.12
    ]

    if len(candidates) < min_touches:
        return None, f"No Clear Pivot: fewer than {min_touches} nearby swing highs"

    # Build candidate resistance clusters.
    #
    # Important: cluster_pct applies to the TOTAL width of the cluster,
    # not ±cluster_pct around an anchor. E.g. with 2%, the highest and lowest
    # touch in the cluster must be within roughly 2% of each other.
    valid_clusters = []

    for start in range(len(candidates)):
        for end in range(start + 1, len(candidates)):
            raw_cluster = candidates[start:end + 1]

            prices = [p for _, p in raw_cluster]
            cluster_low = min(prices)
            cluster_high = max(prices)

            if cluster_low <= 0:
                continue

            width_pct = cluster_high / cluster_low - 1.0
            if width_pct > cluster_pct:
                continue

            # De-duplicate nearby swing highs. Two highs only a day or two apart
            # are usually one topping attempt, not two independent "touches".
            touches = []
            for idx, price in raw_cluster:
                if not touches or idx - touches[-1][0] >= min_touch_sep:
                    touches.append((idx, price))
                else:
                    # If two highs are too close in time, retain the higher high
                    # as the representative touch.
                    if price > touches[-1][1]:
                        touches[-1] = (idx, price)

            if len(touches) < min_touches:
                continue

            span_days = touches[-1][0] - touches[0][0]
            if span_days < min_cluster_span:
                continue

            touch_prices = [p for _, p in touches]
            touch_low = min(touch_prices)
            touch_high = max(touch_prices)
            touch_width_pct = (touch_high / touch_low - 1.0) * 100.0

            valid_clusters.append({
                "touches": touches,
                "touch_count": len(touches),
                "span_days": span_days,
                "width_pct": touch_width_pct,
                "latest_idx": touches[-1][0],
                "pivot": touch_high,
            })

    if not valid_clusters:
        return (
            None,
            "No Clear Pivot: no resistance cluster meeting "
            f"{min_touches}+ touches / {min_touch_sep}D separation / "
            f"{min_cluster_span}D span / {cluster_pct * 100:.1f}% width",
        )

    # Prefer:
    #   1. More independent touches
    #   2. Longer-established resistance
    #   3. More recent cluster
    #   4. Tighter price band
    best = max(
        valid_clusters,
        key=lambda c: (
            c["touch_count"],
            c["span_days"],
            c["latest_idx"],
            -c["width_pct"],
        ),
    )

    pivot = best["pivot"]
    reason = (
        f"Resistance cluster: {best['touch_count']} touches / "
        f"{best['span_days']}D span / {best['width_pct']:.1f}% width"
    )

    return pivot, reason

def analyse_entry_setup(stock_hist, ma10, ma20, ma50, config):
    hist = stock_hist.dropna(subset=["close", "high", "low", "volume"]).sort_values("date").copy()
    closes = hist["close"].astype(float).reset_index(drop=True)
    highs = hist["high"].astype(float).reset_index(drop=True)
    lows = hist["low"].astype(float).reset_index(drop=True)
    volumes = hist["volume"].astype(float).reset_index(drop=True)

    if len(closes) < 100:
        return {}

    close = float(closes.iloc[-1])
    prev_close = float(closes.iloc[-2])
    avg_vol_50 = float(volumes.iloc[-50:].mean()) if len(volumes) >= 50 else float(volumes.mean())
    avg_vol_10 = float(volumes.iloc[-10:].mean())
    prior_vol_30 = float(volumes.iloc[-40:-10].mean()) if len(volumes) >= 40 else avg_vol_50
    volume_ratio = float(volumes.iloc[-1] / avg_vol_50) if avg_vol_50 > 0 else None
    volume_dryup_ratio = float(avg_vol_10 / prior_vol_30) if prior_vol_30 > 0 else None

    window = int(config.get("swing_window", 3))
    lookback = int(config.get("swing_lookback_days", 90))
    local_highs, local_lows = find_swing_points(highs, lows, window, lookback)
    contractions = extract_contractions(local_highs, local_lows, max_count=3)
    pivot, pivot_reason = detect_pivot(local_highs, close, len(closes), config)

    dist_pivot = ((close / pivot) - 1.0) * 100.0 if pivot else None
    dist_10ma = (close / ma10 - 1.0) * 100.0 if ma10 else None
    dist_20ma = (close / ma20 - 1.0) * 100.0 if ma20 else None
    dist_50ma = (close / ma50 - 1.0) * 100.0 if ma50 else None

    # VCP approximation: shrinking pullbacks, rising/steady lows, volume dry-up,
    # and price sitting close to the estimated pivot.
    contraction_pcts = [c["pct"] for c in contractions]
    contraction_lows = [c["low"] for c in contractions]
    shrinking = False
    rising_lows = False
    if len(contraction_pcts) >= 2:
        shrinking = all(
            contraction_pcts[i] <= contraction_pcts[i - 1] * 0.90
            for i in range(1, len(contraction_pcts))
        )
        rising_lows = all(
            contraction_lows[i] >= contraction_lows[i - 1] * 0.98
            for i in range(1, len(contraction_lows))
        )
    last_contraction_tight = bool(contraction_pcts and contraction_pcts[-1] <= 10.0)
    dryup = volume_dryup_ratio is not None and volume_dryup_ratio <= float(config.get("vcp_volume_dryup_ratio_max", 0.8))
    near_vcp_pivot = dist_pivot is not None and -5.0 <= dist_pivot <= 2.0
    vcp_candidate = len(contraction_pcts) >= 2 and shrinking and rising_lows and last_contraction_tight and dryup and near_vcp_pivot

    breakout_volume_min = float(config.get("breakout_volume_ratio_min", 1.3))
    confirmed_breakout = bool(
        pivot
        and prev_close <= pivot < close
        and dist_pivot is not None
        and dist_pivot <= float(config.get("extended_above_pivot_pct", 5.0))
        and volume_ratio is not None
        and volume_ratio >= breakout_volume_min
    )

    # Pullback candidate: price has retreated at least 3% from the recent 10-day high,
    # is sitting near 10MA/20MA, remains above 50MA, and is not closing weakly today.
    recent_10d_high_close = float(closes.iloc[-10:].max())
    pullback_depth = (close / recent_10d_high_close - 1.0) * 100.0
    tol = float(config.get("pullback_ma_tolerance_pct", 2.5))
    near_10 = dist_10ma is not None and abs(dist_10ma) <= tol
    near_20 = dist_20ma is not None and abs(dist_20ma) <= tol
    turning_up = close >= prev_close
    pullback_candidate = bool(pullback_depth <= -3.0 and close > ma50 and (near_10 or near_20) and turning_up)
    pullback_label = "10MA Pullback" if near_10 else "20MA Pullback"

    extended = bool(
        (dist_pivot is not None and dist_pivot > float(config.get("extended_above_pivot_pct", 5.0)))
        or (dist_20ma is not None and dist_20ma > float(config.get("extended_above_20ma_pct", 10.0)))
        or (dist_50ma is not None and dist_50ma > float(config.get("extended_above_50ma_pct", 15.0)))
    )

    near_pivot_pct = float(config.get("near_pivot_pct", 3.0))
    near_pivot = dist_pivot is not None and -near_pivot_pct <= dist_pivot <= 0.5
    post_breakout = dist_pivot is not None and 0 < dist_pivot <= float(config.get("extended_above_pivot_pct", 5.0))

    if extended:
        setup = "Extended"
        status = "WAIT"
    elif confirmed_breakout:
        setup = "Confirmed Breakout"
        status = "READY"
    elif pullback_candidate:
        setup = pullback_label
        status = "READY"
    elif vcp_candidate:
        setup = "VCP Candidate"
        status = "WATCH"
    elif near_pivot:
        setup = "Near Pivot"
        status = "WATCH"
    elif post_breakout:
        setup = "Post-breakout"
        status = "WATCH"
    else:
        setup = "Strong Trend"
        status = "WATCH"

    return {
        "pivot": pivot,
        "pivot_reason": pivot_reason,
        "dist_from_pivot_pct": dist_pivot,
        "dist_from_10ma_pct": dist_10ma,
        "dist_from_20ma_pct": dist_20ma,
        "dist_from_50ma_pct": dist_50ma,
        "volume_ratio_50d": volume_ratio,
        "volume_dryup_ratio": volume_dryup_ratio,
        "contractions": contraction_pcts,
        "vcp_candidate": vcp_candidate,
        "confirmed_breakout": confirmed_breakout,
        "pullback_candidate": pullback_candidate,
        "extended": extended,
        "entry_setup": setup,
        "entry_status": status,
    }


def calculate_stock_metrics(symbol, stock_hist, meta, benchmark_returns, min_rows, config):
    stock_hist = stock_hist.dropna(subset=["close"]).sort_values("date").copy()
    closes = stock_hist["close"].astype(float).reset_index(drop=True)
    if len(closes) < min_rows:
        return None

    recent_close = float(closes.iloc[-1])
    ma10 = float(closes.rolling(10).mean().iloc[-1])
    ma20 = float(closes.rolling(20).mean().iloc[-1])
    ma50 = float(closes.rolling(50).mean().iloc[-1])
    ma150 = float(closes.rolling(150).mean().iloc[-1])
    ma200_series = closes.rolling(200).mean()
    ma200 = float(ma200_series.iloc[-1])
    ma200_21d_ago = float(ma200_series.iloc[-22]) if len(ma200_series) >= 222 else None

    trailing_52w = closes.iloc[-252:]
    high_52w = float(trailing_52w.max())
    low_52w = float(trailing_52w.min())

    ret_5d = pct_return_from_bars(closes, 5)
    ret_20d = pct_return_from_bars(closes, 20)
    ret_60d = pct_return_from_bars(closes, 60)
    ret_63d = pct_return_from_bars(closes, 63)
    ret_126d = pct_return_from_bars(closes, 126)
    ret_189d = pct_return_from_bars(closes, 189)
    ret_252d = pct_return_from_bars(closes, 252)
    needed = [ret_5d, ret_20d, ret_60d, ret_63d, ret_126d, ret_189d, ret_252d]
    if any(v is None for v in needed):
        return None

    # Liquidity: average daily dollar volume = mean(close * shares traded) over 20 days.
    if "volume" not in stock_hist.columns:
        return None
    dollar_volume = stock_hist["close"].astype(float) * stock_hist["volume"].astype(float)
    avg_dollar_volume_20d = float(dollar_volume.iloc[-20:].mean())

    rs_raw = 0.40 * ret_63d + 0.20 * ret_126d + 0.20 * ret_189d + 0.20 * ret_252d
    rs_5d_vs_spy = ret_5d - benchmark_returns["ret_5d"]
    rs_20d_vs_spy = ret_20d - benchmark_returns["ret_20d"]
    rs_60d_vs_spy = ret_60d - benchmark_returns["ret_60d"]
    dist_from_high = (recent_close / high_52w - 1.0) * 100.0
    pct_above_low = (recent_close / low_52w - 1.0) * 100.0

    structural_conditions = {
        "price_above_150_200": recent_close > ma150 and recent_close > ma200,
        "ma150_above_200": ma150 > ma200,
        "ma200_rising": ma200_21d_ago is not None and ma200 > ma200_21d_ago,
        "ma50_above_150_200": ma50 > ma150 and ma50 > ma200,
        "price_above_50": recent_close > ma50,
        "price_30pct_above_52w_low": recent_close >= low_52w * 1.30,
        "price_within_25pct_52w_high": recent_close >= high_52w * 0.75,
    }

    entry = analyse_entry_setup(stock_hist, ma10, ma20, ma50, config)

    return {
        "symbol": symbol,
        "company": meta["company"],
        "exchange": meta["exchange"],
        "market_cap": meta["market_cap"],
        "recent_close": recent_close,
        "ma10": ma10,
        "ma20": ma20,
        "ma50": ma50,
        "ma150": ma150,
        "ma200": ma200,
        "high_52w": high_52w,
        "low_52w": low_52w,
        "dist_from_52w_high_pct": dist_from_high,
        "pct_above_52w_low": pct_above_low,
        "avg_dollar_volume_20d": avg_dollar_volume_20d,
        "five_day_return_pct": ret_5d,
        "twenty_day_return_pct": ret_20d,
        "sixty_day_return_pct": ret_60d,
        "rs_5d_vs_spy_pct": rs_5d_vs_spy,
        "rs_20d_vs_spy_pct": rs_20d_vs_spy,
        "rs_60d_vs_spy_pct": rs_60d_vs_spy,
        "custom_rs_raw": rs_raw,
        "structural_conditions": structural_conditions,
        **entry,
    }


def benchmark_metrics(history_df, benchmark_symbol):
    bh = history_df[history_df["symbol"] == benchmark_symbol].copy()
    if bh.empty:
        raise RuntimeError(f"No benchmark history returned for {benchmark_symbol}")
    closes = bh.dropna(subset=["close"]).sort_values("date")["close"].astype(float).reset_index(drop=True)
    values = {
        "ret_5d": pct_return_from_bars(closes, 5),
        "ret_20d": pct_return_from_bars(closes, 20),
        "ret_60d": pct_return_from_bars(closes, 60),
    }
    if any(v is None for v in values.values()):
        raise RuntimeError(f"Not enough benchmark history for {benchmark_symbol}")
    return values


def round_or_none(value, digits=1):
    n = normalize_number(value)
    return None if n is None else round(n, digits)


def build_results():
    config = load_config()
    print("Package versions: " + ", ".join(
        f"{name}={version(name)}" for name in
        ("pandas", "numpy", "yahooquery", "yfinance", "pandas-market-calendars")
    ))
    target_session = latest_completed_session()
    print(f"Required completed trading session: {target_session.date()}")
    benchmark_symbol = str(config.get("benchmark_symbol", "SPY")).upper()

    symbols_df = fetch_us_symbols()
    all_symbols = symbols_df["Symbol"].tolist()
    print(f"Listed non-ETF symbols: {len(all_symbols)}")

    metadata = fetch_quote_metadata(all_symbols, config)
    large_cap_symbols = sorted(metadata.keys())
    print(f"Market-cap eligible: {len(large_cap_symbols)}")

    history_symbols = sorted(set(large_cap_symbols + [benchmark_symbol]))
    history_df = fetch_histories(history_symbols, config, target_session)
    if history_df.empty:
        raise RuntimeError("No history data returned; keeping previous results.json")

    benchmark = benchmark_metrics(history_df, benchmark_symbol)
    min_rows = int(config.get("min_history_rows", 260))
    metrics = []

    for symbol in large_cap_symbols:
        stock_hist = history_df[history_df["symbol"] == symbol]
        if stock_hist.empty:
            continue
        try:
            row = calculate_stock_metrics(symbol, stock_hist, metadata[symbol], benchmark, min_rows, config)
            if row:
                metrics.append(row)
        except Exception as exc:
            print(f"Metric error {symbol}: {exc}")

    minimum_ok = int(config.get("minimum_data_eligible_stocks", 100))
    if len(metrics) < minimum_ok:
        raise RuntimeError(
            f"Only {len(metrics)} stocks had usable history (< {minimum_ok}); refusing to overwrite results.json."
        )

    df = pd.DataFrame(metrics)
    df["rs_rating"] = percentile_rank(df["custom_rs_raw"]).round(0)

    template_scores, template_passes = [], []
    for idx, row in df.iterrows():
        conditions = dict(row["structural_conditions"])
        conditions["rs_rating_70_plus"] = float(row["rs_rating"]) >= 70.0
        score = sum(bool(v) for v in conditions.values())
        template_scores.append(score)
        template_passes.append(score == 8)
        df.at[idx, "structural_conditions"] = conditions
    df["trend_template_score"] = template_scores
    df["trend_template_pass"] = template_passes

    min_liquidity = float(config.get("min_avg_dollar_volume_20d", 20_000_000))
    min_rs = float(config.get("min_rs_rating", 80))
    min_rel20 = float(config.get("min_rs_20d_vs_spy_pct", 0))
    min_rel60 = float(config.get("min_rs_60d_vs_spy_pct", 0))
    max_from_high = float(config.get("max_dist_from_52w_high_pct", 15))

    liquidity_mask = df["avg_dollar_volume_20d"] >= min_liquidity
    final_mask = (
        liquidity_mask
        & df["trend_template_pass"]
        & (df["rs_rating"] >= min_rs)
        & (df["rs_20d_vs_spy_pct"] >= min_rel20)
        & (df["rs_60d_vs_spy_pct"] >= min_rel60)
        & (df["dist_from_52w_high_pct"] >= -max_from_high)
    )
    final_df = df[final_mask].copy()

    status_order = {"READY": 0, "WATCH": 1, "WAIT": 2}
    final_df["status_order"] = final_df["entry_status"].map(status_order).fillna(9)
    final_df = final_df.sort_values(
        ["status_order", "rs_rating", "rs_60d_vs_spy_pct", "dist_from_52w_high_pct"],
        ascending=[True, False, False, False],
    )

    rows = []
    for _, row in final_df.iterrows():
        rows.append({
            "data_as_of": target_session.strftime("%Y-%m-%d"),
            "symbol": row["symbol"],
            "company": row["company"],
            "exchange": row["exchange"],
            "market_cap": int(row["market_cap"]),
            "recent_close": round_or_none(row["recent_close"], 2),
            "avg_dollar_volume_20d": round_or_none(row["avg_dollar_volume_20d"], 0),
            "trend_template_score": int(row["trend_template_score"]),
            "trend_template_pass": bool(row["trend_template_pass"]),
            "rs_rating": int(row["rs_rating"]),
            "rs_20d_vs_spy_pct": round_or_none(row["rs_20d_vs_spy_pct"], 1),
            "rs_60d_vs_spy_pct": round_or_none(row["rs_60d_vs_spy_pct"], 1),
            "high_52w": round_or_none(row["high_52w"], 2),
            "low_52w": round_or_none(row["low_52w"], 2),
            "dist_from_52w_high_pct": round_or_none(row["dist_from_52w_high_pct"], 1),
            "pct_above_52w_low": round_or_none(row["pct_above_52w_low"], 1),
            "ma10": round_or_none(row["ma10"], 2),
            "ma20": round_or_none(row["ma20"], 2),
            "ma50": round_or_none(row["ma50"], 2),
            "ma150": round_or_none(row["ma150"], 2),
            "ma200": round_or_none(row["ma200"], 2),
            "pivot": round_or_none(row.get("pivot"), 2),
            "pivot_reason": row.get("pivot_reason"),
            "dist_from_pivot_pct": round_or_none(row.get("dist_from_pivot_pct"), 1),
            "dist_from_10ma_pct": round_or_none(row.get("dist_from_10ma_pct"), 1),
            "dist_from_20ma_pct": round_or_none(row.get("dist_from_20ma_pct"), 1),
            "dist_from_50ma_pct": round_or_none(row.get("dist_from_50ma_pct"), 1),
            "volume_ratio_50d": round_or_none(row.get("volume_ratio_50d"), 2),
            "volume_dryup_ratio": round_or_none(row.get("volume_dryup_ratio"), 2),
            "contractions": [round(float(x), 1) for x in (row.get("contractions") or [])],
            "vcp_candidate": bool(row.get("vcp_candidate", False)),
            "confirmed_breakout": bool(row.get("confirmed_breakout", False)),
            "pullback_candidate": bool(row.get("pullback_candidate", False)),
            "extended": bool(row.get("extended", False)),
            "entry_setup": row.get("entry_setup") or "Strong Trend",
            "entry_status": row.get("entry_status") or "WATCH",
            "template_conditions": row["structural_conditions"],
        })

    output = {
        "data_as_of": target_session.strftime("%Y-%m-%d"),
        "benchmark_data_as_of": target_session.strftime("%Y-%m-%d"),
        "data_validation": {"status": "passed", "validated_symbols": int(history_df["symbol"].nunique()),
                            "requested_symbols": len(history_symbols),
                            "excluded_history_symbols": history_df.attrs.get("excluded_history_symbols", {}),
                            "run_id": os.environ.get("GITHUB_RUN_ID"),
                            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT")},
        "generated_at": pd.Timestamp.now("UTC").strftime("%Y-%m-%d %H:%M UTC"),
        "method": "Minervini trend + custom RS + liquidity + entry setup scanner",
        "rules": {
            "market_cap_min": config["market_cap_min"],
            "benchmark_symbol": benchmark_symbol,
            "min_avg_dollar_volume_20d": min_liquidity,
            "trend_template_required_score": 8,
            "template_rs_rating_min": 70,
            "min_rs_rating": min_rs,
            "min_rs_20d_vs_spy_pct": min_rel20,
            "min_rs_60d_vs_spy_pct": min_rel60,
            "max_dist_from_52w_high_pct": max_from_high,
            "near_pivot_pct": config.get("near_pivot_pct", 3.0),
            "extended_above_pivot_pct": config.get("extended_above_pivot_pct", 5.0),
            "breakout_volume_ratio_min": config.get("breakout_volume_ratio_min", 1.3),
            "spy_twenty_day_return_pct": round_or_none(benchmark["ret_20d"], 1),
            "spy_sixty_day_return_pct": round_or_none(benchmark["ret_60d"], 1),
            "rs_definition": "Custom percentile: 40% 3M + 20% 6M + 20% 9M + 20% 12M cumulative returns; not proprietary IBD RS Rating.",
        },
        "scan_stats": {
            "listed_non_etf_symbols": len(all_symbols),
            "market_cap_eligible": len(large_cap_symbols),
            "data_eligible": len(metrics),
            "liquidity_eligible": int(liquidity_mask.sum()),
            "trend_template_8_of_8": int(df["trend_template_pass"].sum()),
            "final_matches": len(rows),
            "entry_ready": sum(r["entry_status"] == "READY" for r in rows),
            "entry_watch": sum(r["entry_status"] == "WATCH" for r in rows),
            "entry_wait": sum(r["entry_status"] == "WAIT" for r in rows),
        },
        "results": rows,
    }

    if latest_completed_session() != target_session:
        raise RuntimeError("A newer session closed during this run; rerun before publishing")

    tmp_path = RESULTS_PATH.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    tmp_path.replace(RESULTS_PATH)
    print(f"Done. final matches={len(rows)} | READY={output['scan_stats']['entry_ready']} | WATCH={output['scan_stats']['entry_watch']} | WAIT={output['scan_stats']['entry_wait']}")


if __name__ == "__main__":
    build_results()
