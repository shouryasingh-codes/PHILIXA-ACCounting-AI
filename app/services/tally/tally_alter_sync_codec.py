"""Pure-Python AlterID Tally sync codec & XML normalizers (zero SQLAlchemy/DB imports).

Shared safely between the desktop Windows Connector (MSIX/EXE) and the server ETL module.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from app.services.tally.tally_connector import TallyError, name, value

WAREHOUSE_PAGE_SIZE = 100
WAREHOUSE_MAX_PAGE_BYTES = 250_000
WAREHOUSE_MAX_PAGES = 1000
IST = ZoneInfo("Asia/Kolkata")

_QTY_UNIT_RE = re.compile(r"^\s*([+-]?[\d,]+(?:\.\d+)?)\s*(.*?)\s*$")
_NUM_RE = re.compile(r"([+-]?[\d,]+(?:\.\d+)?)")
_DAYS_RE = re.compile(r"^\s*(\d+)\s*days?\s*$", re.IGNORECASE)
_GSTIN_CLEAN_RE = re.compile(r"^[A-Z0-9]{15}$")
_GST_STATE_CODES: dict[str, str] = {
    "01": "Jammu & Kashmir",
    "02": "Himachal Pradesh",
    "03": "Punjab",
    "04": "Chandigarh",
    "05": "Uttarakhand",
    "06": "Haryana",
    "07": "Delhi",
    "08": "Rajasthan",
    "09": "Uttar Pradesh",
    "10": "Bihar",
    "11": "Sikkim",
    "12": "Arunachal Pradesh",
    "13": "Nagaland",
    "14": "Manipur",
    "15": "Mizoram",
    "16": "Tripura",
    "17": "Meghalaya",
    "18": "Assam",
    "19": "West Bengal",
    "20": "Jharkhand",
    "21": "Odisha",
    "22": "Chhattisgarh",
    "23": "Madhya Pradesh",
    "24": "Gujarat",
    "25": "Daman and Diu",
    "26": "Dadra and Nagar Haveli and Daman and Diu",
    "27": "Maharashtra",
    "28": "Andhra Pradesh (Old)",
    "29": "Karnataka",
    "30": "Goa",
    "31": "Lakshadweep",
    "32": "Kerala",
    "33": "Tamil Nadu",
    "34": "Puducherry",
    "35": "Andaman and Nicobar Islands",
    "36": "Telangana",
    "37": "Andhra Pradesh",
    "38": "Ladakh",
    "97": "Other Territory",
    "99": "Centre Jurisdiction",
}


def _sanitize_gstin(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", str(raw)).upper()[:32]
    return cleaned or None


def _derive_state_from_gstin(gstin: str | None) -> str | None:
    cleaned = _sanitize_gstin(gstin)
    if not cleaned or not _GSTIN_CLEAN_RE.match(cleaned):
        return None
    return _GST_STATE_CODES.get(cleaned[:2])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _today_ist() -> str:
    return datetime.now(IST).date().isoformat()



def _parse_int(raw: str | None, default: int = 0) -> int:
    text_val = (raw or "").strip().replace(",", "")
    if not text_val:
        return default
    try:
        return int(Decimal(text_val))
    except (InvalidOperation, ValueError):
        return default


def _parse_optional_int(raw: str | None) -> int | None:
    text_val = (raw or "").strip().replace(",", "")
    if not text_val:
        return None
    try:
        return int(Decimal(text_val))
    except (InvalidOperation, ValueError):
        return None


def _parse_decimal_safe(raw: str | None, default: Decimal = Decimal("0.00")) -> Decimal:
    text_val = (raw or "").strip().replace(",", "")
    if not text_val:
        return default
    try:
        val = Decimal(text_val)
        if not val.is_finite():
            return default
        return val
    except (InvalidOperation, ValueError):
        return default


def _parse_tally_date(raw: str | None) -> date | None:
    text_val = (raw or "").strip()
    if not text_val:
        return None
    if len(text_val) == 8 and text_val.isdigit():
        try:
            return datetime.strptime(text_val, "%Y%m%d").date()
        except ValueError:
            return None
    try:
        return date.fromisoformat(text_val[:10])
    except ValueError:
        return None


def _parse_qty_unit(raw: str | None, fallback_unit: str | None = None) -> tuple[Decimal, str | None]:
    text_val = (raw or "").strip()
    if not text_val:
        return Decimal("0"), fallback_unit
    match = _QTY_UNIT_RE.match(text_val)
    if not match:
        return Decimal("0"), fallback_unit
    qty = _parse_decimal_safe(match.group(1), Decimal("0"))
    unit = match.group(2).strip() or fallback_unit
    return qty, (unit or None)


def _parse_rate(raw: str | None) -> tuple[Decimal, str | None]:
    text_val = (raw or "").strip()
    if not text_val:
        return Decimal("0"), None
    rate_part, sep, unit_part = text_val.partition("/")
    rate = _parse_decimal_safe(rate_part, Decimal("0"))
    unit = unit_part.strip() if sep else None
    return rate, (unit or None)


def _node_int(node: Any, *tags: str, default: int = 0) -> int:
    for tag_name in tags:
        raw = value(node, tag_name)
        if raw:
            return _parse_int(raw, default=default)
    return default


def _node_optional_int(node: Any, *tags: str) -> int | None:
    for tag_name in tags:
        raw = value(node, tag_name)
        if raw:
            parsed = _parse_optional_int(raw)
            if parsed is not None:
                return parsed
    return None


def build_group_ancestry(group_nodes: list[Any]) -> dict[str, set[str]]:
    """Map lowercased Tally Group name -> set of lowercased ancestor group names (including itself)."""
    parent_map: dict[str, str] = {}
    for g in group_nodes:
        g_name = name(g).strip()
        if not g_name:
            continue
        parent = value(g, "PARENT").strip()
        parent_map[g_name.casefold()] = parent.casefold() if parent else ""

    ancestry: dict[str, set[str]] = {}
    for group_key in parent_map:
        seen: set[str] = set()
        curr = group_key
        while curr and curr not in seen:
            seen.add(curr)
            curr = parent_map.get(curr, "")
        ancestry[group_key] = seen
    return ancestry


def _format_group_lineage(parent_group: str | None, group_ancestry: dict[str, set[str]]) -> str | None:
    if not parent_group or not parent_group.strip():
        return None
    p_key = parent_group.strip().casefold()
    lineage = {p_key} | group_ancestry.get(p_key, set())
    clean = sorted(part.strip() for part in lineage if part and part.strip())
    if not clean:
        return None
    return "|" + "|".join(clean) + "|"


def _classify_party_group(parent_group: str | None, group_ancestry: dict[str, set[str]]) -> tuple[bool, bool]:
    if not parent_group:
        return False, False
    p_key = parent_group.strip().casefold()
    lineage = {p_key} | group_ancestry.get(p_key, set())
    return ("sundry creditors" in lineage, "sundry debtors" in lineage)


def _extract_ledger_gstin(node: Any) -> str | None:
    direct = value(node, "PHILIXALEDGERGSTIN") or value(node, "PARTYGSTIN") or value(node, "GSTIN")
    cleaned = _sanitize_gstin(direct)
    if cleaned:
        return cleaned
    reg_entries = node.findall("LEDGSTREGDETAILS.LIST")
    for entry in reversed(reg_entries):
        gstin = _sanitize_gstin(value(entry, "GSTIN"))
        if gstin:
            return gstin
    return None


def _extract_ledger_state(node: Any) -> str | None:
    direct = (
        value(node, "PHILIXALEDGERSTATE")
        or value(node, "LEDSTATENAME")
        or value(node, "PRIORSTATENAME")
        or value(node, "STATENAME")
    )
    if direct:
        return direct.strip()[:100]
    for list_tag, child_tag in (("LEDGSTREGDETAILS.LIST", "STATE"), ("LEDMAILINGDETAILS.LIST", "STATE")):
        for entry in reversed(node.findall(list_tag)):
            st = value(entry, child_tag)
            if st:
                return st.strip()[:100]
    return None


def _extract_ledger_gst_reg_type(node: Any) -> str | None:
    direct_comp = value(node, "PHILIXALEDGERGSTTYPE")
    if direct_comp:
        return direct_comp.strip()[:64]
    for entry in reversed(node.findall("LEDGSTREGDETAILS.LIST")):
        reg = value(entry, "GSTREGISTRATIONTYPE")
        if reg:
            return reg.strip()[:64]
    direct = value(node, "GSTREGISTRATIONTYPE")
    return direct.strip()[:64] if direct else None


def normalize_ledger_xml(node: Any, group_ancestry: dict[str, set[str]] | None = None) -> dict[str, Any] | None:
    guid = value(node, "GUID")
    ledger_name = name(node).strip()
    if not guid or not ledger_name:
        return None
    parent_group = value(node, "PARENT").strip() or None
    ancestry = group_ancestry or {}
    is_supplier, is_customer = _classify_party_group(parent_group, ancestry)
    raw_bal = value(node, "PHILIXACLOSINGBAL") or value(node, "CLOSINGBALANCE")
    bal_match = _NUM_RE.search(raw_bal.replace(",", "")) if raw_bal else None
    closing_bal = (
        _parse_decimal_safe(bal_match.group(1), Decimal("0.00")).quantize(Decimal("0.01"))
        if bal_match
        else Decimal("0.00")
    )
    gstin = _extract_ledger_gstin(node)
    state = _extract_ledger_state(node) or _derive_state_from_gstin(gstin)
    return {
        "guid": guid[:250],
        "master_id": _node_optional_int(node, "PHILIXAMASTERID", "MASTERID"),
        "alter_id": _node_int(node, "PHILIXAALTERID", "ALTERID", default=0),
        "name": ledger_name[:255],
        "parent_group": parent_group[:255] if parent_group else None,
        "group_lineage": _format_group_lineage(parent_group, ancestry),
        "gstin": gstin,
        "gst_registration_type": _extract_ledger_gst_reg_type(node),
        "state": state,
        "closing_balance": str(closing_bal),
        "is_supplier": is_supplier,
        "is_customer": is_customer,
    }


def _extract_rate_details_gst(container: Any) -> Decimal | None:
    if container is None:
        return None
    rate_nodes = container.findall(".//RATEDETAILS.LIST")
    if not rate_nodes:
        return None
    igst: Decimal | None = None
    cgst: Decimal | None = None
    sgst: Decimal | None = None
    for rn in rate_nodes:
        head = value(rn, "GSTRATEDUTYHEAD").casefold()
        rate_val = _parse_decimal_safe(value(rn, "GSTRATE"), Decimal("-1"))
        if rate_val < 0:
            continue
        if "igst" in head or "integrated" in head:
            igst = rate_val
        elif "cgst" in head or "central" in head:
            cgst = rate_val
        elif "sgst" in head or "state" in head:
            sgst = rate_val
    if igst is not None:
        return igst.quantize(Decimal("0.01"))
    if cgst is not None and sgst is not None:
        return (cgst + sgst).quantize(Decimal("0.01"))
    return None


def _extract_item_hsn_gst(node: Any) -> tuple[str | None, Decimal | None]:
    hsn: str | None = None
    eff_hsn = value(node, "PHILIXAEFFECTIVEHSN")
    if eff_hsn:
        hsn = eff_hsn.strip()[:32]

    if not hsn:
        hsn_nodes = node.findall("HSNDETAILS.LIST")
        for hn in reversed(hsn_nodes):
            code = value(hn, "HSNCODE") or value(hn, "HSN")
            if code:
                hsn = code.strip()[:32]
                break

    gst_rate: Decimal | None = None
    eff_rate_raw = value(node, "PHILIXAEFFECTIVERATE")
    if eff_rate_raw:
        eff_rate = _parse_decimal_safe(eff_rate_raw, Decimal("-1"))
        if eff_rate >= 0:
            gst_rate = eff_rate.quantize(Decimal("0.01"))

    gst_nodes = node.findall("GSTDETAILS.LIST")
    for gn in reversed(gst_nodes):
        if not hsn:
            code = value(gn, "HSNCODE") or value(gn, "HSN")
            if code:
                hsn = code.strip()[:32]
        if gst_rate is None:
            extracted = _extract_rate_details_gst(gn)
            if extracted is not None:
                gst_rate = extracted
        if hsn and gst_rate is not None:
            break
    if not hsn:
        direct_hsn = value(node, "HSNCODE")
        if direct_hsn:
            hsn = direct_hsn.strip()[:32]
    return hsn, gst_rate


def _extract_hsn_src_hint(node: Any) -> str:
    for hn in reversed(node.findall("HSNDETAILS.LIST")):
        src = value(hn, "SRCOFHSNDETAILS")
        if src:
            return src.casefold()
    return ""


def _extract_item_hsn_gst_with_hierarchy(
    node: Any,
    stock_group_map: dict[str, Any] | None = None,
    company_node: Any = None,
) -> tuple[str | None, Decimal | None, str | None]:
    hsn, gst_rate = _extract_item_hsn_gst(node)
    hsn_source: str | None = "item" if hsn else None
    src_hint = _extract_hsn_src_hint(node)
    skip_groups = "company" in src_hint and "group" not in src_hint

    if (hsn is None or gst_rate is None) and stock_group_map and not skip_groups:
        curr = value(node, "PARENT").strip().casefold()
        seen: set[str] = set()
        while curr and curr not in seen and not curr.endswith("primary"):
            seen.add(curr)
            sg = stock_group_map.get(curr)
            if sg is None:
                break
            sg_hsn, sg_rate = _extract_item_hsn_gst(sg)
            if hsn is None and sg_hsn:
                hsn = sg_hsn
                hsn_source = "stock_group"
            if gst_rate is None and sg_rate is not None:
                gst_rate = sg_rate
            if hsn is not None and gst_rate is not None:
                break
            curr = value(sg, "PARENT").strip().casefold()

    if (hsn is None or gst_rate is None) and company_node is not None:
        co_hsn, co_rate = _extract_item_hsn_gst(company_node)
        if hsn is None and co_hsn:
            hsn = co_hsn
            hsn_source = "company"
        if gst_rate is None and co_rate is not None:
            gst_rate = co_rate

    return hsn, gst_rate, hsn_source


def normalize_stock_item_xml(
    node: Any,
    *,
    stock_group_map: dict[str, Any] | None = None,
    company_node: Any = None,
) -> dict[str, Any] | None:
    guid = value(node, "GUID")
    item_name = name(node).strip()
    if not guid or not item_name:
        return None
    base_unit = value(node, "BASEUNITS").strip() or None
    raw_qty = value(node, "PHILIXACLOSINGQTY") or value(node, "CLOSINGBALANCE")
    if value(node, "PHILIXACLOSINGQTY"):
        closing_qty = _parse_decimal_safe(raw_qty, Decimal("0")).quantize(Decimal("0.0001"))
    else:
        closing_qty, parsed_u = _parse_qty_unit(raw_qty, base_unit)
        closing_qty = closing_qty.quantize(Decimal("0.0001"))
        if not base_unit and parsed_u:
            base_unit = parsed_u

    raw_val = value(node, "PHILIXACLOSINGVALUE") or value(node, "CLOSINGVALUE")
    closing_value = _parse_decimal_safe(raw_val, Decimal("0.00")).quantize(Decimal("0.01"))
    hsn_code, gst_rate, hsn_source = _extract_item_hsn_gst_with_hierarchy(
        node, stock_group_map=stock_group_map, company_node=company_node
    )
    parent_group = value(node, "PARENT").strip() or None
    return {
        "guid": guid[:250],
        "master_id": _node_optional_int(node, "PHILIXAMASTERID", "MASTERID"),
        "alter_id": _node_int(node, "PHILIXAALTERID", "ALTERID", default=0),
        "name": item_name[:255],
        "parent_group": parent_group[:255] if parent_group else None,
        "base_unit": base_unit[:64] if base_unit else None,
        "hsn_code": hsn_code,
        "gst_rate": str(gst_rate) if gst_rate is not None else None,
        "hsn_source": hsn_source,
        "closing_qty": str(closing_qty),
        "closing_value": str(closing_value),
    }


def extract_company_gst_profile(catalog: dict[str, Any], company_name: str) -> dict[str, Any]:
    """Extract GST activation, company GSTIN(s) from named TaxUnits, state, country, and books_from."""
    companies = list(catalog.get("companies") or [])
    target_cf = (company_name or "").strip().casefold()
    company_node = next((c for c in companies if name(c).strip().casefold() == target_cf), None)
    if company_node is None and len(companies) == 1:
        company_node = companies[0]

    is_gst_on: bool | None = None
    company_state: str | None = None
    company_country: str | None = None
    books_from: date | None = None
    direct_co_gstin: str | None = None

    if company_node is not None:
        raw_gst_on = value(company_node, "ISGSTON").casefold()
        if raw_gst_on == "yes":
            is_gst_on = True
        elif raw_gst_on == "no":
            is_gst_on = False
        company_state = (value(company_node, "STATENAME") or value(company_node, "STATE") or "").strip()[:100] or None
        company_country = (value(company_node, "COUNTRYNAME") or "").strip()[:100] or None
        books_from = _parse_tally_date(value(company_node, "BOOKSFROM") or value(company_node, "STARTINGFROM"))
        co_gst = _sanitize_gstin(value(company_node, "CMPGSTAXNUMBER") or value(company_node, "GSTIN") or value(company_node, "GSTREGNUMBER"))
        if co_gst:
            direct_co_gstin = co_gst

    gst_registrations: list[dict[str, Any]] = []
    seen_units: set[str] = set()
    for unit in catalog.get("tax_units") or []:
        u_name = (name(unit) or "").strip() or "Registration"
        gstin = _sanitize_gstin(value(unit, "GSTREGNUMBER") or value(unit, "GSTIN"))
        if not gstin:
            continue
        u_state = (value(unit, "STATENAME") or value(unit, "STATE") or "").strip()[:100] or _derive_state_from_gstin(gstin)
        reg_type = (value(unit, "GSTREGISTRATIONTYPE") or "").strip()[:64] or None
        dedup_key = f"{u_name.casefold()}::{gstin.casefold()}"
        if dedup_key in seen_units:
            continue
        seen_units.add(dedup_key)
        gst_registrations.append(
            {
                "name": u_name[:120],
                "gstin": gstin,
                "state": u_state,
                "registration_type": reg_type,
            }
        )

    company_gstin = gst_registrations[0]["gstin"] if gst_registrations else direct_co_gstin
    return {
        "company_node": company_node,
        "is_gst_on": is_gst_on,
        "company_gstin": company_gstin,
        "company_state": company_state,
        "company_country": company_country,
        "books_from": books_from,
        "gst_registrations": gst_registrations or None,
    }


def _parse_due_date(bill_node: Any, vdate: date) -> str | None:
    raw = (
        value(bill_node, "BILLCREDITPERIOD")
        or value(bill_node, "DUECREDITPERIOD")
        or value(bill_node, "DUEDATE")
    ).strip()
    if not raw:
        return None
    if raw.casefold() in ("on demand", "on-demand"):
        return vdate.isoformat()
    parsed_date = _parse_tally_date(raw)
    if parsed_date is not None:
        return parsed_date.isoformat()
    m = _DAYS_RE.match(raw)
    if m:
        return (vdate + timedelta(days=int(m.group(1)))).isoformat()
    return None


def normalize_voucher_xml(
    node: Any,
    *,
    ledger_guid_by_name: dict[str, str] | None = None,
    ledger_group_by_name: dict[str, str | None] | None = None,
    item_guid_by_name: dict[str, str] | None = None,
    item_unit_by_name: dict[str, str | None] | None = None,
) -> dict[str, Any] | None:
    guid = value(node, "GUID")
    vdate = _parse_tally_date(value(node, "DATE"))
    vtype = (value(node, "VOUCHERTYPENAME") or node.get("VCHTYPE") or "").strip()
    if not guid or vdate is None or not vtype:
        return None

    l_guids = ledger_guid_by_name or {}
    l_groups = ledger_group_by_name or {}
    i_guids = item_guid_by_name or {}
    i_units = item_unit_by_name or {}

    party_name = value(node, "PARTYLEDGERNAME").strip() or None
    is_cancelled = value(node, "ISCANCELLED").casefold() == "yes"
    is_optional = value(node, "ISOPTIONAL").casefold() == "yes"

    inventory_rows: list[dict[str, Any]] = []
    inv_nodes = node.findall("ALLINVENTORYENTRIES.LIST") or node.findall("INVENTORYENTRIES.LIST")
    for entry in inv_nodes:
        item_name = value(entry, "STOCKITEMNAME").strip()
        if not item_name:
            continue
        fallback_unit = i_units.get(item_name)
        qty_raw = value(entry, "BILLEDQTY") or value(entry, "ACTUALQTY")
        qty, unit = _parse_qty_unit(qty_raw, fallback_unit)
        qty = abs(qty).quantize(Decimal("0.0001"))

        rate, rate_unit = _parse_rate(value(entry, "RATE"))
        rate = abs(rate).quantize(Decimal("0.0001"))
        unit = (unit or rate_unit or fallback_unit)
        if unit:
            unit = unit[:64]

        amount = abs(_parse_decimal_safe(value(entry, "AMOUNT"), Decimal("0.00"))).quantize(Decimal("0.01"))
        if qty > 0 and rate > 0:
            gross = (qty * rate).quantize(Decimal("0.01"))
            discount_amount = (gross - amount).quantize(Decimal("0.01")) if gross > amount else Decimal("0.00")
        else:
            discount_amount = Decimal("0.00")

        gst_rate = _extract_rate_details_gst(entry)
        inventory_rows.append(
            {
                "voucher_date": vdate.isoformat(),
                "voucher_type": vtype[:100],
                "party_name": party_name[:255] if party_name else None,
                "item_guid": i_guids.get(item_name),
                "item_name": item_name[:255],
                "quantity": str(qty),
                "unit": unit,
                "rate": str(rate),
                "discount_amount": str(discount_amount),
                "amount": str(amount),
                "gst_rate": str(gst_rate) if gst_rate is not None else None,
            }
        )

    ledger_rows: list[dict[str, Any]] = []
    le_nodes = node.findall("ALLLEDGERENTRIES.LIST") or node.findall("LEDGERENTRIES.LIST")
    party_total = Decimal("0.00")
    matched_party_ledger = False
    for le in le_nodes:
        lname = value(le, "LEDGERNAME").strip()
        if not lname:
            continue
        le_amount = _parse_decimal_safe(value(le, "AMOUNT"), Decimal("0.00")).quantize(Decimal("0.01"))
        deemed_pos = value(le, "ISDEEMEDPOSITIVE").casefold() == "yes"
        lguid = l_guids.get(lname)
        lgroup = l_groups.get(lname)
        if party_name and lname == party_name:
            party_total += abs(le_amount)
            matched_party_ledger = True

        bills = [b for b in le.findall("BILLALLOCATIONS.LIST") if value(b, "NAME")]
        if bills:
            for b in bills:
                bill_amt_raw = value(b, "AMOUNT")
                bill_amt = (
                    _parse_decimal_safe(bill_amt_raw, le_amount).quantize(Decimal("0.01"))
                    if bill_amt_raw
                    else le_amount
                )
                ledger_rows.append(
                    {
                        "voucher_date": vdate.isoformat(),
                        "ledger_guid": lguid,
                        "ledger_name": lname[:255],
                        "ledger_group": lgroup[:255] if lgroup else None,
                        "amount": str(bill_amt),
                        "is_deemed_positive": deemed_pos,
                        "bill_ref_name": value(b, "NAME")[:255],
                        "bill_type": (value(b, "BILLTYPE") or None),
                        "due_date": _parse_due_date(b, vdate),
                    }
                )
        else:
            ledger_rows.append(
                {
                    "voucher_date": vdate.isoformat(),
                    "ledger_guid": lguid,
                    "ledger_name": lname[:255],
                    "ledger_group": lgroup[:255] if lgroup else None,
                    "amount": str(le_amount),
                    "is_deemed_positive": deemed_pos,
                    "bill_ref_name": None,
                    "bill_type": None,
                    "due_date": None,
                }
            )

    if matched_party_ledger and party_total > 0:
        total_amount = party_total.quantize(Decimal("0.01"))
    elif inventory_rows:
        total_amount = sum((Decimal(r["amount"]) for r in inventory_rows), Decimal("0.00")).quantize(Decimal("0.01"))
    else:
        total_amount = max((abs(Decimal(r["amount"])) for r in ledger_rows), default=Decimal("0.00")).quantize(
            Decimal("0.01")
        )

    vno = value(node, "VOUCHERNUMBER").strip() or None
    ref_no = value(node, "REFERENCE").strip() or None
    narr = value(node, "NARRATION").strip() or None

    return {
        "guid": guid[:250],
        "master_id": _node_optional_int(node, "PHILIXAMASTERID", "MASTERID"),
        "alter_id": _node_int(node, "PHILIXAALTERID", "ALTERID", default=0),
        "voucher_number": vno[:128] if vno else None,
        "reference_no": ref_no[:128] if ref_no else None,
        "voucher_date": vdate.isoformat(),
        "voucher_type": vtype[:100],
        "party_ledger_guid": l_guids.get(party_name) if party_name else None,
        "party_name": party_name[:255] if party_name else None,
        "total_amount": str(total_amount),
        "is_cancelled": is_cancelled,
        "is_optional": is_optional,
        "narration": narr,
        "inventory_lines": inventory_rows,
        "ledger_lines": ledger_rows,
    }


def validate_alter_sync_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TallyError("Invalid alter_sync payload.")
    allowed = {"last_master_alter_id", "last_voucher_alter_id", "as_of"}
    if set(payload) - allowed:
        raise TallyError("Unexpected alter_sync payload fields.")
    m_id = payload.get("last_master_alter_id", 0)
    v_id = payload.get("last_voucher_alter_id", 0)
    if (
        isinstance(m_id, bool)
        or isinstance(v_id, bool)
        or not isinstance(m_id, int)
        or not isinstance(v_id, int)
        or m_id < 0
        or v_id < 0
    ):
        raise TallyError("Invalid AlterID watermark values.")
    as_of = payload.get("as_of")
    if as_of is not None:
        if not isinstance(as_of, str):
            raise TallyError("Invalid as_of date.")
        date.fromisoformat(as_of)
    return {"last_master_alter_id": m_id, "last_voucher_alter_id": v_id, "as_of": as_of}


def _paginate_records(records: list[dict[str, Any]]) -> tuple[list[list[dict[str, Any]]], list[str]]:
    pages: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_bytes = 2
    for rec in records:
        encoded = json.dumps(rec, sort_keys=True).encode("utf-8")
        if len(encoded) > WAREHOUSE_MAX_PAGE_BYTES:
            raise TallyError("Warehouse record exceeds page limit.")
        if current and (len(current) >= WAREHOUSE_PAGE_SIZE or current_bytes + len(encoded) + 2 > WAREHOUSE_MAX_PAGE_BYTES):
            pages.append(current)
            current = []
            current_bytes = 2
        current.append(rec)
        current_bytes += len(encoded) + 2
    if current:
        pages.append(current)
    hashes = [hashlib.sha256(json.dumps(p, sort_keys=True).encode("utf-8")).hexdigest() for p in pages]
    return pages, hashes


async def execute_alter_sync_delta(
    connector: Any,
    company: str,
    identity: str,
    payload: Any,
    generation: str | None,
    page: int | None,
    journal_path: str,
) -> dict[str, Any]:
    from app.services.tally.tally_sync_protocol import journal

    if generation is not None:
        if not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation) or type(page) is not int:
            raise TallyError("Invalid alter_sync page request.")
        with journal(journal_path) as db:
            record = db.execute("SELECT payload, created FROM snapshots WHERE key=?", ("alter_sync:" + generation,)).fetchone()
        if not record or record[1] < time.time() - 600:
            raise TallyError("alter_sync generation expired.")
        stored = json.loads(record[0])
        if (stored.get("company"), stored.get("identity")) != (company, identity) or not 0 <= page < len(stored["pages"]):
            raise TallyError("alter_sync page scope mismatch.")
        return {"company": company, "identity": identity, "generation": generation, "page": page, "records": stored["pages"][page]}

    clean_payload = validate_alter_sync_payload(payload or {})
    min_master = clean_payload["last_master_alter_id"]
    min_voucher = clean_payload["last_voucher_alter_id"]
    as_of = clean_payload["as_of"] or _today_ist()

    group_nodes = await connector.collection_after_alter_id("Group", company, 0)
    ancestry = build_group_ancestry(group_nodes)

    all_ledgers_for_lookup = (
        await connector.collection_after_alter_id("Ledger", company, 0)
        if min_master > 0 and min_voucher >= 0
        else None
    )
    ledger_delta_nodes = (
        all_ledgers_for_lookup
        if all_ledgers_for_lookup is not None and min_master == 0
        else await connector.collection_after_alter_id("Ledger", company, min_master)
    )
    item_delta_nodes = await connector.collection_after_alter_id("StockItem", company, min_master, as_of=as_of)

    # Always resolve item/ledger identity lookups even on incremental deltas.
    if all_ledgers_for_lookup is None:
        all_ledgers_for_lookup = ledger_delta_nodes
    all_items_for_lookup = (
        item_delta_nodes
        if min_master == 0
        else await connector.collection_after_alter_id("StockItem", company, 0, as_of=as_of)
    )

    ledger_guid_by_name: dict[str, str] = {}
    ledger_group_by_name: dict[str, str | None] = {}
    for ln in all_ledgers_for_lookup:
        lname = name(ln).strip()
        lguid = value(ln, "GUID")
        if lname and lguid:
            ledger_guid_by_name[lname] = lguid
            ledger_group_by_name[lname] = value(ln, "PARENT").strip() or None

    item_guid_by_name: dict[str, str] = {}
    item_unit_by_name: dict[str, str | None] = {}
    for sn in all_items_for_lookup:
        sname = name(sn).strip()
        sguid = value(sn, "GUID")
        if sname and sguid:
            item_guid_by_name[sname] = sguid
            item_unit_by_name[sname] = value(sn, "BASEUNITS").strip() or None

    voucher_nodes = await connector.collection_after_alter_id("Voucher", company, min_voucher)

    records: list[dict[str, Any]] = []
    max_master_alter_id = min_master
    max_voucher_alter_id = min_voucher
    counts = {"ledgers": 0, "stock_items": 0, "vouchers": 0}

    for ln in ledger_delta_nodes:
        row = normalize_ledger_xml(ln, ancestry)
        if row:
            max_master_alter_id = max(max_master_alter_id, row["alter_id"])
            records.append({"kind": "ledger", "row": row})
            counts["ledgers"] += 1

    for sn in item_delta_nodes:
        row = normalize_stock_item_xml(sn)
        if row:
            max_master_alter_id = max(max_master_alter_id, row["alter_id"])
            records.append({"kind": "stock_item", "row": row})
            counts["stock_items"] += 1

    for vn in voucher_nodes:
        row = normalize_voucher_xml(
            vn,
            ledger_guid_by_name=ledger_guid_by_name,
            ledger_group_by_name=ledger_group_by_name,
            item_guid_by_name=item_guid_by_name,
            item_unit_by_name=item_unit_by_name,
        )
        if row:
            max_voucher_alter_id = max(max_voucher_alter_id, row["alter_id"])
            records.append({"kind": "voucher", "row": row})
            counts["vouchers"] += 1

    pages, hashes = _paginate_records(records)
    if len(hashes) > WAREHOUSE_MAX_PAGES:
        raise TallyError("alter_sync exceeds maximum page limit.")

    gen = uuid.uuid4().hex
    collected_at = _utcnow().isoformat()
    with journal(journal_path) as db:
        db.execute("DELETE FROM snapshots WHERE created < ?", (time.time() - 600,))
        db.execute(
            "INSERT INTO snapshots VALUES (?,?,?)",
            ("alter_sync:" + gen, json.dumps({"company": company, "identity": identity, "pages": pages}), time.time()),
        )

    return {
        "company": company,
        "identity": identity,
        "generation": gen,
        "collected_at": collected_at,
        "max_master_alter_id": max_master_alter_id,
        "max_voucher_alter_id": max_voucher_alter_id,
        "counts": counts,
        "hashes": hashes,
    }


async def execute_alter_guid_reconcile(
    connector: Any,
    company: str,
    identity: str,
    payload: Any,
    generation: str | None,
    page: int | None,
    journal_path: str,
) -> dict[str, Any]:
    from app.services.tally.tally_sync_protocol import journal

    if generation is not None:
        if not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation) or type(page) is not int:
            raise TallyError("Invalid alter_guid_reconcile page request.")
        with journal(journal_path) as db:
            record = db.execute("SELECT payload, created FROM snapshots WHERE key=?", ("alter_guid:" + generation,)).fetchone()
        if not record or record[1] < time.time() - 600:
            raise TallyError("alter_guid_reconcile generation expired.")
        stored = json.loads(record[0])
        if (stored.get("company"), stored.get("identity")) != (company, identity) or not 0 <= page < len(stored["pages"]):
            raise TallyError("alter_guid_reconcile page scope mismatch.")
        return {"company": company, "identity": identity, "generation": generation, "page": page, "records": stored["pages"][page]}

    records: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for kind, label in (("Ledger", "ledgers"), ("StockItem", "stock_items"), ("Voucher", "vouchers")):
        nodes = await connector.collection_after_alter_id(kind, company, 0, guid_only=True)
        guids = sorted({value(n, "GUID")[:250] for n in nodes if value(n, "GUID")})
        counts[label] = len(guids)
        for guid in guids:
            records.append({"kind": label, "guid": guid})

    pages, hashes = _paginate_records(records)
    gen = uuid.uuid4().hex
    with journal(journal_path) as db:
        db.execute("DELETE FROM snapshots WHERE created < ?", (time.time() - 600,))
        db.execute(
            "INSERT INTO snapshots VALUES (?,?,?)",
            ("alter_guid:" + gen, json.dumps({"company": company, "identity": identity, "pages": pages}), time.time()),
        )

    return {
        "company": company,
        "identity": identity,
        "generation": gen,
        "collected_at": _utcnow().isoformat(),
        "counts": counts,
        "hashes": hashes,
    }


