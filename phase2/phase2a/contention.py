"""Standalone CPU-contention generator for Phase 2A workloads.

Spawns ``--workers`` busy-loop child processes to saturate host CPU cores while
Reticle runs in its own isolated worker process. Exits cleanly when terminated.
"""

from __future__ import annotations

import argparse
import multiprocessing
import os
import signal
import time


def _burn(stop_event) -> None:
    x = 1.0001
    while not stop_event.is_set():
        # Tight pure-CPU math loop without allocating memory.
        for _ in range(50_000):
            x = (x * 1.000001 + 0.000001) % 1_000_003.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CPU contention burner for Phase 2A benchmarks")
    parser.add_argument("--workers", type=int, default=max(1, os.cpu_count() or 1))
    args = parser.parse_args(argv)

    stop_event = multiprocessing.Event()

    def _handle_stop(_signum, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    procs = [
        multiprocessing.Process(target=_burn, args=(stop_event,), daemon=True)
        for _ in range(max(1, args.workers))
    ]
    for p in procs:
        p.start()
    print(f"CONTENTION_READY workers={len(procs)}", flush=True)

    try:
        while not stop_event.is_set():
            time.sleep(0.1)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        stop_event.set()
        for p in procs:
            p.join(timeout=1.0)
            if p.is_alive():
                p.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
