"""Governed SemanticQuery planner, multi-turn AST patcher, and Hinglish analytical response builder."""
from __future__ import annotations

from decimal import Decimal
import logging
import re
from typing import Any

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.services.purchase import purchase_draft_service as drafts
from app.services.routing.intent_router import AnalyticsSpec, HavingFilter, _term_in_message
from app.services.tally.semantic_query import (
    CURRENCY_METRICS,
    DATASET_SPECS,
    QTY_METRICS,
    QueryPatch,
    SemanticFilter,
    SemanticQuery,
    apply_query_patch,
    execute_semantic_query,
    get_nearest_voucher_dates,
)
from app.services.tally.supplier_purchase_read import _fmt_inr

logger = logging.getLogger(__name__)
_UNSET = object()


def _sanitize_filter_grounding(query: SemanticQuery, message: str, prior_query: SemanticQuery | None) -> SemanticQuery:
    """Prevent ungrounded hallucinated party/item filter terms not in message or prior_query."""
    prior_terms: set[str] = set()
    if prior_query:
        for f in prior_query.filters:
            if f.field in ("party_name", "item_name"):
                if f.value:
                    prior_terms.add(f.value.casefold())
                for v in f.values or []:
                    prior_terms.add(v.casefold())
    cleaned = []
    for f in query.filters:
        if f.field in ("party_name", "item_name"):
            vals = f.values if f.op == "in" else ([f.value] if f.value else [])
            if not all(_term_in_message(v, message) or v.casefold() in prior_terms for v in vals):
                raise ValueError(f"Filter {f.field} lacks message/context evidence")
        cleaned.append(f)
    return query.model_copy(update={"filters": cleaned})


def _purchase_history_analytics_spec(decision: Any) -> AnalyticsSpec:
    """Compile legacy purchase_history_read decisions into unified universal filters."""
    filters: list[SemanticFilter] = []
    if decision.party_name:
        filters.append(SemanticFilter(field="party_name", op="eq", value=decision.party_name))
    if decision.item_name:
        filters.append(SemanticFilter(field="item_name", op="eq", value=decision.item_name))
    if decision.ranking == "latest":
        return AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_amount", "total_qty"],
            dimensions=["voucher_date", "party_name", "item_name"],
            filters=filters,
            order_by="voucher_date",
            order_dir="desc",
            limit=25 if filters else 5,
        )
    if decision.ranking == "top_supplier":
        return AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend", "total_qty", "voucher_count"] if decision.item_name else ["total_spend", "voucher_count"],
            dimensions=["party_name"],
            filters=filters,
            order_by="total_spend",
            order_dir="desc",
            limit=25,
        )
    if decision.ranking == "top_spend":
        return AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend", "total_qty"],
            dimensions=["item_name", "party_name"],
            filters=filters,
            order_by="total_spend",
            order_dir="desc",
            limit=25,
        )
    if decision.ranking == "top_qty":
        return AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_qty", "total_spend"],
            dimensions=["item_name", "party_name"],
            filters=filters,
            order_by="total_qty",
            order_dir="desc",
            limit=25,
        )
    return AnalyticsSpec(
        op="query",
        dataset="purchase_items",
        metrics=["total_qty", "total_spend"],
        dimensions=["party_name", "item_name"],
        filters=filters,
        order_by="total_spend",
        order_dir="desc",
        limit=25,
    )


_METRIC_LABELS: dict[str, str] = {
    "total_spend": "Total Spend",
    "total_sales": "Total Sales",
    "total_amount": "Total Amount",
    "total_qty": "Qty",
    "avg_rate": "Avg Rate",
    "total_discount": "Discount",
    "voucher_count": "Vouchers",
    "net_tax_amount": "Est. GST",
    "closing_balance": "Closing Balance",
    "closing_qty": "Closing Qty",
    "closing_value": "Closing Value",
    "overdue_amount": "Overdue",
}

_DIM_LABELS: dict[str, str] = {
    "item_name": "Item",
    "party_name": "Party",
    "voucher_type": "Voucher Type",
    "voucher_date": "Date",
    "month": "Month",
    "gst_rate": "GST Rate",
    "ledger_group": "Group",
    "parent_group": "Group",
    "hsn_code": "HSN",
    "bill_ref": "Bill Ref",
    "unit": "Unit",
    "gstin": "GSTIN",
    "state": "State",
    "gst_registration_type": "GST Reg Type",
    "is_gst_on": "GST Enabled",
    "books_from": "Books From",
    "reference_no": "Invoice / Ref No.",
    "voucher_number": "Voucher No.",
    "overdue_days": "Overdue (Days)",
}

_DATASET_TITLES: dict[str, str] = {
    "purchase_items": "Purchase Analytics",
    "sales_items": "Sales Analytics",
    "vouchers": "Voucher Summary",
    "ledger_balances": "Ledger Balances",
    "stock_balances": "Stock Valuation & Balances",
    "bills_outstanding": "Bills & Receivables/Payables",
    "company_profile": "Company GST Profile",
}


def _fmt_qty_compact(raw: str) -> str:
    d = Decimal(raw)
    if d == d.to_integral():
        return str(int(d))
    return format(d.normalize(), "f")


def _format_cell(key: str, val: Any, is_metric: bool) -> str:
    if val is None or str(val).strip() == "":
        return "N/A"
    if key == "gst_rate":
        return f"{_fmt_qty_compact(str(val))}%"
    if not is_metric:
        return str(val)
    if key in CURRENCY_METRICS:
        return f"₹{_fmt_inr(Decimal(str(val)))}"
    if key in QTY_METRICS:
        return _fmt_qty_compact(str(val))
    return str(val)


def _format_analytics_response(
    company_name: str,
    query: SemanticQuery,
    exec_result: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    rows = exec_result["rows"]
    dims = exec_result["dimensions"]
    metrics = exec_result["metrics"]
    totals = exec_result["totals"]
    wm = exec_result["watermark"]
    mixed_unit = bool(exec_result.get("mixed_unit_split"))
    total_rows = max(int(exec_result.get("total_rows", len(rows))), len(rows))
    truncated = bool(exec_result.get("truncated")) or total_rows > len(rows)
    aging_as_of = exec_result.get("aging_as_of") if query.dataset == "bills_outstanding" else None
    primary_m = query.order_by if (query.order_by in metrics) else metrics[0]
    period_str = f"{query.from_date} to {query.to_date}" if query.from_date and query.to_date else None

    resolutions = exec_result.get("entity_resolutions") or []
    missing_groups = list(
        dict.fromkeys([
            *(exec_result.get("missing_groups") or []),
            *(str(er["query"]) for er in resolutions if er.get("status") == "missing" and er.get("query")),
        ])
    )
    match_notes = [
        f'"{er["query"]}" -> "{er["matched"]}"'
        for er in resolutions
        if er.get("query") and er.get("matched") and str(er["query"]).casefold() != str(er["matched"]).casefold()
    ]
    match_prefix = f"Matched ({', '.join(match_notes)}): " if match_notes else ""
    trunc_tag = f" (showing top {len(rows)} of {total_rows} — truncated)" if truncated else ""
    aging_tag = f" · Aging as of {aging_as_of}" if aging_as_of else ""

    if not rows:
        is_neg_stock = (
            query.dataset == "stock_balances"
            and any(f.field == "closing_qty" and f.op in ("lt", "lte") and f.value is not None and Decimal(f.value) == 0 for f in query.filters)
        )
        is_dup_check = (
            query.dataset == "vouchers"
            and any(h.field == "voucher_count" and h.op in ("gt", "gte") and Decimal(h.value) >= 1 for h in query.having)
            and any(f.field == "reference_no" and f.op == "is_not_null" for f in query.filters)
        )
        if missing_groups:
            headline = f"**{company_name}** mein **{', '.join(missing_groups)}** group/ledger Tally mein nahi mila."
        elif is_neg_stock:
            headline = f"**{company_name}** mein abhi koi negative stock item nahi hai (sabhi synced items ka closing stock >= 0 hai)."
        elif is_dup_check:
            headline = f"**{company_name}** mein koi duplicate invoice/reference number nahi mila."
        else:
            period_note = f" ({period_str})" if period_str else ""
            headline = f"**{company_name}** mein is query/period{period_note} ke liye koi matching Tally record nahi mila."
    elif query.dataset == "company_profile":
        r0 = rows[0]
        parts = []
        if "is_gst_on" in r0:
            parts.append(f"GST Enabled: **{r0.get('is_gst_on') or 'Unknown'}**")
        if r0.get("gstin"):
            parts.append(f"Company GSTIN: **{r0['gstin']}**")
        if r0.get("state"):
            parts.append(f"State: **{r0['state']}**")
        if r0.get("books_from"):
            parts.append(f"Books From: **{r0['books_from']}**")
        headline = f"**{company_name}** — " + (" · ".join(parts) if parts else "Profile loaded") + "."
    elif not dims:
        parts = [f"**{_METRIC_LABELS.get(m, m)}**: **{_format_cell(m, rows[0][m], True)}**" for m in metrics]
        headline = f"**{company_name}** — {match_prefix}" + " · ".join(parts)
    else:
        meta_dims = {"gstin", "state", "gst_registration_type", "hsn_code", "gst_rate"}
        top = rows[0]
        if query.order_by == "voucher_date" and "voucher_date" in dims:
            when = top.get("voucher_date") or "N/A"
            non_date = [_format_cell(d, top.get(d), False) for d in dims if d not in ("voucher_date", "unit")]
            subject = " · ".join(p for p in non_date if p and p != "N/A") or "Entry"
            top_val = _format_cell(primary_m, top.get(primary_m), True)
            if primary_m in QTY_METRICS and top.get("unit"):
                top_val = f"{top_val} {top['unit']}"
            tag_lbl = "Earliest" if query.order_dir == "asc" else "Latest"
            headline = f"**{company_name}** — {match_prefix}{tag_lbl} (**{when}**): **{subject}** (**{top_val}**)."
        elif any(d in meta_dims for d in dims) and query.dataset in ("ledger_balances", "stock_balances") and len(rows) <= 5:
            item_summaries: list[str] = []
            flt_label = next(
                (f.value for f in query.filters if f.field in ("party_name", "item_name") and f.value),
                None,
            )
            for r in rows:
                lbl = r.get("party_name") or r.get("item_name") or flt_label or "Record"
                attrs = [f"{_DIM_LABELS.get(d, d)}: **{_format_cell(d, r.get(d), False)}**" for d in dims if d in meta_dims]
                item_summaries.append(f"**{lbl}** (" + ", ".join(attrs) + ")")
            headline = f"**{company_name}** — {match_prefix}" + " | ".join(item_summaries) + "."
        else:
            label_dim = dims[0]
            top_label = _format_cell(label_dim, top.get(label_dim), False)
            top_val = _format_cell(primary_m, top.get(primary_m), True)
            if primary_m in QTY_METRICS and top.get("unit"):
                top_val = f"{top_val} {top['unit']}"
            elif primary_m == "avg_rate" and top.get("unit"):
                top_val = f"{top_val} / {top['unit']}"
            extra = ""
            if (len(rows) > 1 or truncated) and primary_m in totals and primary_m not in QTY_METRICS:
                extra = f" · Total ({total_rows} rows): **{_format_cell(primary_m, totals[primary_m], True)}**{trunc_tag}"
            elif mixed_unit and primary_m in QTY_METRICS:
                extra = f" · Alag-alag units ko alag rakha gaya hai (unit-wise breakdown neeche hai){trunc_tag}"
            elif truncated:
                extra = trunc_tag
            period_tag = f" ({period_str})" if period_str else ""
            if len(rows) == 1 and not truncated and (primary_m == "avg_rate" or any(f.field == label_dim for f in query.filters)):
                headline = f"**{company_name}**{period_tag} — {match_prefix}**{top_label}** ({_METRIC_LABELS.get(primary_m, primary_m)}): **{top_val}**{aging_tag}."
            elif query.dataset == "bills_outstanding" and query.order_by == "overdue_days":
                ov_days = top.get("overdue_days")
                ov_unit = "day" if str(ov_days) == "1" else "days"
                ov_days_txt = f"{ov_days} {ov_unit} · " if ov_days not in (None, "") else ""
                amt_key = "total_amount" if "total_amount" in top else ("overdue_amount" if "overdue_amount" in top else primary_m)
                amt_val = _format_cell(amt_key, top.get(amt_key), True)
                tot_key = "total_amount" if "total_amount" in totals else ("overdue_amount" if "overdue_amount" in totals else (primary_m if primary_m in totals else None))
                if (len(rows) > 1 or truncated) and tot_key and tot_key not in QTY_METRICS:
                    amt_tot = f" · Total ({total_rows} rows): **{_format_cell(tot_key, totals[tot_key], True)}**{trunc_tag}"
                else:
                    amt_tot = trunc_tag
                headline = f"**{company_name}**{period_tag} — {match_prefix}Oldest overdue: **{top_label}** ({ov_days_txt}**{amt_val}**){amt_tot}{aging_tag}."
            elif query.dataset == "bills_outstanding" and query.order_by in ("overdue_amount", "total_amount"):
                headline = f"**{company_name}**{period_tag} — {match_prefix}Largest overdue: **{top_label}** (**{top_val}**){extra}{aging_tag}."
            else:
                headline = f"**{company_name}**{period_tag} — {match_prefix}Top **{top_label}**: **{top_val}**{extra}{aging_tag}."
    if rows and missing_groups:
        headline = f"{headline} (Note: {', '.join(missing_groups)} group/ledger Tally mein nahi mila.)"

    excl_gst_metrics = {"total_spend", "total_sales", "total_amount", "avg_rate"}
    is_excl_gst_ds = query.dataset in ("purchase_items", "sales_items")
    if query.dataset == "company_profile":
        headers = [_DIM_LABELS.get(d, d) for d in dims]
        table_rows = [[_format_cell(d, row.get(d), False) for d in dims] for row in rows]
    else:
        headers = [_DIM_LABELS.get(d, d) for d in dims] + [
            f"{_METRIC_LABELS.get(m, m)} (excl. GST)" if (is_excl_gst_ds and m in excl_gst_metrics) else _METRIC_LABELS.get(m, m)
            for m in metrics
        ]
        table_rows = [
            [_format_cell(d, row.get(d), False) for d in dims] + [_format_cell(m, row.get(m), True) for m in metrics]
            for row in rows
        ]

    note_parts: list[str] = []
    if missing_groups:
        note_parts.append(f"{', '.join(missing_groups)} group/ledger Tally mein nahi mila.")
    if match_notes:
        note_parts.append("Matched masters: " + ", ".join(match_notes) + ".")
    if truncated:
        note_parts.append(
            f"Showing {len(rows)} of {total_rows} matching rows (truncated to top {len(rows)}). "
            f"Full-set totals reflect all {total_rows} rows."
        )
    if mixed_unit:
        note_parts.append("Alag units (e.g. bags vs Nos) ko kabhi mix/add nahi kiya gaya.")
    if any(r.get("gst_rate") is None for r in rows) and "gst_rate" in dims:
        note_parts.append("'N/A' un items ke liye hai jinki Tally master mein item-level GST rate set nahi thi.")
    if is_excl_gst_ds:
        note_parts.append("Amounts taxable value (excl. GST) hain; GST-inclusive invoice/party totals ke liye Vouchers ya Ledger Balance dekhein.")
    if aging_as_of:
        note_parts.append(
            f"Overdue aging calculated as of {aging_as_of} (IST); Tally Live Payables may age from Tally's last voucher date."
        )
    if query.dataset == "bills_outstanding" and exec_result.get("has_assumed_due_date"):
        note_parts.append("Jahan Tally mein credit period (due date) blank tha, wahan voucher date ko On-Demand due date mana gaya hai.")

    display_period = period_str
    if aging_as_of:
        display_period = f"{period_str} · Aging as of {aging_as_of} (IST)" if period_str else f"As of {aging_as_of} (IST)"

    title = _DATASET_TITLES.get(query.dataset, "Tally Analytics")
    if is_excl_gst_ds:
        title = f"{title} (excl. GST)"
    report_payload = {
        "company": company_name,
        "title": title,
        "dataset": query.dataset,
        "columns": headers,
        "rows": table_rows,
        "total_rows": total_rows,
        "truncated": truncated,
        "synced_at": wm.get("last_synced_at"),
        "alter_id": wm.get("last_voucher_alter_id"),
        "period": display_period,
        "note": " ".join(note_parts) if note_parts else None,
    }
    if aging_as_of:
        report_payload["as_of"] = aging_as_of
    return headline, report_payload


_DEFAULT_DATASET_METRICS: dict[str, list[str]] = {
    "purchase_items": ["total_spend"],
    "sales_items": ["total_sales"],
    "vouchers": ["total_amount", "voucher_count"],
    "ledger_balances": ["closing_balance"],
    "stock_balances": ["closing_value", "closing_qty"],
    "bills_outstanding": ["total_amount", "overdue_amount"],
    "company_profile": ["voucher_count"],
}

_BILL_LEVEL_OVERDUE_RE = re.compile(r'\b(?:bills?|invoices?|vouchers?)\b', re.I)
_PARTY_SUMMARY_RE = re.compile(
    r'\b(?:party[- ]?wise|supplier[- ]?wise|customer[- ]?wise|vendor[- ]?wise|'
    r'by\s+(?:party|supplier|customer|vendor)|har\s+(?:party|supplier|customer|vendor)|'
    r'per\s+(?:party|supplier|customer|vendor)|party\s+summary|supplier\s+summary|total\s+by\s+party)\b',
    re.I,
)
_OVERDUE_WORDING_RE = re.compile(r'\b(?:overdue|pending|due|baaki|baki)\b', re.I)


def _spec_filters(spec: AnalyticsSpec) -> list[SemanticFilter]:
    out: list[SemanticFilter] = list(spec.filters or [])
    if len(spec.parties) == 1:
        out.append(SemanticFilter(field="party_name", op="eq", value=spec.parties[0]))
    elif len(spec.parties) > 1:
        out.append(SemanticFilter(field="party_name", op="in", values=list(spec.parties)))
    if len(spec.items) == 1:
        out.append(SemanticFilter(field="item_name", op="eq", value=spec.items[0]))
    elif len(spec.items) > 1:
        out.append(SemanticFilter(field="item_name", op="in", values=list(spec.items)))
    if spec.ledger_group:
        out.append(SemanticFilter(field="ledger_group", op="eq", value=spec.ledger_group))
    if spec.party_role == "supplier":
        out.append(SemanticFilter(field="is_supplier", op="eq", value="true"))
    elif spec.party_role == "customer":
        out.append(SemanticFilter(field="is_customer", op="eq", value="true"))
    return out


def compile_analytics_spec(
    spec: AnalyticsSpec,
    *,
    report_dates: list[dict[str, Any]] | None = None,
    prior_query: SemanticQuery | None = None,
    message: str | None = None,
) -> SemanticQuery:
    """Deterministically compile single-call AnalyticsSpec (+ server-resolved report_dates) into SemanticQuery.

    Fails loudly with ValueError instead of silently stripping unsupported metrics, dimensions, filters, or having.
    """
    dates = {d["field"]: d["value"] for d in (report_dates or []) if isinstance(d, dict) and d.get("field") and d.get("value")}
    from_date = dates.get("from_date")
    to_date = dates.get("to_date") or dates.get("as_of")
    new_filters = _spec_filters(spec)
    new_having: list[HavingFilter] = list(spec.having or [])

    if spec.op == "patch" and prior_query is not None:
        dataset = spec.dataset or prior_query.dataset
        ds_spec = DATASET_SPECS[dataset]
        bad_f = [f.field for f in new_filters if f.field not in ds_spec["filters"]]
        if bad_f:
            raise ValueError(f"Unsupported filter(s) {bad_f} for dataset {dataset}")
        bad_m = [m for m in spec.metrics if m not in ds_spec["metrics"]]
        if bad_m:
            raise ValueError(f"Unsupported metric(s) {bad_m} for dataset {dataset}")
        bad_d = [d for d in spec.dimensions if d not in ds_spec["dimensions"]]
        if bad_d:
            raise ValueError(f"Unsupported dimension(s) {bad_d} for dataset {dataset}")
        bad_h = [h.field for h in new_having if h.field not in ds_spec["metrics"]]
        if bad_h:
            raise ValueError(f"Unsupported having metric(s) {bad_h} for dataset {dataset}")
        remove_fields = (
            [f.field for f in prior_query.filters]
            if spec.clear_filters
            else None
        )
        patch = QueryPatch(
            set_dataset=spec.dataset,
            set_metrics=list(spec.metrics) or None,
            set_dimensions=list(spec.dimensions) if spec.dimensions else None,
            add_or_replace_filters=new_filters or None,
            remove_filter_fields=remove_fields,
            set_having=new_having if new_having else None,
            clear_having=spec.clear_filters and not new_having,
            clear_time_period=spec.clear_period,
            set_order_by=spec.order_by,
            set_order_dir=spec.order_dir,
            set_limit=spec.limit,
        )
        patched = apply_query_patch(prior_query, patch)
        if not spec.clear_period and (from_date or to_date) and ds_spec["date_col"] is not None:
            patched = patched.model_copy(update={"from_date": from_date, "to_date": to_date})
        return patched

    dataset = spec.dataset or "purchase_items"
    has_ledger_filter = bool(
        spec.parties
        or spec.ledger_group
        or any(f.field in ("party_name", "ledger_group", "parent_group") for f in new_filters)
    )
    if dataset == "company_profile" and has_ledger_filter:
        dataset = "ledger_balances"
    ds_spec = DATASET_SPECS[dataset]
    bad_m = [m for m in spec.metrics if m not in ds_spec["metrics"]]
    if bad_m:
        raise ValueError(f"Unsupported metric(s) {bad_m} for dataset {dataset}")
    bad_d = [d for d in spec.dimensions if d not in ds_spec["dimensions"]]
    if bad_d:
        raise ValueError(f"Unsupported dimension(s) {bad_d} for dataset {dataset}")
    bad_f = [f.field for f in new_filters if f.field not in ds_spec["filters"]]
    if bad_f:
        raise ValueError(f"Unsupported filter(s) {bad_f} for dataset {dataset}")
    bad_h = [h.field for h in new_having if h.field not in ds_spec["metrics"]]
    if bad_h:
        raise ValueError(f"Unsupported having metric(s) {bad_h} for dataset {dataset}")

    metrics = list(spec.metrics) if spec.metrics else list(_DEFAULT_DATASET_METRICS[dataset])
    dimensions = list(spec.dimensions)
    if dataset == "company_profile" and not dimensions:
        dimensions = ["is_gst_on", "gstin", "state", "books_from"]
    elif dataset == "ledger_balances":
        has_group_filter = bool(spec.ledger_group) or any(f.field in ("ledger_group", "parent_group") for f in new_filters)
        if has_group_filter and not dimensions:
            dimensions = ["party_name"]
        elif any(d in ("gstin", "state", "gst_registration_type") for d in dimensions) and "party_name" not in dimensions and len(dimensions) < 4:
            dimensions = ["party_name", *dimensions]
    elif dataset == "stock_balances":
        if any(d in ("hsn_code", "gst_rate") for d in dimensions) and "item_name" not in dimensions and len(dimensions) < 4:
            dimensions = ["item_name", *dimensions]
        elif not dimensions and any(f.field in ("gst_rate", "hsn_code", "parent_group") for f in new_filters):
            extra_dims = [f.field for f in new_filters if f.field in ("gst_rate", "hsn_code")]
            dimensions = list(dict.fromkeys(["item_name", *extra_dims]))[:4]
    elif dataset == "bills_outstanding" and message:
        is_overdue_q = (
            "overdue_amount" in metrics
            or "overdue_days" in dimensions
            or spec.order_by in ("overdue_days", "overdue_amount")
            or any(f.field in ("overdue_days", "overdue_amount") for f in new_filters)
            or bool(_OVERDUE_WORDING_RE.search(message))
        )
        if (
            is_overdue_q
            and _BILL_LEVEL_OVERDUE_RE.search(message)
            and not _PARTY_SUMMARY_RE.search(message)
            and "bill_ref" not in dimensions
        ):
            if not dimensions:
                dimensions = ["party_name", "bill_ref", "overdue_days"]
            elif "party_name" in dimensions:
                idx = dimensions.index("party_name") + 1
                dimensions = [*dimensions[:idx], "bill_ref", *dimensions[idx:]][:4]
            else:
                dimensions = ["bill_ref", *dimensions][:4]
    filters = new_filters
    order_by = spec.order_by if (spec.order_by in set(metrics) | set(dimensions)) else metrics[0]
    order_dir = spec.order_dir or "desc"
    limit = spec.limit or 25
    return SemanticQuery(
        dataset=dataset,
        metrics=metrics,
        dimensions=dimensions,
        filters=filters,
        having=new_having,
        order_by=order_by,
        order_dir=order_dir,
        limit=limit,
        from_date=from_date if ds_spec["date_col"] is not None else None,
        to_date=to_date if ds_spec["date_col"] is not None else None,
    )


def _fallback_purchase_ranking(planned_query: SemanticQuery) -> str:
    if planned_query.order_by == "voucher_date":
        return "earliest" if planned_query.order_dir == "asc" else "latest"
    if "total_qty" in planned_query.metrics and planned_query.order_by == "total_qty":
        return "top_qty"
    return "top_supplier" if "party_name" in planned_query.dimensions else "top_spend"


async def run_analytics_query(
    db: AsyncSession,
    principal: Any,
    company_id: str,
    message: str,
    *,
    context: dict[str, Any],
    analytics_spec: AnalyticsSpec | None = None,
    report_dates: list[dict[str, Any]] | None = None,
    fallback_ranking: Any = _UNSET,
) -> dict[str, Any]:
    """Authorize company, compile SemanticQuery, query RLS warehouse (or fallback cleanly)."""
    company = await drafts.company_for(db, principal, company_id)
    today_date = context.get("today_date")
    last_read = context.get("last_read") or {}
    raw_prior = last_read.get("semantic_query")
    prior_query = SemanticQuery.model_validate(raw_prior) if isinstance(raw_prior, dict) else None

    try:
        if analytics_spec is not None:
            planned_query = compile_analytics_spec(
                analytics_spec,
                report_dates=report_dates,
                prior_query=prior_query,
                message=message,
            )
            clarification_msg = None
        else:
            planned_query = None
            clarification_msg = "Aap kis data ya period ki report chahte hain? Thoda clear batayein."
    except (ValidationError, ValueError):
        return {
            "response": "Is query ka structure clear nahi ban paya. Kripya metric aur filter thoda clear likhkar dubara poochhein.",
            "status": "needs_input",
            "response_kind": "routing_clarification",
            "can_resume": False,
        }

    if clarification_msg is not None or planned_query is None:
        return {
            "response": clarification_msg or "Aap kis data ya period ki report chahte hain? Thoda clear batayein.",
            "status": "needs_input",
            "response_kind": "routing_clarification",
            "can_resume": False,
        }

    try:
        exec_result = await execute_semantic_query(
            principal.organization_id,
            company.id,
            planned_query,
            today_date=today_date,
        )
    except (OSError, SQLAlchemyError) as exc:
        logger.warning("Warehouse semantic query unavailable, falling back: %s", type(exc).__name__)
        exec_result = {"warehouse_ready": False, "reason": "warehouse_unavailable"}

    if not exec_result.get("warehouse_ready"):
        warehouse_only_dims = {"gst_rate", "hsn_code", "month", "parent_group", "ledger_group", "bill_ref"}
        if planned_query.dataset == "purchase_items" and not any(
            d in warehouse_only_dims for d in planned_query.dimensions
        ):
            from app.services.tally.supplier_purchase_read import read as history_read

            party = next((f.value for f in planned_query.filters if f.field == "party_name" and f.op == "eq"), None)
            item = next((f.value for f in planned_query.filters if f.field == "item_name" and f.op == "eq"), None)
            ranking = _fallback_purchase_ranking(planned_query) if fallback_ranking is _UNSET else fallback_ranking
            fallback = await history_read(
                db,
                principal,
                company.id,
                party,
                item_name=item,
                from_date=planned_query.from_date,
                to_date=planned_query.to_date,
                ranking=ranking,
            )
            if fallback.get("data_source") == "unavailable" and planned_query.order_by == "voucher_date":
                from datetime import date as _date, datetime as _dt, timedelta as _td
                from zoneinfo import ZoneInfo as _ZI
                from app.services.routing.business_command_service import ParsedCommand
                from app.services.tally.tally_mcp_service import read_report

                end_d = _date.fromisoformat(planned_query.to_date) if planned_query.to_date else _dt.now(_ZI("Asia/Kolkata")).date()
                start_d = _date.fromisoformat(planned_query.from_date) if planned_query.from_date else (end_d - _td(days=180))
                mcp_res = await read_report(
                    db,
                    principal,
                    ParsedCommand(
                        intent="mcp_read",
                        company_id=company.id,
                        company_scope="named",
                        mcp_tool="get_vouchers",
                        mcp_arguments={
                            "from": start_d.strftime("%d-%m-%Y"),
                            "to": end_d.strftime("%d-%m-%Y"),
                            "voucherType": "Purchase",
                        },
                    ),
                )
                view = mcp_res.get("mcp_report") or {}
                m_cols = view.get("columns") or []
                m_rows = view.get("rows") or []
                if mcp_res.get("capability") == "read_result" and m_rows and m_cols:
                    def _parse_row_date(row_vals: list[Any]) -> str:
                        col_map = {str(c).strip().upper(): str(v).strip() for c, v in zip(m_cols, row_vals)}
                        raw_d = col_map.get("DATE") or next((str(v).strip() for k, v in zip(m_cols, row_vals) if "DATE" in str(k).upper()), "")
                        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%b-%y", "%d-%b-%Y", "%Y%m%d"):
                            try:
                                return _dt.strptime(raw_d, fmt).date().isoformat()
                            except ValueError:
                                continue
                        return raw_d

                    sorted_rows = sorted(m_rows, key=_parse_row_date, reverse=(planned_query.order_dir != "asc"))
                    top_r = sorted_rows[0]
                    top_map = {str(c).strip(): str(v).strip() for c, v in zip(m_cols, top_r) if str(v).strip()}
                    party_val = top_map.get("PARTYLEDGERNAME") or top_map.get("Party") or top_map.get("PARTYNAME") or "Purchase entry"
                    date_val = _parse_row_date(top_r) or "N/A"
                    amt_val = top_map.get("AMOUNT") or top_map.get("Amount") or top_map.get("TOTAL") or ""
                    tag_lbl = "Earliest" if planned_query.order_dir == "asc" else "Latest"
                    amt_note = f" (**{amt_val}**)" if amt_val else ""
                    return {
                        **mcp_res,
                        "response": f"**{company.name}** — {tag_lbl} live Purchase voucher (**{date_val}**): **{party_val}**{amt_note}.",
                        "mcp_report": {**view, "rows": sorted_rows[:25]},
                        "period": {"from_date": start_d.isoformat(), "to_date": end_d.isoformat()},
                        "data_source": "live_mcp_fallback",
                        "status": "completed",
                        "response_kind": "domain_read",
                        "can_resume": False,
                    }
            return {
                **fallback,
                "status": fallback.get("status")
                or ("needs_input" if fallback.get("needs_clarification") or fallback.get("unavailable") else "completed"),
                "response_kind": fallback.get("response_kind") or "domain_read",
                "can_resume": False,
            }
        return {
            "response": f"**{company.name}** ka Tally analytics warehouse sync abhi complete nahi hua hai. Thodi der baad dubara poochhein.",
            "status": "needs_input",
            "response_kind": "domain_read",
            "can_resume": False,
        }

    if exec_result.get("needs_clarification"):
        field_label = "supplier/party" if exec_result.get("field") == "party_name" else "item"
        candidates = exec_result.get("candidates") or []
        return {
            "response": f"**{exec_result.get('query')}** se milte hue ek se zyada {field_label} mile. Kripya sahi option chunein:",
            "tally_choices": [{"name": c, "command": {"text": f"{message} ({c})"}} for c in candidates],
            "needs_clarification": True,
            "status": "needs_input",
            "response_kind": "domain_read",
            "can_resume": False,
        }

    resolved_query = SemanticQuery.model_validate(exec_result["query"])
    headline, report_payload = _format_analytics_response(company.name, resolved_query, exec_result)

    if (
        resolved_query.dataset in ("vouchers", "purchase_items", "sales_items")
        and not exec_result.get("rows")
        and resolved_query.from_date
        and resolved_query.from_date == resolved_query.to_date
    ):
        try:
            hint_info = await get_nearest_voucher_dates(principal.organization_id, company.id, resolved_query.from_date)
            if hint_info:
                hint_parts = []
                if hint_info.get("inactive_on_day"):
                    hint_parts.append(f"Is date par {hint_info['inactive_on_day']} Optional/Cancelled voucher hai")
                near = [d for d in (hint_info.get("prev_date"), hint_info.get("next_date")) if d]
                if near:
                    hint_parts.append("Sabse nazdeek posted voucher dates: " + ", ".join(near))
                if hint_parts:
                    hint_txt = " · ".join(hint_parts) + "."
                    headline = f"{headline} {hint_txt}"
                    report_payload["note"] = (
                        f"{report_payload['note']} {hint_txt}" if report_payload.get("note") else hint_txt
                    )
        except Exception:
            pass

    return {
        "response": headline,
        "analytics_report": report_payload,
        "semantic_query": exec_result["query"],
        "period": {
            "from_date": resolved_query.from_date,
            "to_date": resolved_query.to_date,
        },
        "data_source": "warehouse_rls",
        "status": "completed",
        "response_kind": "domain_read",
        "can_resume": False,
        **({"timing": exec_result["timing"]} if exec_result.get("timing") else {}),
    }
