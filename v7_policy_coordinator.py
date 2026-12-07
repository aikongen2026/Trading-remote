"""Shared operational policy coordination for the integrated V7 system.

Existing explicitly selected strategy rules remain the decision source. The
new matched-plan research models are NOT promoted by this refactoring.
No broker interface, configuration changes, new scheduler or new model.
Hard protection, control/quote/risk/ownership and execution guards stay in
the engine and have precedence over every strategy proposal.
"""
from collections import Counter

from adaptive_edge import dynamic_universe, sector_confirmation
from intelligence_engine import group_for_symbol
from paper_ai_stock_pilot import entry_admission
from trade_health import paper_stock_research_selection


class V7PolicyCoordinator:
    def __init__(self, intelligence, profit_engine, adaptive_router, stock_pilot):
        self.intelligence = intelligence
        self.profit_engine = profit_engine
        self.adaptive_router = adaptive_router
        self.stock_pilot = stock_pilot
        self.calls = Counter()

    def route_stock(self, symbol, strategy):
        self.calls['STOCK_ROUTE'] += 1
        return self.adaptive_router.route(symbol, strategy)

    def score(self, market, symbol, closes, signal, debug, profile, *,
              enabled, entry_threshold, exit_threshold,
              sector_enabled=False, strategy=None):
        if market not in ('STOCK', 'CRYPTO'):
            raise ValueError('policy_market')
        self.calls[market+'_SCORE'] += 1
        intel = {"score": 50.0, "entry_allowed": bool(signal > 0),
                 "exit_bias": False, "reason": "intelligence disabled"}
        if enabled:
            try:
                intel = self.intelligence.score_symbol(symbol, market, closes, signal, debug, profile)
                sector_gate = True
                if market == 'STOCK':
                    sector = (sector_confirmation(self.intelligence, symbol) if sector_enabled
                              else {"ok": True, "score": 0.0, "group": group_for_symbol(symbol), "benchmark": ""})
                    intel["sector_confirmation"] = sector
                    intel["sector_score"] = sector.get("score", 0.0)
                    intel["score"] = round(max(0.0, min(100.0, float(intel.get("score", 0)) +
                                                       float(sector.get("score", 0)) * 0.45)), 1)
                    sector_gate = bool(sector.get("ok", True)) or strategy == "meanrev"
                intel["entry_allowed"] = bool(
                    signal > 0 and float(intel.get("score", 0)) >= entry_threshold
                    and sector_gate and not bool(intel.get("event_blackout"))
                    and not bool(intel.get("risk_veto")))
                intel["exit_bias"] = bool(float(intel.get("score", 50)) <= exit_threshold)
                if market == 'STOCK':
                    debug["sector_confirmation"] = sector
                debug["intel_score"] = intel.get("score")
                debug["technical_score"] = intel.get("technical")
                debug["mtf_score"] = intel.get("mtf")
                debug["intel_reason"] = intel.get("reason")
                debug["news_score"] = intel.get("news")
                debug["regime_score"] = intel.get("regime")
                debug["global_risk"] = intel.get("global_risk")
                debug["relative_strength"] = intel.get("relative")
                debug["micro_score"] = intel.get("micro")
                debug["event_blackout"] = intel.get("event_blackout")
                debug["risk_veto"] = intel.get("risk_veto")
            except Exception as exc:
                debug["intel_error"] = str(exc)
                intel["entry_allowed"] = False
        intel["entry_threshold"] = entry_threshold
        return intel

    def plan(self, *, market, **kwargs):
        if market not in ('STOCK', 'CRYPTO'):
            raise ValueError('policy_market')
        self.calls[market+'_PLAN'] += 1
        return self.profit_engine.plan(market=market, **kwargs)

    def select_stock_research(self, rows):
        self.calls['STOCK_RESEARCH_SELECTION'] += 1
        return paper_stock_research_selection(rows)

    def rank_universe(self, stocks, closes, quotes, **kwargs):
        self.calls['STOCK_UNIVERSE'] += 1
        return dynamic_universe(stocks, closes, quotes, self.intelligence, **kwargs)

    def stock_decision_order(self, rows, active, ai_entries, tiers):
        self.calls['STOCK_ORDERING'] += 1
        return sorted(rows, key=lambda s: (
            bool(rows[s][1]), s in active, bool(ai_entries.get(s, {}).get('allowed')),
            ai_entries.get(s, {}).get('p') or 0., tiers.get(s, 0)), reverse=True)

    def stock_pilot_decide(self, kind, row, now):
        if kind not in ('ENTRY', 'EXIT'):
            raise ValueError('policy_kind')
        self.calls['STOCK_PILOT_'+kind] += 1
        return self.stock_pilot.decide(kind, row, now)

    def stock_admission(self, decision, regular_open, plan, *, entry_mode):
        self.calls['STOCK_ADMISSION'] += 1
        return entry_admission(decision, regular_open, plan, entry_mode=entry_mode)

    def soft_exit_reason(self, market, intel, signal, enabled, *, pilot=None, debug=None):
        # Called only after existing hard protections and pending-exit
        # reconciliation. Pilot is a lazy, already ownership-checked call.
        if market not in ('STOCK', 'CRYPTO') or (market == 'CRYPTO' and pilot is not None):
            raise ValueError('policy_exit_market')
        self.calls[market+'_SOFT_EXIT'] += 1
        if pilot is not None:
            decision = pilot()
            if decision['allowed']:
                debug['ai_stock_exit'] = decision
                return 'AI_EXIT'
        if enabled and bool(intel.get('exit_bias')):
            return 'INTELLIGENCE_EXIT'
        if signal < 0:
            return 'SIGNAL_FLIP'
        return ''

    def status(self):
        return {
            'state': 'COORDINATING_EXISTING_POLICY',
            'policy': 'EXISTING_AUTHORIZED_RULES',
            'calls': dict(self.calls),
            'matched_plan_order_authority': False,
            'auto_promotion': False,
            'hard_protection': 'ENGINE_UNCHANGED',
        }
