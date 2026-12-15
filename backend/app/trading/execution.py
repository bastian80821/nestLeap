"""
Weekly broker execution. Each step is idempotent and safe to re-run from cron.

    propose    after the Sunday batch: strategy decides, safeguards check, orders recorded
    approve    (manual mode) you approve or reject the week's orders
    submit     on a US trading day during market hours: sells first, then buys, as limit orders
    sync       poll fills; at end of day cancel anything unfilled
    reconcile  daily: broker positions, executions and cash must match the records

Money model (see config.py): deposits go into a POOL (e.g. EUR). Each week the strategy
may draw at most `trading_weekly_new_money` from it; unused allowance stays in the pool.
Sale proceeds go to a separate PROCEEDS bucket (USD) that the strategy re-buys with or
holds. Buys spend proceeds first, then draw from the pool. Other cash in the account is
never used. The broker's account is the source of truth for holdings.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..analysis.strategy import V2_LIVE, Position, coverage, decide, update_states
from ..config import settings
from ..models import StockAnalysis
from .broker import Broker, fx_rate
from .models import TradingEvent, TradingLedger, TradingOrder, TradingRun, TradingSetting
from .notify import notify

logger = logging.getLogger(__name__)

MAX_ANALYSIS_AGE_DAYS = 3  # propose only from a fresh batch
MAX_SUBMIT_AGE_DAYS = 6  # approved orders expire if not submitted within this
OPEN_STATUSES = ("submitted", "partially_filled")
TERMINAL_STATUSES = ("filled", "cancelled", "failed")
FEE_RESERVE_USD = 2.0  # per buy order, kept back for the commission


def strategy_config():
    return V2_LIVE.with_(top_n=settings.trading_max_buys_per_week, whole_shares=not settings.trading_fractional)


# ── events (hash-chained) ────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def event_hash(prev: str | None, level: str, kind: str, message: str, details, created_at: datetime) -> str:
    payload = json.dumps([prev, level, kind, message, details, created_at.isoformat()], sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def chain_head(db: Session) -> str | None:
    last = db.query(TradingEvent).order_by(TradingEvent.id.desc()).first()
    return last.hash if last else None


def event(db: Session, kind: str, message: str, level: str = "info", details: dict | None = None,
          push: bool = False):
    created = _now()
    prev = chain_head(db)
    db.add(TradingEvent(level=level, kind=kind, message=message, details=details, created_at=created,
                        prev_hash=prev, hash=event_hash(prev, level, kind, message, details, created)))
    db.commit()
    if push or level == "error":
        notify(kind.replace("_", " "), message, level, kind=kind, details=details, mode=mode())
    else:
        getattr(logger, "warning" if level == "warning" else "info")(f"[{kind}] {message}")


def order_event(db: Session, o: TradingOrder, note: str = ""):
    """Every order state change is chained, so the audit can rebuild order history."""
    event(db, "order", f"#{o.id} {o.side} {o.ticker}: {o.status}{(' — ' + note) if note else ''}", details={
        "order_id": o.id, "run_id": o.run_id, "ticker": o.ticker, "side": o.side, "status": o.status,
        "quantity": o.quantity, "est_value": round(o.est_value, 4), "limit_price": o.limit_price,
        "filled_qty": o.filled_qty, "avg_fill_price": o.avg_fill_price, "commission": o.commission,
        "broker_order_id": o.broker_order_id, "block_reason": o.block_reason,
    })


# ── settings ─────────────────────────────────────────────────────────────────

def get_setting(db: Session, key: str, default: str | None = None) -> str | None:
    row = db.get(TradingSetting, key)
    return row.value if row else default


def set_setting(db: Session, key: str, value: str):
    row = db.get(TradingSetting, key)
    if row:
        row.value = value
    else:
        db.add(TradingSetting(key=key, value=value))
    db.commit()


def kill_switch(db: Session) -> tuple[bool, str | None]:
    raw = get_setting(db, "kill_switch")
    if not raw:
        return False, None
    data = json.loads(raw)
    return bool(data.get("on")), data.get("reason")


def set_kill_switch(db: Session, on: bool, reason: str):
    set_setting(db, "kill_switch", json.dumps({"on": on, "reason": reason, "at": _now().isoformat()}))
    event(db, "kill_switch", f"Kill switch {'ON' if on else 'off'}: {reason}",
          level="error" if on else "info", push=True)


def mode() -> str:
    return settings.trading_mode


def universe() -> set[str]:
    from ..analysis.batch import _get_full_ticker_list

    return set(_get_full_ticker_list())


# ── ledger ───────────────────────────────────────────────────────────────────

def _bucket_sum(db: Session, bucket: str, **filters) -> float:
    q = db.query(func.coalesce(func.sum(TradingLedger.amount), 0.0)).filter_by(mode=mode(), bucket=bucket, **filters)
    return float(q.scalar())


def pool_balance(db: Session) -> float:
    return _bucket_sum(db, "pool")


def proceeds_balance(db: Session) -> float:
    return _bucket_sum(db, "proceeds")


def drawn_for_run(db: Session, run_id: int) -> float:
    """New money (pool currency) drawn by this run's buys."""
    return -_bucket_sum(db, "pool", kind="draw", run_id=run_id)


def record_deposit(db: Session, amount: float, broker: Broker | None = None, note: str = "") -> float:
    cur = settings.trading_currency
    kind = "deposit" if amount > 0 else "withdrawal"
    db.add(TradingLedger(mode=mode(), bucket="pool", currency=cur, kind=kind, amount=amount, note=note))
    db.commit()
    if broker is not None and broker.name == "sim":  # money doesn't arrive by itself in a simulation
        broker.deposit(amount, cur)
    event(db, kind, f"{kind.title()} of {cur} {abs(amount):,.2f} recorded; pool now {cur} {pool_balance(db):,.2f}",
          push=True)
    return pool_balance(db)


def _fx_or_fail(db: Session, step: str) -> float | None:
    rate = fx_rate(settings.trading_currency)
    if not rate:
        event(db, f"{step}_skipped", f"No {settings.trading_currency}/USD rate available", level="warning", push=True)
    return rate


# ── guards & calendar ────────────────────────────────────────────────────────

def _guard(db: Session, broker: Broker | None, step: str) -> bool:
    """broker=None: checks that don't need the broker (mode, kill switch) only."""
    if mode() not in ("paper", "live"):
        logger.info(f"{step}: trading mode is {mode()!r}, nothing to do")
        return False
    on, reason = kill_switch(db)
    if on:
        event(db, f"{step}_halted", f"Kill switch is on ({reason}); {step} skipped", level="warning")
        return False
    if broker is None:
        return True
    acct = broker.account_id()
    if broker.name == "ibkr":  # IBKR paper accounts start with "DU". Never let the modes cross.
        is_paper = acct.upper().startswith("DU")
        if mode() == "paper" and not is_paper:
            set_kill_switch(db, True, f"TRADING_MODE=paper but gateway is logged into non-paper account {acct}")
            return False
        if mode() == "live" and is_paper:
            set_kill_switch(db, True, f"TRADING_MODE=live but gateway is logged into paper account {acct}")
            return False
    elif mode() == "live":
        set_kill_switch(db, True, f"TRADING_MODE=live requires TRADING_BROKER=ibkr (got {broker.name})")
        return False
    return True


def market_open(now_utc: datetime | None = None, minutes_before_close: int = 30) -> bool:
    import exchange_calendars as xc
    import pandas as pd

    cal = xc.get_calendar("XNYS")
    ts = pd.Timestamp(now_utc or datetime.now(timezone.utc))
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    if not cal.is_open_on_minute(ts):
        return False
    return ts <= cal.session_close(cal.minute_to_session(ts)) - pd.Timedelta(minutes=minutes_before_close)


# ── propose ──────────────────────────────────────────────────────────────────

def strategy_states(db: Session, max_analysis_id: int | None = None):
    """Signal state as of an analysis id (the audit replays with the id stored on the run)."""
    from ..analysis.portfolio import _signal_rounds

    rounds = _signal_rounds(db, max_analysis_id=max_analysis_id)
    cfg = strategy_config()
    states: dict = {}
    for idx, (_, sigs) in enumerate(rounds):
        update_states(states, sigs, idx, cfg)
    return rounds, states


def recorded_holdings(db: Session, allowed: set[str]) -> dict[str, Position]:
    """Holdings from NestLeap's own records: the baseline plus every fill since (the same
    numbers reconcile checks against the broker). Cost basis: fills plus fees, reduced
    proportionally on sells; baseline shares use the average cost IBKR reported at the last
    reconcile."""
    snap = json.loads(get_setting(db, f"account_snapshot_{mode()}", "{}")).get("positions", {})
    out: dict[str, list[float]] = {}
    for t, q in json.loads(get_setting(db, f"position_baseline_{mode()}", "{}")).items():
        if abs(float(q)) > 1e-9:
            out[t] = [float(q), float(q) * float((snap.get(t) or [0, 0])[1])]
    rows = (db.query(TradingOrder).join(TradingRun, TradingRun.id == TradingOrder.run_id)
            .filter(TradingRun.mode == mode(), TradingOrder.filled_qty > 0).order_by(TradingOrder.id).all())
    for o in rows:
        shares, cost = out.get(o.ticker, [0.0, 0.0])
        if o.side == "buy":
            out[o.ticker] = [shares + o.filled_qty, cost + o.filled_qty * (o.avg_fill_price or 0.0) + (o.commission or 0.0)]
        else:
            left = shares - o.filled_qty
            out[o.ticker] = [left, cost * left / shares if shares > 1e-9 else 0.0]
    return {t: Position(q, c) for t, (q, c) in out.items() if q > 1e-6 and t in allowed}


def propose(db: Session, broker: Broker, today: date | None = None) -> TradingRun | None:
    # IBKR is logged out between trading sessions, so the proposal works from NestLeap's own
    # records (checked against IBKR at the end of every session). The account itself is checked
    # again when the orders go out: positions, prices and cash.
    from_records = broker.name == "ibkr"
    if not _guard(db, None if from_records else broker, "propose"):
        return None
    from ..analysis.portfolio import _spy_market_state

    today = today or _now().date()
    max_id = db.query(func.max(StockAnalysis.id)).scalar()
    rounds, states = strategy_states(db, max_id)
    if not rounds:
        return None
    round_date, signals = rounds[-1]
    if (today - round_date).days > MAX_ANALYSIS_AGE_DAYS:
        event(db, "propose_skipped", f"Latest analyses are from {round_date}, older than "
              f"{MAX_ANALYSIS_AGE_DAYS} days; not trading on stale data", level="warning", push=True)
        return None
    existing = db.query(TradingRun).filter_by(mode=mode(), round_date=round_date).first()
    if existing:
        return existing  # idempotent: one decision per batch

    fx = _fx_or_fail(db, "propose")
    if fx is None:
        return None
    cfg = strategy_config()
    cur = settings.trading_currency
    cov = coverage(signals)
    market = _spy_market_state()

    pool, proceeds = pool_balance(db), proceeds_balance(db)
    allowance = max(0.0, min(settings.trading_weekly_new_money, pool))
    budget = max(0.0, proceeds) + allowance * fx
    allowed = universe()
    if from_records:
        cash = budget  # submit caps buys by the account's actual cash
        holdings = recorded_holdings(db, allowed)
        held = {t: p.shares for t, p in holdings.items()}
    else:
        balances = broker.cash_balances()
        broker_cash_usd = sum(v * (1.0 if c == "USD" else (fx if c == cur else 0.0)) for c, v in balances.items())
        cash = max(0.0, min(budget, broker_cash_usd))
        positions = broker.positions()
        holdings = {t: Position(p.shares, p.shares * p.avg_cost) for t, p in positions.items() if t in allowed}
        held = {t: p.shares for t, p in positions.items()}
    holdings_value = sum(p.shares * (states[t].last_price or 0) for t, p in holdings.items() if t in states)
    idx = len(rounds) - 1
    orders = decide(cfg, holdings, cash, states, idx, cov, market)

    inputs = {
        "max_analysis_id": max_id, "round_index": idx, "coverage": cov, "cash_usd": cash,
        "holdings": {t: [p.shares, p.cost_basis] for t, p in holdings.items()},
        "market": {"spy_price": market.spy_price, "spy_sma200": market.spy_sma200},
        "config": {k: (v if v not in (float("inf"),) else "inf") for k, v in asdict(cfg).items()},
        "fx_rate": fx, "pool": pool, "proceeds": proceeds, "allowance": allowance,
        "holdings_source": "records" if from_records else "broker",
    }
    run = TradingRun(mode=mode(), broker=broker.name, round_date=round_date, status="no_trades",
                     coverage=cov, risk_off=int(market.risk_off), fx_rate=fx, pool_before=pool,
                     allowance=allowance, proceeds_before=proceeds, budget_usd=budget,
                     holdings_value=holdings_value, inputs=inputs)
    if cov < cfg.min_coverage:
        run.status, run.note = "skipped", f"only {cov:.0%} of analyses usable (min {cfg.min_coverage:.0%})"
    db.add(run)
    db.flush()

    latest_ids = dict(db.query(StockAnalysis.ticker, func.max(StockAnalysis.id))
                      .filter(StockAnalysis.id <= max_id).group_by(StockAnalysis.ticker).all())
    auto = settings.trading_approval == "auto"
    buys_total = 0.0
    created = []
    for o in orders:
        value, qty, reason, block = o.total, o.shares, o.reason, None
        if o.ticker not in allowed:
            block = "not in the analysed universe"
        elif o.action == "buy":
            room = min(settings.trading_max_order_value, settings.trading_max_weekly_buys - buys_total)
            if value > room:
                value, reason = room, f"{reason} [clipped to ${room:.0f} by safety cap]"
                qty = value / o.price
            if value < cfg.min_trade_value:
                block = "weekly buy cap reached"
            else:
                buys_total += value
        elif o.action == "sell":
            if qty > held.get(o.ticker, 0.0) + 1e-6:
                block = "sell exceeds position"
        row = TradingOrder(
            run_id=run.id, ticker=o.ticker, side=o.action, quantity=qty, strategy_quantity=o.shares,
            est_price=o.price, est_value=value, reason=reason[:250], analysis_id=latest_ids.get(o.ticker),
            status="blocked" if block else ("approved" if auto else "proposed"),
            block_reason=block, approved_at=_now() if auto and not block else None,
        )
        db.add(row)
        created.append(row)
    db.flush()
    if run.status != "skipped" and any(r.status in ("proposed", "approved") for r in created):
        run.status = "approved" if auto else "awaiting_approval"
    db.commit()
    for r in created:
        order_event(db, r, "proposed by strategy")

    lines = [f"{r.side.upper()} {r.ticker} ${r.est_value:,.0f} — {r.status}"
             + (f" ({r.block_reason})" if r.block_reason else "") for r in created]
    head = (f"[{mode()}] week of {round_date}: {len(lines)} orders. Budget ${budget:,.0f} = proceeds "
            f"${proceeds:,.0f} + new money {cur} {allowance:,.0f}{', RISK-OFF (holding cash)' if market.risk_off else ''}. "
            f"Status: {run.status}.")
    action = (f"\nApprove in the admin page or: trading.sh approve {run.id}"
              if run.status == "awaiting_approval" else "")
    event(db, "proposed", head + ("\n" + "\n".join(lines) if lines else "") + action,
          details={"run_id": run.id}, push=True)

    weeks_left = (pool - allowance) / settings.trading_weekly_new_money if settings.trading_weekly_new_money else 99
    if weeks_left < 2:
        event(db, "pool_low", f"Pool has {cur} {pool - allowance:,.0f} left after this week (about "
              f"{max(weeks_left, 0):.1f} weeks of new money). Deposit more and record it with "
              f"`trading.sh deposit <amount>`; until then only sale proceeds are reinvested.",
              level="warning", push=True)
    return run


# ── approval ─────────────────────────────────────────────────────────────────

def decide_run(db: Session, run_id: int, approve: bool, who: str = "admin") -> TradingRun:
    run = db.get(TradingRun, run_id)
    if run is None or run.mode != mode():
        raise ValueError(f"No {mode()} run {run_id}")
    if run.status != "awaiting_approval":
        raise ValueError(f"Run {run_id} is {run.status}, not awaiting approval")
    now = _now()
    changed = []
    for o in db.query(TradingOrder).filter_by(run_id=run_id, status="proposed"):
        o.status = "approved" if approve else "rejected"
        o.approved_at = now
        changed.append(o)
    run.status = "approved" if approve else "rejected"
    run.decided_at = now
    db.commit()
    for o in changed:
        order_event(db, o, f"by {who}")
    msg = f"Run {run_id} {run.status} by {who}"
    if approve and settings.trading_broker == "ibkr":
        msg += f". IBKR login {login_text(next_submit_login(now))}: approve the IBKR Mobile push then"
    event(db, "approved" if approve else "rejected", msg, details={"run_id": run_id, "by": who}, push=True)
    return run


# ── submit ───────────────────────────────────────────────────────────────────

def approved_run(db: Session, now: datetime | None = None) -> TradingRun | None:
    """The approved run waiting to go out; expires it (and returns None) once it's too old."""
    now = now or _now()
    run = (db.query(TradingRun).filter_by(mode=mode(), status="approved")
           .order_by(TradingRun.id.desc()).first())
    if run is None or (now.date() - run.round_date).days <= MAX_SUBMIT_AGE_DAYS:
        return run
    for o in db.query(TradingOrder).filter_by(run_id=run.id, status="approved"):
        o.status = "expired"
        order_event(db, o)
    run.status = "expired"
    db.commit()
    event(db, "expired", f"Run {run.id} expired before it could be submitted", level="warning",
          details={"run_id": run.id}, push=True)
    return None


def submit(db: Session, broker: Broker, now_utc: datetime | None = None) -> int:
    now = now_utc or _now()
    if approved_run(db, now) is None:
        return 0
    if not _guard(db, broker, "submit"):
        return 0
    run = approved_run(db, now)
    if run is None:
        return 0
    if not market_open(now):
        logger.info("submit: US market not open (or closing within 30 min); will retry")
        return 0
    fx = _fx_or_fail(db, "submit")
    if fx is None:
        return 0

    tol, off = settings.trading_price_tolerance, settings.trading_limit_offset
    cfg = strategy_config()
    orders = db.query(TradingOrder).filter_by(run_id=run.id, status="approved").all()
    held = broker.positions()
    placed = 0

    def check_price(o) -> float | None:
        px = broker.last_price(o.ticker)
        if not px:
            o.status, o.block_reason = "blocked", "no current price"
            return None
        move = px / o.est_price - 1
        if abs(move) <= tol:
            return px
        if abs(move) > settings.trading_max_price_move:
            o.status, o.block_reason = "blocked", (f"price moved {move:+.1%} since proposal "
                                                   f"(over ±{settings.trading_max_price_move:.0%}; waits for the next analysis)")
            return None
        # 3-10%: re-check the decision at the live price against the fair value it was based on.
        if o.side == "sell" and "position cap" in (o.reason or ""):
            order_event(db, o, f"price moved {move:+.1%}; cap trim still applies")
            return px
        analysis = db.get(StockAnalysis, o.analysis_id) if o.analysis_id else None
        fv = analysis.fair_value if analysis else None
        if not fv:
            o.status, o.block_reason = "blocked", f"price moved {move:+.1%} and no fair value to re-check against"
            return None
        upside = fv / px - 1
        if o.side == "buy" and upside < cfg.buy_upside:
            o.status, o.block_reason = "blocked", (f"price moved {move:+.1%}: upside now {upside:+.0%}, "
                                                   f"below the {cfg.buy_upside:+.0%} buy line")
            return None
        if o.side == "sell" and upside > cfg.sell_upside:
            o.status, o.block_reason = "blocked", (f"price moved {move:+.1%}: upside now {upside:+.0%}, "
                                                   f"no longer in the sell zone")
            return None
        order_event(db, o, f"price moved {move:+.1%}; re-checked at ${px:.2f}: upside {upside:+.0%}, still valid")
        return px

    def place(o, qty, limit):
        try:
            o.broker_order_id = broker.place_limit(o.ticker, o.side, qty, limit, ref=f"nestleap-{o.id}")
            o.status, o.limit_price, o.submitted_quantity, o.submitted_at = "submitted", limit, qty, _now()
            return True
        except Exception as e:
            o.status, o.error = "failed", str(e)[:1000]
            event(db, "order_failed", f"{o.side} {o.ticker}: {e}", level="error")
            return False

    sells = [x for x in orders if x.side == "sell"]
    for o in sells:
        px = check_price(o)
        if px is not None:
            have = held.get(o.ticker)
            qty = min(o.quantity, have.shares if have else 0.0)
            if qty <= 1e-9:
                o.status, o.block_reason = "blocked", "no shares held at submit time"
            else:
                placed += place(o, qty, round(px * (1 - off), 2))
        db.commit()
        order_event(db, o)
    if sells:
        _sync_orders(db, broker, [o for o in sells if o.status in OPEN_STATUSES])  # book proceeds that filled

    # Buy budget: proceeds + whatever is left of this week's new-money allowance.
    budget = max(0.0, proceeds_balance(db)) + max(0.0, (run.allowance or 0.0) - drawn_for_run(db, run.id)) * fx
    buys = sorted([x for x in orders if x.side == "buy"], key=lambda x: -x.est_value)
    planned = min(budget, sum(b.est_value for b in buys)) + FEE_RESERVE_USD * len(buys)
    usd = broker.cash("USD")
    cur = settings.trading_currency
    if buys and usd < planned and settings.trading_auto_fx and cur != "USD":
        have_ccy = broker.cash(cur)
        need = (planned - usd) / fx * 1.01
        amount = min(have_ccy, max(need, settings.trading_fx_min_conversion))
        if amount > 1:
            try:
                conv = broker.convert(cur, "USD", amount)
                db.add(TradingLedger(mode=mode(), bucket="pool", currency=cur, kind="fx_fee",
                                     amount=-conv.fee_usd / fx, fx_rate=conv.rate, run_id=run.id,
                                     note=f"converted {cur} {conv.sold_amount:,.2f} -> USD {conv.bought_amount:,.2f}"))
                db.commit()
                event(db, "fx", f"Converted {cur} {conv.sold_amount:,.2f} to USD {conv.bought_amount:,.2f} "
                      f"at {conv.rate:.4f} (fee USD {conv.fee_usd:.2f})", details={**asdict(conv), "mode": mode()})
                usd = broker.cash("USD")
            except Exception as e:
                event(db, "fx_failed", f"Currency conversion failed: {e}", level="error")

    available = min(usd, budget)
    for o in buys:
        px = check_price(o)
        if px is not None:
            limit = round(px * (1 + off), 2)
            value = min(o.est_value, available - FEE_RESERVE_USD)
            if settings.trading_fractional:
                qty = value / limit
            else:
                # Keep the proposed whole-share count; drop shares only if the money (at the
                # limit price, which is up to 0.5% above the estimate) doesn't cover them.
                qty = float(int(o.quantity))
                while qty > 0 and qty * limit > available - FEE_RESERVE_USD:
                    qty -= 1
            if qty * limit < cfg.min_trade_value or qty <= 0:
                o.status, o.block_reason = "blocked", f"not enough budget (${available:,.0f} available)"
            elif place(o, round(qty, 4), limit):
                placed += 1
                available -= round(qty, 4) * limit + FEE_RESERVE_USD
        db.commit()
        order_event(db, o)

    run.status = "submitted"
    db.commit()
    blocked = [o for o in orders if o.status == "blocked"]
    event(db, "submitted", f"Run {run.id}: {placed} orders sent to {broker.name}"
          + (f", {len(blocked)} blocked: " + "; ".join(f"{o.ticker} ({o.block_reason})" for o in blocked)
             if blocked else ""), level="warning" if blocked else "info", details={"run_id": run.id}, push=True)
    return placed


# ── sync ─────────────────────────────────────────────────────────────────────

def _book_fill(db: Session, o: TradingOrder):
    value = (o.filled_qty or 0.0) * (o.avg_fill_price or 0.0)
    fee = o.commission or 0.0
    if value <= 0 and not fee:
        return
    desc = f"{o.ticker} {o.filled_qty:.4f} @ {o.avg_fill_price or 0:.2f}, fee {fee:.2f}"
    if o.side == "sell":
        db.add(TradingLedger(mode=mode(), bucket="proceeds", currency="USD", kind="sell", amount=value - fee,
                             run_id=o.run_id, order_id=o.id, note=desc))
        return
    cost = value + fee
    from_proceeds = min(max(proceeds_balance(db), 0.0), cost)
    if from_proceeds > 0:
        db.add(TradingLedger(mode=mode(), bucket="proceeds", currency="USD", kind="buy", amount=-from_proceeds,
                             run_id=o.run_id, order_id=o.id, note=desc))
    rest = cost - from_proceeds
    if rest > 1e-9:
        fx = fx_rate(settings.trading_currency) or db.get(TradingRun, o.run_id).fx_rate
        db.add(TradingLedger(mode=mode(), bucket="pool", currency=settings.trading_currency, kind="draw",
                             amount=-rest / fx, fx_rate=fx, run_id=o.run_id, order_id=o.id,
                             note=f"{desc}; USD {rest:,.2f} of new money"))


def _sync_orders(db: Session, broker: Broker, orders, end_of_day: bool = False) -> dict:
    counts: dict[str, int] = {}
    for o in orders:
        try:
            if end_of_day:
                if broker.order_update(o.broker_order_id).status in OPEN_STATUSES:
                    broker.cancel(o.broker_order_id)
            upd = broker.order_update(o.broker_order_id)
        except Exception as e:
            event(db, "sync_failed", f"{o.ticker} order {o.broker_order_id}: {e}", level="error")
            continue
        if end_of_day and upd.status in OPEN_STATUSES:
            upd.status = "cancelled"  # DAY orders expire at the close anyway
        changed = (upd.status, upd.filled_qty) != (o.status, o.filled_qty)
        o.status, o.filled_qty, o.avg_fill_price, o.commission = upd.status, upd.filled_qty, upd.avg_fill_price, upd.commission
        o.updated_at = _now()
        if o.status in TERMINAL_STATUSES:
            _book_fill(db, o)
        db.commit()
        if changed:
            order_event(db, o)
        counts[o.status] = counts.get(o.status, 0) + 1
    return counts


def _book_extra_fee(db: Session, o: TradingOrder, fee: float):
    """Book a commission that arrived after the fill was booked (IBKR reports it separately)."""
    desc = f"late commission {o.ticker} #{o.id}: ${fee:.2f}"
    if o.side == "sell":
        db.add(TradingLedger(mode=mode(), bucket="proceeds", currency="USD", kind="sell", amount=-fee,
                             run_id=o.run_id, order_id=o.id, note=desc))
        return
    from_proceeds = min(max(proceeds_balance(db), 0.0), fee)
    if from_proceeds > 0:
        db.add(TradingLedger(mode=mode(), bucket="proceeds", currency="USD", kind="buy", amount=-from_proceeds,
                             run_id=o.run_id, order_id=o.id, note=desc))
    rest = fee - from_proceeds
    if rest > 1e-9:
        fx = fx_rate(settings.trading_currency) or db.get(TradingRun, o.run_id).fx_rate
        db.add(TradingLedger(mode=mode(), bucket="pool", currency=settings.trading_currency, kind="draw",
                             amount=-rest / fx, fx_rate=fx, run_id=o.run_id, order_id=o.id, note=desc))


def refresh_commissions(db: Session, broker: Broker, days: int = 5) -> int:
    """Re-read commissions for recent fills recorded without one, and book the difference."""
    from datetime import timedelta

    since = _now() - timedelta(days=days)
    rows = (db.query(TradingOrder).join(TradingRun, TradingRun.id == TradingOrder.run_id)
            .filter(TradingRun.mode == mode(), TradingOrder.status == "filled", TradingOrder.filled_qty > 0,
                    TradingOrder.updated_at >= since,
                    (TradingOrder.commission.is_(None)) | (TradingOrder.commission <= 0)).all())
    fixed = 0
    for o in rows:
        try:
            upd = broker.order_update(o.broker_order_id)
        except Exception as e:
            event(db, "sync_failed", f"commission lookup {o.ticker} #{o.id}: {e}", level="warning")
            continue
        if upd.commission and upd.commission > 0:
            _book_extra_fee(db, o, upd.commission)
            o.commission = upd.commission
            o.updated_at = _now()
            db.commit()
            order_event(db, o, f"commission ${upd.commission:.2f} reported after the fill")
            fixed += 1
    return fixed


def sync(db: Session, broker: Broker, end_of_day: bool = False) -> dict:
    if mode() not in ("paper", "live"):
        return {}
    if broker.name == "ibkr":
        refresh_commissions(db, broker)
    open_orders = (db.query(TradingOrder).join(TradingRun, TradingRun.id == TradingOrder.run_id)
                   .filter(TradingRun.mode == mode(), TradingOrder.status.in_(OPEN_STATUSES)).all())
    counts = _sync_orders(db, broker, open_orders, end_of_day)
    cur = settings.trading_currency
    for run in db.query(TradingRun).filter_by(mode=mode(), status="submitted"):
        if not db.query(TradingOrder).filter(TradingOrder.run_id == run.id,
                                             TradingOrder.status.in_(OPEN_STATUSES)).count():
            run.status = "done"
            db.commit()
            set_setting(db, f"reconcile_pending_{mode()}", "1")  # check the account before logging out
            filled = db.query(TradingOrder).filter_by(run_id=run.id, status="filled").count()
            unfilled = db.query(TradingOrder).filter(TradingOrder.run_id == run.id,
                                                     TradingOrder.status.in_(("cancelled", "failed"))).count()
            event(db, "week_done", f"Run {run.id}: {filled} filled, {unfilled} unfilled/failed. New money drawn "
                  f"{cur} {drawn_for_run(db, run.id):,.2f}; pool {cur} {pool_balance(db):,.2f}; proceeds "
                  f"${proceeds_balance(db):,.2f}", level="warning" if unfilled else "info",
                  details={"run_id": run.id}, push=True)
    return counts


# ── reconcile ────────────────────────────────────────────────────────────────

def expected_positions(db: Session) -> dict[str, float]:
    baseline = json.loads(get_setting(db, f"position_baseline_{mode()}", "{}"))
    out = {t: float(q) for t, q in baseline.items()}
    rows = (db.query(TradingOrder).join(TradingRun, TradingRun.id == TradingOrder.run_id)
            .filter(TradingRun.mode == mode(), TradingOrder.filled_qty > 0).all())
    for o in rows:
        out[o.ticker] = out.get(o.ticker, 0.0) + (o.filled_qty if o.side == "buy" else -o.filled_qty)
    return {t: q for t, q in out.items() if abs(q) > 1e-6}


def adopt_baseline(db: Session, broker: Broker):
    """Record the account's current universe positions as the starting point (run once,
    e.g. if the account already held some of these stocks before NestLeap traded)."""
    allowed = universe()
    current = {t: p.shares for t, p in broker.positions().items() if t in allowed}
    implied = expected_positions(db)
    baseline = json.loads(get_setting(db, f"position_baseline_{mode()}", "{}"))
    for t in set(current) | set(implied):
        baseline[t] = baseline.get(t, 0.0) + current.get(t, 0.0) - implied.get(t, 0.0)
    set_setting(db, f"position_baseline_{mode()}", json.dumps({t: q for t, q in baseline.items() if abs(q) > 1e-9}))
    allowed_refs = json.loads(get_setting(db, f"known_foreign_executions_{mode()}", "[]"))
    allowed_refs += [e.broker_order_id for e in broker.executions() if not e.ref.startswith("nestleap-")]
    set_setting(db, f"known_foreign_executions_{mode()}", json.dumps(sorted(set(allowed_refs))))
    event(db, "baseline", f"Adopted broker positions as baseline: {current}", push=True)


def foreign_executions(db: Session, broker: Broker) -> list:
    """Broker executions NestLeap did not place (manual trades, other software)."""
    known = {o.broker_order_id for o in db.query(TradingOrder).filter(TradingOrder.broker_order_id.isnot(None))}
    accepted = set(json.loads(get_setting(db, f"known_foreign_executions_{mode()}", "[]")))
    return [e for e in broker.executions()
            if e.broker_order_id not in known and e.broker_order_id not in accepted]


def cash_check(db: Session, broker: Broker, fx: float) -> tuple[float, float]:
    """(broker cash in USD terms, ledger cash in USD terms) for the strategy's currencies."""
    cur = settings.trading_currency
    bal = broker.cash_balances()
    physical = bal.get("USD", 0.0) + (bal.get(cur, 0.0) * fx if cur != "USD" else 0.0)
    ledger = proceeds_balance(db) + pool_balance(db) * fx
    return physical, ledger


def reconcile(db: Session, broker: Broker, tolerance_shares: float = 1e-3) -> bool:
    if mode() not in ("paper", "live"):
        return True
    allowed = universe()
    actual = {t: p.shares for t, p in broker.positions().items() if t in allowed}
    expected = expected_positions(db)
    diffs = {t: (expected.get(t, 0.0), actual.get(t, 0.0)) for t in set(actual) | set(expected)
             if abs(expected.get(t, 0.0) - actual.get(t, 0.0)) > tolerance_shares}
    if diffs:
        detail = "; ".join(f"{t}: expected {e:.4f}, broker {a:.4f}" for t, (e, a) in sorted(diffs.items()))
        set_kill_switch(db, True, f"Reconciliation mismatch — {detail}")
        return False
    foreign = foreign_executions(db, broker)
    if foreign:
        detail = "; ".join(f"{e.side} {e.ticker} {e.shares:g} ({e.ref or 'no ref'})" for e in foreign)
        set_kill_switch(db, True, f"Executions not placed by NestLeap: {detail}")
        return False
    fx = fx_rate(settings.trading_currency)
    if fx:
        physical, ledger = cash_check(db, broker, fx)
        if physical < ledger * 0.95 - 5:
            set_kill_switch(db, True, f"Account cash ${physical:,.2f} is far below the recorded ${ledger:,.2f}")
            return False
        if physical < ledger * 0.98 - 5:
            event(db, "reconcile_cash", f"Account cash ${physical:,.2f} below recorded ${ledger:,.2f} "
                  f"(currency moves or unrecorded withdrawal?)", level="warning", push=True)
        elif physical > ledger * 1.02 + 5:
            # Extra cash is never used (buys are limited to pool + proceeds), so it's only noted:
            # it may be an unrecorded deposit, or simply money kept in the account.
            event(db, "reconcile_cash", f"Account holds ${physical - ledger:,.2f} more cash than NestLeap manages "
                  f"(not used; record new deposits with `trading.sh deposit <amount>`)")
    set_setting(db, f"account_snapshot_{mode()}", json.dumps({
        "at": _now().isoformat(), "account": broker.account_id(), "cash": broker.cash_balances(),
        "positions": {t: [p.shares, p.avg_cost] for t, p in broker.positions().items()},
    }))
    set_setting(db, f"reconcile_pending_{mode()}", "0")
    event(db, "reconciled", f"{len(actual)} positions match, no foreign executions; pool "
          f"{settings.trading_currency} {pool_balance(db):,.2f}, proceeds ${proceeds_balance(db):,.2f}")
    return True


def last_reconciled(db: Session) -> str | None:
    snap = json.loads(get_setting(db, f"account_snapshot_{mode()}", "{}"))
    return snap.get("at")


# ── IBKR session ─────────────────────────────────────────────────────────────
# IB Gateway is logged out unless there's work: an approved week, open orders, or the check
# against the account after a trading day. Every login is an IBKR Mobile push you approve, so
# logins happen only in YOUR login window (TRADING_LOGIN_WINDOW in TRADING_USER_TZ, default
# 19:00-23:00 Sydney), the last one before the trading day's open. The session then lasts through
# the market day: submit, the 19:45 UTC cancel and the 22:00 UTC reconcile, about 10-14 hours, all
# before IB Gateway's daily restart (23:59 New York). scripts/gateway-watchdog.sh asks
# `cli gateway-wanted` and starts or stops the gateway. At most one login per trading week, at a
# time you chose, none in weeks without trades.

SUBMIT_CUTOFF = timedelta(minutes=30)  # submit stops 30 min before the close (market_open)
SESSION_AFTER_CLOSE = timedelta(hours=2, minutes=30)  # covers the 19:45 cancel and 22:00 reconcile


def trading_window(now: datetime) -> tuple[datetime, datetime, datetime]:
    """(market open, submit until, session until), naive UTC, for today's NYSE session if its
    session hasn't ended yet, else the next one's."""
    import exchange_calendars as xc
    import pandas as pd

    cal = xc.get_calendar("XNYS")
    day = pd.Timestamp(now.date())
    while True:
        s = cal.date_to_session(day, direction="next")
        o = cal.session_open(s).tz_convert("UTC").tz_localize(None).to_pydatetime()
        c = cal.session_close(s).tz_convert("UTC").tz_localize(None).to_pydatetime()
        if now < c + SESSION_AFTER_CLOSE:
            return o, c - SUBMIT_CUTOFF, c + SESSION_AFTER_CLOSE
        day = s + pd.Timedelta(days=1)


def _user_tz():
    from zoneinfo import ZoneInfo

    return ZoneInfo(settings.trading_user_tz)


def _utc(aware: datetime) -> datetime:
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


def login_window(market_open: datetime) -> tuple[datetime, datetime]:
    """Your last local login window that starts before this market open, as naive UTC."""
    from datetime import time as dtime

    tz = _user_tz()
    start_t, end_t = (dtime.fromisoformat(x.strip()) for x in settings.trading_login_window.split("-"))
    open_local = market_open.replace(tzinfo=timezone.utc).astimezone(tz)
    for back in range(3):
        day = open_local.date() - timedelta(days=back)
        start = datetime.combine(day, start_t, tz)
        end = datetime.combine(day if end_t > start_t else day + timedelta(days=1), end_t, tz)
        if start < open_local:
            return _utc(start), _utc(end)
    raise ValueError(f"TRADING_LOGIN_WINDOW {settings.trading_login_window!r} is not like 19:00-23:00")


def _session(now: datetime, full: bool) -> tuple[datetime, datetime, datetime]:
    """(login from, login until, keep logged in until) for the next session that work can use.
    full: the session must last past the close (open orders, the check after trading);
    otherwise it's only useful until the submit cutoff."""
    market_open, submit_until, session_until = trading_window(now)
    end = session_until if full else submit_until
    if now >= end:  # too late for today's session
        market_open, submit_until, session_until = trading_window(session_until)
        end = session_until if full else submit_until
    w_start, w_end = login_window(market_open)
    return w_start, min(w_end, end), end


def next_submit_login(now: datetime | None = None) -> datetime:
    """When an approved run makes NestLeap log in: now if inside your login window, else the next one."""
    now = now or _now()
    w_start, login_until, end = _session(now, full=False)
    return max(now, w_start) if now < login_until else _session(end, full=False)[0]


def login_text(when: datetime, now: datetime | None = None) -> str:
    if when <= (now or _now()) + timedelta(minutes=1):
        return "within 15 minutes"
    local = when.replace(tzinfo=timezone.utc).astimezone(_user_tz())
    return f"{local:%a %d %b %H:%M} {settings.trading_user_tz.split('/')[-1].replace('_', ' ')} time"


def gateway_plan(db: Session, now: datetime | None = None) -> dict:
    """wanted: IB Gateway should be logged in now (keep it running). login: it may log in now
    (inside your login window). next_login: when it next will, if it can't now."""
    now = now or _now()
    plan = {"wanted": False, "login": False, "reason": "", "next_login": None}
    if settings.trading_broker != "ibkr" or mode() not in ("paper", "live"):
        return plan | {"reason": "not trading via IBKR"}
    until = get_setting(db, "gateway_requested_until")
    if until and datetime.fromisoformat(until) > now:
        return plan | {"wanted": True, "login": True, "reason": f"requested until {until[11:16]} UTC"}
    on, why = kill_switch(db)
    if on:
        return plan | {"reason": f"trading halted ({why})"}
    n_open = (db.query(TradingOrder).join(TradingRun, TradingRun.id == TradingOrder.run_id)
              .filter(TradingRun.mode == mode(), TradingOrder.status.in_(OPEN_STATUSES)).count())
    run = approved_run(db, now)
    pending = get_setting(db, f"reconcile_pending_{mode()}") == "1"
    work = ([f"{n_open} open orders"] if n_open else []) + ([f"run {run.id} approved"] if run else []) \
        + (["check against IBKR after trading"] if pending else [])
    if not work:
        return plan | {"reason": "nothing to trade"}
    full = bool(n_open or pending)
    w_start, login_until, end = _session(now, full)
    plan["reason"] = "; ".join(work)
    if w_start <= now < end:
        can = now < login_until
        return plan | {"wanted": True, "login": can, "next_login": None if can else _session(end, full)[0]}
    return plan | {"next_login": w_start}


def request_session(db: Session, minutes: int) -> str:
    """Ask for a gateway session outside the schedule (e.g. for `check`); 0 cancels."""
    if minutes <= 0:
        set_setting(db, "gateway_requested_until", "")
        event(db, "session_requested", "IBKR session request cancelled")
        return "cancelled"
    until = (_now() + timedelta(minutes=minutes)).isoformat()
    set_setting(db, "gateway_requested_until", until)
    event(db, "session_requested", f"IBKR session requested until {until[11:16]} UTC")
    return until


# ── archive (switching brokers within a mode) ────────────────────────────────

def archive_book(db: Session, label: str) -> dict:
    """Move the current mode's runs, ledger, audit reports and position settings under
    `label` (e.g. "paper-sim"), so a new broker starts from a clean book. Nothing is
    deleted; the move itself is recorded in the hash-chained log."""
    from .models import AuditReport

    if not label or label in ("paper", "live", "off") or label == mode():
        raise ValueError("Choose a new label such as 'paper-sim-2026-11'")
    if db.query(TradingRun).filter_by(mode=label).count() or db.query(TradingLedger).filter_by(mode=label).count():
        raise ValueError(f"Label {label!r} is already in use")
    counts = {}
    for name, model in (("runs", TradingRun), ("ledger_rows", TradingLedger), ("audit_reports", AuditReport)):
        counts[name] = db.query(model).filter_by(mode=mode()).update({"mode": label}, synchronize_session=False)
    for key in ("position_baseline", "known_foreign_executions"):
        row = db.get(TradingSetting, f"{key}_{mode()}")
        if row:
            db.add(TradingSetting(key=f"{key}_{label}", value=row.value))
            db.delete(row)
    db.commit()
    event(db, "archived", f"Archived the {mode()!r} book as {label!r}: {counts}", details={"label": label, **counts},
          push=True)
    return counts


# ── status ───────────────────────────────────────────────────────────────────

def status(db: Session) -> dict:
    from .models import AuditReport

    on, reason = kill_switch(db)
    run = db.query(TradingRun).filter_by(mode=mode()).order_by(TradingRun.id.desc()).first()
    orders = db.query(TradingOrder).filter_by(run_id=run.id).all() if run else []
    events = db.query(TradingEvent).order_by(TradingEvent.id.desc()).limit(25).all()
    audit = db.query(AuditReport).filter_by(mode=mode()).order_by(AuditReport.id.desc()).first()
    return {
        "mode": mode(), "broker": settings.trading_broker, "approval": settings.trading_approval,
        "kill_switch": on, "kill_reason": reason, "currency": settings.trading_currency,
        "pool": round(pool_balance(db), 2), "proceeds_usd": round(proceeds_balance(db), 2),
        "weekly_new_money": settings.trading_weekly_new_money,
        "max_buys_per_week": settings.trading_max_buys_per_week,
        "run": None if not run else {
            "id": run.id, "round_date": str(run.round_date), "status": run.status, "coverage": run.coverage,
            "risk_off": bool(run.risk_off), "budget_usd": run.budget_usd, "allowance": run.allowance,
            "drawn": round(drawn_for_run(db, run.id), 2), "note": run.note,
            "orders": [{
                "id": o.id, "ticker": o.ticker, "side": o.side, "est_value": round(o.est_value, 2),
                "quantity": o.quantity, "est_price": o.est_price, "status": o.status, "reason": o.reason,
                "block_reason": o.block_reason, "filled_qty": o.filled_qty, "avg_fill_price": o.avg_fill_price,
                "commission": o.commission, "limit_price": o.limit_price,
            } for o in orders],
        },
        "audit": None if not audit else {
            "id": audit.id, "kind": audit.kind, "at": audit.created_at.isoformat() if audit.created_at else None,
            "passed": audit.passed, "critical_failures": audit.critical_failures, "warnings": audit.warnings,
            "checks": audit.checks, "performance": audit.performance, "chain_head": audit.chain_head,
        },
        "events": [{"at": e.created_at.isoformat() if e.created_at else None, "level": e.level,
                    "kind": e.kind, "message": e.message} for e in events],
    }


# ── short summary (Telegram / life-agent) ────────────────────────────────────

def _order_line(o: TradingOrder) -> str:
    why = re.sub(r"^(Buy|Sell|Trim)[^:]*:\s*", "", o.reason or "")
    why = re.sub(r",\s*\d+(\.\d+)? shares?$", "", why)
    qty = f"{o.quantity:g}" if o.quantity else "?"
    head = f"{o.side.upper()} {qty} {o.ticker} ~${o.est_value:,.0f}"
    if o.status == "filled":
        state = f"filled {o.filled_qty:g} @ ${o.avg_fill_price:,.2f}" + (f", fee ${o.commission:,.2f}" if o.commission else "")
    elif o.status == "blocked":
        state = f"blocked: {o.block_reason}"
    elif o.status in ("submitted", "partially_filled"):
        state = f"{o.status.replace('_', ' ')}, limit ${o.limit_price:,.2f}" if o.limit_price else o.status
    elif o.status in ("proposed", "approved"):
        state = ""
    else:
        state = o.status
    return f"• {head} — {why}" + (f" [{state}]" if state else "")


def summary(db: Session) -> dict:
    """Compact state of the broker book for chat: the current run, its orders, last audit, recent problems."""
    from .models import AuditReport

    on, reason = kill_switch(db)
    cur = settings.trading_currency
    run = db.query(TradingRun).filter_by(mode=mode()).order_by(TradingRun.id.desc()).first()
    orders = db.query(TradingOrder).filter_by(run_id=run.id).order_by(TradingOrder.id).all() if run else []
    audit = db.query(AuditReport).filter_by(mode=mode()).order_by(AuditReport.id.desc()).first()
    since = _now() - timedelta(hours=24)
    problems = (db.query(TradingEvent).filter(TradingEvent.level == "error", TradingEvent.created_at >= since)
                .order_by(TradingEvent.id.desc()).limit(3).all())

    lines = [f"NestLeap {mode().upper()} · pool {cur} {pool_balance(db):,.0f} · proceeds ${proceeds_balance(db):,.0f}"
             + (f" · HALTED: {reason}" if on else "")]
    if run:
        lines.append(f"Run {run.id} · week of {run.round_date} · {run.status.replace('_', ' ').upper()}")
        if run.risk_off:
            lines.append(f"RISK-OFF: S&P 500 below its 200-day average, holding "
                         f"{strategy_config().risk_off_cash_pct:.0%} cash")
        lines.append(f"Budget ${run.budget_usd or 0:,.0f} · new money drawn {cur} {abs(drawn_for_run(db, run.id)):,.0f}"
                     f" of {run.allowance or 0:,.0f}")
        lines += [_order_line(o) for o in orders] or ["No orders this week"]
        if run.status == "awaiting_approval" and settings.trading_broker == "ibkr":
            lines.append(f"If approved: IBKR login {login_text(next_submit_login())} (approve the IBKR Mobile "
                         f"push), orders after the market opens.")
        elif run.status == "awaiting_approval":
            lines.append("Orders go out from 15:00 UTC on the next trading day after approval.")
    else:
        lines.append("No runs yet")
    if audit:
        lines.append(f"Last audit {audit.created_at:%Y-%m-%d}: "
                     + ("passed" if audit.passed else f"FAILED ({audit.critical_failures} critical)")
                     + (f", {audit.warnings} warnings" if audit.warnings else ""))
    plan = gateway_plan(db) if settings.trading_broker == "ibkr" else None
    if plan:
        if plan["wanted"] and plan["login"]:
            lines.append(f"IBKR: login window now, approve the IBKR Mobile push ({plan['reason']})")
        elif plan["wanted"]:
            lines.append(f"IBKR: session for today ({plan['reason']})"
                         + (f"; if not logged in, next login {login_text(plan['next_login'])}" if plan["next_login"] else ""))
        elif plan["next_login"]:
            lines.append(f"IBKR: logged out · next login {login_text(plan['next_login'])} ({plan['reason']})")
        else:
            checked = last_reconciled(db)
            lines.append(f"IBKR: logged out ({plan['reason']})" + (f" · last checked {checked[:10]}" if checked else ""))
    for e in problems:
        lines.append(f"Problem {e.created_at:%d %b %H:%M} UTC: {e.kind}: {e.message[:160]}")
    return {
        "text": "\n".join(lines), "mode": mode(), "kill_switch": on, "kill_reason": reason,
        "run_id": run.id if run else None, "run_status": run.status if run else None,
        "awaiting_approval": bool(run and run.status == "awaiting_approval"),
        "risk_off": bool(run and run.risk_off),
        "ibkr_session": {"wanted": plan["wanted"], "login": plan["login"], "reason": plan["reason"],
                         "next_login": plan["next_login"].isoformat() if plan["next_login"] else None} if plan else None,
        "orders": [{"id": o.id, "side": o.side, "ticker": o.ticker, "quantity": o.quantity,
                    "est_value": round(o.est_value, 2), "status": o.status} for o in orders],
    }
