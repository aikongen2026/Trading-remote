"""Read-only Alpaca trade stream and restart/backfill archive. Never sends orders."""
from __future__ import annotations
import hashlib
import copy
import json
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

ORDER_FIELDS = {'id','client_order_id','group_id','group_role','symbol','asset_class','side','type','order_type','order_class',
                'qty','filled_qty','filled_avg_price','limit_price','stop_price','status','submitted_at',
                'filled_at','canceled_at','expired_at','updated_at','created_at','time_in_force'}

def clean_order(order):
    out = {k:v for k,v in order.items() if k in ORDER_FIELDS}
    if isinstance(order.get('legs'), list):
        out['legs'] = [clean_order(o) for o in order['legs'] if isinstance(o,dict)]
    return out

class BrokerHistory:
    _instances = {}
    _instances_lock = threading.Lock()

    def __init__(self, state_dir):
        self.path = str(Path(state_dir)/'broker_history.sqlite')
        self.lock = threading.RLock()
        self.reconcile_needed = threading.Event()
        self.reconcile_needed.set()
        self.stop = threading.Event()
        self.health = {'stream':'STARTING', 'last_event_utc':None, 'last_sync_utc':None,
                       'sync_complete':False, 'last_error':'', 'backfill_days':35}
        self._fill_revision = 0
        from pnl_activity_recovery import ActivityRecovery
        self._activity_recovery=ActivityRecovery()
        self._sale_pnl = {}
        self._exit_audit = {}
        self._symbol_pnl = {'status':'PENDING', 'asof':None, 'last_success_at':None,
                            'window_days':7, 'history_since':None, 'currency':'USD',
                            'basis':'FIFO_GROSS_USD', 'reason':'HISTORY_PENDING', 'by_symbol':{}}
        self.enabled=True
        try:
            with closing(sqlite3.connect(self.path,timeout=5)) as db, db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE IF NOT EXISTS trade_events(id TEXT PRIMARY KEY,ts TEXT,payload TEXT)')
                db.execute('CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,payload TEXT)')
                db.execute('CREATE TABLE IF NOT EXISTS activities(id TEXT PRIMARY KEY,payload TEXT)')
        except Exception as exc:
            self.enabled=False
            self.health.update(stream='ARCHIVE_ERROR',last_error=type(exc).__name__)

    def ingest(self, message):
        if isinstance(message, bytes): message=message.decode('utf-8')
        if isinstance(message, str): message=json.loads(message)
        if isinstance(message, list):
            for item in message: self.ingest(item)
            return
        if not isinstance(message,dict): return
        stream=message.get('stream'); data=message.get('data') or {}
        if stream=='authorization':
            if data.get('status')!='authorized':
                self.health['stream']='AUTH_ERROR'
                raise PermissionError('Trade stream authorization rejected')
            return
        if stream=='listening':
            self.health['stream']='CONNECTED' if 'trade_updates' in data.get('streams',[]) else 'SUBSCRIPTION_ERROR'
            return
        if stream!='trade_updates' or not isinstance(data,dict) or not isinstance(data.get('order'),dict): return
        row={k:data[k] for k in ('event','timestamp','execution_id','price','qty','position_qty') if k in data}
        row['order']=clean_order(data['order'])
        raw=json.dumps(row,sort_keys=True,separators=(',',':'))
        identity=(str(row['order'].get('id'))+'|'+str(row.get('event'))+'|'+str(row['execution_id'])) if row.get('execution_id') else raw
        eid=hashlib.sha256(identity.encode()).hexdigest()
        ts=str(row.get('timestamp') or datetime.now(timezone.utc).isoformat())
        with self.lock, closing(sqlite3.connect(self.path,timeout=5)) as db, db:
            db.execute('INSERT OR IGNORE INTO trade_events VALUES(?,?,?)',(eid,ts,raw))
            order=row['order']
            if order.get('id'):
                db.execute('INSERT OR REPLACE INTO orders VALUES(?,?)',(order['id'],json.dumps(order)))
            if row.get('event') in {'fill', 'partial_fill', 'trade_bust', 'trade_correct'}:
                self._fill_revision += 1
                self._pnl_unavailable('POSITIONS_NOT_RECONCILED',status='PENDING')
        self.health['last_event_utc']=ts
        self.reconcile_needed.set()  # REST positions/orders remain execution authority.

    def sync(self, api, now=None):
        from trade_export import _fetch_orders, _fetch_activities
        from symbol_pnl import build_realized_report, position_quantities
        explicit_now = now
        now=now or datetime.now(timezone.utc)
        # Full bounded backfill catches orders changed while the process was asleep.
        try:
            orders=_fetch_orders(api,now-timedelta(days=35),until=now)
        except Exception:
            self._pnl_unavailable('HISTORY_UNAVAILABLE')
            raise
        # Two bounded reads per existing five-minute backfill, never per UI
        # request. Quantities must bracket the exact fill-history cutoff.
        bracket_start = explicit_now or datetime.now(timezone.utc)
        with self.lock:
            revision_before = self._fill_revision
        pnl_error = None
        before = after = None
        try:
            before = api.positions()
        except Exception:
            pnl_error = 'POSITIONS_UNAVAILABLE'
        cutoff = explicit_now or datetime.now(timezone.utc)
        try:
            activities=_fetch_activities(api,cutoff-timedelta(days=35),cutoff)
        except Exception:
            self._pnl_unavailable('HISTORY_UNAVAILABLE')
            raise
        # Supplemental exact-ID metadata is optional and read-only. The
        # original provider rows are archived below, not overwritten by guesses.
        from pnl_activity_recovery import input_diagnostics
        effective,recovery=self._activity_recovery.enrich(api,activities,cutoff)
        recovery['remaining']=input_diagnostics(effective)
        print('PNL_INPUT_AUDIT '+json.dumps(recovery,sort_keys=True),flush=True)
        try:
            after = api.positions()
        except Exception:
            pnl_error = 'POSITIONS_UNAVAILABLE'
        with self.lock, closing(sqlite3.connect(self.path,timeout=5)) as db, db:
            # A filled order may have been submitted before the history
            # query, or omitted as a nested leg. Exact archived IDs only.
            from symbol_pnl import _order_instruments
            current=_order_instruments(orders)
            needed=sorted({str(a.get('order_id')) for a in effective
                           if isinstance(a,dict) and str(a.get('activity_type')).upper()=='FILL'
                           and a.get('order_id') and str(a['order_id']) not in current})[:2000]
            archived=[]
            for i in range(0,len(needed),200):
                batch=needed[i:i+200]
                for identity,raw in db.execute('SELECT id,payload FROM orders WHERE id IN ('+
                        ','.join('?' for _ in batch)+')',batch):
                    try:
                        item=json.loads(raw)
                        if isinstance(item,dict) and str(item.get('id'))==identity:
                            archived.append(item)
                    except (ValueError,TypeError):
                        pass
            db.executemany('INSERT OR REPLACE INTO orders VALUES(?,?)',
                           [(o['id'],json.dumps(clean_order(o))) for o in orders if o.get('id')])
            db.executemany('INSERT OR REPLACE INTO activities VALUES(?,?)',
                           [(a['id'],json.dumps(a)) for a in activities if a.get('id')])
        self.health.update(last_sync_utc=cutoff.isoformat(),sync_complete=True,last_error='')
        # A round trip can leave the same final quantity. Reject any fill at
        # the first-position boundary, as well as observable fills during reads.
        boundary_fill = False
        for row in effective:
            if str(row.get('activity_type') or row.get('type') or '').upper() != 'FILL':
                continue
            try:
                stamp = datetime.fromisoformat(str(row.get('transaction_time')).replace('Z','+00:00'))
                boundary_fill |= stamp.tzinfo is not None and bracket_start <= stamp <= cutoff
            except (TypeError, ValueError):
                pass  # The strict calculator reports malformed fill evidence.
        before_qty, after_qty = position_quantities(before), position_quantities(after)
        with self.lock:
            racing = self._fill_revision != revision_before
        if pnl_error or before_qty is None or after_qty is None:
            self._pnl_unavailable(pnl_error or 'POSITIONS_UNAVAILABLE')
        elif racing or boundary_fill or before_qty != after_qty:
            self._pnl_unavailable('POSITIONS_NOT_RECONCILED', status='PENDING')
        else:
            try:
                report = build_realized_report(effective, after, asof=cutoff,
                                               history_since=cutoff-timedelta(days=35),
                                               orders=orders+archived,include_sales=True)
                from exit_trade_audit import audit_recent_exits
                audit=audit_recent_exits(Path(self.path).parent,effective,report.get('sales',{}),cutoff,
                                         orders=orders+archived)
                with self.lock:
                    # Close the final handoff race after computing the report.
                    if self._fill_revision != revision_before:
                        self._pnl_unavailable('POSITIONS_NOT_RECONCILED', status='PENDING')
                    else:
                        previous_success = self._symbol_pnl.get('last_success_at')
                        self._sale_pnl=report.get('sales',{}) if report['state']=='OK' else {}
                        self._exit_audit=audit
                        self._symbol_pnl = {
                            'status':report['state'], 'asof':report['realized_asof'],
                            'last_success_at':report['realized_asof'] if report['state']=='OK' else previous_success,
                            'window_days':report['window_days'], 'history_since':report['history_since'],
                            'currency':report['currency'], 'basis':report['basis'],
                            'reason':report['reason'], 'by_symbol':report['symbols'],
                            'unscoped_activity_counts':report.get('unscoped_activity_counts', {}),
                            'excess_symbols':report.get('excess_symbols', False),
                            'input_recovery':recovery,
                        }
            except Exception:
                # Display accounting never interrupts the broker archive or
                # execution reconciliation when its own validation fails.
                self._pnl_unavailable('PNL_CALCULATION_UNAVAILABLE')
        self._log_symbol_pnl()

    def _pnl_unavailable(self, reason, status='UNAVAILABLE'):
        with self.lock:
            self._sale_pnl={}
            self._exit_audit={}
            self._symbol_pnl = {**self._symbol_pnl, 'status':status, 'reason':reason, 'by_symbol':{},
                                'unscoped_activity_counts':{}, 'excess_symbols':False,'input_recovery':{}}

    def symbol_pnl_snapshot(self, now=None):
        """Cheap in-memory copy; no network or database read on dashboard poll."""
        now = now or datetime.now(timezone.utc)
        with self.lock:
            result = copy.deepcopy(self._symbol_pnl)
        if result.get('status') == 'OK':
            try:
                stamp = datetime.fromisoformat(str(result.get('asof')))
                age = (now-stamp).total_seconds()
            except (TypeError, ValueError):
                age = float('inf')
            if not 0 <= age <= 600:
                result.update(status='STALE', reason='HISTORY_STALE', by_symbol={})
        return result

    @classmethod
    def chart_sales(cls,root,symbol,markers,now):
        """Fresh reconciled execution results only; no network or DB read."""
        from symbol_pnl import canonical_symbol
        with cls._instances_lock:
            instance=cls._instances.get(str(Path(root)/'broker_history.sqlite'))
        if instance is None:
            return
        with instance.lock:
            report=instance._symbol_pnl
            try:
                age=now-datetime.fromisoformat(str(report['asof'])).timestamp()
            except (KeyError,TypeError,ValueError):
                return
            if report.get('status')!='OK' or not 0<=age<=600:
                return
            for marker in markers:
                sale=instance._sale_pnl.get(marker['id'])
                if (sale and marker['side']=='sell' and sale['symbol']==canonical_symbol(symbol)
                        and sale['price']==marker['price'] and sale['qty']==marker['qty']
                        and datetime.fromisoformat(sale['fill_time']).timestamp()==marker['fill_epoch']):
                    marker['realized_gross_usd']=sale['gross_usd']
                    marker['pnl_basis']='FIFO_GROSS_USD'
                    marker['pnl_asof']=report['asof']

    def _log_symbol_pnl(self):
        with self.lock:
            report = self._symbol_pnl
            rows = list(report['by_symbol'].values())
            amounts = [row['realized_gross_usd'] for row in rows if row.get('realized_state')=='OK' and row.get('realized_gross_usd') is not None]
            summary = {'status':report['status'], 'asof':report['asof'], 'reason':report['reason'],
                       'unscoped_activity_counts':report.get('unscoped_activity_counts', {}),
                       'excess_symbols':report.get('excess_symbols', False),
                       'window_days':7, 'basis':'FIFO_GROSS_USD', 'symbols':len(rows),
                       # A subtotal of only verified symbol rows; not account
                       # net P/L and never zero for a wholly unavailable report.
                       'verified_gross_subtotal_usd':round(sum(amounts),6) if amounts else None,
                       'closed_symbols':len(amounts), 'profitable_symbols':sum(value>0 for value in amounts),
                       'losing_symbols':sum(value<0 for value in amounts),
                       'incomplete_symbols':sum(row.get('realized_state')=='INCOMPLETE' for row in rows),
                       'incomplete_reasons':{s:r.get('realized_reason') for s,r in report['by_symbol'].items()
                                             if r.get('realized_state')=='INCOMPLETE'},
                       'xlp':{k:report['by_symbol'].get('XLP',{}).get(k) for k in
                              ('realized_state','realized_reason','realized_gross_usd','closed_count')}}
            audit=copy.deepcopy(self._exit_audit)
        print('SYMBOL_PNL_REFRESH '+json.dumps(summary), flush=True)
        if audit:
            print('FILLED_EXIT_AUDIT '+json.dumps(audit,sort_keys=True),flush=True)

    def snapshot(self, since, until):
        start=datetime.fromisoformat(str(since).replace('Z','+00:00'))
        end=datetime.fromisoformat(str(until).replace('Z','+00:00'))
        def within(value):
            try: return start <= datetime.fromisoformat(str(value).replace('Z','+00:00')) <= end
            except (ValueError,TypeError): return False
        with closing(sqlite3.connect(self.path,timeout=5)) as db:
            events=[json.loads(raw) for ts,raw in db.execute('SELECT ts,payload FROM trade_events') if within(ts)]
            activities=[json.loads(row[0]) for row in db.execute('SELECT payload FROM activities')]
        return {'trade_updates':events, 'activities': [a for a in activities if within(a.get('transaction_time') or a.get('created_at') or a.get('date'))]}

    def summary(self):
        return dict(self.health)

    def start(self, api, cfg):
        if not self.enabled: return
        if getattr(self,'started',False): return
        self.started=True
        with self._instances_lock:
            previous=self._instances.get(self.path)
            if previous is not None: previous.stop.set()
            self._instances[self.path]=self
        def backfill():
            while not self.stop.is_set():
                try: self.sync(api)
                except Exception as exc:
                    self.health.update(sync_complete=False,last_error=type(exc).__name__)
                    self._pnl_unavailable('HISTORY_UNAVAILABLE')
                self.stop.wait(300)
        def stream():
            import websocket
            url='wss://paper-api.alpaca.markets/stream' if cfg.paper else 'wss://api.alpaca.markets/stream'
            while not self.stop.is_set():
                ws=None
                try:
                    self.health['stream']='CONNECTING'
                    ws=websocket.create_connection(url,timeout=10)
                    ws.send(json.dumps({'action':'auth','key':cfg.key,'secret':cfg.secret}))
                    auth=ws.recv(); self.ingest(auth)
                    # Authentication must be positively confirmed before subscribing.
                    parsed=json.loads(auth.decode() if isinstance(auth,bytes) else auth)
                    if isinstance(parsed,list): parsed=next((m for m in parsed if m.get('stream')=='authorization'),{})
                    if parsed.get('stream')!='authorization' or parsed.get('data',{}).get('status')!='authorized':
                        raise PermissionError('Missing authorization acknowledgement')
                    ws.send(json.dumps({'action':'listen','data':{'streams':['trade_updates']}}))
                    self.reconcile_needed.set()
                    while not self.stop.is_set():
                        try: self.ingest(ws.recv())
                        except websocket.WebSocketTimeoutException:
                            ws.ping()
                except Exception as exc:
                    self.health['stream']='AUTH_ERROR' if isinstance(exc,PermissionError) else 'RECONNECTING'
                    self.health['last_error']=type(exc).__name__
                finally:
                    if ws is not None: ws.close()
                self.stop.wait(10)
        threading.Thread(target=backfill,name='broker-history',daemon=True).start()
        threading.Thread(target=stream,name='broker-trade-updates',daemon=True).start()

def archived_evidence(state_dir,since,until):
    path=Path(state_dir)/'broker_history.sqlite'
    if not path.exists(): return {'trade_updates':[], 'activities':[], 'warning':'Broker archive not yet available'}
    try: return BrokerHistory(state_dir).snapshot(since,until)
    except Exception as exc: return {'trade_updates':[], 'activities':[], 'warning':type(exc).__name__}
