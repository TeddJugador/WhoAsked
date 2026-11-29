"""Payment allocation (spec 5.6): properties and worked examples."""

from __future__ import annotations

import itertools
import random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from finance.fees.allocation import Allocation, OpenInvoice, allocate

invoices_strategy = st.lists(
    st.builds(
        OpenInvoice,
        invoice_id=st.text("ABCDEF0123", min_size=3, max_size=6),
        due_date=st.sampled_from(["2027-02-14", "2027-03-03", "2027-05-01"]),
        issued_at=st.sampled_from(["2027-01-15T08:00:00.000Z", "2027-02-01T08:00:00.000Z"]),
        outstanding_minor=st.integers(0, 2_000_000),
    ),
    max_size=6,
    unique_by=lambda i: i.invoice_id,
)


@given(st.integers(1, 5_000_000), invoices_strategy)
def test_money_is_conserved_and_never_over_allocated(
    amount: int, invoices: list[OpenInvoice]
) -> None:
    allocations, credit = allocate(amount, invoices)
    assert sum(a.amount_minor for a in allocations) + credit == amount
    outstanding = {i.invoice_id: i.outstanding_minor for i in invoices}
    for allocation in allocations:
        assert 0 < allocation.amount_minor <= outstanding[allocation.invoice_id]
    # Credit only remains once every invoice is fully paid.
    if credit > 0:
        assert sum(a.amount_minor for a in allocations) == sum(outstanding.values())


@given(st.integers(1, 5_000_000), invoices_strategy)
def test_oldest_first(amount: int, invoices: list[OpenInvoice]) -> None:
    allocations, _ = allocate(amount, invoices)
    order = sorted(
        (i for i in invoices if i.outstanding_minor > 0),
        key=lambda i: (i.due_date, i.issued_at, i.invoice_id),
    )
    paid = {a.invoice_id: a.amount_minor for a in allocations}
    # No later invoice gets money while an earlier one still has some outstanding.
    for earlier, later in itertools.pairwise(order):
        if later.invoice_id in paid:
            assert paid.get(earlier.invoice_id) == earlier.outstanding_minor


@given(st.integers(1, 5_000_000), invoices_strategy, st.randoms(use_true_random=False))
def test_listing_order_never_matters(
    amount: int, invoices: list[OpenInvoice], rnd: random.Random
) -> None:
    shuffled = list(invoices)
    rnd.shuffle(shuffled)
    assert allocate(amount, invoices) == allocate(amount, shuffled)


def test_worked_example() -> None:
    term1 = OpenInvoice("INV-T1", "2027-02-14", "2027-01-15T08:00:00.000Z", 300_000)
    term2 = OpenInvoice("INV-T2", "2027-05-01", "2027-04-10T08:00:00.000Z", 1_300_000)
    # R5,000 pays the R3,000 left on term 1, then R2,000 towards term 2.
    assert allocate(500_000, [term2, term1]) == (
        [Allocation("INV-T1", 300_000), Allocation("INV-T2", 200_000)],
        0,
    )
    # R20,000 clears both and leaves R4,000 credit for the next invoice.
    assert allocate(2_000_000, [term1, term2]) == (
        [Allocation("INV-T1", 300_000), Allocation("INV-T2", 1_300_000)],
        400_000,
    )
    assert allocate(100_000, []) == ([], 100_000)  # a prepayment: all credit


@pytest.mark.parametrize("bad", [0, -1, 1.5, True])
def test_payments_are_positive_integers(bad: object) -> None:
    with pytest.raises(ValueError, match="positive"):
        allocate(bad, [])  # type: ignore[arg-type]
