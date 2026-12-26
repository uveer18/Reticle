"""Reticle Phase 1: reliable remote capture and interval photography.

Module responsibilities (requirement NFR 6, separation of concerns):

* ``state``     - state enums and transition tables for all five machines
* ``policy``    - specification limits and tunables
* ``clock``     - monotonic time source (injectable for deterministic tests)
* ``camera``    - the only Phase 1 module with Sony protocol knowledge
* ``frame``     - logical frame lifecycle and per-frame budgets
* ``engine``    - capture engine (one shutter transaction at a time)
* ``scheduler`` - interval / immediate dispatch, bounded queues
* ``recovery``  - bounded automatic recovery and user intervention
* ``session``   - orchestration, termination and the final summary

Requires ``phase0`` on ``sys.path`` (``reticle0`` is reused for transport).
"""

__version__ = "1.0.0"
