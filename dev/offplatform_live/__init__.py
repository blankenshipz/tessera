"""Opt-in Tier 2 harness: an off-platform peer talks to a hosted agent across real processes.

``run.py`` is the command line and the plan (a dry run unless ``--run``); ``live.py`` starts the
processes. The default test suite runs the dry run and imports ``live.py`` to check its cleanup
and report with the steps replaced. It never runs the live ``--run`` path against real services.
"""
