"""Bounded read-only supplier purchases, using the existing native history protocol."""
import asyncio
from datetime import datetime, timedelta
import difflib
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.services import purchase_draft_service as drafts, tally_sync as sync
from app.services.purchase_identity import master_fingerprint, master_identity, normalized
from app.services.tally_connector import TallyError, name, value
from app.services.tally_purchase_history import digest_query, validate_query
from app.services.tally_supplier_codec import supplier_rows
from app.services.tally_sync_protocol import deserialize_catalog


_ALLOWED_PARTIAL_ISSUES = {'Discounted historical line needs review.'}
_MAX_LIVE_SUPPLIERS = 25
_NON_SUPPLIER_QUESTION_RE = re.compile(
    r'\b(?:kya|kiya|kaun|kaunsa|kitna|kitne|purchase|kharida|kharidte|kharide|pichhle|pichle|mahine|mahina|din|liya|liye|hua|hue|stock|sabhi|saare)\b',
    re.I,
)


def _looks_like_question_not_supplier(text: str | None) -> bool:
    s = (text or '').strip()
    if not s:
        return False
    if '?' in s:
        return True
    return len(s.split()) >= 3 and bool(_NON_SUPPLIER_QUESTION_RE.search(s))


def _fallback_misplaced_supplier(catalog: dict, supplier: str | None, resolved_item: str | None, sup_msg: str | None):
    """Recover cleanly when router places an item name or full purchase question in party_name."""
    if not (supplier is not None and resolved_item is None and sup_msg and sup_msg.endswith('naam ka verified supplier Tally masters mein nahi mila.')):
        return None
    matched_item, item_choices, item_msg = _resolve_item_filter(catalog, supplier)
    if item_choices:
        return ('clarify', supplier, resolved_item, [], item_choices, item_msg)
    if matched_item:
        return ('reclassify', None, matched_item, _catalog_suppliers(catalog), None, None)
    if _looks_like_question_not_supplier(supplier):
        return ('reclassify', None, None, _catalog_suppliers(catalog), None, None)
    return None


class _LiveEvidenceError(TallyError):
    """Raised when live Tally responded but evidence/manifest verification failed."""


def unavailable(reason, **extra):
    return {
        'response': reason,
        'status': 'needs_input',
        'data_source': 'unavailable',
        'history_complete': False,
        'response_kind': 'purchase_history',
        'can_resume': False,
        **extra,
    }


def _fmt_qty(val: Decimal) -> str:
    n = val.normalize()
    if n == n.to_integral_value():
        return str(n.quantize(Decimal('1')))
    return format(n, 'f')


def _fmt_money(val: Decimal) -> str:
    q = val.quantize(Decimal('0.01'))
    if q == q.to_integral_value():
        return str(q.quantize(Decimal('1')))
    return format(q, 'f')


def _norm_rate(raw: str) -> str:
    text = (raw or '').strip()
    if not text:
        return ''
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return text
    if dec == dec.to_integral_value():
        return str(dec.quantize(Decimal('1')))
    return str(dec.quantize(Decimal('0.01')) if dec.as_tuple().exponent < -2 else dec.normalize())


def _item_matches(item_text: str, item_filter: str | None) -> bool:
    if not item_filter or item_filter == '*':
        return True
    needle = normalized(item_filter)
    hay = normalized(item_text)
    return bool(needle and (hay == needle or needle in hay))


def _verified_action_records(actions, supplier_name: str | None, start_iso: str, end_iso: str,
                             existing_vouchers: set[str], *, allowed_ops: tuple[str, ...],
                             after_ts=None, item_filter: str | None = None) -> list[dict]:
    """Convert verified TallyAction purchase/receipt vouchers into normalized history rows."""
    from app.services.tally_multi_purchase_service import action_lines

    out: list[dict] = []
    target = normalized(supplier_name) if supplier_name else None
    for action in actions:
        payload = action.payload or {}
        op = payload.get('operation')
        if op not in allowed_ops:
            continue
        if op != 'goods_receipt' and after_ts is not None and action.created_at <= after_ts:
            continue
        party = (payload.get('party') or '').strip()
        if target and normalized(party) != target:
            continue
        if not party:
            continue
        entry_date = (payload.get('date') or '').strip()
        if not (start_iso <= entry_date <= end_iso):
            continue
        voucher_id = (payload.get('guid') or '').strip() or f'action-{action.created_at.isoformat()}'
        if voucher_id in existing_vouchers:
            continue
        invoice_no = (payload.get('invoice_number') or payload.get('tracking') or '').strip()
        label = 'Receipt Note' if op == 'goods_receipt' else 'Verified Tally Voucher'
        for line in action_lines(payload):
            line_item = (line.get('item') or '').strip()
            if not line_item or not _item_matches(line_item, item_filter):
                continue
            try:
                qty = Decimal(str(line.get('quantity') or '0'))
                rate = Decimal(str(line.get('rate') or '0'))
            except (InvalidOperation, ValueError):
                continue
            if qty <= 0 or rate < 0:
                continue
            amount = (qty * rate).quantize(Decimal('0.01'))
            out.append({
                'voucher_id': voucher_id,
                'voucher_type': 'Receipt Note' if op == 'goods_receipt' else 'Purchase',
                'invoice_number': invoice_no,
                'entry_date': entry_date,
                'supplier': supplier_name or party,
                'item': line_item,
                'quantity': _fmt_qty(qty),
                'unit': str(line.get('unit') or '').strip(),
                'rate': _fmt_money(rate),
                'amount': str(amount),
                'source_label': label,
            })
    return out


async def _load_db_history(db, company_id: str, supplier_name: str | None, start_iso: str, end_iso: str,
                           *, include_cache: bool, existing_vouchers: set[str],
                           item_filter: str | None = None,
                           supplier_filter_set: set[str] | None = None):
    """Load verified TallyAction rows and optionally PurchaseHistoryCache rows from PostgreSQL."""
    if not hasattr(db, 'scalars'):
        return [], None
    from app.models.tally import TallyAction
    from app.models.purchase_agent import PurchaseHistoryCache

    cache_records: list[dict] = []
    cache_collected_at = None
    cache_ts_by_supplier: dict[str, datetime] = {}
    newest_ts = None
    seen_vouchers = set(existing_vouchers)
    target = normalized(supplier_name) if supplier_name else None

    if include_cache:
        cache_rows = (await db.scalars(
            select(PurchaseHistoryCache)
            .where(PurchaseHistoryCache.company_id == company_id, PurchaseHistoryCache.status == 'ready')
            .order_by(PurchaseHistoryCache.collected_at.desc(), PurchaseHistoryCache.updated_at.desc())
        )).all()
        seen_suppliers: set[str] = set()
        for row in cache_rows:
            row_sup = ((row.query or {}).get('supplier') or '').strip()
            row_sup_norm = normalized(row_sup)
            if target and row_sup_norm != target:
                continue
            if supplier_filter_set is not None and row_sup_norm not in supplier_filter_set:
                continue
            if row_sup_norm and row_sup_norm in seen_suppliers:
                continue
            raw_recs = (row.data or {}).get('records') or []
            filtered = [
                {**r, 'voucher_type': r.get('voucher_type') or 'Purchase', 'supplier': r.get('supplier') or row_sup}
                for r in raw_recs
                if start_iso <= (r.get('entry_date') or '') <= end_iso and _item_matches(r.get('item') or '', item_filter)
            ]
            if target:
                if filtered or cache_collected_at is None:
                    cache_records = filtered
                    newest_ts = row.collected_at
                    cache_collected_at = row.collected_at.isoformat() if row.collected_at else None
                    for r in filtered:
                        if r.get('voucher_id'):
                            seen_vouchers.add(str(r['voucher_id']))
                    if filtered:
                        break
            else:
                if row_sup_norm:
                    seen_suppliers.add(row_sup_norm)
                if row.collected_at:
                    cache_ts_by_supplier[row_sup_norm] = row.collected_at
                    if cache_collected_at is None or row.collected_at.isoformat() > cache_collected_at:
                        cache_collected_at = row.collected_at.isoformat()
                for r in filtered:
                    if r.get('voucher_id'):
                        seen_vouchers.add(str(r['voucher_id']))
                cache_records.extend(filtered)

    actions = (await db.scalars(
        select(TallyAction)
        .where(TallyAction.company_id == company_id, TallyAction.status == 'verified')
        .order_by(TallyAction.created_at.desc())
    )).all()
    allowed_ops = ('goods_receipt', 'purchase_multi', 'purchase_gst') if include_cache else ('goods_receipt',)
    action_records = _verified_action_records(
        actions, supplier_name, start_iso, end_iso, seen_vouchers,
        allowed_ops=allowed_ops,
        after_ts=newest_ts if (include_cache and supplier_name) else None,
        item_filter=item_filter,
    )
    if include_cache and supplier_name is None and cache_ts_by_supplier:
        filtered_actions = []
        action_ts_by_id = {
            ((a.payload or {}).get('guid') or '').strip() or f'action-{a.created_at.isoformat()}': a.created_at
            for a in actions
        }
        for rec in action_records:
            sup_k = normalized(rec.get('supplier'))
            c_ts = cache_ts_by_supplier.get(sup_k)
            a_ts = action_ts_by_id.get(rec['voucher_id'])
            if rec.get('voucher_type') == 'Purchase' and c_ts is not None and a_ts is not None and a_ts <= c_ts:
                continue
            if supplier_filter_set is not None and sup_k not in supplier_filter_set:
                continue
            filtered_actions.append(rec)
        action_records = filtered_actions
    elif supplier_filter_set is not None and supplier_name is None:
        action_records = [r for r in action_records if normalized(r.get('supplier')) in supplier_filter_set]

    return cache_records + action_records, cache_collected_at


def _catalog_suppliers(catalog: dict) -> list:
    if catalog.get('groups'):
        return supplier_rows(catalog)
    return [r for r in catalog.get('ledgers', []) if value(r, 'PARENT') == 'Sundry Creditors']


def _resolve_supplier_targets(catalog: dict, supplier: str | None) -> tuple[list, list[dict], str | None]:
    """Return (resolved_ledgers, ambiguity_choices, not_found_message)."""
    suppliers = _catalog_suppliers(catalog)
    if supplier is None:
        return suppliers, [], None
    q_norm = normalized(supplier)
    exact = [l for l in suppliers if normalized(name(l)) == q_norm]
    if len(exact) == 1:
        return exact, [], None
    if len(exact) > 1:
        choices = [{'name': name(l), 'supplier': name(l)} for l in exact[:10]]
        return [], choices, 'Exact supplier naam ambiguous hai; neeche se exact supplier select karein.'
    partial = [l for l in suppliers if q_norm and q_norm in normalized(name(l))]
    if len(partial) == 1:
        return partial, [], None
    if len(partial) > 1:
        choices = [{'name': name(l), 'supplier': name(l)} for l in partial[:10]]
        names = ', '.join(name(l) for l in partial[:5])
        return [], choices, f"'{supplier}' se {len(partial)} suppliers match hote hain ({names}). Kaunsa supplier dekhna hai?"
    by_norm = {normalized(name(l)): l for l in suppliers if name(l)}
    close_keys = difflib.get_close_matches(q_norm, list(by_norm.keys()), n=5, cutoff=0.78)
    close = [by_norm[k] for k in close_keys]
    if len(close) == 1:
        return close, [], None
    if len(close) > 1:
        choices = [{'name': name(l), 'supplier': name(l)} for l in close[:10]]
        names = ', '.join(name(l) for l in close[:5])
        return [], choices, f"'{supplier}' se milte-julte {len(close)} suppliers mile ({names}). Kaunsa supplier dekhna hai?"
    others = [l for l in catalog.get('ledgers', []) if normalized(name(l)) == q_norm]
    if len(others) == 1:
        return [], [], f"'{supplier}' Tally mein `{value(others[0], 'PARENT')}` group mein hai; `Sundry Creditors` supplier group verify nahi hua."
    return [], [], f"'{supplier}' naam ka verified supplier Tally masters mein nahi mila."


def _resolve_item_filter(catalog: dict, item_name: str | None) -> tuple[str | None, list[dict], str | None]:
    """Resolve user item text against Tally stock items; return (resolved_item, choices, message)."""
    if not item_name or item_name == '*':
        return None, [], None
    items = catalog.get('items', []) if catalog else []
    if not items:
        return item_name, [], None
    q_norm = normalized(item_name)
    exact = [i for i in items if normalized(name(i)) == q_norm]
    if len(exact) == 1:
        return name(exact[0]), [], None
    if len(exact) > 1:
        choices = [{'name': name(i), 'item_name': name(i)} for i in exact[:10]]
        return None, choices, f"'{item_name}' naam ke {len(exact)} stock items mile; exact item batayein."
    partial = [i for i in items if q_norm and q_norm in normalized(name(i))]
    if len(partial) == 1:
        return name(partial[0]), [], None
    if len(partial) > 1:
        choices = [{'name': name(i), 'item_name': name(i)} for i in partial[:10]]
        names = ', '.join(name(i) for i in partial[:5])
        return None, choices, f"'{item_name}' se {len(partial)} stock items match hote hain ({names}). Kaunse item ki purchases dekhni hain?"
    by_norm = {normalized(name(i)): i for i in items if name(i)}
    close_keys = difflib.get_close_matches(q_norm, list(by_norm.keys()), n=5, cutoff=0.75)
    close = [by_norm[k] for k in close_keys]
    if len(close) == 1:
        return name(close[0]), [], None
    if len(close) > 1:
        choices = [{'name': name(i), 'item_name': name(i)} for i in close[:10]]
        names = ', '.join(name(i) for i in close[:5])
        return None, choices, f"'{item_name}' se milte-julte {len(close)} items mile ({names}). Kaunsa item dekhna hai?"
    return None, [], f"'{item_name}' stock item Tally masters mein nahi mila."


async def _fetch_live_supplier_history(
    db, company, identity: str, party, items: list, start, end, *,
    prebound_device=None, skip_commit: bool = False,
) -> tuple[list[dict], datetime, list[str]]:
    """Fetch verified native history for one supplier; return (records, collected_at, partial_issues)."""
    query = validate_query({
        'supplier': name(party),
        'supplier_id': master_identity(party),
        'items': [{'name': name(i), 'id': master_identity(i)} for i in items],
        'from_date': start.isoformat(),
        'to_date': end.isoformat(),
    })
    if not skip_commit:
        await db.commit()  # No transaction/row lock held during connector I/O.
    op_kwargs = {'payload': query}
    if prebound_device is not None:
        op_kwargs['device'] = prebound_device
    manifest = await sync.operation(db, company, 'purchase_history_read', **op_kwargs)
    binding = {'company': company.name, 'identity': identity, 'query': digest_query(query)}
    hashes = manifest.get('hashes')
    complete_flag = manifest.get('complete')
    raw_issues = manifest.get('issues')
    partial_issues: list[str] = []
    manifest_ok = False
    if complete_flag is True:
        manifest_ok = True
    elif (complete_flag is False and isinstance(raw_issues, list) and raw_issues
          and set(raw_issues) <= _ALLOWED_PARTIAL_ISSUES):
        manifest_ok = True
        partial_issues = list(dict.fromkeys(raw_issues))
    if (any(manifest.get(k) != v for k, v in binding.items()) or
        not manifest_ok or not isinstance(hashes, list) or len(hashes) > 50 or
        not re.fullmatch('[a-f0-9]{32}', str(manifest.get('generation', ''))) or
        type(manifest.get('count')) is not int or not 0 <= manifest['count'] <= 5000):
        raise _LiveEvidenceError('Incomplete history manifest')
    collected = datetime.fromisoformat(manifest['collected_at'])
    if collected.tzinfo is None or not -60 <= (sync.now() - collected).total_seconds() <= 120:
        raise _LiveEvidenceError('History capture stale')
    records = []
    size = 0
    for page, expected in enumerate(hashes):
        page_kwargs = {'payload': query, 'generation': manifest['generation'], 'page': page}
        if prebound_device is not None:
            page_kwargs['device'] = prebound_device
        reply = await sync.operation(db, company, 'purchase_history_read', **page_kwargs)
        entries = reply.get('records')
        encoded = json.dumps(entries, sort_keys=True).encode()
        size += len(encoded)
        if (any(reply.get(k) != v for k, v in binding.items()) or
            reply.get('generation') != manifest['generation'] or reply.get('page') != page or
            not isinstance(entries, list) or not 1 <= len(entries) <= 100 or size > 10_000_000 or
            hashlib.sha256(encoded).hexdigest() != expected):
            raise _LiveEvidenceError('History page incomplete')
        records.extend(entries)
    if len(records) != manifest['count']:
        raise _LiveEvidenceError('History row coverage mismatch')
    indexed = {master_identity(i): i for i in items}
    seen = set()
    normalized_records = []
    for row in records:
        try:
            item = indexed[row['item_id']]
            qty, rate, amount = (Decimal(row[k]) for k in ('quantity', 'rate', 'amount'))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise _LiveEvidenceError('History source evidence invalid') from None
        key = (row.get('voucher_id'), row.get('item_id'))
        if (key in seen or not row.get('voucher_id') or not row.get('alteration_id') or
            row.get('supplier_id') != query['supplier_id'] or row.get('supplier') != name(party) or
            row.get('supplier_fingerprint') != master_fingerprint(party) or
            row.get('item_fingerprint') != master_fingerprint(item) or row.get('item') != name(item) or
            row.get('unit') != value(item, 'BASEUNITS') or not start.isoformat() <= row.get('entry_date', '') <= end.isoformat() or
            not all(v.is_finite() and v > 0 for v in (qty, rate, amount)) or
            abs(qty * rate - amount) > Decimal('.01') or Decimal(str(row.get('discount', '0')).rstrip('%')) != 0):
            raise _LiveEvidenceError('History source evidence invalid')
        seen.add(key)
        normalized_records.append({**row, 'voucher_type': row.get('voucher_type') or 'Purchase'})
    return normalized_records, collected, partial_issues


def _summarize_records(records: list[dict]) -> list[dict]:
    """Group records by (supplier, item, voucher_type) using Decimal totals."""
    buckets: dict[tuple[str, str, str], dict] = {}
    for r in records:
        sup = (r.get('supplier') or '').strip()
        item = (r.get('item') or '').strip()
        vtype = r.get('voucher_type') or ('Receipt Note' if r.get('source_label') == 'Receipt Note' else 'Purchase')
        try:
            qty = Decimal(str(r.get('quantity') or '0'))
            amt = Decimal(str(r.get('amount') or '0'))
        except (InvalidOperation, ValueError):
            continue
        b = buckets.setdefault((sup, item, vtype), {
            'supplier': sup,
            'item': item,
            'voucher_type': vtype,
            'quantity': Decimal(0),
            'amount': Decimal(0),
            'unit': (r.get('unit') or '').strip(),
            'rates': [],
            'vouchers': 0,
        })
        b['quantity'] += qty
        b['amount'] += amt
        b['vouchers'] += 1
        if not b['unit'] and r.get('unit'):
            b['unit'] = str(r['unit']).strip()
        r_norm = _norm_rate(str(r.get('rate') or ''))
        if r_norm and r_norm not in b['rates']:
            b['rates'].append(r_norm)
    out = []
    for b in sorted(buckets.values(), key=lambda x: (x['supplier'].casefold(), x['item'].casefold(), x['voucher_type'])):
        out.append({
            'supplier': b['supplier'],
            'item': b['item'],
            'voucher_type': b['voucher_type'],
            'quantity': _fmt_qty(b['quantity']),
            'unit': b['unit'],
            'amount': _fmt_money(b['amount']),
            'rates': b['rates'],
            'vouchers': b['vouchers'],
        })
    return out


def _supplier_totals(grouped: list[dict]) -> tuple[str, dict[str, str]]:
    """Compute exact Decimal grand total and per-supplier subtotals from grouped summary rows."""
    grand = Decimal(0)
    by_sup: dict[str, Decimal] = {}
    for g in grouped:
        try:
            amt = Decimal(str(g.get('amount') or '0'))
        except (InvalidOperation, ValueError):
            continue
        sup = (g.get('supplier') or '').strip()
        grand += amt
        if sup:
            by_sup[sup] = by_sup.get(sup, Decimal(0)) + amt
    return _fmt_money(grand), {k: _fmt_money(v) for k, v in by_sup.items()}


def _format_history_response(
    *,
    company_name: str,
    supplier_scope: str | None,
    item_scope: str | None,
    start_iso: str,
    end_iso: str,
    default_window: bool,
    data_source: str,
    history_complete: bool,
    records: list[dict],
    grouped: list[dict],
    partial_suppliers: dict[str, list[str]],
    failed_suppliers: list[str],
    truncated_note: str | None = None,
    snapshot_note: str | None = None,
) -> str:
    if supplier_scope and item_scope:
        title_scope = f"**{supplier_scope}** se **{item_scope}** ki purchases"
    elif supplier_scope:
        title_scope = f"**{supplier_scope}** se purchases"
    elif item_scope:
        title_scope = f"**{item_scope}** kis-kis supplier se kharida"
    else:
        title_scope = "Kis supplier se kaunsa stock kharida (Purchase History)"

    if data_source == 'live' and history_complete:
        source_label = 'Live Tally (complete verified coverage)'
    elif data_source == 'live':
        source_label = 'Live Tally (partial coverage — detail neeche dekhein)'
    else:
        source_label = 'Saved/Cached verified records (Tally abhi live nahi hai — complete live history nahi)'

    period_suffix = ' (default 180 din window)' if default_window else ''
    lines = [
        f"**{company_name}** — {title_scope}",
        f"Period: {start_iso} se {end_iso}{period_suffix} | Source: {source_label}",
    ]
    if snapshot_note:
        lines.append(snapshot_note)
    if truncated_note:
        lines.append(truncated_note)
    if partial_suppliers:
        parts = [f"{s} ({'; '.join(rs)})" for s, rs in sorted(partial_suppliers.items())]
        lines.append("Partial coverage warning (discounted/excluded lines): " + ', '.join(parts))
    if failed_suppliers:
        lines.append("Live coverage incomplete for: " + ', '.join(failed_suppliers))
    lines.append("")

    if grouped:
        line_limit = 50 if supplier_scope else 10
        lines.append("Supplier & Item summary:")
        by_sup: dict[str, list[dict]] = {}
        for g in grouped:
            by_sup.setdefault(g['supplier'], []).append(g)
        for sup, items_list in by_sup.items():
            if not supplier_scope:
                lines.append(f"**{sup}:**")
            for g in items_list:
                unit_s = f" {g['unit']}" if g['unit'] else ''
                rate_s = ' @ ' + '/'.join(f"₹{r}" for r in g['rates']) if g['rates'] else ''
                kind_s = 'Receipt Note' if g['voucher_type'] == 'Receipt Note' else 'Purchase'
                prefix = "  - " if not supplier_scope else "- "
                lines.append(
                    f"{prefix}{g['item']}: **{g['quantity']}{unit_s}** ({kind_s}, {g['vouchers']} voucher{'s' if g['vouchers'] != 1 else ''}{rate_s}) = **₹{g['amount']}**"
                )
        lines.append("")
        lines.append("Recent voucher lines:")
        for row in records[:line_limit]:
            src = row.get('source_label') or ('Receipt Note' if row.get('voucher_type') == 'Receipt Note' else 'Tally Purchase line')
            sup_tag = '' if supplier_scope else f"[{row['supplier']}] "
            lines.append(
                f"- **{row['entry_date']}:** {sup_tag}{row['item']} — {row['quantity']} {row.get('unit', '')} × ₹{row['rate']} = **₹{row['amount']}** ({src}); bill `{row.get('invoice_number') or 'reference missing'}`"
            )
    elif history_complete:
        line_limit = 50 if supplier_scope else 10
        item_note = f" (item: {item_scope})" if item_scope else ''
        lines.append(f"Is verified period aur covered stock items mein koi matching Purchase voucher line nahi mili{item_note}.")
    else:
        line_limit = 50 if supplier_scope else 10
        lines.append("Complete live coverage verify nahi hui (discounted lines ya partial connector response ke karan koi matching line verify nahi ho saki); isliye zero purchases assume nahi kiya gaya.")

    if len(records) > line_limit:
        lines.append(f"Pehli {line_limit}/{len(records)} recent voucher lines dikhayi hain; poore details ke liye specific supplier ya narrower period de sakte hain.")
    return '\n'.join(lines)


async def read(db, principal, company_id, supplier=None, from_date=None, to_date=None, *, item_name=None):
    # A default search window is explicitly labelled, never an invented invoice date.
    today = datetime.now(ZoneInfo('Asia/Kolkata')).date()
    default_window = (from_date is None and to_date is None)
    try:
        end = today if to_date is None else today.fromisoformat(to_date)
        start = end - timedelta(days=180) if from_date is None else today.fromisoformat(from_date)
    except (ValueError, TypeError):
        return unavailable('Purchase history ka valid date range batayein (YYYY-MM-DD).')
    if not 0 <= (end - start).days <= 180 or end > today:
        return unavailable('Purchase history ke liye 180 din tak ka non-future date range dein.')
    period_info = {'from': start.isoformat(), 'to': end.isoformat(), 'from_date': start.isoformat(), 'to_date': end.isoformat(), 'default': default_window}

    company = await drafts.company_for(db, principal, company_id)
    identity, device_id = company.identity, company.device_id
    snapshot = None
    catalog = None
    stale_snapshot_note = None
    targets: list = []
    resolved_item = item_name if (item_name and item_name != '*') else None
    live_protocol_started = False
    partial_suppliers: dict[str, list[str]] = {}
    failed_suppliers: list[str] = []
    truncated_note = None
    all_records: list[dict] = []
    collected_latest = None

    try:
        async with asyncio.timeout(65 if (supplier is None or _looks_like_question_not_supplier(supplier)) else 45):
            snapshot = await sync.saved_snapshot(db, company)
            if snapshot is not None:
                catalog = deserialize_catalog(snapshot.catalog)
                # Clarify ambiguous supplier/item names immediately from existing catalog
                # before spending time on live snapshot capture or voucher scans.
                _, pre_sup_choices, pre_sup_msg = _resolve_supplier_targets(catalog, supplier)
                if pre_sup_choices:
                    return unavailable(pre_sup_msg, tally_choices=pre_sup_choices, needs_clarification=True, period=period_info)
                pre_fb = _fallback_misplaced_supplier(catalog, supplier, resolved_item, pre_sup_msg)
                if pre_fb and pre_fb[0] == 'clarify':
                    return unavailable(pre_fb[5], tally_choices=pre_fb[4], needs_clarification=True, period=period_info)
                if pre_fb and pre_fb[0] == 'reclassify':
                    supplier, resolved_item = pre_fb[1], pre_fb[2]
                if resolved_item:
                    _, pre_item_choices, pre_item_msg = _resolve_item_filter(catalog, resolved_item)
                    if pre_item_choices:
                        return unavailable(pre_item_msg, tally_choices=pre_item_choices, needs_clarification=True, period=period_info)
            if snapshot is None or sync.now() - snapshot.collected_at > timedelta(minutes=15):
                try:
                    async with asyncio.timeout(12):
                        captured = await sync.capture_snapshot(db, company)
                    catalog = deserialize_catalog(captured['catalog'])
                except (TallyError, TimeoutError) as exc:
                    if snapshot is not None:
                        stale_snapshot_note = f"Note: Saved master snapshot stale hai (collected_at: {snapshot.collected_at.isoformat()})."
                    if not (snapshot is not None and (isinstance(exc, TimeoutError) or 'timeout' in str(exc).casefold())):
                        raise
            targets, sup_choices, sup_msg = _resolve_supplier_targets(catalog, supplier)
            if sup_choices:
                return unavailable(sup_msg, tally_choices=sup_choices, needs_clarification=True, period=period_info)
            post_fb = _fallback_misplaced_supplier(catalog, supplier, resolved_item, sup_msg)
            if post_fb and post_fb[0] == 'clarify':
                return unavailable(post_fb[5], tally_choices=post_fb[4], needs_clarification=True, period=period_info)
            if post_fb and post_fb[0] == 'reclassify':
                supplier, resolved_item, targets, sup_msg = post_fb[1], post_fb[2], post_fb[3], None
            if sup_msg:
                return {
                    'response': f"**{company.name}** — {sup_msg}\nPeriod: {start.isoformat()} se {end.isoformat()}",
                    'status': 'completed',
                    'response_kind': 'purchase_history',
                    'data_source': 'live',
                    'history_complete': True,
                    'history_records': [],
                    'history_count': 0,
                    'period': period_info,
                    'can_resume': False,
                }
            if resolved_item:
                resolved_item, item_choices, item_msg = _resolve_item_filter(catalog, resolved_item)
                if item_choices:
                    return unavailable(item_msg, tally_choices=item_choices, needs_clarification=True, period=period_info)
                if item_msg:
                    return {
                        'response': f"**{company.name}** — {item_msg}\nPeriod: {start.isoformat()} se {end.isoformat()}",
                        'status': 'completed',
                        'response_kind': 'purchase_history',
                        'data_source': 'live',
                        'history_complete': True,
                        'history_records': [],
                        'history_count': 0,
                        'period': period_info,
                        'can_resume': False,
                    }
            items = catalog.get('items', [])
            # No partial catalog silently becomes "no purchases".
            if not 1 <= len(items) <= 100:
                return unavailable('Is company ki item coverage ke liye narrower purchase report chahiye; history complete verify nahi hui.', period=period_info)
            if supplier is None and not targets:
                return {
                    'response': f"**{company.name}** — Is company mein abhi koi Sundry Creditors supplier verify nahi hai.\nPeriod: {start.isoformat()} se {end.isoformat()}",
                    'status': 'completed',
                    'response_kind': 'purchase_history',
                    'data_source': 'live',
                    'history_complete': True,
                    'history_records': [],
                    'history_count': 0,
                    'period': period_info,
                    'can_resume': False,
                }
            total_targets = len(targets)
            if supplier is None and total_targets > _MAX_LIVE_SUPPLIERS:
                truncated_note = f"Note: Pehle {_MAX_LIVE_SUPPLIERS}/{total_targets} suppliers scan kiye gaye; baaqi suppliers ke liye supplier ya item ka naam batayein."
                targets = targets[:_MAX_LIVE_SUPPLIERS]

            if len(targets) == 1 and supplier is not None:
                # Single-supplier strict behavior: fail closed on incomplete/corrupt manifest without partial DB mix.
                party = targets[0]
                recs, collected, p_issues = await _fetch_live_supplier_history(db, company, identity, party, items, start, end)
                live_protocol_started = True
                collected_latest = collected
                if p_issues:
                    partial_suppliers[name(party)] = p_issues
                all_records.extend(recs)
            else:
                # All-suppliers mode: resolve device + release DB transaction once, then scan concurrently.
                from app.models.tally import TallyDevice
                dev = await sync.bound_device(db, company)
                prebound = dev if isinstance(dev, TallyDevice) else None
                await db.commit()
                # Windows connector holds a single local lock on Tally port 9000; serialize
                # per-supplier bridge jobs so later suppliers do not starve in the queue.
                sem = asyncio.Semaphore(1)

                async def _scan_one(party):
                    async with sem:
                        try:
                            async with asyncio.timeout(18):
                                recs, collected, p_issues = await _fetch_live_supplier_history(
                                    db, company, identity, party, items, start, end,
                                    prebound_device=prebound, skip_commit=True,
                                )
                            return ('ok', name(party), recs, collected, p_issues)
                        except _LiveEvidenceError as exc:
                            return ('tamper', name(party), exc, None, None)
                        except (TallyError, TimeoutError):
                            return ('fail', name(party), None, None, None)

                scan_results = await asyncio.gather(*(_scan_one(party) for party in targets))
                for status_tag, sup_name, payload_or_recs, collected, p_issues in scan_results:
                    if status_tag == 'tamper':
                        raise payload_or_recs
                    if status_tag == 'fail':
                        failed_suppliers.append(sup_name)
                    else:
                        live_protocol_started = True
                        if collected_latest is None or collected > collected_latest:
                            collected_latest = collected
                        if p_issues:
                            partial_suppliers[sup_name] = p_issues
                        all_records.extend(payload_or_recs)

            if not live_protocol_started:
                raise TallyError('No live supplier history collected')

            # Recheck grants/device/master identity after transport, including a concurrent refresh.
            current = await drafts.company_for(db, principal, company_id)
            await db.refresh(current)
            await drafts.company_for(db, principal, company_id)
            if current.identity != identity or current.device_id != device_id:
                raise TallyError('Company changed')
            await sync.bound_device(db, current)
            latest = await sync.saved_snapshot(db, current)
            if latest:
                fresh = deserialize_catalog(latest.catalog)
                fresh_sup_map = {normalized(name(s)): s for s in _catalog_suppliers(fresh)}
                for party in targets:
                    fresh_party = fresh_sup_map.get(normalized(name(party)))
                    if fresh_party is None or master_fingerprint(fresh_party) != master_fingerprint(party):
                        raise TallyError('Masters changed during history read')
                fresh_item_map = {normalized(name(i)): i for i in fresh.get('items', [])}
                for item in items:
                    fresh_item = fresh_item_map.get(normalized(name(item)))
                    if fresh_item is None or master_fingerprint(fresh_item) != master_fingerprint(item):
                        raise TallyError('Masters changed during history read')
    except (TallyError, TimeoutError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
        if not isinstance(exc, _LiveEvidenceError) and not live_protocol_started and company is not None and hasattr(db, 'scalars'):
            await drafts.company_for(db, principal, company_id)
            resolved_sup_name = name(targets[0]) if len(targets) == 1 and supplier is not None else None
            if supplier is not None and resolved_sup_name is None and targets == [] and catalog is None:
                resolved_sup_name = supplier
            fallback_item = resolved_item or (item_name if item_name and item_name != '*' else None)
            if supplier is None or resolved_sup_name:
                fallback, cache_collected_at = await _load_db_history(
                    db, company.id, resolved_sup_name, start.isoformat(), end.isoformat(),
                    include_cache=True, existing_vouchers=set(), item_filter=fallback_item,
                )
                if fallback:
                    fallback.sort(key=lambda r: (r.get('entry_date', ''), r.get('voucher_id', '')), reverse=True)
                    grouped = _summarize_records(fallback)
                    total_amount, supplier_totals = _supplier_totals(grouped)
                    resp = _format_history_response(
                        company_name=company.name,
                        supplier_scope=resolved_sup_name,
                        item_scope=fallback_item,
                        start_iso=start.isoformat(),
                        end_iso=end.isoformat(),
                        default_window=default_window,
                        data_source='cached',
                        history_complete=False,
                        records=fallback,
                        grouped=grouped,
                        partial_suppliers={},
                        failed_suppliers=[],
                        snapshot_note=stale_snapshot_note,
                    )
                    return {
                        'response': resp,
                        'status': 'completed',
                        'response_kind': 'purchase_history',
                        'company': company.name,
                        'data_source': 'cached',
                        'history_complete': False,
                        'collected_at': cache_collected_at,
                        'history_records': fallback[:50],
                        'history_summary': grouped,
                        'history_count': len(fallback),
                        'total_amount': total_amount,
                        'supplier_totals': supplier_totals,
                        'supplier': resolved_sup_name,
                        'item_name': fallback_item,
                        'period': period_info,
                        'can_resume': False,
                    }
        return unavailable(
            'Tally purchase history complete verify nahi hui. Connector, supplier aur date range check karke dobara try karein; purchases na hone ka claim nahi kiya.',
            period=period_info,
        )

    supplier_scope = name(targets[0]) if (supplier is not None and len(targets) == 1) else None
    filter_records = [r for r in all_records if _item_matches(r.get('item') or '', resolved_item)]
    existing_vouchers = {str(r['voucher_id']) for r in all_records if r.get('voucher_id')}
    extra_actions, _ = await _load_db_history(
        db, company.id, supplier_scope, start.isoformat(), end.isoformat(),
        include_cache=False, existing_vouchers=existing_vouchers, item_filter=resolved_item,
    )
    if failed_suppliers:
        failed_norm = {normalized(s) for s in failed_suppliers}
        failed_fallback, _ = await _load_db_history(
            db, company.id, None, start.isoformat(), end.isoformat(),
            include_cache=True, existing_vouchers=existing_vouchers,
            item_filter=resolved_item, supplier_filter_set=failed_norm,
        )
        if failed_fallback:
            extra_actions = list(extra_actions) + [r for r in failed_fallback if str(r.get('voucher_id') or '') not in existing_vouchers]

    combined = list(filter_records) + list(extra_actions)
    combined.sort(key=lambda r: (r.get('entry_date', ''), r.get('voucher_id', '')), reverse=True)
    grouped = _summarize_records(combined)
    total_amount, supplier_totals = _supplier_totals(grouped)
    history_complete = not partial_suppliers and not failed_suppliers and not truncated_note
    resp = _format_history_response(
        company_name=company.name,
        supplier_scope=supplier_scope,
        item_scope=resolved_item,
        start_iso=start.isoformat(),
        end_iso=end.isoformat(),
        default_window=default_window,
        data_source='live',
        history_complete=history_complete,
        records=combined,
        grouped=grouped,
        partial_suppliers=partial_suppliers,
        failed_suppliers=failed_suppliers,
        truncated_note=truncated_note,
    )
    out = {
        'response': resp,
        'status': 'completed',
        'response_kind': 'purchase_history',
        'company': company.name,
        'data_source': 'live',
        'history_complete': history_complete,
        'collected_at': collected_latest.isoformat() if collected_latest else sync.now().isoformat(),
        'history_records': combined[:50],
        'history_summary': grouped,
        'history_count': len(combined),
        'total_amount': total_amount,
        'supplier_totals': supplier_totals,
        'supplier': supplier_scope,
        'item_name': resolved_item,
        'period': period_info,
        'can_resume': False,
    }
    if partial_suppliers:
        out['partial_suppliers'] = partial_suppliers
    if failed_suppliers:
        out['failed_suppliers'] = failed_suppliers
    return out
