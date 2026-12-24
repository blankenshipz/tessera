"""The market model in PyTorch: factorized date and stock attention, one direct head per horizon.

``forward`` reads a whole history at once, ``[T, N, F]`` with a ``[T, N]`` mask, and returns
``{horizon: [T, N]}``. ``step`` reads one session and the :class:`History` of the sessions before
it, and returns that session's scores. They share weights and layer blocks but not the way the past
is selected: ``forward`` masks a full lag matrix and ``step`` holds only the past it may see.

Shape and parameter count are those of ``MarketModelSpec``. Everything runs in float64 on the CPU,
where the two forms differ only by rounding far below any difference between two scores.
"""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Mapping
from dataclasses import dataclass

import torch
from tessera_trading_marketmodel import (
    MarketModelRefused,
    MarketModelSpec,
    TargetBatch,
    TokenBatch,
    check_batch,
    spec_digest,
)
from torch import Tensor, nn

DTYPE = torch.float64
LAG_BIAS_STD = 0.02
LEARNING_RATE = 1e-4


@dataclass(frozen=True)
class LayerHistory:
    """One layer's date-attention keys and values, ``[sessions, stocks, heads, head_dim]``."""

    keys: Tensor
    values: Tensor


@dataclass(frozen=True)
class History:
    """The last ``context_sessions - 1`` sessions, oldest first, of the stocks seen in them."""

    last_session: str | None
    entities: tuple[str, ...]
    present: Tensor  # [sessions, stocks]
    layers: tuple[LayerHistory, ...]


class Attention(nn.Module):
    """Projections and the weighted sum. The caller says which keys each query may read."""

    def __init__(self, d_model: int, n_heads: int) -> None:
        super().__init__()
        self.n_heads = n_heads
        self.query = nn.Linear(d_model, d_model)
        self.key = nn.Linear(d_model, d_model)
        self.value = nn.Linear(d_model, d_model)
        self.output = nn.Linear(d_model, d_model)

    def split(self, x: Tensor) -> Tensor:
        """``[..., d]`` as ``[..., heads, head_dim]``."""
        return x.unflatten(-1, (self.n_heads, -1))

    def attend(
        self, q: Tensor, k: Tensor, v: Tensor, allowed: Tensor, bias: Tensor | None = None
    ) -> Tensor:
        """``q`` is ``[B, Q, heads, h]``, ``k`` and ``v`` are ``[B, K, heads, h]``, ``allowed`` is
        ``[B, Q, K]`` with at least one key per query, and ``bias`` is ``[heads, Q, K]``."""
        q, k, v = (item.transpose(1, 2) for item in (q, k, v))
        scores = q @ k.transpose(-1, -2) / math.sqrt(q.shape[-1])
        if bias is not None:
            scores = scores + bias
        weights = scores.masked_fill(~allowed.unsqueeze(1), -math.inf).softmax(-1)
        return self.output((weights @ v).transpose(1, 2).flatten(-2))


class Layer(nn.Module):
    """Date attention, stock attention, feed-forward; each pre-norm with a residual."""

    def __init__(self, spec: MarketModelSpec) -> None:
        super().__init__()
        d = spec.d_model
        self.context = spec.context_sessions
        self.date_norm, self.stock_norm, self.ffn_norm = (nn.LayerNorm(d) for _ in range(3))
        self.date_attention = Attention(d, spec.n_heads)
        self.stock_attention = Attention(d, spec.n_heads)
        # Not zeros: with those, a lag read at the wrong index would change nothing until trained.
        self.lag_bias = nn.Parameter(
            torch.randn(spec.n_heads, spec.context_sessions) * LAG_BIAS_STD
        )
        self.expand = nn.Linear(d, spec.ffn_dim)
        self.contract = nn.Linear(spec.ffn_dim, d)
        self.dropout = nn.Dropout(spec.dropout)

    def forward(self, x: Tensor, mask: Tensor) -> Tensor:
        """All sessions at once. A query reads its own stock at lags 0 to ``context - 1``."""
        length = x.shape[0]
        days = torch.arange(length)
        lag = days[:, None] - days[None, :]  # query session less key session
        causal = (lag >= 0) & (lag < self.context)
        by_stock = mask.transpose(0, 1)
        # An absent query reads only itself, so that no softmax is over nothing; ``_across`` and
        # the mask below then discard what it gives.
        allowed = causal & by_stock[:, None, :] & by_stock[:, :, None]
        allowed = allowed | torch.eye(length, dtype=torch.bool)
        normed = self.date_norm(x).transpose(0, 1)
        attention = self.date_attention
        q, k, v = (attention.split(f(normed)) for f in self._projections())
        bias = self.lag_bias[:, lag.clamp(0, self.context - 1)]
        read = attention.attend(q, k, v, allowed, bias).transpose(0, 1)
        return self._across(x + self.dropout(read) * mask.unsqueeze(-1), mask)

    def step(self, x: Tensor, past: LayerHistory, seen: Tensor) -> tuple[Tensor, Tensor, Tensor]:
        """One session's present stocks, ``[n, d]``, after ``past``, ``[H, n, heads, h]``, of which
        ``seen`` ``[H, n]`` marks the sessions a stock was present. Also returns its key and
        value for the next session."""
        normed = self.date_norm(x)
        attention = self.date_attention
        q, k, v = (attention.split(f(normed)) for f in self._projections())
        keys = torch.cat([past.keys, k.unsqueeze(0)]).transpose(0, 1)
        values = torch.cat([past.values, v.unsqueeze(0)]).transpose(0, 1)
        today = torch.ones(1, x.shape[0], dtype=torch.bool)
        allowed = torch.cat([seen, today]).transpose(0, 1).unsqueeze(1)
        bias = self.lag_bias[:, : keys.shape[1]].flip(-1).unsqueeze(1)  # oldest first
        read = attention.attend(q.unsqueeze(1), keys, values, allowed, bias).squeeze(1)
        out = self._across((x + self.dropout(read)).unsqueeze(0), today).squeeze(0)
        return out, k, v

    def _projections(self) -> tuple[nn.Linear, nn.Linear, nn.Linear]:
        return self.date_attention.query, self.date_attention.key, self.date_attention.value

    def _across(self, x: Tensor, mask: Tensor) -> Tensor:
        """Stock attention within each session, then the feed-forward block. ``x`` is
        ``[T, N, d]``; an absent stock is never read and stays zero."""
        allowed = mask[:, None, :] & mask[:, :, None]
        allowed = allowed | torch.eye(mask.shape[1], dtype=torch.bool)
        normed = self.stock_norm(x)
        attention = self.stock_attention
        q, k, v = (
            attention.split(f(normed)) for f in (attention.query, attention.key, attention.value)
        )
        present = mask.unsqueeze(-1)
        x = x + self.dropout(attention.attend(q, k, v, allowed)) * present
        hidden = self.contract(nn.functional.gelu(self.expand(self.ffn_norm(x))))
        return (x + self.dropout(hidden)) * present


class MarketModelTransformer(nn.Module):
    """Build one with :func:`seeded_model`, so that its weights follow from a seed."""

    def __init__(self, spec: MarketModelSpec) -> None:
        super().__init__()
        self.spec = spec
        self.input_projection = nn.Linear(spec.input_dim, spec.d_model)
        self.layers = nn.ModuleList(Layer(spec) for _ in range(spec.n_layers))
        self.final_norm = nn.LayerNorm(spec.d_model)
        self.heads = nn.ModuleDict({str(h): nn.Linear(spec.d_model, 1) for h in spec.horizons})
        self.to(DTYPE)
        count = sum(parameter.numel() for parameter in self.parameters())
        if count != spec.parameter_count():
            raise MarketModelRefused(
                "parameter_count_mismatch", f"{count} parameters, not {spec.parameter_count()}"
            )

    def forward(self, values: Tensor, mask: Tensor) -> dict[int, Tensor]:
        """``{horizon: [T, N]}``. A score where ``mask`` is false is zero and means nothing."""
        x = self.input_projection(values) * mask.unsqueeze(-1)
        for layer in self.layers:
            x = layer(x, mask)
        return {h: scores * mask for h, scores in self._read(x).items()}

    def _read(self, x: Tensor) -> dict[int, Tensor]:
        x = self.final_norm(x)
        return {h: self.heads[str(h)](x).squeeze(-1) for h in self.spec.horizons}

    # -- one session at a time -------------------------------------------------------------

    def empty_history(self) -> History:
        spec = self.spec
        blank = torch.zeros(0, 0, spec.n_heads, spec.d_model // spec.n_heads, dtype=DTYPE)
        layers = tuple(LayerHistory(blank, blank) for _ in self.layers)
        return History(None, (), torch.zeros(0, 0, dtype=torch.bool), layers)

    def step(
        self, session: str, entities: tuple[str, ...], values: Tensor, history: History
    ) -> tuple[dict[int, Tensor], History]:
        """The scores ``{horizon: [n]}`` of the ``entities`` present on ``session``, sorted, from
        their tokens ``[n, F]``, and the history for the next session."""
        if history.last_session is not None and session <= history.last_session:
            raise MarketModelRefused(
                "session_misaligned", f"{session} does not follow {history.last_session}"
            )
        width = tuple(sorted({*history.entities, *entities}))
        place = {entity: index for index, entity in enumerate(width)}
        old = torch.tensor([place[entity] for entity in history.entities], dtype=torch.long)
        now = torch.tensor([place[entity] for entity in entities], dtype=torch.long)

        def widen(stored: Tensor) -> Tensor:
            out = stored.new_zeros(stored.shape[0], len(width), *stored.shape[2:])
            out[:, old] = stored
            return out

        def append(stored: Tensor, today: Tensor) -> Tensor:
            row = stored.new_zeros(1, *stored.shape[1:])
            row[0, now] = today
            kept = self.spec.context_sessions - 1
            joined = torch.cat([stored, row])
            return joined[max(0, joined.shape[0] - kept) :]

        present = widen(history.present)
        x = self.input_projection(values)
        layers = []
        for layer, stored in zip(self.layers, history.layers, strict=True):
            keys, held = widen(stored.keys), widen(stored.values)
            past = LayerHistory(keys[:, now], held[:, now])
            if entities:
                x, k, v = layer.step(x, past, present[:, now])
            else:
                k = v = keys.new_zeros(0, *keys.shape[2:])
            layers.append(LayerHistory(append(keys, k), append(held, v)))
        present = append(present, torch.ones(len(entities), dtype=torch.bool))
        # Forget a stock once it has left the window, so that the state stays bounded.
        kept = present.any(0).nonzero().squeeze(-1)
        after = History(
            session,
            tuple(width[index] for index in kept.tolist()),
            present[:, kept],
            tuple(LayerHistory(item.keys[:, kept], item.values[:, kept]) for item in layers),
        )
        return self._read(x), after


# -- tensors, seeds and digests ----------------------------------------------------------------


def batch_tensors(batch: TokenBatch) -> tuple[Tensor, Tensor]:
    values = torch.tensor(batch.values, dtype=DTYPE).reshape(batch.shape)
    return values, torch.tensor(batch.mask, dtype=torch.bool).reshape(batch.shape[:2])


def seeded_model(spec: MarketModelSpec, seed: int) -> MarketModelTransformer:
    """The model whose initial weights ``seed`` gives. The global generator is left as it was."""
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(seed)
        return MarketModelTransformer(spec)


def weights_digest(model: MarketModelTransformer) -> str:
    """sha256 over the specification's digest and every parameter's name, shape and exact value."""
    found = hashlib.sha256(spec_digest(model.spec).encode("ascii"))
    for name, value in sorted(model.state_dict().items()):
        flat = value.detach().to(torch.float64).flatten().tolist()
        found.update(f"{name}{tuple(value.shape)}".encode("ascii"))
        found.update(struct.pack(f"<{len(flat)}d", *flat))
    return found.hexdigest()


# -- training ------------------------------------------------------------------------------------


def masked_loss(
    scores: Mapping[int, Tensor], targets: Mapping[int, Tensor], masks: Mapping[int, Tensor]
) -> Tensor:
    """The sum over horizons of the mean squared error on the labelled stocks."""
    total = torch.zeros((), dtype=DTYPE)
    for horizon, score in scores.items():
        mask = masks[horizon]
        if not mask.any():
            raise MarketModelRefused("labels_empty", f"no {horizon}-session label has matured")
        total = total + (score - targets[horizon])[mask].square().mean()
    return total


def train_steps(
    model: MarketModelTransformer,
    batch: TokenBatch,
    targets: TargetBatch,
    *,
    steps: int,
    seed: int,
    learning_rate: float = LEARNING_RATE,
) -> list[float]:
    """Train ``model`` in place on one full batch and return the loss before each step.

    Both batches must carry the synthetic admission that ``training_batch`` gives them; any other
    is refused before the model is touched. ``seed`` drives dropout, the only random part."""
    check_batch(batch, targets)
    if (batch.sessions, batch.entities) != (targets.sessions, targets.entities):
        raise MarketModelRefused("label_misaligned", "the targets are on another grid")
    values, mask = batch_tensors(batch)
    shape = batch.shape[:2]
    wanted = {h: torch.tensor(v, dtype=DTYPE).reshape(shape) for h, v in targets.values.items()}
    usable = {h: torch.tensor(m, dtype=torch.bool).reshape(shape) for h, m in targets.mask.items()}
    optimizer = torch.optim.Adam(model.parameters(), lr=learning_rate, foreach=False)
    losses = []
    model.train()
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(seed)
        for _ in range(steps):
            optimizer.zero_grad(set_to_none=True)
            loss = masked_loss(model(values, mask), wanted, usable)
            loss.backward()
            optimizer.step()
            losses.append(loss.item())
    model.eval()
    return losses
