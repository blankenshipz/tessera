"""Stage entrypoint of the synthetic-only LightGBM diagnostic arm: pre-registration in, JSON out.

It synthesizes every pre-registered panel, fits the learned objective with LightGBM, and judges it
by the smoothing control's cut rules against the plain ridge and its smoothed scores. It reads no
data: its only input file is the pre-registration. See README.md.

LightGBM and NumPy are imported here, in ``lightgbm_fitter``, and nowhere else. A refusal prints
``code: detail`` on stderr and exits 2.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tessera_trading_diagnostics import (
    EVIDENCE,
    DiagnosticsRefused,
    LightGBMFitter,
    cli,
    parse_json,
)
from tessera_trading_diagnostics.persistence import ModelSetup
from tessera_trading_diagnostics.smoothing_control import run_fitted_control

RUN_FORMAT = "tessera-trading-diagnostics-lightgbm-run-v1"


def lightgbm_fitter() -> LightGBMFitter:
    """The fitter with the real library. It still takes only pre-registered synthetic data."""
    try:
        import lightgbm
        import numpy
    except (ImportError, OSError) as error:  # OSError: a system library it loads is missing
        raise DiagnosticsRefused(
            "lightgbm_unavailable", f"cannot import LightGBM and NumPy ({type(error).__name__})"
        ) from None

    def train(
        features: Sequence[Sequence[float]],
        labels: Sequence[float],
        params: Mapping[str, Any],
        num_boost_round: int,
    ):
        data = lightgbm.Dataset(numpy.asarray(features, dtype=float), numpy.asarray(labels))
        booster = lightgbm.train(dict(params), data, num_boost_round=num_boost_round)

        def predict(matrix: Sequence[Sequence[float]]) -> list[float]:
            return [float(value) for value in booster.predict(numpy.asarray(matrix, dtype=float))]

        return predict

    return LightGBMFitter(train, f"lightgbm {lightgbm.__version__}")


def require_synthetic_file(path: Path) -> None:
    """A file that declares other evidence gets the fitter's own refusal code."""
    raw = parse_json(path.read_bytes())
    if isinstance(raw, dict) and raw.get("evidence", EVIDENCE) != EVIDENCE:
        raise DiagnosticsRefused("not_synthetic", f"this stage runs on {EVIDENCE} evidence only")


def lightgbm_arm(arguments: argparse.Namespace) -> dict[str, Any]:
    require_synthetic_file(arguments.prereg)
    prereg, config = cli.study_inputs(arguments)
    report = run_fitted_control(
        prereg,
        fitter=lightgbm_fitter(),
        expected_digest=arguments.expected_digest,
        setup=ModelSetup(arguments.train_sessions, arguments.ridge_penalty),
        cost_bps_per_side=config.cost_bps_per_side,
        limits=cli.LIMITS,
    )
    return {
        "format": RUN_FORMAT,
        "evidence": EVIDENCE,
        "diagnostic_only": True,
        "report": report.to_mapping(),
        "report_digest": report.digest,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="trading-diagnostics-lightgbm", description=__doc__.split("\n")[0]
    )
    cli.persistence_options(parser)
    parser.set_defaults(action=lightgbm_arm)
    return cli.run_action(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
