"""Manual corrections to parsed invoice fields.

Recognition output is editable, and every edit is auditable: each changed field
gets an ``invoice_edits`` row with the old and new value, and the field's
confidence becomes ``high`` (or ``low`` when cleared).

Corrections never clear the review flag on their own: a "待确认" record can
carry a conflict or multi-invoice warning that a category edit does not resolve.
Clearing it requires the explicit ``confirm_invoice`` action, which writes a
``review`` audit entry. Editing a critical field to empty re-enters review.
Warnings and low-confidence notes stay visible either way.

A category correction additionally teaches a seller rule; see
``app.core.learning``. Source PDFs are never touched: corrections only update
the local database.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.core import db, learning
from app.core.importer import CONFLICT_WARNING, INCOMPLETE_WARNING
from app.core.models import NON_INVOICE_TYPES
from app.core.text import normalize

DUPLICATE_WARNING = "修正后票号与既有发票完全相同,需人工核对是否重复"
# Warnings that a human resolves by picking one record per invoice number.
CONFLICT_WARNINGS = (CONFLICT_WARNING, DUPLICATE_WARNING)
ARCHIVE_FIELD = "archive"
CONFLICT_FIELD = "conflict"
DELETE_FIELD = "delete"
MAX_DELETE_IDS = 500
_NON_INVOICE_SORTED = tuple(sorted(NON_INVOICE_TYPES))
# Red-letter invoices are legitimately negative, so only an absurd magnitude
# (a typo such as one extra group of digits) is rejected. SQLite binds 64-bit
# integers; this bound stays far below that while catching paste accidents.
MAX_ABS_AMOUNT_CENTS = 10**15
# A correction to any of these can change whether two records are the same
# invoice, so it re-runs the duplicate/conflict check the importer performs.
IDENTITY_FIELDS = (
    "invoice_number",
    "invoice_date",
    "seller_name",
    "amount_total_cents",
)

# Database column -> confidence key used by the parser/export notes.
EDITABLE_FIELDS: dict[str, str] = {
    "invoice_number": "invoice_number",
    "invoice_date": "invoice_date",
    "seller_name": "seller_name",
    "buyer_name": "buyer_name",
    "amount_total_cents": "amount_total",
    "category": "category",
    "item_summary": "item",
}

FIELD_LIMITS: dict[str, int] = {
    "invoice_number": 64,
    "seller_name": 200,
    "buyer_name": 200,
    "category": 50,
    "item_summary": 1000,
}
FIELD_LABELS: dict[str, str] = {
    "invoice_number": "票号",
    "seller_name": "销售方",
    "buyer_name": "购买方",
    "category": "分类",
    "item_summary": "项目",
}

_UNSET: Any = object()


class InvoiceError(ValueError):
    """An invoice correction was rejected for a reason the UI can show."""


@dataclass(frozen=True)
class InvoiceEdit:
    id: int
    field: str
    old_value: str
    new_value: str
    edited_at: str


@dataclass(frozen=True)
class InvoiceUpdateResult:
    changed: tuple[InvoiceEdit, ...]
    rule: learning.CategoryRule | None
    conflict: bool = False


@dataclass(frozen=True)
class ConflictResolution:
    kept_id: int
    archived_ids: tuple[int, ...]
    cleared_warnings: tuple[str, ...]


@dataclass(frozen=True)
class RestoreResult:
    invoice_id: int
    conflict_warning: str | None


@dataclass(frozen=True)
class DeleteResult:
    deleted_ids: tuple[int, ...]


def _clean_text(value: str) -> str:
    return normalize(str(value))


def _snippet(value: Any, limit: int = 32) -> str:
    """Echo only a short prefix of rejected input back to the UI."""
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clean_number(value: str) -> str:
    # A pasted invoice number often carries spaces; identity dedup compares the
    # stored digits, so drop whitespace instead of storing a lookalike.
    return re.sub(r"\s+", "", normalize(str(value)))


def _clean_date(value: str) -> str:
    text = normalize(str(value)).strip()
    if not text:
        return ""
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise InvoiceError(f"日期格式应为 YYYY-MM-DD：{_snippet(value)}") from exc
    if not 1990 <= parsed.year <= 2100:
        raise InvoiceError(f"日期超出范围：{_snippet(value)}")
    return parsed.isoformat()


def _clean_amount(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvoiceError("金额必须是整数分")
    if abs(value) > MAX_ABS_AMOUNT_CENTS:
        raise InvoiceError("金额超出可处理范围")
    return value


def _display(column: str, value: Any) -> str:
    if value is None:
        return ""
    if column == "amount_total_cents":
        money = db.cents_to_money(value)
        return "" if money is None else f"{money:.2f}"
    return str(value)


def _bounded(column: str, value: str) -> str:
    limit = FIELD_LIMITS[column]
    if len(value) > limit:
        raise InvoiceError(f"{FIELD_LABELS[column]}最多 {limit} 个字符")
    return value


def _normalized_fields(
    *,
    invoice_number: str | None,
    invoice_date: str | None,
    seller_name: str | None,
    buyer_name: str | None,
    amount_total_cents: Any,
    category: str | None,
    item_summary: str | None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if invoice_number is not None:
        fields["invoice_number"] = _bounded(
            "invoice_number", _clean_number(invoice_number)
        )
    if invoice_date is not None:
        fields["invoice_date"] = _clean_date(invoice_date)
    if seller_name is not None:
        fields["seller_name"] = _bounded(
            "seller_name", _clean_text(seller_name)
        )
    if buyer_name is not None:
        fields["buyer_name"] = _bounded("buyer_name", _clean_text(buyer_name))
    if amount_total_cents is not _UNSET:
        fields["amount_total_cents"] = _clean_amount(amount_total_cents)
    if category is not None:
        cleaned = _bounded("category", _clean_text(category))
        if not cleaned:
            raise InvoiceError("分类不能为空")
        fields["category"] = cleaned
    if item_summary is not None:
        fields["item_summary"] = _bounded(
            "item_summary", _clean_text(item_summary)
        )
    return fields


def _warnings_list(raw: Any) -> list[str]:
    """Parse warnings without ever discarding damaged data on write-back."""
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError) as exc:
        raise InvoiceError("发票警告数据损坏，无法保存修正") from exc
    if not isinstance(parsed, list) or any(
        not isinstance(item, str) for item in parsed
    ):
        raise InvoiceError("发票警告数据损坏，无法保存修正")
    return parsed


def _audit_warning(
    connection: sqlite3.Connection,
    invoice_id: int,
    field: str,
    old_value: str,
    new_value: str,
    stamp: str,
) -> None:
    connection.execute(
        "INSERT INTO invoice_edits"
        " (invoice_id, field, old_value, new_value, edited_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (invoice_id, field, old_value, new_value, stamp),
    )


def _flag_identity_conflict(
    connection: sqlite3.Connection,
    invoice_id: int,
    row: sqlite3.Row,
    fields: dict[str, Any],
    stamp: str,
) -> str | None:
    """Re-check same-number records after an identity edit.

    An exact identity match is a duplicate; same number with different or
    incomplete identity is a conflict. Both sides get a warning and re-enter
    review, matching the importer's rule. Nothing is merged or deleted. The
    affected peer records get their own audit row so the cross-invoice
    side effect is traceable from either side.
    """
    number = fields.get("invoice_number", row["invoice_number"])
    if not number:
        return None
    others = connection.execute(
        "SELECT id, invoice_date, amount_total_cents, seller_name, warnings,"
        " needs_review FROM invoices WHERE invoice_number = ? AND id <> ?"
        " AND archived_at = ''",
        (number, invoice_id),
    ).fetchall()
    if not others:
        return None
    date = fields.get("invoice_date", row["invoice_date"])
    amount = fields.get("amount_total_cents", row["amount_total_cents"])
    seller = fields.get("seller_name", row["seller_name"])
    identity_complete = bool(date) and amount is not None and bool(seller)
    if not identity_complete:
        warning = INCOMPLETE_WARNING
    elif any(
        (other["invoice_date"], other["amount_total_cents"], other["seller_name"])
        == (date, amount, seller)
        for other in others
    ):
        warning = DUPLICATE_WARNING
    else:
        warning = CONFLICT_WARNING
    for other in others:
        if warning not in _warnings_list(other["warnings"]):
            _audit_warning(connection, other["id"], "warning", "", warning, stamp)
        elif not other["needs_review"]:
            _audit_warning(
                connection, other["id"], "review", "已确认", "待确认", stamp
            )
        db.append_warning(connection, other["id"], warning)
    return warning


def _refresh_confidence(row: sqlite3.Row, fields: dict[str, Any]) -> str:
    raw = row["confidence"]
    try:
        confidence = json.loads(raw) if raw else {}
    except (TypeError, ValueError) as exc:
        raise InvoiceError("发票置信度数据损坏，无法保存修正") from exc
    if not isinstance(confidence, dict):
        raise InvoiceError("发票置信度数据损坏，无法保存修正")
    for column, value in fields.items():
        present = value is not None and (not isinstance(value, str) or bool(value))
        confidence[EDITABLE_FIELDS[column]] = "high" if present else "low"
    return json.dumps(confidence, ensure_ascii=False, sort_keys=True)


def update_invoice(
    connection: sqlite3.Connection,
    invoice_id: int,
    *,
    invoice_number: str | None = None,
    invoice_date: str | None = None,
    seller_name: str | None = None,
    buyer_name: str | None = None,
    amount_total_cents: Any = _UNSET,
    category: str | None = None,
    item_summary: str | None = None,
    edited_at: str | None = None,
) -> InvoiceUpdateResult:
    """Apply a manual correction, record it, and learn from its category.

    Omitted fields stay unchanged. Passing ``None`` as ``amount_total_cents``
    clears the amount; passing ``""`` clears a text field.
    """
    row = connection.execute(
        "SELECT * FROM invoices WHERE id = ?", (invoice_id,)
    ).fetchone()
    if row is None:
        raise InvoiceError(f"发票不存在：#{invoice_id}")
    fields = _normalized_fields(
        invoice_number=invoice_number,
        invoice_date=invoice_date,
        seller_name=seller_name,
        buyer_name=buyer_name,
        amount_total_cents=amount_total_cents,
        category=category,
        item_summary=item_summary,
    )
    changed = {
        column: value
        for column, value in fields.items()
        if row[column] != value
    }
    if not changed:
        # Same-value submissions ("120" vs "120.00") are idempotent no-ops;
        # the UI normalizes amounts, and other clients may not.
        return InvoiceUpdateResult(changed=(), rule=None)
    if not set(changed) <= set(EDITABLE_FIELDS):
        # Column names are interpolated into SQL below; keep the whitelist
        # explicit rather than relying on the caller's construction.
        raise InvoiceError("包含不支持的修正字段")

    stamp = edited_at or db.utc_now()
    number = changed.get("invoice_number", row["invoice_number"])
    date = changed.get("invoice_date", row["invoice_date"])
    amount = changed.get("amount_total_cents", row["amount_total_cents"])
    # Edits can add a review flag, never remove one: unresolved warnings or
    # conflicts require the explicit confirmation below.
    needs_review = 1 if not number or not date or amount is None else row["needs_review"]
    warnings = _warnings_list(row["warnings"])
    conflict = False
    extra_audits = 0

    with connection:
        if any(column in changed for column in IDENTITY_FIELDS):
            warning = _flag_identity_conflict(
                connection, invoice_id, row, changed, stamp
            )
            if warning is not None:
                conflict = True
                needs_review = 1
                if warning not in warnings:
                    warnings.append(warning)
                    _audit_warning(
                        connection, invoice_id, "warning", "", warning, stamp
                    )
                    extra_audits += 1
                elif not row["needs_review"]:
                    _audit_warning(
                        connection,
                        invoice_id,
                        "review",
                        "已确认",
                        "待确认",
                        stamp,
                    )
                    extra_audits += 1
        assignments = ", ".join(f"{column} = ?" for column in changed)
        params: list[Any] = [*changed.values()]
        rule_assignment = ""
        if "category" in changed:
            rule_assignment = ", category_rule = ?"
            params.append(learning.MANUAL_CATEGORY_RULE)
        connection.execute(
            f"UPDATE invoices SET {assignments}{rule_assignment}, warnings = ?,"
            " confidence = ?, needs_review = ? WHERE id = ?",
            (
                *params,
                json.dumps(warnings, ensure_ascii=False),
                _refresh_confidence(row, changed),
                needs_review,
                invoice_id,
            ),
        )
        for column, value in changed.items():
            connection.execute(
                "INSERT INTO invoice_edits"
                " (invoice_id, field, old_value, new_value, edited_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    invoice_id,
                    column,
                    _display(column, row[column]),
                    _display(column, value),
                    stamp,
                ),
            )
        rule = None
        if "category" in changed:
            effective_seller = changed.get("seller_name", row["seller_name"])
            rule = learning.remember_seller_category(
                connection, effective_seller, changed["category"], now=stamp
            )
    return InvoiceUpdateResult(
        changed=tuple(
            invoice_edits(connection, invoice_id, limit=len(changed) + extra_audits)
        ),
        rule=rule,
        conflict=conflict,
    )


def confirm_invoice(
    connection: sqlite3.Connection,
    invoice_id: int,
    *,
    confirmed_at: str | None = None,
) -> InvoiceEdit:
    """Explicitly mark a record as reviewed and audit that decision."""
    row = connection.execute(
        "SELECT needs_review FROM invoices WHERE id = ?", (invoice_id,)
    ).fetchone()
    if row is None:
        raise InvoiceError(f"发票不存在：#{invoice_id}")
    if not row["needs_review"]:
        raise InvoiceError("这张发票不需要确认")
    stamp = confirmed_at or db.utc_now()
    with connection:
        connection.execute(
            "UPDATE invoices SET needs_review = 0 WHERE id = ?", (invoice_id,)
        )
        cursor = connection.execute(
            "INSERT INTO invoice_edits"
            " (invoice_id, field, old_value, new_value, edited_at)"
            " VALUES (?, 'review', '待确认', '已确认', ?)",
            (invoice_id, stamp),
        )
    edit_id = cursor.lastrowid
    if edit_id is None:  # pragma: no cover - sqlite always returns a row id
        raise RuntimeError("无法记录复核")
    return InvoiceEdit(
        id=edit_id,
        field="review",
        old_value="待确认",
        new_value="已确认",
        edited_at=stamp,
    )


def reopen_invoice(
    connection: sqlite3.Connection,
    invoice_id: int,
    *,
    reopened_at: str | None = None,
) -> InvoiceEdit:
    """Undo an accidental confirmation by putting the record back in review.

    Only the flag flips: confirmation never removed warnings or low-confidence
    notes, so re-entering review restores exactly what the user had confirmed.
    """
    row = connection.execute(
        "SELECT needs_review FROM invoices WHERE id = ?", (invoice_id,)
    ).fetchone()
    if row is None:
        raise InvoiceError(f"发票不存在：#{invoice_id}")
    if row["needs_review"]:
        raise InvoiceError("这张发票已经在待确认队列中")
    stamp = reopened_at or db.utc_now()
    with connection:
        connection.execute(
            "UPDATE invoices SET needs_review = 1 WHERE id = ?", (invoice_id,)
        )
        cursor = connection.execute(
            "INSERT INTO invoice_edits"
            " (invoice_id, field, old_value, new_value, edited_at)"
            " VALUES (?, 'review', '已确认', '待确认', ?)",
            (invoice_id, stamp),
        )
    edit_id = cursor.lastrowid
    if edit_id is None:  # pragma: no cover - sqlite always returns a row id
        raise RuntimeError("无法记录复核")
    return InvoiceEdit(
        id=edit_id,
        field="review",
        old_value="已确认",
        new_value="待确认",
        edited_at=stamp,
    )


def delete_invoices(
    connection: sqlite3.Connection,
    invoice_ids: Sequence[int],
    *,
    deleted_at: str | None = None,
    allow_invoices: bool = False,
) -> DeleteResult:
    """Remove records from the pool (e.g. itineraries that are not invoices).

    Deletion is the same soft delete as duplicate archiving: ``archived_at``
    hides the record from every default read path while the row (and its
    audit trail) stays in the database and ``restore_invoice`` can bring it
    back. Records linked to a report line are refused so a submitted report
    never loses its evidence; source PDFs are never touched.

    Only non-invoice documents (``NON_INVOICE_TYPES``) are deleted by default;
    a recognized invoice needs ``allow_invoices=True``, which the workbench
    passes only after an explicit second confirmation. Deleting a recognized
    invoice is marked as such in the ``delete`` audit row.
    """
    ids = list(dict.fromkeys(int(value) for value in invoice_ids))
    if not ids:
        raise InvoiceError("请选择要删除的记录")
    if len(ids) > MAX_DELETE_IDS:
        raise InvoiceError(f"一次最多删除 {MAX_DELETE_IDS} 条记录")
    placeholders = ",".join("?" for _ in ids)
    type_placeholders = ",".join("?" for _ in _NON_INVOICE_SORTED)
    stamp = deleted_at or db.utc_now()
    with connection:
        rows = connection.execute(
            f"SELECT * FROM invoices WHERE id IN ({placeholders})", tuple(ids)
        ).fetchall()
        found = {row["id"] for row in rows}
        missing = [value for value in ids if value not in found]
        if missing:
            shown = "、".join(f"#{value}" for value in missing[:5])
            raise InvoiceError(f"记录不存在：{shown}")
        for row in rows:
            if row["archived_at"]:
                raise InvoiceError(f"记录 #{row['id']} 已归档或已删除")
            months = _linked_report_months(connection, row["id"])
            if months:
                raise InvoiceError(
                    f"记录 #{row['id']} 已关联报销单（{'、'.join(months)}），"
                    "请先从报销单移除再删除"
                )
            if not allow_invoices and row["invoice_type"] not in NON_INVOICE_TYPES:
                raise InvoiceError(
                    f"记录 #{row['id']} 是已识别发票，不是非发票记录；"
                    "确要删除需显式确认"
                )
        for row in rows:
            # The UPDATE re-checks archived/linked/type state in the same
            # statement, so another connection cannot link, archive or
            # reclassify the record between the validation above and this write.
            cursor = connection.execute(
                "UPDATE invoices SET archived_at = ?"
                " WHERE id = ? AND archived_at = ''"
                f" AND (invoice_type IN ({type_placeholders}) OR ?)"
                " AND NOT EXISTS (SELECT 1 FROM report_line_invoices li"
                "                 WHERE li.invoice_id = invoices.id)",
                (
                    stamp,
                    row["id"],
                    *_NON_INVOICE_SORTED,
                    1 if allow_invoices else 0,
                ),
            )
            if cursor.rowcount != 1:
                raise InvoiceError(
                    f"记录 #{row['id']} 刚刚被改动（已归档、已关联报销单或已改判类型），"
                    "请刷新后重试"
                )
            is_non_invoice = row["invoice_type"] in NON_INVOICE_TYPES
            _audit_warning(
                connection,
                row["id"],
                DELETE_FIELD,
                "在池中",
                "删除（移出发票池）"
                if is_non_invoice
                else f"删除已识别发票（{row['invoice_type']}，移出发票池）",
                stamp,
            )
    return DeleteResult(deleted_ids=tuple(ids))


def _linked_report_months(
    connection: sqlite3.Connection, invoice_id: int
) -> list[str]:
    return [
        row["month"] or f"#{row['report_id']}"
        for row in connection.execute(
            "SELECT DISTINCT r.id AS report_id, r.month"
            " FROM report_line_invoices li"
            " JOIN report_lines l ON l.id = li.line_id"
            " JOIN reports r ON r.id = l.report_id"
            " WHERE li.invoice_id = ? ORDER BY r.id",
            (invoice_id,),
        )
    ]


def resolve_conflicts(
    connection: sqlite3.Connection,
    keep_id: int,
    archive_ids: list[int] | tuple[int, ...],
    *,
    resolved_at: str | None = None,
) -> ConflictResolution:
    """Keep one record for an invoice number and archive the duplicates.

    Archiving hides a record from the pool, exports, and future dedup checks
    without deleting it: source PDFs stay untouched and the record can be
    restored. Records already attached to a report line are refused so a
    submitted report never loses a linked invoice.
    """
    ids = list(dict.fromkeys(int(value) for value in archive_ids))
    if not ids:
        raise InvoiceError("请选择要归档的重复票")
    if keep_id in ids:
        raise InvoiceError("保留的发票不能在归档列表中")
    keep = connection.execute(
        "SELECT * FROM invoices WHERE id = ?", (keep_id,)
    ).fetchone()
    if keep is None:
        raise InvoiceError(f"发票不存在：#{keep_id}")
    if keep["archived_at"]:
        raise InvoiceError("保留的发票已归档，请先从归档中恢复")
    number = keep["invoice_number"]
    if not number:
        raise InvoiceError("这张发票没有票号，无法按票号审查")

    placeholders = ",".join("?" for _ in ids)
    archived = connection.execute(
        f"SELECT * FROM invoices WHERE id IN ({placeholders})", tuple(ids)
    ).fetchall()
    found = {row["id"] for row in archived}
    missing = [value for value in ids if value not in found]
    if missing:
        shown = "、".join(f"#{value}" for value in missing[:5])
        raise InvoiceError(f"发票不存在：{shown}")
    for row in archived:
        if row["archived_at"]:
            raise InvoiceError(f"发票 #{row['id']} 已归档")
        if row["invoice_number"] != number:
            raise InvoiceError("只能归档票号相同的发票")
        months = _linked_report_months(connection, row["id"])
        if months:
            raise InvoiceError(
                f"发票 #{row['id']} 已关联报销单（{'、'.join(months)}），"
                "请先从报销单移除再归档"
            )

    stamp = resolved_at or db.utc_now()
    archived_ids: list[int] = []
    cleared: list[str] = []
    with connection:
        for row in archived:
            warnings = _warnings_list(row["warnings"])
            remaining = [item for item in warnings if item not in CONFLICT_WARNINGS]
            connection.execute(
                "UPDATE invoices SET archived_at = ?, warnings = ? WHERE id = ?",
                (stamp, json.dumps(remaining, ensure_ascii=False), row["id"]),
            )
            _audit_warning(
                connection,
                row["id"],
                ARCHIVE_FIELD,
                "保留",
                f"归档（与 #{keep_id} 重复）",
                stamp,
            )
            archived_ids.append(row["id"])
        keep_warnings = _warnings_list(keep["warnings"])
        resolved = [item for item in keep_warnings if item in CONFLICT_WARNINGS]
        if resolved:
            remaining = [item for item in keep_warnings if item not in CONFLICT_WARNINGS]
            connection.execute(
                "UPDATE invoices SET warnings = ? WHERE id = ?",
                (json.dumps(remaining, ensure_ascii=False), keep_id),
            )
            _audit_warning(
                connection,
                keep_id,
                CONFLICT_FIELD,
                "；".join(resolved),
                "已解决：保留本张，归档 "
                + "、".join(f"#{value}" for value in archived_ids),
                stamp,
            )
            cleared = resolved
    return ConflictResolution(
        kept_id=keep_id,
        archived_ids=tuple(archived_ids),
        cleared_warnings=tuple(cleared),
    )


def restore_invoice(
    connection: sqlite3.Connection,
    invoice_id: int,
    *,
    restored_at: str | None = None,
) -> RestoreResult:
    """Bring an archived record back; re-flag it if the number still collides."""
    row = connection.execute(
        "SELECT * FROM invoices WHERE id = ?", (invoice_id,)
    ).fetchone()
    if row is None:
        raise InvoiceError(f"发票不存在：#{invoice_id}")
    if not row["archived_at"]:
        raise InvoiceError("这张发票没有归档")
    stamp = restored_at or db.utc_now()
    with connection:
        connection.execute(
            "UPDATE invoices SET archived_at = '' WHERE id = ?", (invoice_id,)
        )
        warning = _flag_identity_conflict(connection, invoice_id, row, {}, stamp)
        if warning is not None:
            warnings = _warnings_list(row["warnings"])
            if warning not in warnings:
                warnings.append(warning)
            connection.execute(
                "UPDATE invoices SET warnings = ?, needs_review = 1 WHERE id = ?",
                (json.dumps(warnings, ensure_ascii=False), invoice_id),
            )
            _audit_warning(connection, invoice_id, "warning", "", warning, stamp)
        _audit_warning(
            connection,
            invoice_id,
            ARCHIVE_FIELD,
            "归档",
            "恢复为有效发票" + (f"；仍有同号冲突：{warning}" if warning else ""),
            stamp,
        )
    return RestoreResult(invoice_id=invoice_id, conflict_warning=warning)


def invoice_edits(
    connection: sqlite3.Connection, invoice_id: int, *, limit: int = 20
) -> list[InvoiceEdit]:
    """Newest corrections first, capped so a long history cannot flood the UI."""
    rows = connection.execute(
        "SELECT id, field, old_value, new_value, edited_at FROM invoice_edits"
        " WHERE invoice_id = ? ORDER BY id DESC LIMIT ?",
        (invoice_id, limit),
    ).fetchall()
    return [
        InvoiceEdit(
            id=row["id"],
            field=row["field"],
            old_value=row["old_value"],
            new_value=row["new_value"],
            edited_at=row["edited_at"],
        )
        for row in rows
    ]
