"""Accountant-facing reports; no generated totals, SQL, retrieval or answer model."""
import calendar
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from app.services.tally.tally_mcp import CONTRACTS
from app.services.tally.tally_connector import TallyError

FORMAT_VERSION = 'v3'

LABELS = {
    'get_ledgers':'Ledger list', 'get_stock_items':'Stock item masters',
    'get_vouchers':'Day book', 'get_company_info':'Company details',
    'get_profit_and_loss':'Profit and loss', 'get_balance_sheet':'Balance sheet',
    'get_trial_balance':'Trial balance', 'get_groups':'Account groups',
    'get_voucher_types':'Voucher types', 'get_cost_centres':'Cost centres',
    'get_stock_summary':'Stock summary', 'get_bills_receivable':'Receivables',
    'get_bills_payable':'Payables', 'get_cash_flow':'Cash flow',
    'get_funds_flow':'Funds flow', 'get_ratio_analysis':'Ratio analysis',
    'get_sales_register':'Sales register', 'get_purchase_register':'Purchase register',
    'get_journal_register':'Journal register', 'get_payment_register':'Payment register',
    'get_receipts_and_payments':'Receipts and payments', 'get_reorder_status':'Reorder status',
    'get_vat_liability_summary':'VAT liability', 'get_gst_liability_summary':'GST liability',
    'get_ledger_vouchers':'Ledger transactions', 'get_health_check':'Connection check',
}

_MONTH_NAMES: dict[str, int] = {}
for _m in range(1, 13):
    _MONTH_NAMES[calendar.month_name[_m].casefold()] = _m
    _MONTH_NAMES[calendar.month_abbr[_m].casefold()] = _m

_REGISTER_TOOLS = frozenset({
    'get_purchase_register',
    'get_sales_register',
    'get_journal_register',
    'get_payment_register',
})

_TAX_CATEGORY_LABELS = {
    'input': 'Input (ITC)',
    'output': 'Output',
    'rcm': 'RCM',
    'other': 'Other',
}

_TAX_MATCH_LABELS = {
    'structural': 'Tally tax tag',
    'name_pattern': 'Ledger name',
}


def report_catalog():
    return [{'tool':key,'label':LABELS[key], 'schema':c['inputSchema']}
            for key,c in CONTRACTS.items() if c['category']=='read']


def dates(arguments):
    """Only normalize explicitly supplied dates. Never select a reporting period silently."""
    result=dict(arguments)
    for key in ('from','to','asOf'):
        if key not in result:continue
        v=result[key]
        if not isinstance(v,str):raise TallyError('Invalid report date.')
        try:
            if re.fullmatch(r'\d{4}-\d{2}-\d{2}',v):d=date.fromisoformat(v)
            elif re.fullmatch(r'\d{2}-\d{2}-\d{4}',v):
                day,month,year=map(int,v.split('-'));d=date(year,month,day)
            else:raise ValueError()
        except ValueError:raise TallyError('Report date invalid; YYYY-MM-DD date dein.') from None
        result[key]=d.strftime('%d-%m-%Y')
    if 'from' in result and 'to' in result:
        def ordered(v):return tuple(reversed(tuple(map(int,v.split('-')))))
        if ordered(result['from'])>ordered(result['to']):raise TallyError('Report start date must be before end date.')
    return result


def _parse_arg_date(raw) -> date | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', s):
            return date.fromisoformat(s)
        if re.fullmatch(r'\d{2}-\d{2}-\d{4}', s):
            day, month, year = map(int, s.split('-'))
            return date(year, month, day)
    except ValueError:
        return None
    return None


def _parse_tally_row_date(raw: str) -> date | None:
    """Parse TallyPrime voucher row dates (YYYYMMDD, ISO, DD-MM-YYYY, or D-Mon-YY/YYYY)."""
    s = (raw or '').strip()
    if not s:
        return None
    direct = _parse_arg_date(s)
    if direct is not None:
        return direct
    m_compact = re.fullmatch(r'(\d{4})(\d{2})(\d{2})', s)
    if m_compact:
        try:
            return date(int(m_compact.group(1)), int(m_compact.group(2)), int(m_compact.group(3)))
        except ValueError:
            return None
    m_text = re.fullmatch(r'(\d{1,2})[\s\-/]([A-Za-z]{3,9})[\s\-/](\d{2}|\d{4})', s)
    if m_text:
        m_num = _MONTH_NAMES.get(m_text.group(2).casefold())
        if m_num is not None:
            y_raw = int(m_text.group(3))
            y_num = (2000 + y_raw) if len(m_text.group(3)) == 2 else y_raw
            try:
                return date(y_num, m_num, int(m_text.group(1)))
            except ValueError:
                return None
    return None


def _indian_group(digits: str) -> str:
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    parts = []
    while len(head) > 2:
        parts.append(head[-2:])
        head = head[:-2]
    if head:
        parts.append(head)
    parts.reverse()
    return ','.join(parts) + ',' + tail


def _fmt_inr_indian(value, *, show_sign: str = 'drcr', min_decimals: int = 2, max_decimals: int | None = None) -> str:
    """Lossless pure-Decimal Indian INR formatter. Supports ONLY 'drcr' and 'abs' (CSV-safe)."""
    if show_sign not in ('drcr', 'abs'):
        raise ValueError("show_sign must be 'drcr' or 'abs'")
    if value is None or value == '':
        return ''
    if isinstance(value, bool):
        raise TallyError('Report amount invalid; review required.')
    if isinstance(value, Decimal):
        raw = format(value, 'f')
    elif isinstance(value, int):
        raw = str(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return ''
        m_paren = re.fullmatch(r'\(-\)\s*(\d+(?:\.\d+)?)', raw)
        if m_paren:
            raw = '-' + m_paren.group(1)
    else:
        raise TallyError('Report amount invalid; review required.')
    if len(raw) > 100 or not re.fullmatch(r'-?\d+(?:\.\d+)?', raw):
        raise TallyError('Report amount invalid; review required.')
    try:
        dec = Decimal(raw)
    except InvalidOperation:
        raise TallyError('Report amount invalid.') from None
    if not dec.is_finite():
        raise TallyError('Report amount invalid.')
    exp = dec.as_tuple().exponent
    raw_prec = -exp if isinstance(exp, int) and exp < 0 else 0
    precision = max(min_decimals, raw_prec)
    if max_decimals is not None:
        precision = max(min_decimals, min(precision, int(max_decimals)))
    abs_dec = dec.copy_abs()
    quant = Decimal(1).scaleb(-precision)
    abs_str = format(abs_dec.quantize(quant, rounding=ROUND_HALF_UP), f'.{precision}f') if precision > 0 else format(abs_dec.to_integral_value(rounding=ROUND_HALF_UP), 'f')
    if '.' in abs_str:
        int_part, frac_part = abs_str.split('.', 1)
        formatted = f'₹{_indian_group(int_part)}.{frac_part}'
    else:
        formatted = f'₹{_indian_group(abs_str)}'
    if show_sign == 'abs' or dec == 0:
        return formatted
    return f'{formatted} Dr' if dec < 0 else f'{formatted} Cr'


def _ci_get(row: dict, *keys: str):
    """Case-insensitive dict lookup handling Tally UPPERCASE and camelCase/snake_case MCP keys."""
    if not isinstance(row, dict):
        return None
    for k in keys:
        if k in row and row[k] is not None:
            return row[k]
    lower_map = {str(k).casefold(): v for k, v in row.items()}
    for k in keys:
        v = lower_map.get(k.casefold())
        if v is not None:
            return v
    return None


def text(value):
    return '' if value is None else str(value)


def _as_list(val):
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def _extract_period_month_year(label: str) -> tuple[int | None, int | None]:
    tokens = re.findall(r'[A-Za-z]+|\d{4}|\d{2}', label or '')
    month_num = None
    year_num = None
    for tok in tokens:
        low = tok.casefold()
        if month_num is None and low in _MONTH_NAMES:
            month_num = _MONTH_NAMES[low]
        elif year_num is None and re.fullmatch(r'\d{4}', tok):
            y = int(tok)
            if 1900 <= y <= 2200:
                year_num = y
    if year_num is None and month_num is not None:
        m2 = re.search(r'(?:^|[\s\-/])(\d{2})$', (label or '').strip())
        if m2:
            year_num = 2000 + int(m2.group(1))
    return month_num, year_num


def _resolve_period_bounds(arguments: dict | None) -> tuple[tuple[int, int], tuple[int, int]] | None:
    if not isinstance(arguments, dict):
        return None
    d_from = _parse_arg_date(arguments.get('from'))
    d_to = _parse_arg_date(arguments.get('to'))
    if d_from is None or d_to is None or d_from > d_to:
        return None
    return (d_from.year, d_from.month), (d_to.year, d_to.month)


def _disambiguate_and_filter_months(
    raw_rows: list[tuple[str, list[str]]],
    arguments: dict | None,
) -> tuple[list[list[str]], int, list[str]]:
    """Disambiguate months and exclude out-of-range months when BOTH from & to are supplied."""
    bounds = _resolve_period_bounds(arguments)
    if bounds is None:
        return [[p, *vals] for p, vals in raw_rows], 0, []
    start_ym, end_ym = bounds
    seen_months: dict[int, int] = {}
    out_rows: list[list[str]] = []
    omitted_blank = 0
    omitted_non_blank: list[str] = []

    raw_months = {_extract_period_month_year(p)[0] for p, _ in raw_rows}
    cursor_y, cursor_m = start_ym
    for idx, (period, vals) in enumerate(raw_rows):
        m_num, y_num = _extract_period_month_year(period)
        display_label = period
        ym: tuple[int, int] | None = None
        if m_num is not None:
            if y_num is not None:
                ym = (y_num, m_num)
                cursor_y, cursor_m = y_num, m_num
            else:
                if idx == 0 and m_num == start_ym[1]:
                    ym = (start_ym[0], m_num)
                    cursor_y, cursor_m = ym
                elif idx == 0 and start_ym[1] in raw_months:
                    anchor_y = start_ym[0] if m_num <= start_ym[1] else start_ym[0] - 1
                    ym = (anchor_y, m_num)
                    cursor_y, cursor_m = ym
                elif m_num == cursor_m:
                    ym = (cursor_y, cursor_m)
                else:
                    # Advance cursor forward up to 12 months to find matching month name.
                    test_y, test_m = cursor_y, cursor_m
                    matched = False
                    for _ in range(12):
                        test_m += 1
                        if test_m > 12:
                            test_m = 1
                            test_y += 1
                        if test_m == m_num:
                            ym = (test_y, test_m)
                            cursor_y, cursor_m = ym
                            matched = True
                            break
                    if not matched:
                        ym = None
                if ym is not None:
                    seen_months[m_num] = seen_months.get(m_num, 0) + 1
                    display_label = f"{period.strip()} {ym[0]}" if seen_months[m_num] > 1 else display_label
        is_blank = all(v == '' for v in vals)
        in_range = True if ym is None else (start_ym <= ym <= end_ym)
        if not in_range:
            if is_blank:
                omitted_blank += 1
            else:
                omitted_non_blank.append(display_label)
            continue
        out_rows.append([display_label, *vals])
    return out_rows, omitted_blank, omitted_non_blank


def _safe_dsp_sub(entry, group: str, key: str):
    if entry is None:
        return None
    if not isinstance(entry, dict):
        return None
    nested = entry.get(group)
    if nested is None or not isinstance(nested, dict):
        return None
    return nested.get(key)


def monthly_register_summary(envelope, tool='get_purchase_register', *, arguments=None):
    """Present the native monthly register, without inventing voucher details or totals."""
    periods = _as_list(envelope['DSPPERIOD'])
    info = _as_list(envelope['DSPACCINFO'])
    if len(periods) != len(info):
        raise TallyError('Register report columns do not match; review required.')
    raw_rows: list[tuple[str, list[str]]] = []
    for period, entry in zip(periods[:2000], info[:2000]):
        if not isinstance(period, str):
            raise TallyError('Register report shape invalid.')
        if entry is not None and not isinstance(entry, dict):
            raise TallyError('Register report shape invalid.')
        dr = _safe_dsp_sub(entry, 'DSPDRAMT', 'DSPDRAMTA')
        cr = _safe_dsp_sub(entry, 'DSPCRAMT', 'DSPCRAMTA')
        cl = _safe_dsp_sub(entry, 'DSPCLAMT', 'DSPCLAMTA')
        vals = [
            _fmt_inr_indian(dr, show_sign='abs'),
            _fmt_inr_indian(cr, show_sign='abs'),
            _fmt_inr_indian(cl, show_sign='drcr'),
        ]
        raw_rows.append((period, vals))
    rows, omitted_blank, omitted_non_blank = _disambiguate_and_filter_months(raw_rows, arguments)
    title = 'Purchase register — monthly summary' if tool == 'get_purchase_register' else f'{LABELS.get(tool, tool)} — monthly summary'
    note = (
        'Monthly summary for the selected date range; rows are months, not individual vouchers. '
        'Debit/credit amounts show magnitudes. Closing balance (Tally cumulative) is Tally’s running cumulative '
        'closing balance (not single-month net movement). Blank amounts were not supplied by Tally.'
    )
    if omitted_blank:
        note = f'{note} {omitted_blank} blank out-of-range months omitted.'
    if omitted_non_blank:
        note = f"{note} {len(omitted_non_blank)} non-empty out-of-range month(s) excluded from table ({', '.join(omitted_non_blank[:6])})."
    return {
        'title': title,
        'columns': ['Month', 'Debit amount', 'Credit amount', 'Closing balance (Tally cumulative)'],
        'rows': rows,
        'total_rows': len(rows) if (omitted_blank or omitted_non_blank) else len(periods),
        'truncated': len(periods) > 2000,
        'note': note,
    }


def _parse_outstanding_bills(envelope: dict, tool: str) -> dict:
    fixed = _as_list(envelope.get('BILLFIXED'))
    cl = _as_list(envelope.get('BILLCL'))
    if not fixed and not cl:
        return {
            'title': LABELS[tool],
            'columns': ['Bill date', 'Ref no.', 'Party', 'Pending amount', 'Due date', 'Overdue (days)'],
            'rows': [],
            'total_rows': 0,
            'truncated': False,
            'note': 'Tally reported no outstanding bills for the selected period/date.',
        }
    if len(fixed) != len(cl):
        raise TallyError('Outstanding bills columns do not match; review required.')
    due_list = _as_list(envelope.get('BILLDUE')) if 'BILLDUE' in envelope else None
    overdue_list = _as_list(envelope.get('BILLOVERDUE')) if 'BILLOVERDUE' in envelope else None
    if due_list is not None and len(due_list) != len(fixed):
        raise TallyError('Outstanding bills due date column mismatch; review required.')
    if overdue_list is not None and len(overdue_list) != len(fixed):
        raise TallyError('Outstanding bills overdue column mismatch; review required.')

    full_cols = ['Bill date', 'Ref no.', 'Party', 'Pending amount', 'Due date', 'Overdue (days)']
    full_rows: list[list[str]] = []
    for idx, (f_item, cl_val) in enumerate(zip(fixed[:2000], cl[:2000])):
        f_dict = f_item if isinstance(f_item, dict) else {}
        due_raw = due_list[idx] if due_list is not None else ''
        ov_raw = overdue_list[idx] if overdue_list is not None else ''
        ov_str = text(ov_raw).strip()
        if ov_str and not re.search(r'days?$', ov_str, re.I):
            unit = 'day' if ov_str in ('1', '+1', '-1') else 'days'
            ov_str = f'{ov_str} {unit}'
        full_rows.append([
            text(f_dict.get('BILLDATE', '')).strip(),
            text(f_dict.get('BILLREF', '')).strip(),
            text(f_dict.get('BILLPARTY', '')).strip(),
            _fmt_inr_indian(cl_val, show_sign='drcr'),
            text(due_raw).strip(),
            ov_str,
        ])
    keep_idx = [i for i in range(len(full_cols)) if i < 4 or any(r[i] != '' for r in full_rows)]
    cols = [full_cols[i] for i in keep_idx]
    rows = [[r[i] for i in keep_idx] for r in full_rows]
    return {
        'title': LABELS[tool],
        'columns': cols,
        'rows': rows,
        'total_rows': len(fixed),
        'truncated': len(fixed) > 2000,
        'note': 'Outstanding bills as reported by Tally (Dr = receivable/debit, Cr = payable/credit).',
    }


def _parse_flow_statement(envelope: dict, tool: str, *, arguments=None) -> dict:
    periods = _as_list(envelope['DSPPERIOD'])
    info = _as_list(envelope.get('DSPACCINFO'))
    if len(periods) != len(info):
        raise TallyError('Flow statement columns do not match; review required.')
    raw_rows: list[tuple[str, list[str]]] = []
    for period, entry in zip(periods[:2000], info[:2000]):
        p_label = text(period).strip()
        if entry is None:
            vals = ['', '', '']
        elif isinstance(entry, dict):
            dr = _safe_dsp_sub(entry, 'DSPDRAMT', 'DSPDRAMTA')
            cr = _safe_dsp_sub(entry, 'DSPCRAMT', 'DSPCRAMTA')
            cl = _safe_dsp_sub(entry, 'DSPCLAMT', 'DSPCLAMTA')
            vals = [
                _fmt_inr_indian(dr, show_sign='abs'),
                _fmt_inr_indian(cr, show_sign='abs'),
                _fmt_inr_indian(cl, show_sign='drcr'),
            ]
        else:
            vals = ['', '', _fmt_inr_indian(entry, show_sign='drcr')]
        raw_rows.append((p_label, vals))
    rows, omitted_blank, omitted_non_blank = _disambiguate_and_filter_months(raw_rows, arguments)
    note = 'Flow statement from Tally (blank entries were not supplied by Tally).'
    if omitted_blank:
        note = f'{note} {omitted_blank} blank out-of-range months omitted.'
    if omitted_non_blank:
        note = f"{note} {len(omitted_non_blank)} non-empty out-of-range month(s) excluded from table ({', '.join(omitted_non_blank[:6])})."
    return {
        'title': LABELS[tool],
        'columns': ['Month', 'Inflow (Dr)', 'Outflow (Cr)', 'Net flow (Dr/Cr)'],
        'rows': rows,
        'total_rows': len(rows) if (omitted_blank or omitted_non_blank) else len(periods),
        'truncated': len(periods) > 2000,
        'note': note,
    }


def _parse_ratio_analysis(envelope: dict, tool: str) -> dict:
    names = _as_list(envelope.get('RATIONAME'))
    values = _as_list(envelope.get('RATIOVALUE'))
    if len(names) != len(values):
        raise TallyError('Ratio analysis columns do not match; review required.')
    rows: list[list[str]] = []
    for r_name, r_val in zip(names[:2000], values[:2000]):
        label = text(r_name.get('DSPDISPNAME', r_name) if isinstance(r_name, dict) else r_name).strip()
        raw_v = text(r_val).strip()
        if not raw_v or re.fullmatch(r'(?:days|months|%|:)', raw_v, re.I):
            val_fmt = '— (no activity)'
        elif re.fullmatch(r'-?\d+(?:\.\d+)?', raw_v):
            val_fmt = _fmt_inr_indian(raw_v, show_sign='drcr')
        else:
            m_drcr = re.fullmatch(r'([0-9,]+(?:\.\d+)?)\s*(Dr|Cr)', raw_v, re.I)
            if m_drcr and not raw_v.startswith('₹'):
                num_clean = m_drcr.group(1).replace(',', '')
                try:
                    sign_val = f'-{num_clean}' if m_drcr.group(2).casefold() == 'dr' else num_clean
                    val_fmt = _fmt_inr_indian(sign_val, show_sign='drcr')
                except TallyError:
                    val_fmt = raw_v
            else:
                val_fmt = raw_v
        rows.append([label, val_fmt])
    return {
        'title': LABELS[tool],
        'columns': ['Ratio', 'Value'],
        'rows': rows,
        'total_rows': len(names),
        'truncated': len(names) > 2000,
        'note': 'Values reported directly by Tally Ratio Analysis.',
    }


def _parse_tax_liability(payload: dict, tool: str) -> dict:
    raw_rows = payload.get('rows') if isinstance(payload.get('rows'), list) else []
    rows: list[list[str]] = []
    for r in raw_rows[:2000]:
        if not isinstance(r, dict):
            continue
        cat_raw = text(r.get('category', '')).strip()
        cat_lbl = _TAX_CATEGORY_LABELS.get(cat_raw.casefold(), cat_raw)
        mm_raw = text(r.get('matchMethod', '')).strip()
        mm_lbl = _TAX_MATCH_LABELS.get(mm_raw.casefold(), mm_raw)
        bal_fmt = _fmt_inr_indian(r.get('closingBalance'), show_sign='drcr', max_decimals=2)
        rows.append([text(r.get('ledgerName', '')).strip(), cat_lbl, mm_lbl, bal_fmt])
    notes: list[str] = []
    if payload.get('note'):
        notes.append(str(payload['note']).strip())
    if payload.get('netTotal') is not None and payload.get('netTotal') != '':
        net_fmt = _fmt_inr_indian(payload['netTotal'], show_sign='drcr', max_decimals=2)
        notes.append(f'Tally net total: {net_fmt}.')
    return {
        'title': LABELS[tool],
        'columns': ['Ledger', 'Category', 'Match method', 'Closing balance'],
        'rows': rows,
        'total_rows': len(raw_rows),
        'truncated': len(raw_rows) > 2000,
        'note': ' '.join(notes) if notes else None,
    }


def _parse_trial_balance(envelope: dict, tool: str) -> dict:
    names = _as_list(envelope['DSPACCNAME'])
    info = _as_list(envelope['DSPACCINFO'])
    if len(names) != len(info):
        raise TallyError('Report columns do not match; review required.')
    has_dict_info = any(isinstance(a, dict) for a in info)
    rows: list[list[str]] = []
    if has_dict_info:
        for n, a in zip(names[:2000], info[:2000]):
            acct = text(n.get('DSPDISPNAME', n) if isinstance(n, dict) else n).strip()
            if isinstance(a, dict):
                dr_val = _safe_dsp_sub(a, 'DSPCLDRAMT', 'DSPCLDRAMTA')
                cr_val = _safe_dsp_sub(a, 'DSPCLCRAMT', 'DSPCLCRAMTA')
                rows.append([
                    acct,
                    _fmt_inr_indian(dr_val, show_sign='abs'),
                    _fmt_inr_indian(cr_val, show_sign='abs'),
                ])
            else:
                rows.append([acct, _fmt_inr_indian(a, show_sign='abs'), ''])
        cols = ['Account', 'Debit (Dr)', 'Credit (Cr)']
    else:
        for n, a in zip(names[:2000], info[:2000]):
            acct = text(n.get('DSPDISPNAME', n) if isinstance(n, dict) else n).strip()
            rows.append([acct, _fmt_inr_indian(a, show_sign='drcr')])
        cols = ['Account', 'Balance']
    return {
        'title': LABELS[tool],
        'columns': cols,
        'rows': rows,
        'total_rows': len(names),
        'truncated': len(names) > 2000,
        'note': None,
    }


def _parse_balance_sheet(envelope: dict, tool: str) -> dict:
    names = _as_list(envelope['BSNAME'])
    amounts = _as_list(envelope['BSAMT'])
    if len(names) != len(amounts):
        raise TallyError('Balance sheet columns do not match; review required.')
    rows: list[list[str]] = []
    for n, a in zip(names[:2000], amounts[:2000]):
        acct = text(n.get('DSPACCNAME', {}).get('DSPDISPNAME', '') if isinstance(n, dict) else n).strip()
        if isinstance(a, dict):
            if 'BSMAINAMT' in a and a['BSMAINAMT'] not in (None, ''):
                raw_amt = a['BSMAINAMT']
            else:
                raw_amt = a.get('BSSUBAMT')
        else:
            raw_amt = a
        rows.append([acct, _fmt_inr_indian(raw_amt, show_sign='drcr')])
    return {
        'title': LABELS[tool],
        'columns': ['Particulars', 'Amount (Dr/Cr)'],
        'rows': rows,
        'total_rows': len(names),
        'truncated': len(names) > 2000,
        'note': None,
    }


def _parse_profit_and_loss_native(envelope: dict, tool: str) -> dict:
    names = _as_list(envelope['PLNAME'])
    amounts = _as_list(envelope['PLAMT'])
    if len(names) != len(amounts):
        raise TallyError('Profit and loss columns do not match; review required.')
    rows: list[list[str]] = []
    for n, a in zip(names[:2000], amounts[:2000]):
        acct = text(n.get('DSPACCNAME', {}).get('DSPDISPNAME', '') if isinstance(n, dict) else n).strip()
        if isinstance(a, dict):
            raw_amt = None
            for k in ('PLMAINAMT', 'PLSUBAMT', 'BSMAINAMT', 'BSSUBAMT'):
                if k in a and a[k] not in (None, ''):
                    raw_amt = a[k]
                    break
        else:
            raw_amt = a
        rows.append([acct, _fmt_inr_indian(raw_amt, show_sign='drcr')])
    return {
        'title': LABELS[tool],
        'columns': ['Account', 'Amount (Dr/Cr)'],
        'rows': rows,
        'total_rows': len(names),
        'truncated': len(names) > 2000,
        'note': None,
    }


_PL_TRADING_GROUPS = frozenset({
    'sales accounts', 'purchase accounts', 'direct incomes', 'direct expenses', 'stock-in-hand',
})
_PL_INDIRECT_GROUPS = frozenset({'indirect incomes', 'indirect expenses'})


def _parse_decimal_opt(value) -> Decimal | None:
    if value is None or value == '' or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        m_paren = re.fullmatch(r'\(-\)\s*(\d+(?:\.\d+)?)', raw)
        if m_paren:
            raw = '-' + m_paren.group(1)
        if len(raw) > 100 or not re.fullmatch(r'-?\d+(?:\.\d+)?', raw):
            return None
        try:
            dec = Decimal(raw)
        except InvalidOperation:
            return None
        return dec if dec.is_finite() else None
    return None


def _parse_profit_and_loss_flat(payload: dict, tool: str) -> dict:
    raw_rows = payload['rows']
    rows: list[list[str]] = []
    parsed_entries: list[tuple[str, str, Decimal | None]] = []
    for r in raw_rows[:2000]:
        if not isinstance(r, dict):
            continue
        ledger_name = text(r.get('ledgerName', '')).strip()
        group_name = text(r.get('groupName', '')).strip()
        bal_dec = _parse_decimal_opt(r.get('closingBalance'))
        parsed_entries.append((ledger_name, group_name, bal_dec))
        rows.append([
            ledger_name,
            group_name,
            _fmt_inr_indian(r.get('closingBalance'), show_sign='drcr'),
        ])
    summary_rows: list[list[str]] = []
    has_stock_or_purchase = False
    if len(raw_rows) <= 2000 and parsed_entries:
        trading_rows = [
            b for l_name, g_name, b in parsed_entries
            if g_name.casefold() in _PL_TRADING_GROUPS or l_name.casefold() in ('opening stock', 'closing stock')
        ]
        indirect_rows = [b for _, g_name, b in parsed_entries if g_name.casefold() in _PL_INDIRECT_GROUPS]
        has_stock_rows = any(
            g_name.casefold() == 'stock-in-hand' or l_name.casefold() in ('opening stock', 'closing stock')
            for l_name, g_name, _ in parsed_entries
        )
        has_stock_or_purchase = has_stock_rows or any(
            g_name.casefold() == 'purchase accounts' for _, g_name, _ in parsed_entries
        )
        if len(rows) >= 2 and all(b is not None for _, _, b in parsed_entries):
            net_sum = sum((b for _, _, b in parsed_entries if b is not None), Decimal('0'))
            if trading_rows and (indirect_rows or has_stock_rows):
                trading_sum = sum((b for b in trading_rows if b is not None), Decimal('0'))
                summary_rows.append([
                    'Gross Profit / (Loss) — ledgers + stock',
                    'Trading Summary',
                    _fmt_inr_indian(trading_sum, show_sign='drcr'),
                ])
                summary_rows.append([
                    'Net Profit / (Loss) — ledgers + stock',
                    'P&L Summary',
                    _fmt_inr_indian(net_sum, show_sign='drcr'),
                ])
            elif trading_rows or indirect_rows:
                summary_rows.append([
                    'Net Profit / (Loss) — ledgers',
                    'P&L Summary',
                    _fmt_inr_indian(net_sum, show_sign='drcr'),
                ])
    note = payload.get('note') or 'Tally Trading A/c sign convention: Dr = debit/expense, Cr = credit/income (Closing Stock appears on credit side of Trading A/c).'
    if has_stock_or_purchase:
        rn_note = 'Unbilled Receipt Notes ("Purchase Bills to Come") appear in Trial Balance / Balance Sheet & Closing Stock, not as $IsRevenue ledgers here.'
        if rn_note not in note:
            note = f'{note} {rn_note}'.strip()
    out = {
        'title': LABELS[tool],
        'columns': ['Ledger', 'Group', 'Closing balance (Dr/Cr)'],
        'rows': rows,
        'total_rows': len(raw_rows),
        'truncated': len(raw_rows) > 2000,
        'note': note,
    }
    if summary_rows:
        out['summary_rows'] = summary_rows
    return out


def _fmt_tally_yyyymmdd(raw: str) -> str:
    s = (raw or '').strip()
    m = re.fullmatch(r'(\d{4})(\d{2})(\d{2})', s)
    if m:
        return f'{m.group(3)}-{m.group(2)}-{m.group(1)}'
    return s


def _parse_ledger_vouchers(raw_rows: list, tool: str) -> dict:
    full_cols = ['Date', 'Voucher type', 'Voucher no.', 'Particulars', 'Amount (Dr/Cr)', 'Narration', 'Ref GUID']
    full_rows: list[list[str]] = []
    net_dec = Decimal('0')
    all_parsed = True
    has_opening = False
    for r in raw_rows[:2000]:
        if not isinstance(r, dict):
            continue
        vtype = text(_ci_get(r, 'voucher_type', 'vouchertypename') or '').strip()
        if vtype.casefold() == 'opening':
            has_opening = True
        amt_raw = _ci_get(r, 'amount')
        amt_dec = _parse_decimal_opt(amt_raw)
        if amt_dec is None:
            all_parsed = False
        else:
            net_dec += amt_dec
        particulars = text(_ci_get(r, 'alternate_ledger', 'party_ledger', 'particulars') or '').strip()
        full_rows.append([
            _fmt_tally_yyyymmdd(text(_ci_get(r, 'date') or '')),
            vtype,
            text(_ci_get(r, 'voucher_number', 'vouchernumber') or '').strip(),
            particulars,
            _fmt_inr_indian(amt_raw, show_sign='drcr', max_decimals=2),
            text(_ci_get(r, 'narration') or '').strip(),
            text(_ci_get(r, 'guid') or '').strip(),
        ])
    keep_idx = [i for i in range(len(full_cols)) if any(r[i] != '' for r in full_rows)] or [0]
    summary_rows: list[list[str]] = []
    note: str | None = None
    if full_rows and len(raw_rows) <= 2000 and all_parsed:
        label = 'Closing Balance' if has_opening else 'Net Period Movement'
        bal_fmt = _fmt_inr_indian(net_dec, show_sign='drcr', max_decimals=2)
        summary_full = [''] * len(full_cols)
        label_idx = 3 if 3 in keep_idx else (next((i for i in keep_idx if i != 4), keep_idx[0]))
        summary_full[label_idx] = label
        if 4 in keep_idx:
            summary_full[4] = bal_fmt
        summary_rows.append([summary_full[i] for i in keep_idx])
        suffix = '' if has_opening else ' (excluding any opening balance not returned by Tally)'
        note = f'{label}: {bal_fmt}.{suffix}'
    out = {
        'title': LABELS[tool],
        'columns': [full_cols[i] for i in keep_idx],
        'rows': [[r[i] for i in keep_idx] for r in full_rows],
        'total_rows': len(raw_rows),
        'truncated': len(raw_rows) > 2000,
        'note': note,
    }
    if summary_rows:
        out['summary_rows'] = summary_rows
    return out


def _parse_day_book(raw_rows: list, tool: str, *, arguments: dict | None = None) -> dict:
    full_cols = ['Date', 'Voucher type', 'Voucher no.', 'Reference', 'Party', 'Amount', 'Narration']
    optional_idx = {2, 3, 6}
    d_from = _parse_arg_date(arguments.get('from')) if isinstance(arguments, dict) else None
    d_to = _parse_arg_date(arguments.get('to')) if isinstance(arguments, dict) else None
    enforce_cutoff = d_from is not None or d_to is not None
    excluded_out_of_range = 0
    latest_excluded: date | None = None
    in_range_rows: list[dict] = []
    for r in raw_rows:
        if not isinstance(r, dict):
            continue
        if enforce_cutoff:
            row_d = _parse_tally_row_date(text(_ci_get(r, 'date') or ''))
            if row_d is not None and ((d_from is not None and row_d < d_from) or (d_to is not None and row_d > d_to)):
                excluded_out_of_range += 1
                if latest_excluded is None or row_d > latest_excluded:
                    latest_excluded = row_d
                continue
        in_range_rows.append(r)
    full_rows: list[list[str]] = []
    for r in in_range_rows[:2000]:
        amt_raw = _ci_get(r, 'amount')
        amt_fmt = _fmt_inr_indian(amt_raw, show_sign='abs', max_decimals=2) if amt_raw not in (None, '') else ''
        full_rows.append([
            _fmt_tally_yyyymmdd(text(_ci_get(r, 'date') or '')),
            text(_ci_get(r, 'voucher_type', 'vouchertypename') or '').strip(),
            text(_ci_get(r, 'voucher_number', 'vouchernumber') or '').strip(),
            text(_ci_get(r, 'reference', 'reference_no') or '').strip(),
            text(_ci_get(r, 'party_ledger', 'party_name', 'partyledgername') or '').strip(),
            amt_fmt,
            text(_ci_get(r, 'narration') or '').strip(),
        ])
    range_label = f"{arguments.get('from', '')} to {arguments.get('to', '')}" if isinstance(arguments, dict) else ''
    if not full_rows:
        if excluded_out_of_range > 0:
            latest_note = f"; latest voucher date in Tally reply: {latest_excluded.strftime('%d-%m-%Y')}" if latest_excluded else ''
            return _empty_report(
                tool,
                note=f"No vouchers found in {range_label} ({excluded_out_of_range} out-of-range Tally voucher(s) excluded{latest_note}).",
            )
        return _empty_report(tool, note='Tally reported no vouchers for the selected period.')
    keep_idx = [i for i in range(len(full_cols)) if i not in optional_idx or any(r[i] != '' for r in full_rows)]
    note = (
        f"{excluded_out_of_range} out-of-range Tally voucher(s) outside {range_label} excluded."
        if excluded_out_of_range > 0
        else None
    )
    return {
        'title': LABELS[tool],
        'columns': [full_cols[i] for i in keep_idx],
        'rows': [[r[i] for i in keep_idx] for r in full_rows],
        'total_rows': len(in_range_rows),
        'truncated': len(in_range_rows) > 2000,
        'note': note,
    }


def _empty_report(tool: str, note: str | None = None) -> dict:
    return {
        'title': LABELS.get(tool, tool),
        'columns': [],
        'rows': [],
        'total_rows': 0,
        'truncated': False,
        'note': note or 'Tally reported no records for the selected period/date.',
    }


def display(result, tool, *, arguments=None):
    """Lossless bounded source view. Parallel report arrays are paired only when lengths agree."""
    if not isinstance(result, dict) or result.get('isError'):
        raise TallyError('MCP report failed.')
    blocks = result.get('content')
    if not isinstance(blocks, list) or not blocks or any(b.get('type') != 'text' for b in blocks):
        raise TallyError('Invalid report result.')
    if sum(len(b.get('text', '')) for b in blocks) > 1_500_000:
        raise TallyError('Report too large.')
    try:
        payload = json.loads('\n'.join(b['text'] for b in blocks), parse_float=str, parse_int=str)
    except (ValueError, KeyError, TypeError):
        raise TallyError('Report is not structured data.') from None

    def errors(v):
        if isinstance(v, dict):
            if any(k.upper() in ('LINEERROR', 'ERROR', 'ERRORMSG', 'TALLYREQUESTERROR') and val for k, val in v.items()):
                return True
            return any(errors(x) for x in v.values())
        return isinstance(v, list) and any(errors(x) for x in v)

    if errors(payload):
        raise TallyError('Tally rejected this report.')

    # Empty-envelope guard: clean.ts maps empty XML tags to null -> {"ENVELOPE": null}.
    if payload in (None, {}, []):
        return _empty_report(tool)
    if isinstance(payload, dict) and 'ENVELOPE' in payload and payload['ENVELOPE'] in (None, {}, '', []):
        return _empty_report(tool)
    if isinstance(payload, dict) and 'DATA' in payload and len(payload) == 1 and payload['DATA'] in (None, {}, '', []):
        return _empty_report(tool)

    envelope = payload.get('ENVELOPE', payload) if isinstance(payload, dict) else {}

    if tool in _REGISTER_TOOLS and isinstance(envelope, dict) and 'DSPPERIOD' in envelope:
        if 'DSPACCINFO' not in envelope:
            raise TallyError('Register report amount columns missing.')
        return monthly_register_summary(envelope, tool, arguments=arguments)

    if tool == 'get_receipts_and_payments' and isinstance(envelope, dict):
        if 'DSPPERIOD' in envelope and 'DSPACCINFO' in envelope:
            return monthly_register_summary(envelope, tool, arguments=arguments)
        if 'DSPACCNAME' in envelope and 'DSPACCINFO' in envelope:
            return _parse_trial_balance(envelope, tool)

    if tool in ('get_bills_payable', 'get_bills_receivable') and isinstance(envelope, dict):
        if 'BILLFIXED' in envelope or 'BILLCL' in envelope:
            return _parse_outstanding_bills(envelope, tool)

    if tool in ('get_cash_flow', 'get_funds_flow') and isinstance(envelope, dict) and 'DSPPERIOD' in envelope:
        return _parse_flow_statement(envelope, tool, arguments=arguments)

    if tool == 'get_ratio_analysis' and isinstance(envelope, dict) and 'RATIONAME' in envelope and 'RATIOVALUE' in envelope:
        return _parse_ratio_analysis(envelope, tool)

    if tool in ('get_gst_liability_summary', 'get_vat_liability_summary') and isinstance(payload, dict) and isinstance(payload.get('rows'), list):
        return _parse_tax_liability(payload, tool)

    if tool == 'get_trial_balance' and isinstance(envelope, dict) and 'DSPACCNAME' in envelope and 'DSPACCINFO' in envelope:
        return _parse_trial_balance(envelope, tool)

    if tool == 'get_balance_sheet' and isinstance(envelope, dict) and 'BSNAME' in envelope and 'BSAMT' in envelope:
        return _parse_balance_sheet(envelope, tool)

    if tool == 'get_profit_and_loss':
        if isinstance(payload, dict) and isinstance(payload.get('rows'), list) and (
            not payload['rows'] or any(isinstance(r, dict) and ('ledgerName' in r or 'closingBalance' in r) for r in payload['rows'])
        ):
            return _parse_profit_and_loss_flat(payload, tool)
        if isinstance(envelope, dict) and 'PLNAME' in envelope and 'PLAMT' in envelope:
            return _parse_profit_and_loss_native(envelope, tool)

    if tool == 'get_ledger_vouchers' and isinstance(payload, dict) and isinstance(payload.get('DATA'), dict) and 'ROW' in payload['DATA']:
        lv_raw = _as_list(payload['DATA']['ROW'])
        return _parse_ledger_vouchers(lv_raw, tool)

    if tool == 'get_vouchers':
        if isinstance(payload, list):
            return _parse_day_book(payload, tool, arguments=arguments)
        if isinstance(payload, dict) and isinstance(payload.get('rows'), list):
            return _parse_day_book(payload['rows'], tool, arguments=arguments)
        if isinstance(payload, dict) and isinstance(payload.get('DATA'), dict) and 'ROW' in payload['DATA']:
            return _parse_day_book(_as_list(payload['DATA']['ROW']), tool, arguments=arguments)

    rows = None
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict) and isinstance(payload.get('rows'), list):
        rows = payload['rows']
    elif isinstance(payload, dict) and isinstance(payload.get('DATA'), dict) and 'ROW' in payload['DATA']:
        val = payload['DATA']['ROW']
        rows = val if isinstance(val, list) else [val] if val else []
    elif isinstance(envelope, dict) and 'PLNAME' in envelope and 'PLAMT' in envelope:
        return _parse_profit_and_loss_native(envelope, tool)
    elif isinstance(envelope, dict) and 'BSNAME' in envelope and 'BSAMT' in envelope:
        return _parse_balance_sheet(envelope, tool)
    elif isinstance(envelope, dict) and 'DSPACCNAME' in envelope and 'DSPACCINFO' in envelope:
        return _parse_trial_balance(envelope, tool)

    if rows is None:
        rows = [payload] if payload else []

    flattened = []
    def flatten(v, prefix='', depth=0):
        if depth > 12:
            raise TallyError('Report nesting exceeds limit.')
        if isinstance(v, dict):
            output = {}
            for k, x in v.items():
                output.update(flatten(x, f'{prefix} / {k}' if prefix else k, depth + 1))
            return output
        if isinstance(v, list):
            return {prefix: json.dumps(v, ensure_ascii=False)}
        return {prefix or 'Value': text(v)}

    for row in rows[:2000]:
        flattened.append(flatten(row))
    columns = list(dict.fromkeys(k for row in flattened for k in row))
    if len(columns) > 100:
        raise TallyError('Report shape too wide; use a narrower period.')
    if flattened:
        non_empty = [c for c in columns if any(str(row.get(c, '')).strip() != '' for row in flattened)]
        columns = non_empty or columns[:1]
    note = payload.get('note') if isinstance(payload, dict) else None
    out_rows = [[row.get(c, '') for c in columns] for row in flattened]
    if tool == 'get_stock_summary' and columns and out_rows:
        val_indices = [
            i for i, c in enumerate(columns)
            if c.upper().replace(' ', '') in ('CLOSINGVALUE', 'OPENINGVALUE')
            or 'CLOSINGVALUE' in c.upper()
            or 'OPENINGVALUE' in c.upper()
        ]
        normalized_negative = False
        for r in out_rows:
            for idx in val_indices:
                raw = str(r[idx] or '').strip()
                if re.fullmatch(r'-?\d+(?:\.\d+)?', raw):
                    try:
                        dec = Decimal(raw)
                    except InvalidOperation:
                        continue
                    if dec < 0:
                        normalized_negative = True
                        dec = dec.copy_abs()
                    r[idx] = _fmt_inr_indian(dec, show_sign='abs', min_decimals=0 if dec == dec.to_integral_value() else 2)
        if normalized_negative:
            mag_note = 'Stock closing/opening values are displayed in INR (positive asset magnitude).'
            note = f'{note} {mag_note}'.strip() if note else mag_note
    return {
        'title': LABELS[tool],
        'columns': columns,
        'rows': out_rows,
        'total_rows': len(rows),
        'truncated': len(rows) > 2000,
        'note': note,
    }
