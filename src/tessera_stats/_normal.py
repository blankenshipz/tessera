"""Standard normal and Student-t helpers (stdlib only).

The inverse normal uses Peter J. Acklam's rational approximation, refined
with one Halley step (Acklam, "An algorithm for computing the inverse normal
cumulative distribution function", 2003). The Student-t CDF uses the regularized
incomplete beta and a Lentz continued fraction (Abramowitz and Stegun 26.5,
26.7).
"""

from __future__ import annotations

import math

_SQRT2 = math.sqrt(2.0)
_SQRT2PI = math.sqrt(2.0 * math.pi)
_LOG_SQRT2PI = 0.5 * math.log(2.0 * math.pi)

# Acklam coefficients for the central region.
_A = (
    -3.969683028665376e01,
    2.209460984245205e02,
    -2.759285104469687e02,
    1.383577518672690e02,
    -3.066479806614716e01,
    2.506628277459239e00,
)
_B = (
    -5.447609879822406e01,
    1.615858368580409e02,
    -1.556989798598866e02,
    6.680131188771972e01,
    -1.328068155288572e01,
)
# Acklam coefficients for the tails.
_C = (
    -7.784894002430293e-03,
    -3.223964580411365e-01,
    -2.400758277161838e00,
    -2.549732539343734e00,
    4.374664141464968e00,
    2.938163982698783e00,
)
_D = (
    7.784695709041462e-03,
    3.224671290700398e-01,
    2.445134137142996e00,
    3.754408661907416e00,
)
_P_LOW = 0.02425
_P_HIGH = 1.0 - _P_LOW


def norm_pdf(x: float) -> float:
    """Standard normal density."""
    return math.exp(-0.5 * x * x) / _SQRT2PI


def norm_logpdf(x: float) -> float:
    """Log of the standard normal density."""
    return -0.5 * x * x - _LOG_SQRT2PI


def norm_cdf(x: float) -> float:
    """Standard normal CDF, via ``math.erf``."""
    if x > 8.0:
        return 1.0
    if x < -8.0:
        return 0.0
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def norm_sf(x: float) -> float:
    """Standard normal survival function ``1 - Φ(x)``, stable in the right tail."""
    if x < -8.0:
        return 1.0
    if x > 8.0:
        return 0.0
    return 0.5 * math.erfc(x / _SQRT2)


def norm_ppf(p: float) -> float:
    """Standard normal quantile function Φ⁻¹(p).

    Acklam's approximation plus one Halley refinement. Relative error on
    ``(0, 1)`` is typically below 1e-12; endpoints map to ±∞.
    """
    if p == 0.0:
        return -math.inf
    if p == 1.0:
        return math.inf
    if not 0.0 < p < 1.0:
        raise ValueError(f"norm_ppf argument must be in [0, 1], got {p!r}")

    if p < _P_LOW:
        q = math.sqrt(-2.0 * math.log(p))
        x = (((((_C[0] * q + _C[1]) * q + _C[2]) * q + _C[3]) * q + _C[4]) * q + _C[5]) / (
            (((_D[0] * q + _D[1]) * q + _D[2]) * q + _D[3]) * q + 1.0
        )
    elif p <= _P_HIGH:
        q = p - 0.5
        r = q * q
        x = (
            (((((_A[0] * r + _A[1]) * r + _A[2]) * r + _A[3]) * r + _A[4]) * r + _A[5])
            * q
            / (((((_B[0] * r + _B[1]) * r + _B[2]) * r + _B[3]) * r + _B[4]) * r + 1.0)
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(
            (((((_C[0] * q + _C[1]) * q + _C[2]) * q + _C[3]) * q + _C[4]) * q + _C[5])
            / ((((_D[0] * q + _D[1]) * q + _D[2]) * q + _D[3]) * q + 1.0)
        )

    # One Halley step: x <- x - f/f' / (1 - (f''/(2 f')) (f/f')).
    # f = Φ(x) - p, f' = φ(x), f'' = -x φ(x).
    pdf = norm_pdf(x)
    if pdf == 0.0:
        return x
    cdf = norm_cdf(x)
    ratio = (cdf - p) / pdf
    x = x - ratio / (1.0 + 0.5 * x * ratio)
    return x


def _betacf(a: float, b: float, x: float, *, max_iter: int = 200, eps: float = 1e-14) -> float:
    """Continued fraction for the incomplete beta, Lentz's algorithm."""
    tiny = 1e-30
    am = 1.0
    bm = 1.0
    az = 1.0
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    bz = 1.0 - qab * x / qap
    if abs(bz) < tiny:
        bz = tiny
    for m in range(1, max_iter + 1):
        em = float(m)
        tem = em + em
        d = em * (b - em) * x / ((qam + tem) * (a + tem))
        ap = az + d * am
        bp = bz + d * bm
        d = -(a + em) * (qab + em) * x / ((a + tem) * (qap + tem))
        app = ap + d * az
        bpp = bp + d * bz
        if abs(bpp) < tiny:
            bpp = tiny
        aold = az
        am = ap / bpp
        bm = bp / bpp
        az = app / bpp
        bz = 1.0
        if abs(az - aold) < eps * abs(az):
            return az
    return az


def regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    """Regularized incomplete beta I_x(a, b) for x in [0, 1], a>0, b>0."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    if a <= 0.0 or b <= 0.0:
        raise ValueError("incomplete-beta parameters a and b must be positive")
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: float) -> float:
    """Student-t CDF with ``df`` degrees of freedom."""
    if df <= 0.0:
        raise ValueError("degrees of freedom must be positive")
    if not math.isfinite(t):
        if t == math.inf:
            return 1.0
        if t == -math.inf:
            return 0.0
        raise ValueError("t must be finite or ±inf")
    if t == 0.0:
        return 0.5
    # I_{df/(df+t²)}(df/2, 1/2) = P(|T| > |t|) * something; see A&S 26.7.2.
    x = df / (df + t * t)
    ib = regularized_incomplete_beta(x, df / 2.0, 0.5)
    if t > 0.0:
        return 1.0 - 0.5 * ib
    return 0.5 * ib


def t_sf(t: float, df: float) -> float:
    """Student-t survival function ``1 - F(t)``."""
    return 1.0 - t_cdf(t, df)


def two_sided_p_from_z(z: float) -> float:
    """Two-sided normal p-value for a z statistic."""
    return 2.0 * norm_sf(abs(z))


def one_sided_p_from_z(z: float, *, alternative: str = "greater") -> float:
    """One-sided normal p-value."""
    if alternative == "greater":
        return norm_sf(z)
    if alternative == "less":
        return norm_cdf(z)
    raise ValueError("alternative must be 'greater' or 'less'")
