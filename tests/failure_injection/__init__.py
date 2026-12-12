"""Failure-injection helpers for the channel self-heal test suite.

Three injectors live in this package:

* :mod:`inject_hl7_disconnect`  — SIGUSR1 closes the listening socket of a
  mock MLLP server; the next resume tick sees ``ConnectionRefusedError``.
* :mod:`inject_heartbeat_loss`  — mock probe server accepts the connection
  but never sends back an ACK; the probe times out (30s by default).
* :mod:`inject_queue_overflow`  — writes 100+ empty spill files into
  ``var/queue/{channel}/`` to trigger the cleanup self-heal path.

Each injector exposes a small ``inject(...)`` callable plus a
``teardown(...)`` so the tests in :mod:`tests.test_failure_injection`
can compose them and assert on the resulting state machine transitions
and ``channel_*.jsonl`` heartbeat lines.
"""
