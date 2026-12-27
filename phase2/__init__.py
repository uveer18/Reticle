"""Reticle Phase 2: reproducible Python baseline and empirical Python-vs-Java benchmark suite.

Kept strictly separate from Phase 0 and Phase 1 production code so that:
* Phase 1 behavioural guarantees are preserved without premature optimization.
* Metric collection is external to the engine and ready for future Prometheus
  integration without runtime overhead or third-party dependencies today.
* Workloads and the standalone HTTP simulator process are language-neutral so
  Python and Java implementations are compared under identical conditions.
"""

__version__ = "2.0.0"
