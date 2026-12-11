# V7 equal-capacity ranking research

Offline companion to the existing recorded-plan evidence and integrated V7
research. Not imported by the operational engine. No new scheduler, network
requests, order authority, model promotion, control or risk changes.

Use compare(rows, split_at, asof) in v7_candidate_rank_research.py. Supply
pre-qualified STOCK snapshots, without using subsequent outcomes to decide
eligibility. Require recorded fresh, spread, positive, score, intelligence and
edge passes, active universe, flat inventory, recorded vetoes clear, valid
bar age and planned quantity. Exclude technical/protection blocks. A recorded
candidate is not necessarily finally admissible: confirmation, position
capacity and order checks remain separate.

Each row has at (UTC epoch of next minute), observed (epoch in preceding
minute), symbol, ev_bps, score, mtf and label. Label is either null or the
existing decision_plan_evidence.path_outcome result on a complete later
15-minute IEX reference path with recorded TP/SL distances and round-trip
cost; never use delayed historical bars as live inputs. Keep feed provenance
and conflicts outside the ranking module. Fixed path has no trailing or
soft exits and is not actual fill or net account P/L. Use separate source
and cost assumptions for any future crypto study.

First recorded observation per symbol/minute; earliest contested minute,
one hypothetical position at a time, fixed 15-minute reservation even when
a path exits sooner. No filling gaps with later winners. Immutable-input
conflicts are excluded; conflicting future labels remain unknown, without
removing the candidate. Compare recorded research EV/score order, EV plus
MTF rank sum, empirical EV and empirical EV plus MTF. Empirical buckets
are fixed (<0, 0 to <4, >=4 bps); train only on mature development slots,
equal time-slot weight, require 30 measured slots, five days and 80% label
coverage. An unsupported candidate bucket makes that whole empirical
comparison unknown, not an entry veto. Compare paired measured slots and
report missing and unsupported slots separately; +25 bps extra cost stress.
No claim of independent validation when historical periods were examined
previously. The existing frozen prospective V7 protocol is unchanged.

Keep private archive inputs, per-trade records, and measured private results
outside GitHub. The module is a bounded pure offline research helper;
operational integration and any ranking promotion require separate review.
Run the six offline tests in tests/test_v7_candidate_rank_research.py.
