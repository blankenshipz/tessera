"""Forward tournament record and paper action boundary for the Trading module.

A paper season is a package-owned, hash-chained record under ``<data_root>/tournament/``. It is
descriptive: every output carries ``evidence_class: "live_paper_descriptive"`` and says that it
decides nothing. The package places no order, moves no money and opens no network connection.
Importing it needs only the standard library and ``tessera_stats``.
"""

from tessera_trading_tournament.records import EVIDENCE_CLASS, NOTICE, TournamentRefused

__all__ = ["EVIDENCE_CLASS", "NOTICE", "TournamentRefused"]
