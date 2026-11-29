"""Allocating a payment to invoices (spec 5.6). A pure function.

Oldest outstanding invoice first: by due date, then issue time, then invoice ID (so the
order never depends on how invoices were listed). Whatever is left becomes account
credit, which is applied automatically to the next invoice issued.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class OpenInvoice:
    invoice_id: str
    due_date: str  # ISO date
    issued_at: str  # ISO timestamp
    outstanding_minor: int


@dataclass(frozen=True)
class Allocation:
    invoice_id: str
    amount_minor: int


def allocate(amount_minor: int, invoices: Sequence[OpenInvoice]) -> tuple[list[Allocation], int]:
    """Returns (allocations, credit left over)."""
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
        raise ValueError("payments are positive integer minor units")
    remaining = amount_minor
    allocations: list[Allocation] = []
    for invoice in sorted(invoices, key=lambda i: (i.due_date, i.issued_at, i.invoice_id)):
        if remaining == 0:
            break
        if invoice.outstanding_minor <= 0:
            continue
        take = min(remaining, invoice.outstanding_minor)
        allocations.append(Allocation(invoice.invoice_id, take))
        remaining -= take
    return allocations, remaining
