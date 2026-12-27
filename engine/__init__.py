"""Reticle: reliable remote capture and interval photography engine.

Module responsibilities (requirement NFR 6, separation of concerns):

* ``state``     - state enums and transition tables for all five machines
* ``policy``    - specification limits and tunables
* ``clock``     - monotonic time source (injectable for deterministic tests)
* ``camera``    - the only engine module with Sony protocol knowledge
* ``frame``     - logical frame lifecycle and per-frame budgets
* ``engine``    - capture engine (one shutter transaction at a time)
* ``scheduler`` - interval / immediate dispatch, bounded queues
* ``recovery``  - bounded automatic recovery and user intervention
* ``session``   - orchestration, termination and the final summary

Uses ``protocol`` for Sony JSON-RPC transport, discovery, and event parsing,
and ``recorder`` for JSONL session logging.
"""

__version__ = "1.0.0"
