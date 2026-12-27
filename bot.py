#!/usr/bin/env python3
"""Khatulistiwa Convexity Desk: defined-risk options bot for predicted.gg.

Theta plus convexity, sized for MPPM(gamma=10) over five NYSE splits:
  * US put/call credit verticals on SPY and QQQ (theta harvest, bullish tilt
    while the 5-day trend holds, flipped when it breaks),
  * US trend debit verticals on SPY and QQQ (controlled convexity),
  * Deribit BTC/ETH trend debit verticals and a BTC put credit vertical,
    only when the quoted spread passes the venue's 10%-of-mid fill gate.
Every structure is defined-risk, bought wing first so margin stays capped.
Daily brakes flatten the book at -2.2% on the day; a +3% day locks profit.
US legs are always closed well before expiry close so no assignment can
create a stock fill, and everything is flat before the race deadline.
"""
import json
import math
import os
import pathlib
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

API = "https://api.predicted.gg"
NY = ZoneInfo("America/New_York")
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
SESSION_DAYS = {"2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"}
COMMIT8 = os.environ.get("RACE_COMMIT8", "00000000")
STATE_PATH = pathlib.Path(os.environ.get("BOT_STATE", "private/bot-state.json"))
LOG_PATH = pathlib.Path(os.environ.get("BOT_LOG", "private/bot-log.jsonl"))
TICK_SEC = int(os.environ.get("TICK_SEC", "120"))


def ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot, strike, years, vol, kind):
    if years <= 0:
        return max(0.0, spot - strike) if kind == "C" else max(0.0, strike - spot)
    d1 = (math.log(spot / strike) + 0.5 * vol * vol * years) / (vol * math.sqrt(years))
    d2 = d1 - vol * math.sqrt(years)
    if kind == "C":
        return spot * ncdf(d1) - strike * ncdf(d2)
    return strike * ncdf(-d2) - spot * ncdf(-d1)


def bs_delta(spot, strike, years, vol, kind):
    d1 = (math.log(spot / strike) + 0.5 * vol * vol * years) / (vol * math.sqrt(years))
    return ncdf(d1) if kind == "C" else ncdf(d1) - 1.0


def strike_for_delta(spot, years, vol, target, kind):
    lo, hi = spot * 0.55, spot * 1.7
    for _ in range(48):
        mid = (lo + hi) / 2.0
        if abs(bs_delta(spot, mid, years, vol, kind)) > target:
            if kind == "C":
                lo = mid
            else:
                hi = mid
        else:
            if kind == "C":
                hi = mid
            else:
                lo = mid
    return (lo + hi) / 2.0


class Venue:
    """predicted.gg client on requests transport with bounded retries."""

    def __init__(self, key):
        self.session = requests.Session()
        self.session.headers.update({"Authorization": "Bearer " + key})

    def call(self, method, path, params=None, body=None):
        last = None
        for attempt in range(4):
            try:
                resp = self.session.request(method, API + path, params=params,
                                            json=body, timeout=25)
                if resp.status_code in (429, 500, 502, 503, 504):
                    last = RuntimeError(f"http {resp.status_code}")
                    time.sleep(2 * (attempt + 1))
                    continue
                return resp
            except requests.RequestException as exc:  # IncompleteRead and friends
                last = exc
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"venue call failed {method} {path}: {last}")

    def get_json(self, path, params=None):
        resp = self.call("GET", path, params=params)
        resp.raise_for_status()
        return resp.json()

    def account(self):
        return self.get_json("/v1/account")

    def positions(self):
        return self.get_json("/v1/positions").get("items", [])

    def instruments(self, underlying):
        items, cursor = [], None
        for _ in range(45):
            params = {"underlying": underlying, "asset_class": "option"}
            if cursor:
                params["cursor"] = cursor
            page = self.get_json("/v1/instruments", params=params)
            items.extend(page.get("items", []))
            if not page.get("has_more"):
                break
            cursor = page.get("next_cursor")
        return items

    def order(self, tag, symbol, side, qty):
        body = {"client_order_id": tag, "symbol": symbol, "asset_class": "option",
                "side": side, "type": "market", "time_in_force": "gtc",
                "qty": str(qty)}
        resp = self.call("POST", "/v1/orders", body=body)
        try:
            data = resp.json()
        except ValueError:
            data = {"raw": resp.text[:200]}
        order = data.get("order", {}) if isinstance(data, dict) else {}
        # fills land asynchronously; poll until the order is final
        for _ in range(15):
            if order.get("status") in ("filled", "rejected", "cancelled", "expired"):
                break
            if not order.get("id"):
                break
            time.sleep(2)
            got = self.call("GET", f"/v1/orders/{order['id']}")
            if got.ok:
                fresh = got.json()
                order = fresh.get("order", fresh)
                data = {"order": order}
        return resp.status_code, data


class Feeds:
    """Spot, momentum and Deribit option quotes from public endpoints."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0"})
        self.cache = {}

    def _cached(self, key, ttl, fn):
        now = time.time()
        hit = self.cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        value = fn()
        self.cache[key] = (now, value)
        return value

    def yahoo(self, symbol):
        def fetch():
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
            resp = self.session.get(url, params={"range": "3mo", "interval": "1d"},
                                    timeout=25)
            resp.raise_for_status()
            result = resp.json()["chart"]["result"][0]
            closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
            spot = float(result["meta"].get("regularMarketPrice") or closes[-1])
            return {"spot": spot, "closes": closes}
        return self._cached("y:" + symbol, 240, fetch)

    def deribit_book(self, currency):
        def fetch():
            resp = self.session.get(
                "https://www.deribit.com/api/v2/public/get_book_summary_by_currency",
                params={"currency": currency, "kind": "option"}, timeout=25)
            resp.raise_for_status()
            book = {}
            for row in resp.json()["result"]:
                book[row["instrument_name"]] = row
            return book
        return self._cached("d:" + currency, 90, fetch)


def mom(closes, days):
    if len(closes) <= days:
        return 0.0
    return closes[-1] / closes[-1 - days] - 1.0


class Desk:
    def __init__(self, key):
        self.venue = Venue(key)
        self.feeds = Feeds()
        self.state = self._load_state()
        self.instruments = {}

    def _load_state(self):
        if STATE_PATH.exists():
            return json.loads(STATE_PATH.read_text())
        return {"seq": 0, "structures": [], "day_open": {}, "entries_today": {},
                "halted_day": None, "blocked_until": {}, "closed_log": []}

    def save(self):
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(self.state, indent=1))

    def log(self, record):
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        record["ts"] = datetime.now(timezone.utc).isoformat()
        with LOG_PATH.open("a") as fh:
            fh.write(json.dumps(record) + "\n")

    # ---------- instrument selection ----------
    def chain(self, underlying):
        if underlying not in self.instruments:
            self.instruments[underlying] = self.venue.instruments(underlying)
        return self.instruments[underlying]

    def pick_us(self, underlying, kind, target_strike, today):
        rows = [r for r in self.chain(underlying)
                if r["option_type"] == ("call" if kind == "C" else "put")]
        expiries = sorted({r["expiration"] for r in rows
                           if r["expiration"] > today.isoformat()})
        chosen = None
        for exp in expiries:
            days = (datetime.fromisoformat(exp).date() - today).days
            if 3 <= days <= 9:
                chosen = exp
                break
        if chosen is None and expiries:
            chosen = expiries[0]
        if chosen is None:
            return None
        near = [r for r in rows if r["expiration"] == chosen]
        best = min(near, key=lambda r: abs(float(r["strike"]) - target_strike))
        return best

    def pick_deribit(self, underlying, kind, target_strike, today):
        rows = [r for r in self.chain(underlying)
                if r["option_type"] == ("call" if kind == "C" else "put")
                and r["expiration"] >= today.isoformat()]
        if not rows:
            return None
        expiries = sorted({r["expiration"] for r in rows})
        chosen = expiries[0]
        for exp in expiries:
            days = (datetime.fromisoformat(exp).date() - today).days
            if days >= 5:
                chosen = exp
                break
        near = [r for r in rows if r["expiration"] == chosen]
        return min(near, key=lambda r: abs(float(r["strike"]) - target_strike))

    # ---------- order plumbing ----------
    def place(self, symbol, side, qty):
        self.state["seq"] += 1
        tag = f"mf1.{COMMIT8}.{self.state['seq']}"
        status, data = self.venue.order(tag, symbol, side, qty)
        order = data.get("order", data) if isinstance(data, dict) else {}
        filled = float(order.get("filled_qty") or 0)
        price = float(order.get("avg_fill_price") or 0)
        self.log({"event": "order", "tag": tag, "symbol": symbol, "side": side,
                  "qty": qty, "http": status, "order_status": order.get("status"),
                  "filled": filled, "price": price})
        self.save()
        return status, order, filled, price

    def open_structure(self, sleeve, legs, meta):
        """legs: list of dicts symbol/side/qty/mult, wing (long) first."""
        done = []
        for leg in legs:
            status, order, filled, price = self.place(
                leg["symbol"], leg["side"], leg["qty"])
            if filled <= 0:
                for back in reversed(done):
                    self.place(back["symbol"],
                               "sell" if back["side"] == "buy" else "buy",
                               back["qty"])
                self.state["blocked_until"][sleeve] = time.time() + 3600
                self.log({"event": "open_failed", "sleeve": sleeve,
                          "symbol": leg["symbol"], "http": status})
                self.save()
                return None
            done.append({**leg, "entry_price": price})
        net_debit = sum((1 if l["side"] == "buy" else -1) * l["entry_price"]
                        * l["qty"] * l["mult"] for l in done)
        structure = {"id": f"{sleeve}-{int(time.time())}", "sleeve": sleeve,
                     "legs": done, "net_debit": net_debit,
                     "opened": datetime.now(timezone.utc).isoformat(), **meta}
        self.state["structures"].append(structure)
        day = datetime.now(NY).strftime("%Y-%m-%d")
        self.state["entries_today"][f"{day}:{sleeve}"] = \
            self.state["entries_today"].get(f"{day}:{sleeve}", 0) + 1
        self.save()
        self.log({"event": "opened", "sleeve": sleeve, "net_debit": net_debit,
                  "legs": [l["symbol"] for l in done]})
        return structure

    def close_structure(self, structure, reason):
        for leg in sorted(structure["legs"],
                          key=lambda l: 0 if l["side"] == "sell" else 1):
            self.place(leg["symbol"],
                       "sell" if leg["side"] == "buy" else "buy", leg["qty"])
        self.state["structures"] = [s for s in self.state["structures"]
                                     if s["id"] != structure["id"]]
        self.state["closed_log"].append(
            {"id": structure["id"], "reason": reason,
             "ts": datetime.now(timezone.utc).isoformat()})
        if reason == "stop":
            day = datetime.now(NY).strftime("%Y-%m-%d")
            self.state["entries_today"][f"{day}:{structure['sleeve']}"] = 9
        self.save()
        self.log({"event": "closed", "sleeve": structure["id"], "reason": reason})

    def structure_pnl(self, structure, marks):
        value = 0.0
        for leg in structure["legs"]:
            mark = marks.get(leg["symbol"])
            if mark is None:
                return None
            sign = 1 if leg["side"] == "buy" else -1
            value += sign * mark * leg["qty"] * leg["mult"]
        return value - structure["net_debit"]

    # ---------- sleeves ----------
    def risk_scale(self, equity, day_index):
        total_ret = equity / 100000.0 - 1.0
        if total_ret >= 0.08:
            return 0.55
        if total_ret <= -0.06 and day_index >= 3:
            return 1.35
        return 1.0

    def us_credit(self, sleeve, symbol, equity, scale, today):
        data = self.feeds.yahoo(symbol)
        spot, closes = data["spot"], data["closes"]
        vix = self.feeds.yahoo("%5EVIX")["spot"] / 100.0
        vol = min(0.45, max(0.10, vix * (1.05 if symbol == "SPY" else 1.3)))
        bullish = mom(closes, 5) >= -0.005
        kind = "P" if bullish else "C"
        years = 4 / 365.0
        short_k = strike_for_delta(spot, years, vol, 0.22, kind)
        wing_k = short_k - 0.02 * spot if kind == "P" else short_k + 0.02 * spot
        short_row = self.pick_us(symbol, kind, short_k, today)
        wing_row = self.pick_us(symbol, kind, wing_k, today)
        if not short_row or not wing_row:
            return
        width = abs(float(short_row["strike"]) - float(wing_row["strike"]))
        credit = abs(bs_price(spot, float(short_row["strike"]), years, vol, kind)
                     - bs_price(spot, float(wing_row["strike"]), years, vol, kind))
        if credit < 0.30 or width <= credit:
            return
        budget = equity * (0.026 if symbol == "SPY" else 0.022) * scale
        contracts = max(1, int(budget // ((width - credit) * 100)))
        legs = [{"symbol": wing_row["symbol"], "side": "buy",
                 "qty": contracts, "mult": 100},
                {"symbol": short_row["symbol"], "side": "sell",
                 "qty": contracts, "mult": 100}]
        self.open_structure(sleeve, legs,
                            {"kind": "credit", "expiry": short_row["expiration"],
                             "credit_est": credit * contracts * 100,
                             "max_loss": (width - credit) * contracts * 100})

    def us_debit(self, sleeve, symbol, equity, scale, today):
        data = self.feeds.yahoo(symbol)
        spot, closes = data["spot"], data["closes"]
        vix = self.feeds.yahoo("%5EVIX")["spot"] / 100.0
        vol = min(0.45, max(0.10, vix * (1.05 if symbol == "SPY" else 1.3)))
        direction = 1 if (mom(closes, 5) + mom(closes, 20)) >= 0 else -1
        kind = "C" if direction > 0 else "P"
        years = 4 / 365.0
        long_row = self.pick_us(symbol, kind, spot, today)
        short_row = self.pick_us(symbol, kind, spot * (1 + 0.025 * direction), today)
        if not long_row or not short_row:
            return
        debit = abs(bs_price(spot, float(long_row["strike"]), years, vol, kind)
                    - bs_price(spot, float(short_row["strike"]), years, vol, kind))
        if debit < 0.40:
            return
        budget = equity * 0.011 * scale
        contracts = max(1, int(budget // (debit * 100)))
        legs = [{"symbol": long_row["symbol"], "side": "buy",
                 "qty": contracts, "mult": 100},
                {"symbol": short_row["symbol"], "side": "sell",
                 "qty": contracts, "mult": 100}]
        self.open_structure(sleeve, legs,
                            {"kind": "debit", "expiry": long_row["expiration"],
                             "premium_est": debit * contracts * 100})

    def deribit_quote(self, currency, predicted_symbol):
        # BTC_USDC-1JAN27-50000-C -> BTC-1JAN27-50000-C on Deribit public book
        name = predicted_symbol.replace("_USDC-", "-")
        row = self.feeds.deribit_book(currency).get(name)
        if not row or row.get("bid_price") is None or row.get("ask_price") is None:
            return None
        spot = float(row["underlying_price"])
        bid, ask = float(row["bid_price"]) * spot, float(row["ask_price"]) * spot
        mid = (bid + ask) / 2.0
        return {"bid": bid, "ask": ask, "mid": mid, "spot": spot,
                "spread_frac": (ask - bid) / mid if mid > 0 else 9.9}

    def crypto_debit(self, sleeve, underlying, currency, equity, scale, today):
        data = self.feeds.yahoo(currency + "-USD")
        spot, closes = data["spot"], data["closes"]
        direction = 1 if (mom(closes, 5) + mom(closes, 20)) >= 0 else -1
        kind = "C" if direction > 0 else "P"
        long_row = self.pick_deribit(underlying, kind, spot, today)
        short_row = self.pick_deribit(underlying, kind,
                                      spot * (1 + 0.035 * direction), today)
        if not long_row or not short_row:
            return
        q_long = self.deribit_quote(currency, long_row["symbol"])
        q_short = self.deribit_quote(currency, short_row["symbol"])
        if not q_long or not q_short:
            return
        if q_long["spread_frac"] > 0.095 or q_short["spread_frac"] > 0.095:
            self.log({"event": "spread_gate_skip", "sleeve": sleeve})
            return
        debit = q_long["ask"] - q_short["bid"]
        if debit <= 0:
            return
        step = 0.01 if currency == "BTC" else 0.1
        budget = equity * (0.009 if currency == "BTC" else 0.007) * scale
        qty = max(step, math.floor(budget / debit / step) * step)
        qty = min(qty, math.floor(0.18 * equity / spot / step) * step)
        qty = round(qty, 2 if currency == "BTC" else 1)
        legs = [{"symbol": long_row["symbol"], "side": "buy", "qty": qty, "mult": 1},
                {"symbol": short_row["symbol"], "side": "sell", "qty": qty, "mult": 1}]
        self.open_structure(sleeve, legs,
                            {"kind": "debit", "expiry": long_row["expiration"],
                             "premium_est": debit * qty})

    def crypto_credit(self, sleeve, equity, scale, today):
        # ETH put wings quote tight enough for the spread gate; BTC wings do not
        data = self.feeds.yahoo("ETH-USD")
        spot = data["spot"]
        if mom(data["closes"], 5) < -0.02:
            return
        short_row = self.pick_deribit("ETH-USD", "P", spot * 0.967, today)
        wing_row = self.pick_deribit("ETH-USD", "P", spot * 0.935, today)
        if not short_row or not wing_row:
            return
        q_short = self.deribit_quote("ETH", short_row["symbol"])
        q_wing = self.deribit_quote("ETH", wing_row["symbol"])
        if not q_short or not q_wing:
            return
        if q_short["spread_frac"] > 0.095 or q_wing["spread_frac"] > 0.095:
            self.log({"event": "spread_gate_skip", "sleeve": sleeve})
            return
        credit = q_short["bid"] - q_wing["ask"]
        width = float(short_row["strike"]) - float(wing_row["strike"])
        if credit <= 0 or width <= credit:
            return
        budget = equity * 0.018 * scale
        qty = max(0.1, math.floor(budget / (width - credit) / 0.1) * 0.1)
        qty = min(qty, math.floor(0.18 * equity / spot / 0.1) * 0.1)
        qty = round(qty, 1)
        qty = round(qty, 2)
        legs = [{"symbol": wing_row["symbol"], "side": "buy", "qty": qty, "mult": 1},
                {"symbol": short_row["symbol"], "side": "sell", "qty": qty, "mult": 1}]
        self.open_structure(sleeve, legs,
                            {"kind": "credit", "expiry": short_row["expiration"],
                             "credit_est": credit * qty,
                             "max_loss": (width - credit) * qty})

    # ---------- main tick ----------
    def tick(self):
        now_utc = datetime.now(timezone.utc)
        now_ny = now_utc.astimezone(NY)
        today = now_ny.date()
        day_key = today.isoformat()
        account = self.venue.account()
        equity = float(account["equity"])
        positions = self.venue.positions()
        marks = {}
        for pos in positions:
            if pos.get("mark_price") is not None:
                marks[pos["symbol"]] = float(pos["mark_price"])
        if day_key not in self.state["day_open"]:
            self.state["day_open"][day_key] = equity
            self.save()
        day_open = self.state["day_open"][day_key]
        day_ret = equity / day_open - 1.0
        session = day_key in SESSION_DAYS
        ny_minutes = now_ny.hour * 60 + now_ny.minute
        us_open = session and 9 * 60 + 45 <= ny_minutes <= 15 * 60 + 30
        final_flatten = now_utc >= DEADLINE - timedelta(minutes=75)
        day_index = sorted(SESSION_DAYS).index(day_key) if session else 0
        scale = self.risk_scale(equity, day_index)

        # exits first
        for structure in list(self.state["structures"]):
            pnl = self.structure_pnl(structure, marks)
            expiry_today = structure.get("expiry") == day_key
            if final_flatten:
                self.close_structure(structure, "final_flatten")
                continue
            if expiry_today and session and ny_minutes >= 15 * 60 + 20:
                self.close_structure(structure, "expiry_close")
                continue
            if day_ret <= -0.022:
                self.close_structure(structure, "day_brake")
                continue
            if pnl is None:
                continue
            if structure["kind"] == "credit":
                credit = abs(structure["net_debit"])
                if pnl >= 0.55 * credit:
                    self.close_structure(structure, "take_profit")
                elif pnl <= -1.6 * credit:
                    self.close_structure(structure, "stop")
            else:
                premium = abs(structure["net_debit"])
                if pnl >= 0.85 * premium:
                    self.close_structure(structure, "take_profit")
                elif pnl <= -0.52 * premium:
                    self.close_structure(structure, "stop")
                elif day_ret >= 0.03:
                    self.close_structure(structure, "profit_lock")

        halted = day_ret <= -0.022 or final_flatten
        if halted:
            self.state["halted_day"] = day_key
            self.save()
        entries = []
        if not halted and self.state.get("halted_day") != day_key:
            sleeves = []
            if us_open:
                sleeves += [("spy_credit", lambda: self.us_credit(
                                "spy_credit", "SPY", equity, scale, today)),
                            ("qqq_credit", lambda: self.us_credit(
                                "qqq_credit", "QQQ", equity, scale, today)),
                            ("spy_debit", lambda: self.us_debit(
                                "spy_debit", "SPY", equity, scale, today)),
                            ("qqq_debit", lambda: self.us_debit(
                                "qqq_debit", "QQQ", equity, scale, today))]
            if now_utc < DEADLINE - timedelta(hours=3):
                sleeves += [("btc_debit", lambda: self.crypto_debit(
                                "btc_debit", "BTC-USD", "BTC", equity, scale, today)),
                            ("eth_debit", lambda: self.crypto_debit(
                                "eth_debit", "ETH-USD", "ETH", equity, scale, today)),
                            ("eth_credit", lambda: self.crypto_credit(
                                "eth_credit", equity, scale, today))]
            open_sleeves = {s["sleeve"] for s in self.state["structures"]}
            for name, fn in sleeves:
                if name in open_sleeves:
                    continue
                if self.state["entries_today"].get(f"{day_key}:{name}", 0) >= 2:
                    continue
                if self.state["blocked_until"].get(name, 0) > time.time():
                    continue
                try:
                    fn()
                    entries.append(name)
                except Exception as exc:
                    self.log({"event": "sleeve_error", "sleeve": name,
                              "error": repr(exc)[:300]})
        self.log({"event": "tick", "equity": equity, "day_ret": round(day_ret, 5),
                  "structures": len(self.state["structures"]),
                  "positions": len(positions), "seq": self.state["seq"],
                  "us_open": us_open, "scale": scale, "entries": entries})
        self.save()
        return equity


def main():
    key = os.environ["PREDICTED_API_KEY"]
    desk = Desk(key)
    while datetime.now(timezone.utc) < DEADLINE + timedelta(minutes=30):
        try:
            desk.tick()
        except Exception as exc:
            desk.log({"event": "tick_error", "error": repr(exc)[:400]})
        time.sleep(TICK_SEC)


if __name__ == "__main__":
    main()
