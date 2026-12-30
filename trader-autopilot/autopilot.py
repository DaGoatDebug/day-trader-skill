#!/usr/bin/env python3
"""Places orders by itself on an Alpaca PAPER account. Standard library only.

This replaces trader-broker. There is no chat approval step: an order that
trader-risk passed is sent. The limits in trader/config.json are what decide.

    python3 autopilot.py run              # place every order trader-risk passed
    python3 autopilot.py run --dry-run    # show what would be sent, send nothing
    python3 autopilot.py sync             # copy cash and positions from Alpaca
    python3 autopilot.py flatten          # close what this tool bought, nothing else
    python3 autopilot.py flatten --symbol TSLA   # cancel its orders, close it
    python3 autopilot.py flatten --all    # close the whole account
    python3 autopilot.py status           # account, positions, open orders
    python3 autopilot.py log              # today's records

An entry is sent only when all of these hold:
  - trader-risk passed this exact order (fingerprint) in the last 10 minutes
  - the market is open, by Alpaca's clock
  - today's loss on the account is inside max_daily_loss_usd
  - it was not already sent today
  - there is no trader/HALT file (create one to stop new entries)
Getting out is never blocked by HALT or by the daily loss.

Keys come from APCA_API_KEY_ID and APCA_API_SECRET_KEY. The address is
Alpaca's paper address and is not configurable here.
"""

import argparse
import datetime
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://paper-api.alpaca.markets"
MAX_CHECK_AGE = 600   # seconds a trader-risk PASS stays usable
ID_PREFIX = "autopilot-"
OWN_DAYS = 7          # how far back flatten looks for this tool's own orders
ALPACA_FIELDS = ("symbol", "side", "qty", "notional", "type", "time_in_force", "limit_price",
                 "stop_price", "trail_price", "trail_percent", "extended_hours", "client_order_id",
                 "order_class", "take_profit_limit_price", "stop_loss_stop_price",
                 "stop_loss_limit_price", "advanced_instructions")


class AutopilotError(Exception):
    pass


class ApiError(AutopilotError):
    def __init__(self, status, text):
        super().__init__("Alpaca answered HTTP %s: %s" % (status, text[:300]))
        self.status = status


# ---------------------------------------------------------------- files

def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except ValueError as e:
        raise AutopilotError("%s is not valid JSON: %s" % (path, e))


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def fingerprint(order):
    """Same function in trader-risk/check.py: the exact order that was checked."""
    core = {k: order[k] for k in ALPACA_FIELDS if k in order and order[k] is not None}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- Alpaca

def api(method, path, body=None):
    key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        raise AutopilotError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY (paper keys) in the environment")
    req = urllib.request.Request(BASE + path, method=method,
                                 data=None if body is None else json.dumps(body).encode("utf-8"),
                                 headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            text = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, e.read().decode("utf-8", "replace"))
    except urllib.error.URLError as e:
        raise AutopilotError("could not reach %s: %s" % (BASE, e.reason))
    return json.loads(text) if text.strip() else None


def payload(order, today):
    """The order in the shape of Alpaca's POST /v2/orders."""
    out = {k: str(order[k]) for k in ("symbol", "side", "qty", "notional", "type", "time_in_force", "limit_price",
                                      "stop_price", "trail_price", "trail_percent") if order.get(k) is not None}
    if order.get("extended_hours"):
        out["extended_hours"] = True
    tp, sl = order.get("take_profit_limit_price"), order.get("stop_loss_stop_price")
    if tp is not None or sl is not None:
        out["order_class"] = order.get("order_class") or "bracket"
        if tp is not None:
            out["take_profit"] = {"limit_price": str(tp)}
        if sl is not None:
            out["stop_loss"] = {"stop_price": str(sl)}
            if order.get("stop_loss_limit_price") is not None:
                out["stop_loss"]["limit_price"] = str(order["stop_loss_limit_price"])
    # the same order on the same day always has the same id, so a retry cannot send it twice
    out["client_order_id"] = "%s%s-%s" % (ID_PREFIX, today, fingerprint(order))
    return out


# ---------------------------------------------------------------- the gate

def verdicts(risk, today, now):
    """fingerprint -> trader-risk result, only if the check is fresh."""
    if not risk:
        raise AutopilotError("trader-risk has not checked these orders: run check.py first")
    try:
        at = datetime.datetime.strptime(risk.get("checked_at", ""), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise AutopilotError("the risk file has no checked_at time: run check.py again")
    age = (now - at).total_seconds()
    if risk.get("date") != today or age > MAX_CHECK_AGE or age < -60:
        raise AutopilotError("the risk check is not from the last %d minutes: run check.py again"
                             % (MAX_CHECK_AGE // 60))
    return {r["fingerprint"]: r for r in risk.get("results", [])}


def loss_today(acct):
    return float(acct["last_equity"]) - float(acct["equity"])


def refusal(order, verdict, cfg, acct, is_open, sent, halted):
    """Why this order must not be sent, or None."""
    if verdict is None:
        return "this exact order was not in the last risk check"
    if verdict["verdict"] != "PASS":
        return "blocked by trader-risk: " + "; ".join(verdict["reasons"])
    if fingerprint(order) in sent:
        return "already sent today"
    if verdict.get("kind") == "exit":
        return None
    if halted:
        return "trader/HALT exists: no new entries"
    if not is_open:
        return "the market is closed"
    limit = cfg.get("max_daily_loss_usd")
    if limit is None:
        return "max_daily_loss_usd is not set in the config"
    if loss_today(acct) >= float(limit):
        return "the account is down $%.2f today, at or over the $%.2f daily limit" % (loss_today(acct), float(limit))
    return None


# ---------------------------------------------------------------- commands

def record(path, rec):
    state = read_json(path, {"orders": []})
    state.setdefault("orders", []).append(rec)
    write_json(path, state)


def stamp(clock):
    return clock["timestamp"][:19]


def cmd_run(a):
    cfg = read_json(a.config, {})
    if cfg.get("paper", True) is not True:
        raise AutopilotError("\"paper\" is not true in %s. This tool only trades the paper account." % a.config)
    doc = read_json(a.orders)
    orders = (doc.get("orders") if isinstance(doc, dict) else doc) or []
    if not orders:
        raise AutopilotError("no orders in %s" % a.orders)
    clock, acct = api("GET", "/v2/clock"), api("GET", "/v2/account")
    if acct.get("trading_blocked"):
        raise AutopilotError("Alpaca has blocked trading on this account")
    today = clock["timestamp"][:10]   # Alpaca's clock is New York time
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    checked = verdicts(read_json(a.risk), today, now)
    state = read_json(a.state, {"orders": []})
    sent = {r.get("fingerprint") for r in state.get("orders", [])
            if r.get("status") == "placed" and r.get("date") == today}
    failed = 0
    for i, order in enumerate(orders, 1):
        fp = fingerprint(order)
        v = checked.get(fp)
        why = refusal(order, v, cfg, acct, clock["is_open"], sent, os.path.exists(a.halt))
        name = "%s %s %s" % (order.get("side"), order.get("qty") or order.get("notional"), order.get("symbol"))
        if why:
            print("SKIP  #%d %s: %s" % (i, name, why))
            failed += 1
            continue
        body = payload(order, today)
        if a.dry_run:
            print("WOULD SEND #%d %s" % (i, json.dumps(body)))
            continue
        try:
            got = api("POST", "/v2/orders", body)
        except ApiError as e:
            print("FAIL  #%d %s: %s" % (i, name, e))
            failed += 1
            continue
        sent.add(fp)
        record(a.state, {"at": stamp(clock), "date": today, "index": i, "fingerprint": fp, "status": "placed",
                         "symbol": v["symbol"], "side": v["side"], "qty": order.get("qty"), "kind": v.get("kind"),
                         "max_loss": v.get("max_loss"), "stop": v.get("stop"), "why": order.get("why"),
                         "broker_order_id": got["id"], "plain": name})
        print("SENT  #%d %s (paper), order id %s, status %s" % (i, name, got["id"], got["status"]))
    return 1 if failed else 0


def sync(a):
    acct, pos = api("GET", "/v2/account"), api("GET", "/v2/positions")
    write_json(a.portfolio, {"cash": float(acct["cash"]), "source": "alpaca paper", "positions": [
        {"ticker": p["symbol"], "shares": float(p["qty"]),
         "lots": [{"id": p["symbol"] + "-1", "shares": float(p["qty"]), "cost": float(p["cost_basis"])}]}
        for p in pos]})
    return acct, pos


def cmd_sync(a):
    acct, pos = sync(a)
    print("Cash $%s, %d open position(s), today %+.2f. Wrote %s."
          % (acct["cash"], len(pos), -loss_today(acct), a.portfolio))
    return 0


def own_symbols(today):
    """Symbols this tool sent an order for in the last OWN_DAYS days. Read from
    Alpaca's order ids, not the local log, so a lost log hides nothing."""
    after = datetime.date.fromisoformat(today) - datetime.timedelta(days=OWN_DAYS)
    out, until = set(), ""
    while True:
        got = api("GET", "/v2/orders?status=all&nested=false&direction=desc&limit=500&after=%sT00:00:00Z%s"
                  % (after, until))
        out |= {o["symbol"] for o in got if str(o.get("client_order_id") or "").startswith(ID_PREFIX)}
        if len(got) < 500:
            return out
        until = "&until=" + urllib.parse.quote(got[-1]["submitted_at"], safe="")


def cmd_flatten(a):
    clock = api("GET", "/v2/clock")
    want = None if a.all else {a.symbol.upper()} if a.symbol else own_symbols(clock["timestamp"][:10])
    held = api("GET", "/v2/positions")
    pos = [p for p in held if want is None or p["symbol"] in want]
    orders = [o for o in api("GET", "/v2/orders?status=open&nested=false&limit=500")
              if want is None or o["symbol"] in want]
    if not a.all and not a.symbol:
        for p in held:
            if p not in pos:
                print("LEFT ALONE %s %s: not bought by this tool (--symbol %s closes it)"
                      % (p["qty"], p["symbol"], p["symbol"]))
    for o in orders:   # a bracket's open legs hold the shares, so they go first
        try:
            api("DELETE", "/v2/orders/" + o["id"])
        except ApiError as e:
            if e.status not in (404, 422):   # already gone
                raise
    left = 0
    for p in pos:
        sym = p["symbol"]
        for n in range(6):
            try:
                got = api("DELETE", "/v2/positions/" + urllib.parse.quote(sym, safe=""))
                break
            except ApiError as e:
                if e.status == 404:      # its stop or target filled in the meantime
                    got = None
                    break
                if e.status != 403 or n == 5:   # 403: the cancel has not released the shares yet
                    raise
                time.sleep(a.wait)
        if got is None:
            continue
        left += 1
        record(a.state, {"at": stamp(clock), "date": clock["timestamp"][:10], "status": "placed", "symbol": sym,
                         "side": got["side"], "qty": p["qty"], "kind": "exit", "broker_order_id": got["id"],
                         "plain": "flatten %s %s" % (p["qty"], sym)})
        print("CLOSING %s %s (paper), order id %s" % (p["qty"], sym, got["id"]))
    print("Canceled %d open order(s), sent %d closing order(s). Run status to confirm they filled." % (len(orders), left))
    if left and not clock["is_open"]:
        print("The market is closed: a closing order waits for the next open.")
    return 0


def cmd_status(a):
    acct, pos = sync(a)
    print("PAPER equity $%s, cash $%s, today %+.2f%s" % (acct["equity"], acct["cash"], -loss_today(acct),
                                                        ", HALTED" if os.path.exists(a.halt) else ""))
    for p in pos:
        print("  %s %s, average %s, now %s, open P/L %s"
              % (p["qty"], p["symbol"], p["avg_entry_price"], p["current_price"], p["unrealized_pl"]))
    for o in api("GET", "/v2/orders?status=open&nested=false&limit=500"):
        print("  open order: %s %s %s %s %s" % (o["side"], o["qty"], o["symbol"], o["type"], o["status"]))
    return 0


def cmd_log(a):
    for r in read_json(a.state, {"orders": []}).get("orders", []):
        if a.all or r.get("date") == api("GET", "/v2/clock")["timestamp"][:10]:
            print("%s %s %s %s" % (r.get("at"), r.get("status"), r.get("plain"), r.get("broker_order_id", "")))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Places risk-checked orders on an Alpaca paper account by itself.")
    ap.add_argument("--orders", default="trader/orders.json")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--risk", default="trader/state/risk.json")
    ap.add_argument("--state", default="trader/state/broker.json")
    ap.add_argument("--portfolio", default="trader/portfolio.json")
    ap.add_argument("--halt", default="trader/HALT")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("run")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_run)
    sub.add_parser("sync").set_defaults(fn=cmd_sync)
    p = sub.add_parser("flatten")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--symbol", help="close only this one, whoever opened it")
    g.add_argument("--all", action="store_true", help="close every position in the account")
    p.add_argument("--wait", type=float, default=1.0, help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_flatten)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    p = sub.add_parser("log")
    p.add_argument("--all", action="store_true")
    p.set_defaults(fn=cmd_log)
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return a.fn(a)
    except AutopilotError as e:
        print("autopilot.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
