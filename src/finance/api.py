"""The finance API: fee schedules, discount rules, families and billing runs (spec 9).

The school comes from the caller's verified token, never the request. Bursars make
changes; finance approvers can also read. Every change writes a FinanceAudit record in
the same transaction. Errors name fields and codes, never amounts or people.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from botocore.exceptions import ClientError

from finance.billing_runs import BillingRunError, BillingRuns
from finance.credit_notes import CreditNoteError, CreditNotes
from finance.events import iso_ms
from finance.fees.families import OVERRIDE_FAMILY
from finance.fees.model import (
    TERM,
    DiscountRule,
    DiscountType,
    FeeError,
    FeeItem,
    FeeSchedule,
    GradeFees,
)
from finance.identity import Caller, Unauthenticated, caller_from
from finance.online_payments import OnlinePayments
from finance.payers import may_act
from finance.payments import PaymentError, Payments
from finance.payroll.service import Payroll, PayrollRunError
from finance.payroll.setup import PayrollSetup
from finance.school_config import ConfigError, SchoolConfig
from finance.store import (
    DynamoClient,
    account_pk,
    audit_put,
    get,
    key,
    latest_config,
    overrides_pk,
    query_all,
    rules_pk,
    run_pk,
    schedule_grades_json,
    schedule_pk,
    to_item,
    version_sk,
)

Body = Any  # a parsed JSON request body: validated by each route
BURSAR = ("bursar",)
READERS = ("bursar", "finance_approver")
PARENTS = ("parent",)
APPROVERS = ("finance_approver",)
STAFF = ("staff", "bursar", "finance_approver", "admin")  # self-service: own payslips only
READERS_AND_PARENTS = (*READERS, *PARENTS)
GUARDIAN_ID = re.compile(r"^GRD-[A-Za-z0-9-]{1,40}$")
RULE_ID = r"^[A-Z0-9][A-Z0-9-]{1,40}$"


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str | None = None) -> None:
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


def response(status: int, body: Body) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, sort_keys=True),
    }


@dataclass
class FinanceApi:
    dynamodb: DynamoClient
    table: str
    audit_table: str
    start_worker: Callable[[dict[str, str]], None]  # async billing_worker invocation
    online: Callable[[], OnlinePayments] | None = None  # online payments (provider wired in)
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def handle(self, event: dict[str, Any]) -> dict[str, Any]:
        routes: dict[
            str, tuple[tuple[str, ...], Callable[[Caller, dict[str, str], Body], dict[str, Any]]]
        ] = {
            "POST /fees/schedules/{termCode}/drafts": (BURSAR, self.create_draft),
            "GET /fees/schedules/{termCode}": (READERS, self.get_schedules),
            "POST /fees/schedules/{termCode}/publish": (BURSAR, self.publish),
            "PUT /fees/discount-rules/{ruleId}": (BURSAR, self.put_rule),
            "PUT /fees/families/{familyId}": (BURSAR, self.put_family),
            "POST /fees/billing-runs": (BURSAR, self.create_run),
            "GET /fees/billing-runs/{runId}/preview": (READERS, self.preview),
            "POST /fees/billing-runs/{runId}/issue": (BURSAR, self.issue),
            "POST /fees/payments": (BURSAR, self.record_payment),
            "GET /fees/accounts/{studentId}/statement": (READERS_AND_PARENTS, self.statement),
            "POST /fees/accounts/{studentId}/payments/online": (PARENTS, self.start_online),
            "GET /fees/accounts/{studentId}/payments/{paymentId}": (
                READERS_AND_PARENTS,
                self.payment_status,
            ),
            "PUT /fees/accounts/{studentId}/payers/{guardianId}": (BURSAR, self.grant_payer),
            "POST /fees/accounts/{studentId}/payers/{guardianId}/revoke": (
                BURSAR,
                self.revoke_payer,
            ),
            "GET /finance/config": (("admin", *READERS), self.read_config),
            "PUT /finance/config": (("admin",), self.change_config),
            "POST /finance/config/{changeId}/approve": (APPROVERS, self.approve_config),
            "POST /fees/credit-notes": (BURSAR, self.create_credit_note),
            "POST /fees/credit-notes/{creditNoteId}/approve": (APPROVERS, self.approve_credit_note),
            "PUT /payroll/profiles/{staffId}": (BURSAR, self.put_profile),
            "PUT /payroll/deduction-rules/{ruleId}": (BURSAR, self.put_deduction_rule),
            "PUT /payroll/pay-grades/{code}": (BURSAR, self.put_pay_grade),
            "POST /payroll/runs": (BURSAR, self.create_payroll_run),
            "GET /payroll/runs/{runId}": (READERS, self.get_payroll_run),
            "POST /payroll/runs/{runId}/recalculate": (BURSAR, self.recalculate_payroll_run),
            "POST /payroll/runs/{runId}/submit": (BURSAR, self.payroll_step("submit")),
            "POST /payroll/runs/{runId}/approve": (APPROVERS, self.payroll_step("approve")),
            "POST /payroll/runs/{runId}/reject": (APPROVERS, self.reject_payroll_run),
            "POST /payroll/runs/{runId}/cancel": (BURSAR, self.payroll_step("cancel")),
            "POST /payroll/runs/{runId}/close": (BURSAR, self.payroll_step("close")),
            "POST /payroll/runs/{runId}/record-paid": (BURSAR, self.record_payroll_paid),
            "POST /payroll/remittances": (BURSAR, self.record_remittance),
            "GET /payroll/payslips": (STAFF, self.my_payslips),
            "GET /payroll/payslips/{runId}": (STAFF, self.my_payslip),
            "POST /payroll/fee-deduction-authorisations": (STAFF, self.authorise_fee_deduction),
        }
        try:
            caller = caller_from(event)
            if event.get("routeKey") not in routes:
                raise ApiError(404, "NOT_FOUND")
            groups, handler = routes[event["routeKey"]]
            if not caller.is_any(*groups):
                raise ApiError(403, "FORBIDDEN")
            body = json.loads(event["body"]) if event.get("body") else {}
            return handler(caller, event.get("pathParameters") or {}, body)
        except Unauthenticated:
            return response(401, {"error": "UNAUTHENTICATED"})
        except json.JSONDecodeError:
            return response(400, {"error": "INVALID_JSON"})
        except FeeError as exc:
            return response(400, {"error": "INVALID_FEE_DATA", "detail": str(exc)})
        except (BillingRunError, PaymentError) as exc:
            return response(exc.status, {"error": exc.code})
        except (PayrollRunError, CreditNoteError, ConfigError) as exc:
            return response(
                exc.status, {"error": exc.code} | ({"detail": exc.detail} if exc.detail else {})
            )
        except ApiError as exc:
            return response(
                exc.status, {"error": exc.code} | ({"detail": exc.detail} if exc.detail else {})
            )
        except LookupError as exc:
            return response(409, {"error": "NOT_ONBOARDED", "detail": str(exc)})

    def _transact(self, items: list[dict[str, Any]], status: int, code: str) -> None:
        try:
            self.dynamodb.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "TransactionCanceledException":
                raise ApiError(status, code) from None
            raise

    @staticmethod
    def _term(path: dict[str, str]) -> str:
        term = path.get("termCode", "")
        if not TERM.fullmatch(term):
            raise ApiError(400, "INVALID_TERM")
        return term

    # --- schedules --------------------------------------------------------------------

    def create_draft(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        sid, term = caller.school_id, self._term(path)
        config = latest_config(self.dynamodb, self.table, sid)
        grades = body.get("grades") if isinstance(body, dict) else None
        if not isinstance(grades, dict) or not grades:
            raise ApiError(400, "INVALID_FEE_DATA", "grades is required")
        try:
            schedule = FeeSchedule(
                sid,
                term,
                0,
                config["currency"],
                {
                    str(code): GradeFees(
                        str(code),
                        tuple(
                            FeeItem(
                                str(i["code"]), i["amountMinor"], bool(i.get("mandatory", True))
                            )
                            for i in grade["items"]
                        ),
                        grade.get("classOverrides", {}),
                    )
                    for code, grade in grades.items()
                },
            )
        except (KeyError, TypeError, AttributeError):
            raise ApiError(
                400, "INVALID_FEE_DATA", "each grade needs items with code and amountMinor"
            ) from None
        versions = query_all(self.dynamodb, self.table, schedule_pk(sid, term), "VERSION#")
        version = max((v["version"] for v in versions), default=0) + 1
        now = self.now()
        item = {
            "termCode": term,
            "version": version,
            "status": "DRAFT",
            "currency": config["currency"],
            "grades": schedule_grades_json(schedule),
            "source": "api",
            "createdBy": caller.sub,
            "createdAt": iso_ms(now),
        }
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(schedule_pk(sid, term), version_sk(version)),
                            **to_item(item),
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=caller.sub,
                    action="FEE_SCHEDULE_DRAFTED",
                    target=f"schedule:{term}:v{version}",
                    before=None,
                    after=item,
                    now=now,
                ),
            ],
            409,
            "VERSION_CONFLICT",
        )
        return response(201, {"termCode": term, "version": version, "status": "DRAFT"})

    def get_schedules(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        term = self._term(path)
        versions = query_all(
            self.dynamodb, self.table, schedule_pk(caller.school_id, term), "VERSION#"
        )
        return response(
            200,
            {
                "termCode": term,
                "versions": [
                    {
                        "version": v["version"],
                        "status": v["status"],
                        "currency": v["currency"],
                        "source": v.get("source"),
                        "grades": json.loads(v["grades"]),
                    }
                    for v in sorted(versions, key=lambda v: v["version"])
                ],
            },
        )

    def publish(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        sid, term = caller.school_id, self._term(path)
        version = body.get("version") if isinstance(body, dict) else None
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ApiError(400, "INVALID_VERSION")
        now = self.now()
        self._transact(
            [
                {
                    "Update": {
                        "TableName": self.table,
                        "Key": key(schedule_pk(sid, term), version_sk(version)),
                        "UpdateExpression": (
                            "SET #s = :published, publishedBy = :by, publishedAt = :now"
                        ),
                        "ConditionExpression": "#s = :draft",  # published versions never change
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": to_item(
                            {
                                ":published": "PUBLISHED",
                                ":draft": "DRAFT",
                                ":by": caller.sub,
                                ":now": iso_ms(now),
                            }
                        ),
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=caller.sub,
                    action="FEE_SCHEDULE_PUBLISHED",
                    target=f"schedule:{term}:v{version}",
                    before="DRAFT",
                    after="PUBLISHED",
                    now=now,
                ),
            ],
            409,
            "NOT_A_DRAFT",
        )
        return response(200, {"termCode": term, "version": version, "status": "PUBLISHED"})

    # --- discount rules and families --------------------------------------------------

    def put_rule(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        sid, rule_id = caller.school_id, path.get("ruleId", "")
        if not re.fullmatch(RULE_ID, rule_id):
            raise ApiError(400, "INVALID_RULE_ID")
        if not isinstance(body, dict):
            raise ApiError(400, "INVALID_FEE_DATA")
        versions = query_all(self.dynamodb, self.table, rules_pk(sid), f"{rule_id}#VERSION#")
        version = max((v["version"] for v in versions), default=0) + 1
        try:
            rule = DiscountRule(
                rule_id=rule_id,
                version=version,
                type=DiscountType(body["type"]),
                applies_to=frozenset(body["appliesTo"]),
                basis_points=body.get("basisPoints"),
                fixed_minor=body.get("fixedMinor"),
                sibling_rates=body.get("siblingRates") or {},
                student_id=body.get("studentId"),
                end_term=body.get("endTerm"),
                reason=body.get("reason"),
            )
        except (KeyError, ValueError, TypeError) as exc:
            if isinstance(exc, FeeError):
                raise
            raise ApiError(400, "INVALID_FEE_DATA", "type and appliesTo are required") from None
        now = self.now()
        item = {
            "ruleId": rule.rule_id,
            "version": version,
            "type": rule.type.value,
            "appliesTo": sorted(rule.applies_to),
            "basisPoints": rule.basis_points,
            "fixedMinor": rule.fixed_minor,
            "siblingRates": dict(rule.sibling_rates) or None,
            "studentId": rule.student_id,
            "endTerm": rule.end_term,
            "reason": rule.reason,
            "active": bool(body.get("active", True)),
            "createdBy": caller.sub,
            "createdAt": iso_ms(now),
        }
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(rules_pk(sid), f"{rule_id}#{version_sk(version)}"),
                            **to_item(item),
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=caller.sub,
                    action="DISCOUNT_RULE_SAVED",
                    target=f"discount-rule:{rule_id}:v{version}",
                    before=versions[-1] if versions else None,
                    after=item,
                    now=now,
                ),
            ],
            409,
            "VERSION_CONFLICT",
        )
        return response(200, {"ruleId": rule_id, "version": version, "active": item["active"]})

    def put_family(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        sid, family_id = caller.school_id, path.get("familyId", "")
        if not OVERRIDE_FAMILY.fullmatch(family_id):
            raise ApiError(400, "INVALID_FAMILY_ID", "family IDs look like FAM-SMITH-1")
        students = body.get("studentIds") if isinstance(body, dict) else None
        if (
            not isinstance(students, list)
            or not all(isinstance(s, str) for s in students)
            or len(students) > 20
        ):
            raise ApiError(400, "INVALID_STUDENTS", "studentIds: up to 20 student IDs")
        current = {
            o["SK"]
            for o in query_all(self.dynamodb, self.table, overrides_pk(sid))
            if o.get("familyId") == family_id
        }
        wanted = set(students)
        now = self.now()
        items: list[dict[str, Any]] = [
            {
                "Put": {
                    "TableName": self.table,
                    "Item": {
                        **key(overrides_pk(sid), s),
                        **to_item(
                            {"familyId": family_id, "setBy": caller.sub, "setAt": iso_ms(now)}
                        ),
                    },
                }
            }
            for s in sorted(wanted)
        ] + [
            {
                "Update": {
                    "TableName": self.table,
                    "Key": key(overrides_pk(sid), s),
                    "UpdateExpression": "REMOVE familyId",
                }
            }
            for s in sorted(current - wanted)
        ]
        items.append(
            audit_put(
                self.audit_table,
                sid,
                actor=caller.sub,
                action="FAMILY_OVERRIDE_SET",
                target=f"family:{family_id}",
                before=sorted(current),
                after=sorted(wanted),
                now=now,
            )
        )
        self._transact(items, 409, "CONFLICT")
        return response(200, {"familyId": family_id, "studentIds": sorted(wanted)})

    # --- billing runs -----------------------------------------------------------------

    def _runs(self) -> BillingRuns:
        return BillingRuns(self.dynamodb, self.table, self.audit_table, now=self.now)

    def create_run(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        term = self._term({"termCode": body.get("termCode", "")} if isinstance(body, dict) else {})
        version = body.get("scheduleVersion")
        if not isinstance(version, int) or isinstance(version, bool):
            raise ApiError(400, "INVALID_VERSION")
        run_id, created = self._runs().request_run(caller.school_id, term, version, caller.sub)
        self.start_worker({"action": "compute", "schoolId": caller.school_id, "runId": run_id})
        return response(202, {"runId": run_id, "created": created, "status": "COMPUTING"})

    def preview(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        run_id = path.get("runId", "")
        run = get(self.dynamodb, self.table, run_pk(caller.school_id, run_id), "META")
        if run is None:
            raise ApiError(404, "NOT_FOUND")  # also for another school's run: never reveal it
        drafts = [
            {
                "studentId": d["studentId"],
                "grossMinor": d["grossMinor"],
                "discountMinor": d["discountMinor"],
                "netMinor": d["netMinor"],
                "lines": json.loads(d["lines"]),
                "issued": bool(d.get("issuedAt")),
            }
            for d in query_all(
                self.dynamodb, self.table, run_pk(caller.school_id, run_id), "DRAFT#"
            )
            if d["computeId"] == run["computeId"]
        ]
        fields = (
            "runId",
            "termCode",
            "runStatus",
            "scheduleVersion",
            "grossMinor",
            "discountMinor",
            "netMinor",
            "discountByType",
            "exceptions",
            "draftCount",
            "failure",
        )
        return response(
            200,
            {
                **{f: run.get(f) for f in fields},
                "lateAdditions": sorted(run.get("lateAdditions", set())),
                "drafts": drafts,
            },
        )

    def issue(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        run_id = path.get("runId", "")
        self._runs().request_issue(caller.school_id, run_id, caller.sub)
        self.start_worker({"action": "issue", "schoolId": caller.school_id, "runId": run_id})
        return response(202, {"runId": run_id, "status": "ISSUING"})

    # --- payments and statements -----------------------------------------------------------

    def record_payment(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        if not isinstance(body, dict) or not isinstance(body.get("studentId"), str):
            raise ApiError(
                400,
                "INVALID_PAYMENT",
                "studentId, method, amountMinor, receivedOn, externalReference",
            )
        payment_id = Payments(
            self.dynamodb, self.table, self.audit_table, now=self.now
        ).record_manual(
            caller.school_id,
            body["studentId"],
            method=body.get("method", ""),
            amount_minor=body.get("amountMinor"),  # type: ignore[arg-type]  # validated there
            received_on=body.get("receivedOn", ""),
            external_reference=body.get("externalReference", ""),
            actor=caller.sub,
        )
        return response(202, {"paymentId": payment_id, "status": "PENDING_LEDGER"})

    def statement(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        """Invoices, payments and allocations in date order, with the balance. For a
        withdrawn student this is their final statement (spec 5.5)."""
        student_id = path.get("studentId", "")
        self._check_parent(caller, student_id)
        items = query_all(self.dynamodb, self.table, account_pk(caller.school_id, student_id))
        meta = next((i for i in items if i["SK"] == "META"), None)
        if meta is None:
            raise ApiError(404, "NOT_FOUND")  # also for another school's student
        entries: list[dict[str, Any]] = []
        for item in items:
            if item["SK"].startswith("INVOICE#"):
                entries.append(
                    {
                        "date": item["issuedAt"][:10],
                        "type": "INVOICE",
                        "invoiceId": item["invoiceId"],
                        "termCode": item["termCode"],
                        "amountMinor": item["amountMinor"],
                        "outstandingMinor": item["outstandingMinor"],
                        "dueDate": item["dueDate"],
                        "status": item["invoiceStatus"],
                    }
                )
            elif item["SK"].startswith("PAYMENT#"):
                entries.append(
                    {
                        "date": item["receivedOn"],
                        "type": "PAYMENT",
                        "paymentId": item["paymentId"],
                        "method": item["method"],
                        "amountMinor": item["amountMinor"],
                        "status": item["paymentStatus"],
                    }
                )
            elif item["SK"].startswith("ALLOCATION#"):
                entries.append(
                    {
                        "date": item["createdAt"][:10],
                        "type": "ALLOCATION",
                        "invoiceId": item["invoiceId"],
                        "source": item["source"],
                        "amountMinor": item["amountMinor"],
                    }
                )
        order = {"INVOICE": 0, "PAYMENT": 1, "ALLOCATION": 2}
        entries.sort(key=lambda e: (e["date"], order[e["type"]]))
        balance = int(meta.get("balanceMinor", 0))
        student = (
            get(self.dynamodb, self.table, f"SCHOOL#{caller.school_id}#STUDENTS", student_id) or {}
        )
        return response(
            200,
            {
                "studentId": student_id,
                "accountId": meta.get("accountId"),
                "currency": meta.get("currency"),
                "balanceMinor": balance,  # negative: credit
                "creditMinor": max(0, -balance),
                "active": bool(student.get("active", True)),
                "final": student.get("active") is False,
                "entries": entries,
            },
        )

    # --- parents: online payments; bursars: who may pay ----------------------------------------

    def _check_parent(self, caller: Caller, student_id: str) -> None:
        """Staff readers see any account in their school. A parent only those of students
        they may act for, and gets the same 403 whether or not the student exists."""
        if caller.is_any(*READERS):
            return
        if not may_act(
            self.dynamodb,
            self.table,
            caller.school_id,
            caller.guardian_id,
            student_id,
            self.now().date(),
        ):
            raise ApiError(403, "FORBIDDEN")

    def _online(self) -> OnlinePayments:
        if self.online is None:
            raise ApiError(409, "ONLINE_PAYMENTS_NOT_ENABLED")
        return self.online()

    def start_online(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        student_id = path.get("studentId", "")
        self._check_parent(caller, student_id)
        amount = body.get("amountMinor") if isinstance(body, dict) else None
        payment_id, url = self._online().start(
            caller.school_id, student_id, actor=caller.sub, email=caller.email, amount_minor=amount
        )
        return response(
            201, {"paymentId": payment_id, "status": "PENDING_PROVIDER", "authorizationUrl": url}
        )

    def payment_status(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        """Also how a payment's failure is found: the provider sends no failed-charge webhook."""
        student_id, payment_id = path.get("studentId", ""), path.get("paymentId", "")
        self._check_parent(caller, student_id)
        payment = get(
            self.dynamodb,
            self.table,
            account_pk(caller.school_id, student_id),
            f"PAYMENT#{payment_id}",
        )
        if (
            payment is not None
            and payment["paymentStatus"] == "PENDING_PROVIDER"
            and self.online is not None
        ):
            payment = self._online().check(caller.school_id, student_id, payment_id)
        if payment is None:
            raise ApiError(404, "NOT_FOUND")
        fields = (
            "paymentId",
            "method",
            "amountMinor",
            "currency",
            "paymentStatus",
            "failureCode",
            "receivedOn",
        )
        return response(200, {f: payment.get(f) for f in fields})

    def _payer_change(
        self, caller: Caller, path: dict[str, str], status: str, until: str | None
    ) -> dict[str, Any]:
        sid, student_id, guardian_id = (
            caller.school_id,
            path.get("studentId", ""),
            path.get("guardianId", ""),
        )
        if not GUARDIAN_ID.fullmatch(guardian_id):
            raise ApiError(400, "INVALID_GUARDIAN_ID")
        if get(self.dynamodb, self.table, f"SCHOOL#{sid}#STUDENTS", student_id) is None:
            raise ApiError(404, "NOT_FOUND")
        now = self.now()
        entry = {"payerStatus": status, "until": until, "setBy": caller.sub, "setAt": iso_ms(now)}
        before = get(self.dynamodb, self.table, account_pk(sid, student_id), f"PAYER#{guardian_id}")
        self._transact(
            [
                {
                    "Put": {
                        "TableName": self.table,
                        "Item": {
                            **key(account_pk(sid, student_id), f"PAYER#{guardian_id}"),
                            **to_item(entry),
                        },
                    }
                },
                audit_put(
                    self.audit_table,
                    sid,
                    actor=caller.sub,
                    action=f"PAYER_{status}",
                    target=f"payer:{student_id}:{guardian_id}",
                    before=before,
                    after=entry,
                    now=now,
                ),
            ],
            409,
            "CONFLICT",
        )
        return response(
            200,
            {"studentId": student_id, "guardianId": guardian_id, "status": status, "until": until},
        )

    def grant_payer(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        until = body.get("until") if isinstance(body, dict) else None
        if until is not None:
            try:
                if date.fromisoformat(until) < self.now().date():
                    raise ApiError(400, "INVALID_UNTIL", "until is in the past")
            except (TypeError, ValueError):
                raise ApiError(400, "INVALID_UNTIL", "until is a date like 2027-12-31") from None
        return self._payer_change(caller, path, "GRANTED", until)

    def revoke_payer(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        return self._payer_change(caller, path, "REVOKED", None)

    # --- payroll -------------------------------------------------------------------------------

    def _payroll(self) -> Payroll:
        return Payroll(self.dynamodb, self.table, self.audit_table, now=self.now)

    def _setup(self) -> PayrollSetup:
        return PayrollSetup(self.dynamodb, self.table, self.audit_table, now=self.now)

    def put_profile(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        self._setup().put_profile(caller.school_id, path.get("staffId", ""), body, caller.sub)
        return response(200, {"staffId": path.get("staffId")})

    def put_deduction_rule(
        self, caller: Caller, path: dict[str, str], body: Body
    ) -> dict[str, Any]:
        version = self._setup().put_deduction_rule(
            caller.school_id, path.get("ruleId", ""), body, caller.sub
        )
        return response(200, {"ruleId": path.get("ruleId"), "version": version})

    def put_pay_grade(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        self._setup().put_pay_grade(caller.school_id, path.get("code", ""), body, caller.sub)
        return response(200, {"code": path.get("code")})

    def create_payroll_run(
        self, caller: Caller, path: dict[str, str], body: Body
    ) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        run_id = self._payroll().create(
            caller.school_id,
            str(body.get("period", "")),
            caller.sub,
            correction_of=body.get("correctionOf"),
            staff_ids=body.get("staffIds"),
        )
        self.start_worker(
            {"action": "payroll-compute", "schoolId": caller.school_id, "runId": run_id}
        )
        return response(202, {"runId": run_id, "status": "COMPUTING"})

    def recalculate_payroll_run(
        self,
        caller: Caller,
        path: dict[str, str],
        body: Body,
    ) -> dict[str, Any]:
        run_id = path.get("runId", "")
        one_offs = body.get("oneOffs", []) if isinstance(body, dict) else None
        self._payroll().recalculate(caller.school_id, run_id, one_offs, caller.sub)
        self.start_worker(
            {"action": "payroll-compute", "schoolId": caller.school_id, "runId": run_id}
        )
        return response(202, {"runId": run_id, "status": "COMPUTING"})

    def payroll_step(self, step: str) -> Callable[[Caller, dict[str, str], Body], dict[str, Any]]:
        def handler(caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
            getattr(self._payroll(), step)(caller.school_id, path.get("runId", ""), caller.sub)
            return response(200, {"runId": path.get("runId"), "done": step})

        return handler

    def reject_payroll_run(
        self, caller: Caller, path: dict[str, str], body: Body
    ) -> dict[str, Any]:
        reason = body.get("reason", "") if isinstance(body, dict) else ""
        self._payroll().reject(caller.school_id, path.get("runId", ""), caller.sub, str(reason))
        return response(200, {"runId": path.get("runId"), "status": "REJECTED"})

    def get_payroll_run(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        payroll, run_id = self._payroll(), path.get("runId", "")
        run = payroll._run(caller.school_id, run_id)
        slips = [
            {
                "staffId": i["staffId"],
                "netMinor": i["netMinor"],
                "paid": bool(i.get("paidAt")),
                "payslip": json.loads(i["payslip"]),
            }
            for i in query_all(
                self.dynamodb,
                self.table,
                f"SCHOOL#{caller.school_id}#PAYROLL_RUN#{run_id}",
                "PAYSLIP#",
            )
            if i["computeId"] == run.get("computeId")
        ]
        fields = (
            "runId",
            "period",
            "runStatus",
            "totals",
            "exceptions",
            "staffCount",
            "createdBy",
            "submittedBy",
            "approvedBy",
            "rejectionReason",
            "paidOn",
        )
        withheld = (
            payroll.withheld(caller.school_id, run_id)
            if run["runStatus"] in ("PAID", "CLOSED")
            else {}
        )
        return response(
            200, {**{f: run.get(f) for f in fields}, "payslips": slips, "remittances": withheld}
        )

    def record_payroll_paid(
        self,
        caller: Caller,
        path: dict[str, str],
        body: Body,
    ) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        payments = Payments(self.dynamodb, self.table, self.audit_table, now=self.now)
        paid = self._payroll().record_paid(
            caller.school_id,
            path.get("runId", ""),
            paid_on=str(body.get("paidOn", "")),
            bank_reference=str(body.get("bankReference", "")),
            actor=caller.sub,
            allocate=payments.allocate_without_ledger,
        )
        return response(200, {"runId": path.get("runId"), "status": "PAID", "payslipsPaid": paid})

    def record_remittance(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        body = body if isinstance(body, dict) else {}
        amount = self._payroll().remit(
            caller.school_id,
            str(body.get("runId", "")),
            str(body.get("ruleId", "")),
            paid_on=str(body.get("paidOn", "")),
            reference=str(body.get("reference", "")),
            actor=caller.sub,
        )
        return response(
            201, {"runId": body.get("runId"), "ruleId": body.get("ruleId"), "amountMinor": amount}
        )

    def my_payslips(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        slips = self._payroll().payslips_for(caller.school_id, caller.sub)
        return response(
            200,
            {
                "payslips": [
                    {"runId": s["runId"], "period": s["period"], "netMinor": s["netMinor"]}
                    for s in slips
                ]
            },
        )

    def my_payslip(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        item = get(
            self.dynamodb,
            self.table,
            f"SCHOOL#{caller.school_id}#PAYROLL_RUN#{path.get('runId', '')}",
            f"PAYSLIP#{caller.sub}",
        )
        if item is None or not item.get("paidAt"):
            raise ApiError(404, "NOT_FOUND")  # unpublished payslips aren't visible yet
        return response(
            200,
            {
                "runId": item["runId"],
                "period": item["period"],
                "payslip": json.loads(item["payslip"]),
            },
        )

    def authorise_fee_deduction(
        self,
        caller: Caller,
        path: dict[str, str],
        body: Body,
    ) -> dict[str, Any]:
        self._setup().authorise_fee_deduction(caller.school_id, caller.sub, body)
        data = body if isinstance(body, dict) else {}
        return response(
            200,
            {
                "staffId": caller.sub,
                "studentId": data.get("studentId"),
                "active": bool(data.get("active", True)),
            },
        )

    # --- credit notes --------------------------------------------------------------------------

    def _credit_notes(self) -> CreditNotes:
        return CreditNotes(self.dynamodb, self.table, self.audit_table, now=self.now)

    def create_credit_note(
        self, caller: Caller, path: dict[str, str], body: Body
    ) -> dict[str, Any]:
        note_id, status = self._credit_notes().create(caller.school_id, body, caller.sub)
        return response(201, {"creditNoteId": note_id, "status": status})

    def approve_credit_note(
        self, caller: Caller, path: dict[str, str], body: Body
    ) -> dict[str, Any]:
        status = self._credit_notes().approve(
            caller.school_id, path.get("creditNoteId", ""), caller.sub
        )
        return response(200, {"creditNoteId": path.get("creditNoteId"), "status": status})

    # --- school settings ---------------------------------------------------------------------

    def _config(self) -> SchoolConfig:
        return SchoolConfig(self.dynamodb, self.table, self.audit_table, now=self.now)

    def read_config(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        return response(200, self._config().read(caller.school_id))

    def change_config(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        change_id, status, version = self._config().propose(caller.school_id, body, caller.sub)
        return response(
            200 if status == "APPLIED" else 202,
            {"changeId": change_id, "status": status, "version": version},
        )

    def approve_config(self, caller: Caller, path: dict[str, str], body: Body) -> dict[str, Any]:
        version = self._config().approve(caller.school_id, path.get("changeId", ""), caller.sub)
        return response(
            200, {"changeId": path.get("changeId"), "status": "APPLIED", "version": version}
        )
