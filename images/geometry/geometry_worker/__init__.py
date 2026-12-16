"""The geometry worker: an HTTP supervisor that runs one geometry job at a time.

Importing the package imports nothing else. The supervisor never imports an
engine; each job's child process imports the one engine it needs
(geometry_worker.child). Run it with `python -m geometry_worker`.
"""

__version__ = "0.1.0"
