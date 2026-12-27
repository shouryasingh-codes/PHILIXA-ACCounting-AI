"""Incremental AlterID Tally sync, XML normalizers, PostgreSQL warehouse ETL, and RLS analytics sessions."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tally import TallyReadCompany, TallySnapshot
from app.models.tally_warehouse import (
    DimTallyLedger,
    DimTallyStockItem,
    FactTallyVoucher,
    FactTallyVoucherInventory,
    FactTallyVoucherLedger,
    TallySyncWatermark,
)
from app.services.tally.tally_connector import TallyError, name, value

logger = logging.getLogger(__name__)

from app.services.tally.tally_alter_sync_codec import (
    IST,
    WAREHOUSE_MAX_PAGES,
    WAREHOUSE_MAX_PAGE_BYTES,
    WAREHOUSE_PAGE_SIZE,
    _DAYS_RE,
    _GSTIN_CLEAN_RE,
    _GST_STATE_CODES,
    _NUM_RE,
    _QTY_UNIT_RE,
    _classify_party_group,
    _derive_state_from_gstin,
    _extract_hsn_src_hint,
    _extract_item_hsn_gst,
    _extract_item_hsn_gst_with_hierarchy,
    _extract_ledger_gst_reg_type,
    _extract_ledger_gstin,
    _extract_ledger_state,
    _extract_rate_details_gst,
    _format_group_lineage,
    _node_int,
    _node_optional_int,
    _paginate_records,
    _parse_decimal_safe,
    _parse_due_date,
    _parse_int,
    _parse_optional_int,
    _parse_qty_unit,
    _parse_rate,
    _parse_tally_date,
    _sanitize_gstin,
    _today_ist,
    _utcnow,
    build_group_ancestry,
    execute_alter_guid_reconcile,
    execute_alter_sync_delta,
    extract_company_gst_profile,
    normalize_ledger_xml,
    normalize_stock_item_xml,
    normalize_voucher_xml,
    validate_alter_sync_payload,
)

RECONCILE_INTERVAL = timedelta(minutes=15)

@asynccontextmanager
async def analytics_session(
    organization_id: str,
    company_id: str,
    *,
    db: AsyncSession | None = None,
):
    """Yield a tenant-scoped read-only session enforced by philixa_analytics_ro + FORCE RLS."""
    if not isinstance(organization_id, str) or not organization_id.strip():
        raise ValueError("organization_id is required for analytics_session")
    if not isinstance(company_id, str) or not company_id.strip():
        raise ValueError("company_id is required for analytics_session")

    org = organization_id.strip()
    comp = company_id.strip()

    if db is None:
        from app.database.session import AsyncSessionLocal

        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(text("SET LOCAL TRANSACTION READ ONLY"))
                await session.execute(text("SET LOCAL ROLE philixa_analytics_ro"))
                await session.execute(
                    text("SELECT set_config('app.org_id', :org_id, true), set_config('app.company_id', :comp_id, true)"),
                    {"org_id": org, "comp_id": comp},
                )
                yield session
        return

    tx_cm = db.begin_nested() if db.in_transaction() else db.begin()
    async with tx_cm:
        await db.execute(text("SET LOCAL ROLE philixa_analytics_ro"))
        await db.execute(
            text("SELECT set_config('app.org_id', :org_id, true), set_config('app.company_id', :comp_id, true)"),
            {"org_id": org, "comp_id": comp},
        )
        try:
            yield db
        finally:
            # If the nested block succeeded cleanly, restore the session role/GUCs for the caller.
            if db.is_active:
                try:
                    await db.execute(
                        text("SELECT set_config('app.org_id', '', true), set_config('app.company_id', '', true)")
                    )
                    await db.execute(text("RESET ROLE"))
                except Exception:
                    pass



async def _ensure_watermark(db: AsyncSession, organization_id: str, company_id: str) -> TallySyncWatermark:
    stmt = (
        pg_insert(TallySyncWatermark)
        .values(
            company_id=company_id,
            organization_id=organization_id,
            last_master_alter_id=0,
            last_voucher_alter_id=0,
            status="idle",
        )
        .on_conflict_do_nothing(index_elements=["company_id"])
    )
    await db.execute(stmt)
    watermark = await db.get(TallySyncWatermark, company_id, populate_existing=True)
    assert watermark is not None
    return watermark


async def upsert_warehouse_delta(
    db: AsyncSession,
    organization_id: str,
    company_id: str,
    records: list[dict[str, Any]],
    *,
    max_master_alter_id: int | None = None,
    max_voucher_alter_id: int | None = None,
    commit: bool = True,
) -> dict[str, int]:
    """Idempotently upsert normalized ledgers, stock items, vouchers, and child lines inside one transaction."""
    watermark = await _ensure_watermark(db, organization_id, company_id)
    now_ts = _utcnow()
    counts = {"ledgers": 0, "stock_items": 0, "vouchers": 0, "inventory_lines": 0, "ledger_lines": 0}

    ledgers = [r["row"] for r in records if r.get("kind") == "ledger"]
    stock_items = [r["row"] for r in records if r.get("kind") == "stock_item"]
    vouchers = [r["row"] for r in records if r.get("kind") == "voucher"]

    observed_master_alter = watermark.last_master_alter_id
    observed_voucher_alter = watermark.last_voucher_alter_id

    if ledgers:
        dedup_ledgers = {row["guid"]: row for row in ledgers}
        ledger_values = []
        for row in dedup_ledgers.values():
            alter_val = int(row.get("alter_id") or 0)
            observed_master_alter = max(observed_master_alter, alter_val)
            ledger_values.append(
                {
                    "id": uuid.uuid4().hex,
                    "organization_id": organization_id,
                    "company_id": company_id,
                    "guid": row["guid"],
                    "master_id": row.get("master_id"),
                    "alter_id": alter_val,
                    "name": row["name"],
                    "parent_group": row.get("parent_group"),
                    "group_lineage": row.get("group_lineage"),
                    "gstin": _sanitize_gstin(row.get("gstin")),
                    "gst_registration_type": row.get("gst_registration_type"),
                    "state": (row.get("state") or "").strip()[:100] or _derive_state_from_gstin(row.get("gstin")),
                    "closing_balance": Decimal(str(row.get("closing_balance") or "0.00")),
                    "is_supplier": bool(row.get("is_supplier")),
                    "is_customer": bool(row.get("is_customer")),
                    "is_deleted": False,
                    "updated_at": now_ts,
                }
            )
        stmt = pg_insert(DimTallyLedger).values(ledger_values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": stmt.excluded.master_id,
                "alter_id": stmt.excluded.alter_id,
                "name": stmt.excluded.name,
                "parent_group": stmt.excluded.parent_group,
                "group_lineage": func.coalesce(stmt.excluded.group_lineage, DimTallyLedger.group_lineage),
                "gstin": func.coalesce(stmt.excluded.gstin, DimTallyLedger.gstin),
                "gst_registration_type": func.coalesce(stmt.excluded.gst_registration_type, DimTallyLedger.gst_registration_type),
                "state": func.coalesce(stmt.excluded.state, DimTallyLedger.state),
                "closing_balance": stmt.excluded.closing_balance,
                "is_supplier": stmt.excluded.is_supplier,
                "is_customer": stmt.excluded.is_customer,
                "is_deleted": False,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await db.execute(stmt)
        counts["ledgers"] = len(ledger_values)

    if stock_items:
        dedup_items = {row["guid"]: row for row in stock_items}
        item_values = []
        for row in dedup_items.values():
            alter_val = int(row.get("alter_id") or 0)
            observed_master_alter = max(observed_master_alter, alter_val)
            gst_raw = row.get("gst_rate")
            item_values.append(
                {
                    "id": uuid.uuid4().hex,
                    "organization_id": organization_id,
                    "company_id": company_id,
                    "guid": row["guid"],
                    "master_id": row.get("master_id"),
                    "alter_id": alter_val,
                    "name": row["name"],
                    "parent_group": row.get("parent_group"),
                    "base_unit": row.get("base_unit"),
                    "hsn_code": row.get("hsn_code"),
                    "gst_rate": Decimal(str(gst_raw)) if gst_raw is not None else None,
                    "hsn_source": row.get("hsn_source"),
                    "closing_qty": Decimal(str(row.get("closing_qty") or "0")),
                    "closing_value": Decimal(str(row.get("closing_value") or "0.00")),
                    "is_deleted": False,
                    "updated_at": now_ts,
                }
            )
        stmt = pg_insert(DimTallyStockItem).values(item_values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": stmt.excluded.master_id,
                "alter_id": stmt.excluded.alter_id,
                "name": stmt.excluded.name,
                "parent_group": stmt.excluded.parent_group,
                "base_unit": stmt.excluded.base_unit,
                "hsn_code": func.coalesce(stmt.excluded.hsn_code, DimTallyStockItem.hsn_code),
                "gst_rate": func.coalesce(stmt.excluded.gst_rate, DimTallyStockItem.gst_rate),
                "hsn_source": func.coalesce(stmt.excluded.hsn_source, DimTallyStockItem.hsn_source),
                "closing_qty": stmt.excluded.closing_qty,
                "closing_value": stmt.excluded.closing_value,
                "is_deleted": False,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await db.execute(stmt)
        counts["stock_items"] = len(item_values)

    if vouchers:
        dedup_vouchers = {row["guid"]: row for row in vouchers}
        voucher_values = []
        for row in dedup_vouchers.values():
            alter_val = int(row.get("alter_id") or 0)
            observed_voucher_alter = max(observed_voucher_alter, alter_val)
            vdate = (
                row["voucher_date"]
                if isinstance(row["voucher_date"], date)
                else date.fromisoformat(str(row["voucher_date"]))
            )
            voucher_values.append(
                {
                    "id": uuid.uuid4().hex,
                    "organization_id": organization_id,
                    "company_id": company_id,
                    "guid": row["guid"],
                    "master_id": row.get("master_id"),
                    "alter_id": alter_val,
                    "voucher_number": row.get("voucher_number"),
                    "reference_no": row.get("reference_no"),
                    "voucher_date": vdate,
                    "voucher_type": row["voucher_type"],
                    "party_ledger_guid": row.get("party_ledger_guid"),
                    "party_name": row.get("party_name"),
                    "total_amount": Decimal(str(row.get("total_amount") or "0.00")),
                    "is_cancelled": bool(row.get("is_cancelled")),
                    "is_optional": bool(row.get("is_optional")),
                    "is_deleted": False,
                    "narration": row.get("narration"),
                    "updated_at": now_ts,
                }
            )
        stmt = pg_insert(FactTallyVoucher).values(voucher_values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": stmt.excluded.master_id,
                "alter_id": stmt.excluded.alter_id,
                "voucher_number": stmt.excluded.voucher_number,
                "reference_no": stmt.excluded.reference_no,
                "voucher_date": stmt.excluded.voucher_date,
                "voucher_type": stmt.excluded.voucher_type,
                "party_ledger_guid": stmt.excluded.party_ledger_guid,
                "party_name": stmt.excluded.party_name,
                "total_amount": stmt.excluded.total_amount,
                "is_cancelled": stmt.excluded.is_cancelled,
                "is_optional": stmt.excluded.is_optional,
                "is_deleted": False,
                "narration": stmt.excluded.narration,
                "updated_at": stmt.excluded.updated_at,
            },
        ).returning(FactTallyVoucher.id, FactTallyVoucher.guid)

        res = await db.execute(stmt)
        voucher_id_by_guid = {guid_val: vid for vid, guid_val in res.all()}
        voucher_ids = list(voucher_id_by_guid.values())

        if voucher_ids:
            await db.execute(delete(FactTallyVoucherInventory).where(FactTallyVoucherInventory.voucher_id.in_(voucher_ids)))
            await db.execute(delete(FactTallyVoucherLedger).where(FactTallyVoucherLedger.voucher_id.in_(voucher_ids)))

        inv_insert_rows: list[dict[str, Any]] = []
        led_insert_rows: list[dict[str, Any]] = []
        for guid_val, row in dedup_vouchers.items():
            vid = voucher_id_by_guid[guid_val]
            for inv in row.get("inventory_lines") or []:
                iv_date = (
                    inv["voucher_date"]
                    if isinstance(inv["voucher_date"], date)
                    else date.fromisoformat(str(inv["voucher_date"]))
                )
                gst_raw = inv.get("gst_rate")
                inv_insert_rows.append(
                    {
                        "id": uuid.uuid4().hex,
                        "organization_id": organization_id,
                        "company_id": company_id,
                        "voucher_id": vid,
                        "voucher_date": iv_date,
                        "voucher_type": inv["voucher_type"],
                        "party_name": inv.get("party_name"),
                        "item_guid": inv.get("item_guid"),
                        "item_name": inv["item_name"],
                        "quantity": Decimal(str(inv["quantity"])),
                        "unit": inv.get("unit"),
                        "rate": Decimal(str(inv.get("rate") or "0")),
                        "discount_amount": Decimal(str(inv.get("discount_amount") or "0.00")),
                        "amount": Decimal(str(inv["amount"])),
                        "gst_rate": Decimal(str(gst_raw)) if gst_raw is not None else None,
                    }
                )
            for le in row.get("ledger_lines") or []:
                le_date = (
                    le["voucher_date"]
                    if isinstance(le["voucher_date"], date)
                    else date.fromisoformat(str(le["voucher_date"]))
                )
                due_raw = le.get("due_date")
                due_val = (
                    due_raw
                    if isinstance(due_raw, date)
                    else (date.fromisoformat(str(due_raw)) if due_raw else None)
                )
                led_insert_rows.append(
                    {
                        "id": uuid.uuid4().hex,
                        "organization_id": organization_id,
                        "company_id": company_id,
                        "voucher_id": vid,
                        "voucher_date": le_date,
                        "ledger_guid": le.get("ledger_guid"),
                        "ledger_name": le["ledger_name"],
                        "ledger_group": le.get("ledger_group"),
                        "amount": Decimal(str(le["amount"])),
                        "is_deemed_positive": bool(le.get("is_deemed_positive")),
                        "bill_ref_name": le.get("bill_ref_name"),
                        "bill_type": le.get("bill_type"),
                        "due_date": due_val,
                    }
                )

        if inv_insert_rows:
            await db.execute(pg_insert(FactTallyVoucherInventory).values(inv_insert_rows))
        if led_insert_rows:
            await db.execute(pg_insert(FactTallyVoucherLedger).values(led_insert_rows))

        counts["vouchers"] = len(voucher_values)
        counts["inventory_lines"] = len(inv_insert_rows)
        counts["ledger_lines"] = len(led_insert_rows)

    if max_master_alter_id is not None:
        observed_master_alter = max(observed_master_alter, max_master_alter_id)
    if max_voucher_alter_id is not None:
        observed_voucher_alter = max(observed_voucher_alter, max_voucher_alter_id)

    watermark.last_master_alter_id = observed_master_alter
    watermark.last_voucher_alter_id = observed_voucher_alter
    watermark.last_synced_at = now_ts
    watermark.masters_synced_at = now_ts
    watermark.status = "synced"
    watermark.error = None

    if commit:
        await db.commit()
    else:
        await db.flush()
    return counts


async def sync_warehouse_from_snapshot(
    db: AsyncSession,
    organization_id: str,
    company_id: str,
    company_name: str,
    raw_catalog: dict[str, Any],
    *,
    snapshot_items: list[dict[str, Any]] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Enrich warehouse masters + company GST profile directly from tally_snapshots.catalog (zero .exe reinstall)."""
    from app.services.tally.tally_sync_protocol import deserialize_catalog

    led_sample = raw_catalog.get("ledgers") or []
    if led_sample and not isinstance(led_sample[0], str):
        catalog = raw_catalog
    else:
        catalog = deserialize_catalog(raw_catalog)

    watermark = await _ensure_watermark(db, organization_id, company_id)
    now_ts = _utcnow()

    profile = extract_company_gst_profile(catalog, company_name)
    watermark.is_gst_on = profile["is_gst_on"]
    if profile["company_gstin"] is not None:
        watermark.company_gstin = profile["company_gstin"]
    if profile["company_state"] is not None:
        watermark.company_state = profile["company_state"]
    if profile["company_country"] is not None:
        watermark.company_country = profile["company_country"]
    if profile["books_from"] is not None:
        watermark.books_from = profile["books_from"]
    if profile["gst_registrations"] is not None:
        watermark.gst_registrations = profile["gst_registrations"]
    watermark.masters_synced_at = now_ts
    # NEVER set watermark.last_synced_at here; only full AlterID voucher sync marks transactions synced.

    group_ancestry = build_group_ancestry(catalog.get("groups") or [])
    stock_group_map = {
        name(sg).strip().casefold(): sg
        for sg in (catalog.get("stock_groups") or [])
        if name(sg).strip()
    }
    qty_overlay: dict[str, str] = {}
    for row in snapshot_items or []:
        if isinstance(row, dict) and row.get("item") and row.get("quantity") not in (None, ""):
            qty_overlay[str(row["item"]).strip().casefold()] = str(row["quantity"])

    counts = {"ledgers": 0, "stock_items": 0, "company_gst_updated": True}

    ledger_rows: list[dict[str, Any]] = []
    for node in catalog.get("ledgers") or []:
        norm = normalize_ledger_xml(node, group_ancestry)
        if not norm:
            continue
        ledger_rows.append(
            {
                "id": uuid.uuid4().hex,
                "organization_id": organization_id,
                "company_id": company_id,
                "guid": norm["guid"],
                "master_id": norm["master_id"],
                "alter_id": norm["alter_id"],
                "name": norm["name"],
                "parent_group": norm["parent_group"],
                "group_lineage": norm["group_lineage"],
                "gstin": norm["gstin"],
                "gst_registration_type": norm["gst_registration_type"],
                "state": norm["state"],
                "closing_balance": Decimal(str(norm["closing_balance"])),
                "is_supplier": bool(norm["is_supplier"]),
                "is_customer": bool(norm["is_customer"]),
                "is_deleted": False,
                "updated_at": now_ts,
            }
        )
    if ledger_rows:
        dedup_ledgers = {r["guid"]: r for r in ledger_rows}
        stmt = pg_insert(DimTallyLedger).values(list(dedup_ledgers.values()))
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": func.coalesce(stmt.excluded.master_id, DimTallyLedger.master_id),
                "alter_id": case(
                    (DimTallyLedger.alter_id > stmt.excluded.alter_id, DimTallyLedger.alter_id),
                    else_=stmt.excluded.alter_id,
                ),
                "name": stmt.excluded.name,
                "parent_group": stmt.excluded.parent_group,
                "group_lineage": func.coalesce(stmt.excluded.group_lineage, DimTallyLedger.group_lineage),
                "gstin": func.coalesce(stmt.excluded.gstin, DimTallyLedger.gstin),
                "gst_registration_type": func.coalesce(stmt.excluded.gst_registration_type, DimTallyLedger.gst_registration_type),
                "state": func.coalesce(stmt.excluded.state, DimTallyLedger.state),
                "closing_balance": case(
                    (
                        ((DimTallyLedger.alter_id > 0) & (DimTallyLedger.alter_id >= stmt.excluded.alter_id))
                        | ((stmt.excluded.closing_balance == Decimal("0.00")) & (DimTallyLedger.closing_balance != Decimal("0.00"))),
                        DimTallyLedger.closing_balance,
                    ),
                    else_=stmt.excluded.closing_balance,
                ),
                "is_supplier": stmt.excluded.is_supplier,
                "is_customer": stmt.excluded.is_customer,
                "is_deleted": False,
                "updated_at": now_ts,
            },
        )
        await db.execute(stmt)
        counts["ledgers"] = len(dedup_ledgers)

    item_rows: list[dict[str, Any]] = []
    for node in catalog.get("items") or []:
        norm = normalize_stock_item_xml(
            node, stock_group_map=stock_group_map, company_node=profile["company_node"]
        )
        if not norm:
            continue
        closing_qty_dec = Decimal(str(norm["closing_qty"]))
        if closing_qty_dec == Decimal("0") and norm["name"].casefold() in qty_overlay:
            closing_qty_dec = _parse_decimal_safe(qty_overlay[norm["name"].casefold()], Decimal("0")).quantize(Decimal("0.0001"))
        gst_raw = norm["gst_rate"]
        item_rows.append(
            {
                "id": uuid.uuid4().hex,
                "organization_id": organization_id,
                "company_id": company_id,
                "guid": norm["guid"],
                "master_id": norm["master_id"],
                "alter_id": norm["alter_id"],
                "name": norm["name"],
                "parent_group": norm["parent_group"],
                "base_unit": norm["base_unit"],
                "hsn_code": norm["hsn_code"],
                "gst_rate": Decimal(str(gst_raw)) if gst_raw is not None else None,
                "hsn_source": norm["hsn_source"],
                "closing_qty": closing_qty_dec,
                "closing_value": Decimal(str(norm["closing_value"])),
                "is_deleted": False,
                "updated_at": now_ts,
            }
        )
    if item_rows:
        dedup_items = {r["guid"]: r for r in item_rows}
        stmt = pg_insert(DimTallyStockItem).values(list(dedup_items.values()))
        stmt = stmt.on_conflict_do_update(
            index_elements=["company_id", "guid"],
            set_={
                "master_id": func.coalesce(stmt.excluded.master_id, DimTallyStockItem.master_id),
                "alter_id": case(
                    (DimTallyStockItem.alter_id > stmt.excluded.alter_id, DimTallyStockItem.alter_id),
                    else_=stmt.excluded.alter_id,
                ),
                "name": stmt.excluded.name,
                "parent_group": stmt.excluded.parent_group,
                "base_unit": func.coalesce(stmt.excluded.base_unit, DimTallyStockItem.base_unit),
                "hsn_code": func.coalesce(stmt.excluded.hsn_code, DimTallyStockItem.hsn_code),
                "gst_rate": func.coalesce(stmt.excluded.gst_rate, DimTallyStockItem.gst_rate),
                "hsn_source": func.coalesce(stmt.excluded.hsn_source, DimTallyStockItem.hsn_source),
                "closing_qty": case(
                    ((DimTallyStockItem.alter_id > 0) & (DimTallyStockItem.alter_id >= stmt.excluded.alter_id), DimTallyStockItem.closing_qty),
                    else_=stmt.excluded.closing_qty,
                ),
                "closing_value": case(
                    (
                        ((DimTallyStockItem.alter_id > 0) & (DimTallyStockItem.alter_id >= stmt.excluded.alter_id))
                        | ((stmt.excluded.closing_value == Decimal("0.00")) & (DimTallyStockItem.closing_value != Decimal("0.00"))),
                        DimTallyStockItem.closing_value,
                    ),
                    else_=stmt.excluded.closing_value,
                ),
                "is_deleted": False,
                "updated_at": now_ts,
            },
        )
        await db.execute(stmt)
        counts["stock_items"] = len(dedup_items)

    if commit:
        await db.commit()
    else:
        await db.flush()
    return counts


async def reconcile_deleted_guids(
    db: AsyncSession,
    organization_id: str,
    company_id: str,
    active_guids: dict[str, list[str] | set[str]],
    *,
    commit: bool = True,
) -> dict[str, int]:
    """Soft-mark warehouse rows deleted when their GUID is absent from Tally's active GUID set."""
    watermark = await _ensure_watermark(db, organization_id, company_id)
    deleted_counts: dict[str, int] = {}
    targets = (
        ("ledgers", DimTallyLedger),
        ("stock_items", DimTallyStockItem),
        ("vouchers", FactTallyVoucher),
    )
    for key, model in targets:
        if key not in active_guids:
            continue
        active_set = sorted({str(g) for g in active_guids[key] if g})
        conds = [
            model.organization_id == organization_id,
            model.company_id == company_id,
            model.is_deleted.is_(False),
        ]
        if active_set:
            conds.append(model.guid.notin_(active_set))
        res = await db.execute(update(model).where(*conds).values(is_deleted=True, updated_at=_utcnow()))
        deleted_counts[key] = int(res.rowcount or 0)

    watermark.last_reconciled_at = _utcnow()
    if commit:
        await db.commit()
    else:
        await db.flush()
    return deleted_counts


async def _run_sync_op(
    db: AsyncSession,
    company: TallyReadCompany,
    op_name: str,
    *,
    use_bridge: bool,
    payload: dict[str, Any] | None = None,
    generation: str | None = None,
    page: int | None = None,
) -> dict[str, Any]:
    from app.services.tally.tally_sync import operation
    from app.services.tally.tally_sync_protocol import execute_sync

    kwargs: dict[str, Any] = {}
    if payload is not None:
        kwargs["payload"] = payload
    if generation is not None:
        kwargs["generation"] = generation
    if page is not None:
        kwargs["page"] = page

    if use_bridge:
        return await operation(db, company, op_name, **kwargs)
    return await execute_sync(op_name, company=company.name, identity=company.identity, **kwargs)


async def _fetch_verified_warehouse_pages(
    db: AsyncSession,
    company: TallyReadCompany,
    op_name: str,
    *,
    use_bridge: bool,
    payload: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    manifest = await _run_sync_op(db, company, op_name, use_bridge=use_bridge, payload=payload)
    if (manifest.get("company"), manifest.get("identity")) != (company.name, company.identity):
        raise TallyError("Warehouse sync company/identity mismatch.")
    hashes = manifest.get("hashes")
    if not isinstance(hashes, list) or len(hashes) > WAREHOUSE_MAX_PAGES:
        raise TallyError("Warehouse sync manifest invalid.")
    gen = manifest.get("generation")
    all_records: list[dict[str, Any]] = []
    for idx, expected_hash in enumerate(hashes):
        reply = await _run_sync_op(
            db,
            company,
            op_name,
            use_bridge=use_bridge,
            payload=payload,
            generation=gen,
            page=idx,
        )
        entries = reply.get("records")
        if reply.get("generation") != gen or reply.get("page") != idx or not isinstance(entries, list):
            raise TallyError("Warehouse sync page mismatch.")
        encoded = json.dumps(entries, sort_keys=True).encode("utf-8")
        if hashlib.sha256(encoded).hexdigest() != expected_hash:
            raise TallyError("Warehouse sync page checksum mismatch.")
        all_records.extend(entries)
    return manifest, all_records


async def sync_company_warehouse(
    db: AsyncSession,
    company: TallyReadCompany,
    *,
    allow_direct_fallback: bool = False,
    force_reconcile: bool = False,
) -> dict[str, Any]:
    """Synchronize one TallyReadCompany incrementally via AlterID into PostgreSQL warehouse."""
    from app.services.tally.tally_sync import bound_device, company_lock

    async with company_lock(company.id) as locked:
        if not locked:
            return {"status": "skipped", "reason": "lock_busy"}

        async def _try_snapshot_masters_fallback() -> dict[str, Any] | None:
            if not hasattr(db, "get"):
                return None
            snapshot = await db.get(TallySnapshot, company.id)
            if snapshot is None or not isinstance(getattr(snapshot, "catalog", None), dict):
                return None
            wm = await _ensure_watermark(db, company.organization_id, company.id)
            snap_ts = getattr(snapshot, "collected_at", None)
            if wm.masters_synced_at is None or (snap_ts is not None and snap_ts > wm.masters_synced_at) or wm.is_gst_on is None:
                counts = await sync_warehouse_from_snapshot(
                    db,
                    company.organization_id,
                    company.id,
                    company.name,
                    snapshot.catalog,
                    snapshot_items=getattr(snapshot, "items", None),
                    commit=True,
                )
                return {"status": "masters_synced", "reason": "snapshot_fallback_v11", "counts": counts}
            return None

        device = await bound_device(db, company)
        use_bridge = False
        if device is None:
            if not (allow_direct_fallback or os.getenv("PHILIXA_TALLY_ALLOW_LOCAL_READS", "0") == "1"):
                fb = await _try_snapshot_masters_fallback()
                if fb is not None:
                    return fb
                return {"status": "skipped", "reason": "device_required"}
        else:
            v13_ready = False
            redis = None
            try:
                from app.core.redis import get_redis_client

                redis = await get_redis_client()
                v13_ready = bool(
                    await redis.exists("tally:online:" + device.id)
                    and await redis.exists("tally:v13online:" + device.id)
                )
            except Exception:
                v13_ready = False
            finally:
                if redis is not None:
                    try:
                        await redis.aclose()
                    except Exception:
                        pass

            if v13_ready:
                use_bridge = True
            elif not (allow_direct_fallback or os.getenv("PHILIXA_TALLY_ALLOW_LOCAL_READS", "0") == "1"):
                fb = await _try_snapshot_masters_fallback()
                if fb is not None:
                    return fb
                return {"status": "skipped", "reason": "connector_v13_required"}

        watermark = await _ensure_watermark(db, company.organization_id, company.id)
        await db.commit()

        payload = {
            "last_master_alter_id": watermark.last_master_alter_id,
            "last_voucher_alter_id": watermark.last_voucher_alter_id,
            "as_of": _today_ist(),
        }
        try:
            manifest, delta_records = await _fetch_verified_warehouse_pages(
                db, company, "alter_sync_delta", use_bridge=use_bridge, payload=payload
            )
            counts = await upsert_warehouse_delta(
                db,
                company.organization_id,
                company.id,
                delta_records,
                max_master_alter_id=manifest.get("max_master_alter_id"),
                max_voucher_alter_id=manifest.get("max_voucher_alter_id"),
                commit=True,
            )

            deleted_counts: dict[str, int] = {}
            watermark = await db.get(TallySyncWatermark, company.id, populate_existing=True)
            if watermark is not None and getattr(watermark, "is_gst_on", "unset") is None and hasattr(db, "get"):
                snap = await db.get(TallySnapshot, company.id)
                if snap is not None and isinstance(getattr(snap, "catalog", None), dict):
                    await sync_warehouse_from_snapshot(
                        db,
                        company.organization_id,
                        company.id,
                        company.name,
                        snap.catalog,
                        snapshot_items=getattr(snap, "items", None),
                        commit=True,
                    )
                    watermark = await db.get(TallySyncWatermark, company.id, populate_existing=True)
            due_reconcile = force_reconcile or (
                watermark is not None
                and (watermark.last_reconciled_at is None or (_utcnow() - watermark.last_reconciled_at) >= RECONCILE_INTERVAL)
            )
            if due_reconcile:
                _, guid_records = await _fetch_verified_warehouse_pages(
                    db, company, "alter_guid_reconcile", use_bridge=use_bridge, payload={}
                )
                active: dict[str, list[str]] = {"ledgers": [], "stock_items": [], "vouchers": []}
                for rec in guid_records:
                    kind = rec.get("kind")
                    guid_val = rec.get("guid")
                    if kind in active and guid_val:
                        active[kind].append(guid_val)
                deleted_counts = await reconcile_deleted_guids(
                    db, company.organization_id, company.id, active, commit=True
                )

            return {
                "status": "synced",
                "counts": counts,
                "deleted_counts": deleted_counts,
                "max_master_alter_id": manifest.get("max_master_alter_id"),
                "max_voucher_alter_id": manifest.get("max_voucher_alter_id"),
            }
        except Exception as exc:
            await db.rollback()
            try:
                wm = await _ensure_watermark(db, company.organization_id, company.id)
                wm.status = "error"
                wm.error = str(exc)[:500]
                await db.commit()
            except Exception:
                await db.rollback()
            raise


_LAST_ALTER_SYNC_TICK_MONO: float = 0.0
_ALTER_SYNC_MIN_INTERVAL_S: float = 20.0


async def alter_sync_tick(ctx: Any) -> None:
    """Periodic ARQ worker job syncing all enabled Tally companies via AlterID."""
    global _LAST_ALTER_SYNC_TICK_MONO
    now_mono = time.monotonic()
    if _LAST_ALTER_SYNC_TICK_MONO and (now_mono - _LAST_ALTER_SYNC_TICK_MONO) < _ALTER_SYNC_MIN_INTERVAL_S:
        return
    _LAST_ALTER_SYNC_TICK_MONO = now_mono

    from app.database.session import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        company_ids = list((await db.scalars(select(TallyReadCompany.id).where(TallyReadCompany.enabled.is_(True)))).all())
        for company_id in company_ids:
            company = await db.get(TallyReadCompany, company_id, populate_existing=True)
            if not company or not company.enabled:
                continue
            try:
                await sync_company_warehouse(db, company)
            except TallyError as exc:
                await db.rollback()
                logger.info("alter_sync_tick company=%s skipped=%s", company_id, str(exc)[:150])
            except Exception as exc:
                await db.rollback()
                logger.error("alter_sync_tick company=%s error=%s", company_id, type(exc).__name__)
    _LAST_ALTER_SYNC_TICK_MONO = time.monotonic()
