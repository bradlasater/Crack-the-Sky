"""Crack the Sky: Massive.com (ex-Polygon.io) options data ingestion.

Subpackages:
    common:  shared config, HTTP client, market gate, landing writers, CLI runner.
    schemas: pyarrow schemas for every landed dataset.
    jobs:    ingestion jobs run by systemd timers (python -m ingest.jobs.<name>).
"""

__version__ = "0.1.0"
