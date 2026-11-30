"""Payroll runs (spec 8.3, 8.4): DRAFT -> SUBMITTED -> APPROVED -> PAID -> CLOSED,
with REJECTED (back to draft) and CANCELLED (drafts only).

- Draft: one regular run per school and month (a lock item, released by cancelling).
  The worker computes a payslip for every profile active in the month; one-off lines
  (with reasons) are replaced on recalculate.
- Submit: a bursar, only with no exceptions. Approve or reject: a finance_approver who is
  NOT the run's creator or submitter (login IDs compared). Approval freezes the payslips
  and publishes PayrollRunApproved (no amounts).
- Record paid (payoutMode RECORD_ONLY): per payslip, one transaction: the net-pay posting
  (BANK:OPERATING -> EXTERNAL), the payslip published to its staff member, and any
  salary deduction for fees recorded as a SALARY_DEDUCTION payment on the child's account
  (allocated at once: no cash moves, so no posting). Then PAID and PayslipsPublished.
  Resumable: a payslip already paid is skipped.
- Remittances: one per rule per run, for exactly the amount withheld (plus the matching
  employer contribution if the rule is an employer one), each with a posting. Close needs
  every rule remitted.
Amounts never appear in logs or events.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any

from botocore.exceptions import ClientError

from finance.events import iso_ms
from finance.ledger.accounts import bank_operating, external
from finance.outbox import new_event, outbox_put
from finance.payroll.calculate import (
    Allowance,
    DeductionRule,
    OneOff,
    PayInputs,
    PayrollError,
    PaySettings,
    Proration,
    RuleType,
    calculate,
)
from finance.payroll.rules import rule_from
from finance.postings import Posting, new_posting_put, payslip_net_posting_id, remittance_posting_id
from finance.store import (
    DynamoClient,
    account_pk,
    audit_put,
    from_item,
    get,
    key,
    latest_config,
    new_id,
    query_all,
    to_item,
)

PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
FEE_RULE_ORDER = 900  # fee deductions come after tax and other deductions


class PayrollRunError(ValueError):
    def __init__(self, code: str, status: int = 409, detail: str | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.detail = code, status, detail


def profiles_pk(sid: str) -> str:
    return f"SCHOOL#{sid}#PAY_PROFILES"


def run_pk(sid: str, run_id: str) -> str:
    return f"SCHOOL#{sid}#PAYROLL_RUN#{run_id}"


def _month(period: str) -> tuple[date, date]:
    year, month = (int(p) for p in period.split("-"))
    first = date(year, month, 1)
    last = date(year + (month == 12), month % 12 + 1, 1).toordinal() - 1
    return first, date.fromordinal(last)


@dataclass
class Payroll:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    # --- helpers --------------------------------------------------------------------------

    def _transact(self, items: list[dict[str, Any]], code: str) -> None:
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                raise PayrollRunError(code) from None
            raise

    def _run(self, sid: str, run_id: str) -> dict[str, Any]:
        run = get(self.dynamodb, self.table, run_pk(sid, run_id), "META")
        if run is None:
            raise PayrollRunError("NOT_FOUND", 404)
        return run

    def _set_status(
        self,
        sid: str,
        run_id: str,
        *,
        expected: tuple[str, ...],
        status: str,
        fields: dict[str, Any],
        actor: str,
        action: str,
        extra: list[dict[str, Any]] | None = None,
    ) -> None:
        names = {"#s": "runStatus", **{f"#f{i}": n for i, n in enumerate(fields)}}
        values = {
            ":new": status,
            **{f":e{i}": e for i, e in enumerate(expected)},
            **{f":v{i}": v for i, v in enumerate(fields.values())},
        }
        sets = ", ".join(["#s = :new", *(f"#f{i} = :v{i}" for i in range(len(fields)))])
        expected_list = ", ".join(f":e{i}" for i in range(len(expected)))
        now = self.now()
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(run_pk(sid, run_id), "META"),
                        "UpdateExpression": f"SET {sets}",
                        "ConditionExpression": f"#s IN ({expected_list})",
                        "ExpressionAttributeNames": names,
                        "ExpressionAttributeValues": to_item(values),
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action=action,
                    target=f"payroll-run:{run_id}",
                    before=list(expected),
                    after=status,
                    now=now,
                ),
                *(extra or []),
            ],
            "WRONG_STATE",
        )

    # --- create, compute, recalculate, cancel ---------------------------------------------

    def create(
        self,
        sid: str,
        period: str,
        actor: str,
        *,
        correction_of: str | None = None,
        staff_ids: object = None,
    ) -> str:
        """A regular run (one per month), or a correction run for a paid month: only the
        named staff, only explicit one-off lines (no base pay or recurring deductions, so
        nothing is paid twice; a tax adjustment is entered as its own one-off line)."""
        if not PERIOD.fullmatch(period or ""):
            raise PayrollRunError("INVALID_PERIOD", 400)
        now, run_id = self.now(), new_id("PRUN")
        meta: dict[str, Any] = {
            "runId": run_id,
            "period": period,
            "runStatus": "COMPUTING",
            "oneOffs": "[]",
            "createdBy": actor,
            "createdAt": iso_ms(now),
        }
        if correction_of is not None:
            original = self._run(sid, str(correction_of))
            if original["runStatus"] not in ("PAID", "CLOSED") or original["period"] != period:
                raise PayrollRunError(
                    "NOT_CORRECTABLE", detail="corrections follow a paid run for the same month"
                )
            paid_staff = {
                i["staffId"]
                for i in query_all(
                    self.dynamodb, self.table, run_pk(sid, str(correction_of)), "PAYSLIP#"
                )
                if i.get("paidAt")
            }
            if not isinstance(staff_ids, list) or not staff_ids or not set(staff_ids) <= paid_staff:
                raise PayrollRunError(
                    "INVALID_STAFF", 400, "staffIds: staff paid in the run being corrected"
                )
            meta |= {
                "runType": "CORRECTION",
                "correctionOf": str(correction_of),
                "staffIds": sorted(set(staff_ids)),
            }
            self._transact(
                [
                    {
                        "Put": {
                            "TableName": self.table,
                            "Item": {**key(run_pk(sid, run_id), "META"), **to_item(meta)},
                        }
                    },
                    audit_put(
                        self.audit_table,
                        sid,
                        actor=actor,
                        action="PAYROLL_CORRECTION_CREATED",
                        target=f"payroll-run:{run_id}",
                        before=None,
                        after={"period": period, "correctionOf": correction_of},
                        now=now,
                    ),
                ],
                "CONFLICT",
            )
            return run_id
        lock_key = key(f"SCHOOL#{sid}#PAYROLL_PERIOD#{period}", "RUN")
        lock = get(self.dynamodb, self.table, lock_key["PK"]["S"], "RUN")
        if lock and self._run(sid, lock["runId"])["runStatus"] != "CANCELLED":
            raise PayrollRunError("RUN_EXISTS_FOR_PERIOD", detail=lock["runId"])
        condition: dict[str, Any] = (
            {
                "ConditionExpression": "runId = :old",
                "ExpressionAttributeValues": to_item({":old": lock["runId"]}),
            }
            if lock
            else {"ConditionExpression": "attribute_not_exists(PK)"}
        )
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {**lock_key, **to_item({"runId": run_id})},
                        **condition,
                    }
                },
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(run_pk(sid, run_id), "META"),
                            **to_item(meta | {"runType": "REGULAR"}),
                        },
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action="PAYROLL_RUN_CREATED",
                    target=f"payroll-run:{run_id}",
                    before=None,
                    after={"period": period},
                    now=now,
                ),
            ],
            "RUN_EXISTS_FOR_PERIOD",
        )
        return run_id

    def recalculate(self, sid: str, run_id: str, one_offs: Any, actor: str) -> None:  # noqa: ANN401
        parsed = self._one_offs(one_offs)
        self._set_status(
            sid,
            run_id,
            expected=("DRAFT", "REJECTED"),
            status="COMPUTING",
            fields={"oneOffs": json.dumps(parsed, sort_keys=True)},
            actor=actor,
            action="PAYROLL_RUN_RECALCULATED",
        )

    @staticmethod
    def _one_offs(raw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if not isinstance(raw, list):
            raise PayrollRunError(
                "INVALID_ONE_OFFS",
                400,
                "oneOffs: a list of {staffId, code, amountMinor, reduction, reason}",
            )
        parsed = []
        for entry in raw:
            try:
                one = OneOff(
                    str(entry["code"]),
                    entry["amountMinor"],
                    bool(entry.get("reduction", False)),
                    str(entry["reason"]),
                )
                staff = str(entry["staffId"])
            except (KeyError, TypeError):
                raise PayrollRunError(
                    "INVALID_ONE_OFFS",
                    400,
                    "each one-off needs staffId, code, amountMinor and reason",
                ) from None
            if (
                not isinstance(one.amount_minor, int)
                or isinstance(one.amount_minor, bool)
                or one.amount_minor <= 0
                or not one.reason.strip()
            ):
                raise PayrollRunError(
                    "INVALID_ONE_OFFS",
                    400,
                    "amountMinor is a positive integer and a reason is required",
                )
            parsed.append({"staffId": staff, **asdict(one)})
        return parsed

    def cancel(self, sid: str, run_id: str, actor: str) -> None:
        self._set_status(
            sid,
            run_id,
            expected=("DRAFT", "REJECTED"),
            status="CANCELLED",
            fields={},
            actor=actor,
            action="PAYROLL_RUN_CANCELLED",
        )

    def compute(self, sid: str, run_id: str) -> None:
        """Worker: every profile active in the month gets a payslip."""
        run = self._run(sid, run_id)
        if run["runStatus"] != "COMPUTING":
            return
        config = latest_config(self.dynamodb, self.table, sid)
        settings = PaySettings(
            rounding_increment_minor=config["roundingIncrementMinor"],
            proration=Proration(config.get("payrollProration", "CALENDAR_DAYS")),
            minimum_net_minor=config.get("minimumNetMinor", 0),
        )
        first, last = _month(run["period"])
        grades = {
            g["SK"]: g for g in query_all(self.dynamodb, self.table, f"SCHOOL#{sid}#PAY_GRADES")
        }
        rules = self._rules_in_force(sid, last)
        authorisations = [
            a
            for a in query_all(self.dynamodb, self.table, f"SCHOOL#{sid}#FEE_DEDUCTIONS")
            if a.get("active")
        ]
        one_offs = json.loads(run.get("oneOffs", "[]"))
        compute_id = new_id("C")
        exceptions: list[dict[str, str]] = []
        totals = {"grossMinor": 0, "netMinor": 0, "deductionsMinor": 0, "employerCostMinor": 0}
        count = 0
        correction = run.get("runType") == "CORRECTION"
        profiles = query_all(self.dynamodb, self.table, profiles_pk(sid))
        if correction:
            # Only one-off lines: base 0, no allowances or recurring rules (all already paid).
            profiles = [
                {"SK": s, "startDate": first.isoformat(), "baseMonthlyMinor": 0}
                for s in run.get("staffIds", [])
            ]
            grades, rules, authorisations = {}, {}, []
        for profile in profiles:
            start, end = date.fromisoformat(profile["startDate"]), profile.get("endDate")
            if start > last or (end and date.fromisoformat(end) < first):
                continue
            staff_id = profile["SK"]
            if correction and not any(o["staffId"] == staff_id for o in one_offs):
                exceptions.append({"staffId": staff_id, "code": "NO_CORRECTION_LINES"})
                continue
            try:
                # Explicitly "is it set": a correction's base of 0 mustn't fall through to a grade.
                own_base = profile.get("baseMonthlyMinor")
                base = (
                    own_base
                    if own_base is not None
                    else grades[profile["payGradeCode"]]["baseMonthlyMinor"]
                )
                staff_rules = [rules[r] for r in profile.get("deductionRuleIds", []) if r in rules]
                fees = [a for a in authorisations if a["staffId"] == staff_id]
                staff_rules += [
                    DeductionRule(
                        f"FEES-{a['studentId']}",
                        1,
                        RuleType.FEE_ACCOUNT,
                        FEE_RULE_ORDER,
                        amount_minor=a["amountMinor"],
                        student_id=a["studentId"],
                        remit_to="school fees",
                    )
                    for a in fees
                ]
                owed = {
                    a["studentId"]: max(
                        int(
                            (
                                get(
                                    self.dynamodb,
                                    self.table,
                                    account_pk(sid, a["studentId"]),
                                    "META",
                                )
                                or {}
                            ).get("balanceMinor", 0)
                        ),
                        0,
                    )
                    for a in fees
                }
                slip = calculate(
                    PayInputs(
                        staff_id,
                        run["period"],
                        base,
                        start,
                        date.fromisoformat(end) if end else None,
                        tuple(
                            Allowance(a["code"], a["amountMinor"], a.get("prorated", True))
                            for a in profile.get("allowances", [])
                        ),
                        tuple(
                            OneOff(o["code"], o["amount_minor"], o["reduction"], o["reason"])
                            for o in one_offs
                            if o["staffId"] == staff_id
                        ),
                    ),
                    staff_rules,
                    settings,
                    outstanding_fees=owed,
                )
            except (KeyError, PayrollError) as exc:
                exceptions.append(
                    {
                        "staffId": staff_id,
                        "code": "PROFILE_INCOMPLETE"
                        if isinstance(exc, KeyError)
                        else "INVALID_RULE",
                    }
                )
                continue
            exceptions += [{"staffId": staff_id, "code": code} for code in slip.exceptions]
            count += 1
            totals["grossMinor"] += slip.gross_minor
            totals["netMinor"] += slip.net_minor
            totals["deductionsMinor"] += slip.deductions_minor
            totals["employerCostMinor"] += slip.employer_cost_minor
            self.dynamodb.put_item(
                TableName=self.table,
                Item={
                    **key(run_pk(sid, run_id), f"PAYSLIP#{staff_id}"),
                    **to_item(
                        {
                            "staffId": staff_id,
                            "computeId": compute_id,
                            "period": run["period"],
                            "runId": run_id,
                            "netMinor": slip.net_minor,
                            "payslip": json.dumps(asdict(slip), sort_keys=True, default=str),
                        }
                    ),
                },
            )
        self.dynamodb.update_item(
            TableName=self.table,
            Key=key(run_pk(sid, run_id), "META"),
            # Placeholders for every name: "exceptions" is a DynamoDB reserved word.
            UpdateExpression="SET #s = :draft, #c = :cid, #t = :t, #x = :x, #n = :n",
            ConditionExpression="#s = :computing",
            ExpressionAttributeNames={
                "#s": "runStatus",
                "#c": "computeId",
                "#t": "totals",
                "#x": "exceptions",
                "#n": "staffCount",
            },
            ExpressionAttributeValues=to_item(
                {
                    ":draft": "DRAFT",
                    ":cid": compute_id,
                    ":t": totals,
                    ":x": exceptions,
                    ":n": count,
                    ":computing": "COMPUTING",
                }
            ),
        )

    def _rules_in_force(self, sid: str, on: date) -> dict[str, DeductionRule]:
        """Each rule's latest version effective on ``on`` (rules are versioned with dates)."""
        latest: dict[str, dict[str, Any]] = {}
        for item in query_all(self.dynamodb, self.table, f"SCHOOL#{sid}#DEDUCTION_RULES"):
            if item["effectiveFrom"] <= on.isoformat() and item.get("active", True):
                current = latest.get(item["ruleId"])
                if current is None or item["version"] > current["version"]:
                    latest[item["ruleId"]] = item
        return {rid: rule_from(json.loads(item["rule"])) for rid, item in latest.items()}

    # --- submit, approve, reject ----------------------------------------------------------

    def submit(self, sid: str, run_id: str, actor: str) -> None:
        run = self._run(sid, run_id)
        if run.get("exceptions"):
            raise PayrollRunError(
                "RUN_HAS_EXCEPTIONS", detail="resolve every exception, then recalculate"
            )
        self._set_status(
            sid,
            run_id,
            expected=("DRAFT",),
            status="SUBMITTED",
            fields={"submittedBy": actor},
            actor=actor,
            action="PAYROLL_RUN_SUBMITTED",
        )

    def approve(self, sid: str, run_id: str, actor: str) -> None:
        run = self._run(sid, run_id)
        if actor in (run.get("createdBy"), run.get("submittedBy")):
            raise PayrollRunError("SELF_APPROVAL", 403, "a different person must approve")
        now = self.now()
        event = new_event(
            "PayrollRunApproved",
            school_id=sid,
            correlation_id=run_id,
            data={
                "runId": run_id,
                "period": run["period"],
                "staffCount": run.get("staffCount", 0),
                "approvedBy": actor,
            },
            now=now,
        )
        self._set_status(
            sid,
            run_id,
            expected=("SUBMITTED",),
            status="APPROVED",
            fields={"approvedBy": actor, "approvedAt": iso_ms(now)},
            actor=actor,
            action="PAYROLL_RUN_APPROVED",
            extra=[outbox_put(self.table, event, now)],
        )

    def reject(self, sid: str, run_id: str, actor: str, reason: str) -> None:
        if not reason or not reason.strip():
            raise PayrollRunError("REASON_REQUIRED", 400)
        run = self._run(sid, run_id)
        if actor == run.get("submittedBy"):
            raise PayrollRunError("SELF_APPROVAL", 403, "a different person must review")
        self._set_status(
            sid,
            run_id,
            expected=("SUBMITTED",),
            status="REJECTED",
            fields={"rejectedBy": actor, "rejectionReason": reason.strip()},
            actor=actor,
            action="PAYROLL_RUN_REJECTED",
        )

    # --- pay, remit, close ----------------------------------------------------------------

    def record_paid(
        self,
        sid: str,
        run_id: str,
        *,
        paid_on: str,
        bank_reference: str,
        actor: str,
        allocate: Callable[[str, str, str], object],
    ) -> int:
        """Returns how many payslips this call paid. ``allocate(sid, student, payment)``
        allocates a salary-deduction payment (payments.Payments.allocate_without_ledger)."""
        config = latest_config(self.dynamodb, self.table, sid)
        if config.get("payoutMode", "RECORD_ONLY") != "RECORD_ONLY":
            raise PayrollRunError(
                "PAYOUT_MODE", detail="this school pays through a provider: use payout"
            )
        try:
            date.fromisoformat(paid_on)
        except (TypeError, ValueError):
            raise PayrollRunError("INVALID_DATE", 400) from None
        if not bank_reference or not str(bank_reference).strip():
            raise PayrollRunError("REFERENCE_REQUIRED", 400)
        run = self._run(sid, run_id)
        if run["runStatus"] not in ("APPROVED", "PAYING"):
            raise PayrollRunError("WRONG_STATE")
        if run["runStatus"] == "APPROVED":
            self._set_status(
                sid,
                run_id,
                expected=("APPROVED",),
                status="PAYING",
                fields={"paidOn": paid_on, "bankReference": str(bank_reference), "paidBy": actor},
                actor=actor,
                action="PAYROLL_RUN_PAID",
            )
        now, paid, staff_ids = self.now(), 0, []
        for slip_item in query_all(self.dynamodb, self.table, run_pk(sid, run_id), "PAYSLIP#"):
            if slip_item["computeId"] != run["computeId"]:
                continue
            staff_ids.append(slip_item["staffId"])
            if slip_item.get("paidAt"):
                continue
            if self._pay_one(sid, run, slip_item, config["currency"], now, allocate):
                paid += 1
        event = new_event(
            "PayslipsPublished",
            school_id=sid,
            correlation_id=run_id,
            data={"runId": run_id, "period": run["period"], "staffIds": sorted(staff_ids)},
            now=now,
        )
        self._set_status(
            sid,
            run_id,
            expected=("PAYING",),
            status="PAID",
            fields={"publishedAt": iso_ms(now)},
            actor=actor,
            action="PAYSLIPS_PUBLISHED",
            extra=[outbox_put(self.table, event, now)],
        )
        return paid

    def _pay_one(
        self,
        sid: str,
        run: dict[str, Any],
        slip_item: dict[str, Any],
        currency: str,
        now: datetime,
        allocate: Callable[[str, str, str], object],
    ) -> bool:
        staff_id, net = slip_item["staffId"], slip_item["netMinor"]
        slip = json.loads(slip_item["payslip"])
        items: list[dict[str, Any]] = [
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(run_pk(sid, run["runId"]), f"PAYSLIP#{staff_id}"),
                    # Published: PayslipsByStaff lets the staff member see it (self-service).
                    "UpdateExpression": "SET paidAt = :now, GSI3PK = :gpk, GSI3SK = :gsk",
                    "ConditionExpression": "attribute_not_exists(paidAt)",
                    "ExpressionAttributeValues": to_item(
                        {
                            ":now": iso_ms(now),
                            ":gpk": f"SCHOOL#{sid}#STAFF#{staff_id}",
                            ":gsk": f"{run['period']}#{run['runId']}",
                        }
                    ),
                }
            }
        ]
        if net > 0:
            items.append(
                new_posting_put(
                    self.table,
                    Posting(
                        sid,
                        payslip_net_posting_id(sid, run["runId"], staff_id),
                        net,
                        currency,
                        bank_operating(sid),
                        external(sid),
                    ),
                    now,
                )
            )
        fee_payments: list[tuple[str, str]] = []
        for line in slip["lines"]:
            if line["category"] == "DEDUCTION" and str(line.get("detail", "")).startswith("fees:"):
                student_id = line["detail"].split(":", 1)[1]
                payment_id = (
                    f"PAY-SD-{run['runId']}-{staff_id}-{student_id}"  # deterministic: never twice
                )
                fee_payments.append((student_id, payment_id))
                items.append(
                    {
                        "Put": {
                            "TableName": self.table,
                            "Item": {
                                **key(account_pk(sid, student_id), f"PAYMENT#{payment_id}"),
                                **to_item(
                                    {
                                        "paymentId": payment_id,
                                        "studentId": student_id,
                                        "method": "SALARY_DEDUCTION",
                                        "amountMinor": line["amount_minor"],
                                        "currency": currency,
                                        "receivedOn": run.get("paidOn") or now.date().isoformat(),
                                        "paymentStatus": "PENDING_LEDGER",
                                        "externalReference": f"payroll:{run['runId']}",
                                        "recordedBy": "payroll",
                                        "recordedAt": iso_ms(now),
                                    }
                                ),
                            },
                            "ConditionExpression": "attribute_not_exists(PK)",
                        }
                    }
                )
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                return False  # paid by an earlier, interrupted attempt
            raise
        for student_id, payment_id in fee_payments:
            allocate(sid, student_id, payment_id)  # no cash moved: allocated without a posting
        return True

    def withheld(self, sid: str, run_id: str) -> dict[str, dict[str, Any]]:
        """Per rule: the amount to remit (employee deductions and employer contributions),
        where to, and whether it has been remitted. Fee deductions aren't remitted."""
        run = self._run(sid, run_id)
        owed: dict[str, dict[str, Any]] = {}
        for slip_item in query_all(self.dynamodb, self.table, run_pk(sid, run_id), "PAYSLIP#"):
            if slip_item["computeId"] != run.get("computeId"):
                continue
            for line in json.loads(slip_item["payslip"])["lines"]:
                if (
                    line["category"] in ("DEDUCTION", "EMPLOYER")
                    and line.get("rule_id")
                    and not str(line.get("detail", "")).startswith("fees:")
                ):
                    entry = owed.setdefault(
                        line["rule_id"],
                        {"amountMinor": 0, "remitTo": line.get("remit_to", ""), "remitted": False},
                    )
                    entry["amountMinor"] += line["amount_minor"]
        for remittance in query_all(self.dynamodb, self.table, run_pk(sid, run_id), "REMITTANCE#"):
            if remittance["ruleId"] in owed:
                owed[remittance["ruleId"]]["remitted"] = True
        return owed

    def remit(
        self, sid: str, run_id: str, rule_id: str, *, paid_on: str, reference: str, actor: str
    ) -> int:
        run = self._run(sid, run_id)
        if run["runStatus"] != "PAID":
            raise PayrollRunError("WRONG_STATE", detail="remit after the run is paid")
        owed = self.withheld(sid, run_id).get(rule_id)
        if owed is None:
            raise PayrollRunError("NOTHING_WITHHELD", 404)
        if not reference or not str(reference).strip():
            raise PayrollRunError("REFERENCE_REQUIRED", 400)
        now, currency = self.now(), latest_config(self.dynamodb, self.table, sid)["currency"]
        posting = Posting(
            sid,
            remittance_posting_id(sid, run_id, rule_id),
            owed["amountMinor"],
            currency,
            bank_operating(sid),
            external(sid),
        )
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(run_pk(sid, run_id), f"REMITTANCE#{rule_id}"),
                            **to_item(
                                {
                                    "ruleId": rule_id,
                                    "amountMinor": owed["amountMinor"],
                                    "remitTo": owed["remitTo"],
                                    "paidOn": paid_on,
                                    "reference": str(reference),
                                    "recordedBy": actor,
                                }
                            ),
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                new_posting_put(self.table, posting, now),
                audit_put(
                    self.audit_table,
                    sid,
                    actor=actor,
                    action="REMITTANCE_RECORDED",
                    target=f"remittance:{run_id}:{rule_id}",
                    before=None,
                    after={"ruleId": rule_id},
                    now=now,
                ),
            ],
            "ALREADY_REMITTED",
        )
        return int(owed["amountMinor"])

    def close(self, sid: str, run_id: str, actor: str) -> None:
        outstanding = [r for r, v in self.withheld(sid, run_id).items() if not v["remitted"]]
        if outstanding:
            raise PayrollRunError("REMITTANCES_OUTSTANDING", detail=", ".join(sorted(outstanding)))
        self._set_status(
            sid,
            run_id,
            expected=("PAID",),
            status="CLOSED",
            fields={},
            actor=actor,
            action="PAYROLL_RUN_CLOSED",
        )

    # --- self-service ---------------------------------------------------------------------

    def payslips_for(self, sid: str, staff_id: str) -> list[dict[str, Any]]:
        """Only published (paid) payslips are in PayslipsByStaff; newest first."""
        page = self.dynamodb.query(
            TableName=self.table,
            IndexName="PayslipsByStaff",
            KeyConditionExpression="GSI3PK = :pk",
            ExpressionAttributeValues=to_item({":pk": f"SCHOOL#{sid}#STAFF#{staff_id}"}),
            ScanIndexForward=False,
        )
        return [from_item(i) for i in page["Items"]]
