"""Reference checks for the stdlib normal and Student-t helpers."""

from __future__ import annotations

import math

import pytest

from tessera_stats._normal import (
    norm_cdf,
    norm_pdf,
    norm_ppf,
    norm_sf,
    regularized_incomplete_beta,
    t_cdf,
)


def test_norm_pdf_at_zero() -> None:
    assert norm_pdf(0.0) == pytest.approx(1.0 / math.sqrt(2.0 * math.pi))


def test_norm_cdf_known_values() -> None:
    assert norm_cdf(0.0) == pytest.approx(0.5)
    assert norm_cdf(-8.0) == pytest.approx(0.0, abs=1e-15)
    assert norm_cdf(8.0) == pytest.approx(1.0, abs=1e-15)
    assert norm_cdf(1.96) == pytest.approx(0.9750021048517795, rel=1e-12)
    assert norm_sf(1.96) == pytest.approx(1.0 - norm_cdf(1.96), rel=1e-12)


def test_norm_ppf_is_inverse_of_cdf() -> None:
    # Acklam (2003).  Φ⁻¹(0.975) = 1.959963984540...
    assert norm_ppf(0.975) == pytest.approx(1.959963984540054, rel=1e-12)
    assert norm_ppf(0.5) == pytest.approx(0.0, abs=1e-15)
    assert norm_ppf(0.025) == pytest.approx(-1.959963984540054, rel=1e-12)
    assert norm_ppf(0.0) == -math.inf
    assert norm_ppf(1.0) == math.inf
    for p in (0.001, 0.1, 0.37, 0.8, 0.999):
        assert norm_cdf(norm_ppf(p)) == pytest.approx(p, rel=1e-12, abs=1e-12)


def test_norm_ppf_rejects_out_of_range() -> None:
    with pytest.raises(ValueError):
        norm_ppf(-0.1)
    with pytest.raises(ValueError):
        norm_ppf(1.1)


def test_student_t_df_one_is_cauchy() -> None:
    # t_1 is standard Cauchy; F(1) = 0.75, F(0) = 0.5.
    assert t_cdf(0.0, 1.0) == pytest.approx(0.5)
    assert t_cdf(1.0, 1.0) == pytest.approx(0.75, rel=1e-12)
    assert t_cdf(-1.0, 1.0) == pytest.approx(0.25, rel=1e-12)


def test_student_t_quantile_table() -> None:
    # Standard two-sided 95% critical values (inverse checked via the CDF).
    assert t_cdf(2.2281388519649385, 10) == pytest.approx(0.975, abs=1e-10)
    assert t_cdf(12.706204736432095, 1) == pytest.approx(0.975, abs=1e-10)


def test_incomplete_beta_known_values() -> None:
    # I_x(1, 1) = x; I_{1/2}(1, 1) = 1/2.
    assert regularized_incomplete_beta(0.3, 1.0, 1.0) == pytest.approx(0.3)
    assert regularized_incomplete_beta(0.0, 2.0, 3.0) == 0.0
    assert regularized_incomplete_beta(1.0, 2.0, 3.0) == 1.0
