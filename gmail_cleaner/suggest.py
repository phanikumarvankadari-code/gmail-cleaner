"""Suggest an action per sender. The core backend is rules only (no model, no network).

Backends are pluggable. A `laya` backend is a stub until laya's runtime has been checked
(local weights? custom label set? input format?). It must never send mail data off-machine.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from .report import sender_stats

TXN = re.compile(
    r"\b(receipt|invoice|order|payment|statement|confirmation|booking|reservation|ticket|"
    r"password|verification|security alert|your account|shipped|delivery)\b", re.I)
PROMO = re.compile(
    r"(\bsale\b|% off|\bdeals?\b|\boffers?\b|discount|newsletter|digest|webinar|coupon|promo|"
    r"\bsave\b|\bfree\b|last chance|don't miss)", re.I)


@dataclass
class Suggestion:
    label: str
    action: str
    confidence: float


@dataclass
class SenderFeatures:
    sender: str
    total: int
    list_ratio: float
    one_click: bool
    templates: list[tuple[str, int]]  # (template, count)


def _share(templates: list[tuple[str, int]], rx: re.Pattern) -> float:
    n = sum(c for _, c in templates)
    return sum(c for t, c in templates if rx.search(t)) / n if n else 0.0


class RulesBackend:
    name = "rules"

    def classify(self, items: list[SenderFeatures]) -> list[Suggestion | None]:
        return [self._one(f) for f in items]

    @staticmethod
    def _one(f: SenderFeatures) -> Suggestion | None:
        if _share(f.templates, TXN) >= 0.5 and f.list_ratio < 0.5:
            return Suggestion("transactional", "keep", 0.9)
        if f.list_ratio >= 0.8:
            if _share(f.templates, PROMO) >= 0.5:
                return Suggestion("promo", "trash", 0.85)
            if f.one_click:
                return Suggestion("mailing_list", "unsub", 0.8)
            return Suggestion("mailing_list", "archive", 0.65)
        return None


class LayaBackend:
    name = "laya"

    def classify(self, items: list[SenderFeatures]) -> list[Suggestion | None]:
        raise NotImplementedError(
            "laya backend is not wired yet. First confirm laya runs locally (downloadable weights), "
            "supports your label set, and what input it expects. Until then use --backend rules."
        )


BACKENDS = {"rules": RulesBackend, "laya": LayaBackend}


def run_suggest(conn: sqlite3.Connection, backend: str = "rules", min_confidence: float = 0.6) -> int:
    clusters: dict[str, list[tuple[str, int]]] = {}
    for r in conn.execute("SELECT sender_email, template, n FROM clusters"):
        clusters.setdefault(r["sender_email"], []).append((r["template"], r["n"]))
    items = [
        SenderFeatures(r["sender_email"], r["total"], r["list_ratio"] or 0.0,
                       bool(r["one_click"]), clusters.get(r["sender_email"], []))
        for r in sender_stats(conn)
    ]
    be = BACKENDS[backend]()
    out = be.classify(items)
    rows = [
        (f.sender, s.label, s.action, s.confidence, be.name)
        for f, s in zip(items, out) if s and s.confidence >= min_confidence
    ]
    with conn:
        conn.execute("DELETE FROM suggestions")
        conn.executemany("INSERT INTO suggestions VALUES (?,?,?,?,?)", rows)
    return len(rows)
