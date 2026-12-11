"""Boucle principale du bot. Compte Paper uniquement (paper=True est écrit en dur)."""

import json
import logging
import os
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, OrderStatus, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetOrdersRequest, MarketOrderRequest, StopLossRequest, TakeProfitRequest,
)

from .config import Settings
from .risk import DayState, check_entry
from .strategy import Bar, breakout_plan, market_ok, size_plan

NY = ZoneInfo("America/New_York")
log = logging.getLogger("bot")
DEAD = {OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}


class Bot:
    def __init__(self, s: Settings):
        if not s.api_key or not s.secret_key:
            raise SystemExit("ALPACA_API_KEY et ALPACA_SECRET_KEY doivent être définis.")
        self.s = s
        self.trading = TradingClient(s.api_key, s.secret_key, paper=True)
        self.data = StockHistoricalDataClient(s.api_key, s.secret_key)
        Path(s.log_dir).mkdir(parents=True, exist_ok=True)
        self.journal = Path(s.log_dir) / "journal.jsonl"
        self._flattened_for = None
        self._stopped_logged = False
        self._seen_open = False
        self._leftovers_checked_for = None
        self._errors_logged = set()
        self._market_blocked_for = None
        self._end_ny = None   # heure de fin du créneau (New York), si on doit tout fermer avant
        self._positions = {}  # symbole -> (quantité, prix moyen d'achat), vu au tour précédent

    def track_closes(self, session_open: datetime):
        """Note dans le journal chaque position qui vient de disparaître (objectif, stop ou fermeture)."""
        now_pos = {p.symbol: (float(p.qty), float(p.avg_entry_price))
                   for p in self.trading.get_all_positions()}
        gone = [s for s in self._positions if s not in now_pos]
        # Vente partielle (par ex. l'objectif n'a été exécuté que sur une partie des actions).
        for s, (qty, entry) in self._positions.items():
            if s in now_pos and now_pos[s][0] < qty:
                self.record("vente_partielle", symbol=s, qty_vendue=qty - now_pos[s][0],
                            qty_restante=now_pos[s][0], entree=round(entry, 2))
        if gone:
            orders = self.trading.get_orders(GetOrdersRequest(
                status=QueryOrderStatus.CLOSED, after=session_open, limit=500, nested=True))
            sells = []
            for o in orders:
                for x in [o, *(o.legs or [])]:
                    if x.side == OrderSide.SELL and x.filled_at and float(x.filled_qty or 0) > 0:
                        sells.append(x)
            for sym in gone:
                qty, entry = self._positions[sym]
                mine = [x for x in sells if x.symbol == sym]
                last = max(mine, key=lambda x: x.filled_at) if mine else None
                if last is None:
                    self.record("position_fermee", symbol=sym, qty=qty, entree=round(entry, 2))
                    continue
                price = float(last.filled_avg_price)
                kind = {"limit": "objectif", "stop": "stop"}.get(last.order_type.value, "fermeture")
                self.record("position_fermee", symbol=sym, qty=qty, entree=round(entry, 2),
                            sortie=round(price, 2), resultat=round((price - entry) * qty, 2), par=kind)
        self._positions = now_pos

    # ---------- journal ----------
    def record(self, event: str, **data):
        line = {"time": datetime.now(NY).isoformat(timespec="seconds"), "event": event, **data}
        with self.journal.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        log.info("%s %s", event, data)

    # ---------- état du jour, relu depuis Alpaca (survit aux redémarrages) ----------
    def day_state(self, session_open: datetime) -> DayState:
        acct = self.trading.get_account()
        orders = self.trading.get_orders(GetOrdersRequest(
            status=QueryOrderStatus.ALL, after=session_open, limit=500))
        st = DayState(pnl_today=float(acct.equity) - float(acct.last_equity))
        for o in orders:
            cid = o.client_order_id or ""
            if not cid.startswith(self.s.order_prefix) or o.status in DEAD:
                continue
            st.trades_today += 1
            st.symbols_today.add(o.symbol)
            try:
                st.risk_used_today += int(cid.rsplit("-", 1)[1]) / 100
            except (IndexError, ValueError):
                st.risk_used_today += self.s.limits.max_loss_per_trade_usd
        st.open_symbols = {p.symbol for p in self.trading.get_all_positions()}
        return st

    def stop_requested(self) -> bool:
        if os.path.exists(self.s.stop_file):
            return True
        try:
            return any(w.name.strip().upper() == self.s.stop_watchlist
                       for w in self.trading.get_watchlists())
        except Exception:
            log.exception("lecture des watchlists impossible")
            return False

    def _open_orders(self):
        return self.trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))

    def flatten(self, why: str) -> bool:
        """Annule les ordres, vend toutes les positions et VÉRIFIE qu'il n'en reste aucune."""
        positions = self.trading.get_all_positions()
        if not positions and not self._open_orders():
            return True
        # 1. Annuler stop/objectif d'abord : tant qu'ils existent, les actions sont « réservées ».
        self.trading.cancel_orders()
        for _ in range(15):
            if not self._open_orders():
                break
            _time.sleep(1)
        # 2. Vendre chaque position au marché.
        for p in self.trading.get_all_positions():
            try:
                self.trading.close_position(p.symbol)
            except Exception as e:
                self.record("flatten_erreur", symbol=p.symbol, erreur=str(e))
        # 3. Vérifier.
        left = []
        for _ in range(10):
            _time.sleep(2)
            left = [p.symbol for p in self.trading.get_all_positions()]
            if not left:
                break
        self.record("flatten", reason=why, positions=[p.symbol for p in positions], restantes=left)
        return not left

    def bars(self, symbols, start: datetime) -> dict:
        req = StockBarsRequest(symbol_or_symbols=list(symbols), timeframe=TimeFrame.Minute,
                               start=start, feed=DataFeed.IEX)
        out = {}
        for sym, rows in self.data.get_stock_bars(req).data.items():
            out[sym] = [Bar(r.timestamp.astimezone(NY), r.open, r.high, r.low, r.close, float(r.volume or 0))
                        for r in rows]
        return out

    def last_prices(self, symbols) -> dict:
        req = StockLatestTradeRequest(symbol_or_symbols=list(symbols), feed=DataFeed.IEX)
        return {k: float(v.price) for k, v in self.data.get_stock_latest_trade(req).items()}

    # ---------- un tour de boucle ----------
    def tick(self) -> int:
        lim, strat = self.s.limits, self.s.strategy
        clock = self.trading.get_clock()
        if not clock.is_open:
            return -1 if self._seen_open else 60   # -1 : séance terminée, on peut s'arrêter
        self._seen_open = True
        now = clock.timestamp.astimezone(NY)
        session_open = now.replace(hour=9, minute=30, second=0, microsecond=0)
        close = clock.next_close.astimezone(NY)
        flatten_at = min(now.replace(hour=lim.flatten_at.hour, minute=lim.flatten_at.minute, second=0,
                                     microsecond=0), close - timedelta(minutes=5))
        entries_until = min(lim.no_entries_after, (close - timedelta(minutes=30)).time())
        # Créneau GitHub limité dans le temps : on ferme tout AVANT qu'il se termine,
        # pour ne jamais dépendre d'un créneau suivant (qui peut ne pas démarrer).
        if self._end_ny is not None:
            flatten_at = min(flatten_at, self._end_ny - timedelta(minutes=5))
            entries_until = min(entries_until, (self._end_ny - timedelta(minutes=30)).time())

        try:
            self.track_closes(session_open)
        except Exception:
            log.exception("suivi des fermetures impossible")

        if self.stop_requested():
            if not self._stopped_logged:
                self.record("stop_demande", detail="fichier STOP ou watchlist STOP")
                self._stopped_logged = True
            self.flatten("arrêt demandé")
            return self.s.poll_seconds
        self._stopped_logged = False

        # Positions restées de la veille (fermeture ratée) : on les vend dès l'ouverture.
        if self._leftovers_checked_for != now.date():
            if self.trading.get_all_positions() and not self.day_state(session_open).trades_today:
                self.flatten("positions de la veille")
            self._leftovers_checked_for = now.date()

        if now >= flatten_at:
            # On réessaie à chaque tour tant que tout n'est pas fermé.
            if self._flattened_for != now.date() and self.flatten("fin de séance"):
                self._flattened_for = now.date()
            return self.s.poll_seconds

        if not (lim.no_entries_before <= now.time() <= entries_until):
            return self.s.poll_seconds

        day = self.day_state(session_open)
        if day.trades_today >= lim.max_trades_per_day or day.pnl_today <= -lim.max_daily_loss_usd:
            return self.s.poll_seconds

        candidates = [s for s in strat.watchlist if s not in day.symbols_today | day.open_symbols]
        if not candidates:
            return self.s.poll_seconds
        all_bars = self.bars(sorted(set(candidates) | {"SPY"}), session_open)
        if not market_ok(all_bars.get("SPY", []), now):
            if self._market_blocked_for != now.date():
                self.record("filtre_marche", detail="SPY sous son ouverture ou sa VWAP : pas d'achat pour l'instant")
                self._market_blocked_for = now.date()
            return self.s.poll_seconds
        prices = self.last_prices(candidates)
        acct = self.trading.get_account()
        equity, cash = float(acct.equity), float(acct.cash)

        for sym in candidates:
            plan = breakout_plan(sym, all_bars.get(sym, []), session_open, now,
                                 prices.get(sym, 0.0), strat)
            if plan is None:
                continue
            plan = size_plan(plan, lim, equity, cash)
            verdict = check_entry(plan, day, lim, now.time(), entries_until, equity, cash)
            info = dict(symbol=sym, qty=plan.qty, entry=plan.entry, stop=plan.stop,
                        target=plan.target, max_loss=round(plan.max_loss, 2),
                        reward_risk=round(plan.reward_risk, 2))
            if not verdict.ok:
                self.record("bloque", **info, raisons=verdict.reasons)
                day.symbols_today.add(sym)  # on ne réessaie pas ce symbole aujourd'hui
                continue
            cid = f"{self.s.order_prefix}{now:%Y%m%d}-{sym}-{int(round(plan.max_loss * 100))}"
            order = self.trading.submit_order(MarketOrderRequest(
                symbol=sym, qty=plan.qty, side=OrderSide.BUY, time_in_force=TimeInForce.GTC,
                order_class=OrderClass.BRACKET, client_order_id=cid,
                take_profit=TakeProfitRequest(limit_price=plan.target),
                stop_loss=StopLossRequest(stop_price=plan.stop)))
            self.record("achat", **info, order_id=str(order.id))
            day.trades_today += 1
            day.risk_used_today += plan.max_loss
            day.symbols_today.add(sym)
            cash -= plan.notional
            if day.trades_today >= lim.max_trades_per_day:
                break
        return self.s.poll_seconds

    def run(self, max_minutes: float = 0):
        """Tourne en boucle. Avec max_minutes > 0, s'arrête après ce temps (GitHub Actions)."""
        deadline = _time.monotonic() + max_minutes * 60 if max_minutes > 0 else None
        if deadline is not None and os.environ.get("BOT_FLATTEN_BEFORE_END") == "1":
            self._end_ny = datetime.now(NY) + timedelta(minutes=max_minutes)
        if deadline is not None:
            clock = self.trading.get_clock()
            if not clock.is_open and clock.next_open - clock.timestamp > timedelta(minutes=max_minutes):
                log.info("marché fermé jusqu'à %s : rien à faire pour ce créneau", clock.next_open)
                return
        self.record("demarrage", mode="paper", watchlist=list(self.s.strategy.watchlist))
        while deadline is None or _time.monotonic() < deadline:
            try:
                wait = self.tick()
            except Exception as e:
                log.exception("erreur pendant le tour de boucle")
                # Visible dans le journal (une fois par type d'erreur), pas seulement dans les logs GitHub.
                key = f"{type(e).__name__}: {e}"[:300]
                if key not in self._errors_logged:
                    self._errors_logged.add(key)
                    self.record("erreur", detail=key)
                wait = 60
            if wait < 0:
                if deadline is not None:
                    log.info("séance terminée, arrêt du créneau")
                    return
                wait = 60
            if deadline is not None:
                wait = min(wait, max(0, deadline - _time.monotonic()))
            _time.sleep(wait)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    Bot(Settings()).run(max_minutes=float(os.environ.get("BOT_MAX_MINUTES", "0")))


if __name__ == "__main__":
    main()
