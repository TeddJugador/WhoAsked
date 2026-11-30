"""Daily reconciliation (spec 7.4): our postings against the ledger's own records.

Ledger item shapes, from its source (src/lambdas/ingestion.py at the contract commit):
transactions are PK = SK = EVENT#<postingId> with amount, currency, source_account,
destination_account and an epoch-seconds timestamp, indexed by GSI1 (GSI1PK =
"STATUS#COMPLETED", GSI1SK = "TS#<epoch>": a string, which sorts correctly while epochs
have ten digits, i.e. until 2286). Accounts are PK = ACCOUNT#<id>, SK = METADATA, balance.

Per school, for the previous UTC day:
1. Every posting we marked POSTED that day must be in the ledger, identical.
2. Every ledger transaction that day for this school must be one we marked POSTED.
   Each side is looked up individually in the other, so a posting recorded just before
   midnight and applied just after is not a false mismatch.
3. Every school account's ledger balance must equal its opening balance plus the sum of
   all our POSTED postings into it, minus those out of it.
Any difference: the ReconciliationMismatch metric (alarm) and a report in the finance
bucket. The ledger is only ever read here.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from finance.ledger.accounts import chart_of_accounts
from finance.ledger.money import MoneyError, from_major
from finance.metrics import MetricsSink
from finance.postings import POSTING_ITEM_TYPE
from finance.store import DynamoClient, from_item, latest_config, query_all, to_item

LEDGER_INDEX = "GSI1"
STUCK_AFTER = timedelta(hours=1)
POSTED_INDEX = "PostingsByStatus"


@dataclass(frozen=True)
class Transfer:
    amount_minor: int
    currency: str
    source: str
    destination: str


@dataclass
class Report:
    school_id: str
    day: str
    missing_in_ledger: list[str] = field(
        default_factory=list
    )  # we say POSTED; the ledger hasn't it
    missing_here: list[str] = field(default_factory=list)  # the ledger has it; we don't say POSTED
    different: list[dict[str, Any]] = field(default_factory=list)
    balances: list[dict[str, Any]] = field(default_factory=list)
    # PENDING for over STUCK_AFTER: never applied, so on neither side. scripts/finance_ops.py
    # requeue-postings sends them again (the ledger deduplicates).
    stuck_pending: list[str] = field(default_factory=list)
    checked_postings: int = 0

    @property
    def mismatches(self) -> int:
        found = (
            self.missing_in_ledger,
            self.missing_here,
            self.different,
            self.balances,
            self.stuck_pending,
        )
        return sum(len(items) for items in found)


def compare(
    posting_id: str, ours: Transfer | None, theirs: Transfer | None, report: Report
) -> None:
    if ours is not None and theirs is None:
        report.missing_in_ledger.append(posting_id)
    elif ours is None and theirs is not None:
        report.missing_here.append(posting_id)
    elif ours != theirs:
        report.different.append(
            {
                "postingId": posting_id,
                "ours": asdict(ours) if ours else None,
                "ledger": asdict(theirs) if theirs else None,
            }
        )


def expected_balances(opening: Mapping[str, int], postings: list[Transfer]) -> dict[str, int]:
    balances = defaultdict(int, opening)
    for p in postings:
        balances[p.source] -= p.amount_minor
        balances[p.destination] += p.amount_minor
    return dict(balances)


@dataclass
class Reconciler:
    dynamodb: DynamoClient
    finance_table: str
    ledger_table: str
    write_report: Callable[[str, str], None]  # (key, JSON)
    metrics: MetricsSink
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def run(self) -> dict[str, int]:
        day = self.now().date() - timedelta(days=1)
        total = 0
        for school in query_all(self.dynamodb, self.finance_table, "SCHOOLS"):
            report = self.reconcile(school["SK"], day)
            total += report.mismatches
        return {"mismatches": total}

    # --- reading each side ----------------------------------------------------------------

    def _ledger_transfer(self, posting_id: str) -> Transfer | None:
        item = self.dynamodb.get_item(
            TableName=self.ledger_table,
            Key=to_item({"PK": f"EVENT#{posting_id}", "SK": f"EVENT#{posting_id}"}),
            ConsistentRead=True,
        ).get("Item")
        if not item:
            return None
        data = from_item_exact(item)
        return Transfer(
            _minor(data["amount"], data["currency"]),
            data["currency"],
            data["source_account"],
            data["destination_account"],
        )

    def _our_transfer(self, sid: str, posting_id: str) -> Transfer | None:
        item = self.dynamodb.get_item(
            TableName=self.finance_table,
            Key=to_item({"PK": f"SCHOOL#{sid}#POSTING#{posting_id}", "SK": "META"}),
            ConsistentRead=True,
        ).get("Item")
        if not item:
            return None
        data = from_item(item)
        return _transfer(data) if data.get("status") == "POSTED" else None

    def _query(
        self, table: str, index: str, condition: str, values: dict[str, Any]
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "TableName": table,
            "IndexName": index,
            "KeyConditionExpression": condition,
            "ExpressionAttributeValues": to_item(values),
        }
        items: list[dict[str, Any]] = []
        while True:
            page = self.dynamodb.query(**kwargs)
            items.extend(page["Items"])
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    # --- one school, one day ----------------------------------------------------------------------

    def reconcile(self, sid: str, day: date) -> Report:
        currency = latest_config(self.dynamodb, self.finance_table, sid)["currency"]
        report = Report(sid, day.isoformat())
        start = datetime.combine(day, time(0), UTC)
        end = start + timedelta(days=1)

        # Ours, POSTED that day (PostingsByStatus: GSI4SK = <updatedAt ISO>#<postingId>).
        posted_today = [
            from_item(i)
            for i in self._query(
                self.finance_table,
                POSTED_INDEX,
                "GSI4PK = :pk AND GSI4SK BETWEEN :a AND :b",
                {
                    ":pk": f"SCHOOL#{sid}#POSTINGS#POSTED",
                    ":a": start.isoformat()[:19],
                    ":b": end.isoformat()[:19],
                },
            )
        ]
        # The ledger's that day, for this school (no tenants in its index: filter by ID prefix).
        ledger_today = [
            from_item_exact(i)
            for i in self._query(
                self.ledger_table,
                LEDGER_INDEX,
                "GSI1PK = :pk AND GSI1SK BETWEEN :a AND :b",
                {
                    ":pk": "STATUS#COMPLETED",
                    ":a": f"TS#{int(start.timestamp())}",
                    ":b": f"TS#{int(end.timestamp()) - 1}",
                },
            )
        ]
        ids = {p["postingId"] for p in posted_today} | {
            str(t["PK"]).removeprefix("EVENT#")
            for t in ledger_today
            if str(t["PK"]).startswith(f"EVENT#{sid}:")
        }
        for posting_id in sorted(ids):
            compare(
                posting_id,
                self._our_transfer(sid, posting_id),
                self._ledger_transfer(posting_id),
                report,
            )
        report.checked_postings = len(ids)

        # Balances: opening balance plus every POSTED posting, against the ledger's balance.
        everything = [
            _transfer(from_item(i))
            for i in self._query(
                self.finance_table,
                POSTED_INDEX,
                "GSI4PK = :pk",
                {":pk": f"SCHOOL#{sid}#POSTINGS#POSTED"},
            )
        ]
        config = latest_config(self.dynamodb, self.finance_table, sid)
        opening = {
            a.account_id: _minor(a.opening_balance_major, currency)
            for a in chart_of_accounts(sid, tuple(config.get("paymentProviders", [])))
        }
        for account, expected in sorted(expected_balances(opening, everything).items()):
            item = self.dynamodb.get_item(
                TableName=self.ledger_table,
                Key=to_item({"PK": f"ACCOUNT#{account}", "SK": "METADATA"}),
                ConsistentRead=True,
            ).get("Item")
            actual = _minor(from_item_exact(item)["balance"], currency) if item else None
            if actual != expected:
                report.balances.append(
                    {"account": account, "expectedMinor": expected, "ledgerMinor": actual}
                )

        # Postings never applied are on neither side: look for them directly.
        cutoff = (self.now() - STUCK_AFTER).isoformat()[:19]
        report.stuck_pending = sorted(
            str(from_item(i)["postingId"])
            for i in self._query(
                self.finance_table,
                POSTED_INDEX,
                "GSI4PK = :pk AND GSI4SK < :cutoff",
                {":pk": f"SCHOOL#{sid}#POSTINGS#PENDING", ":cutoff": cutoff},
            )
        )

        if report.mismatches:
            self.metrics.count("ReconciliationMismatch")  # the report names the school
        self.write_report(
            f"reconciliation/{sid}/{report.day}.json",
            json.dumps({**asdict(report), "mismatches": report.mismatches}, sort_keys=True),
        )
        return report


def from_item_exact(item: Mapping[str, Any]) -> dict[str, Any]:
    """Like store.from_item, but keeps the ledger's decimals exact (never ints)."""
    from boto3.dynamodb.types import TypeDeserializer

    deserializer = TypeDeserializer()
    return {k: deserializer.deserialize(v) for k, v in item.items()}


def _minor(amount: Any, currency: str) -> int:  # noqa: ANN401 - the ledger's Decimal
    try:
        return from_major(str(amount), currency)
    except MoneyError:
        return -1  # a ledger amount with more decimals than the currency allows: a mismatch


def _transfer(posting: Mapping[str, Any]) -> Transfer:
    if posting.get("itemType") != POSTING_ITEM_TYPE:
        raise ValueError("not a posting")
    return Transfer(
        int(posting["amountMinor"]),
        str(posting["currency"]),
        str(posting["source"]),
        str(posting["destination"]),
    )
