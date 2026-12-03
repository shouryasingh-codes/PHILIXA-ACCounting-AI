"""Pure routing contracts/fast paths. No domain execution or permissions here."""
import calendar
import re
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.services.purchase_message import Mention, MessageFields, grounded

VERSION = 'intent-router-v3.9'


class ReportDate(BaseModel):
    model_config=ConfigDict(extra='forbid')
    field: Literal['from_date','to_date','as_of']
    value: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')
    quote: str = Field(min_length=1,max_length=100)


class RouteDecision(BaseModel):
    model_config=ConfigDict(extra='forbid')
    intent: Literal['help','greeting','smalltalk','stock_read','report_read','existing_read','purchase','bill_processing','master_creation','document_question',
                    'task_reply','correction','unsupported','clarification','compound','supplier_read','purchase_history_read']
    relation: Literal['standalone','continue_current','switch_topic','unclear']
    handler: Literal['direct_reply','domain_read','domain_continuation','domain_document','agent','clarify']
    reported_context_relation: Literal['standalone','continue_current','switch_topic','unclear'] | None = None
    target_task_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    target_draft_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    master_targets: list[Literal['supplier','items']] = Field(default_factory=list,max_length=2)
    restrictions: list[Literal['no_master_creation','no_posting','no_draft_mutation']] = Field(default_factory=list,max_length=3)
    document_fields: list[Literal['party_name','invoice_number','entry_date','invoice_total','lines','expected_taxes']] = Field(default_factory=list,max_length=6)
    item_name: str | None = Field(default=None,max_length=200)
    party_name: str | None = Field(default=None,max_length=200)
    report: Literal['get_purchase_register','get_sales_register','get_bills_receivable',
                    'get_bills_payable','get_receipts_and_payments','get_cash_flow'] | None = None
    detail_level: Literal['summary','item_wise'] | None = None
    explicit_fields: list[Mention] = Field(default_factory=list,max_length=100)
    report_dates: list[ReportDate] = Field(default_factory=list,max_length=3)
    clarification: str | None = Field(default=None,max_length=250)
    conversational_reply: str | None = Field(default=None, min_length=1, max_length=600)
    reason: str = Field(max_length=100)

    @model_validator(mode='after')
    def valid_route(self):
        self.master_targets = list(dict.fromkeys(self.master_targets))
        self.restrictions = list(dict.fromkeys(self.restrictions))
        if self.conversational_reply is not None:
            if self.intent not in ('greeting','smalltalk','help','unsupported') or not self.conversational_reply.strip():
                raise ValueError('Unexpected conversational reply')
        if self.intent in ('smalltalk','help') and not self.conversational_reply:
            raise ValueError('Conversational reply required')
        legal={'help':{'direct_reply'},'greeting':{'direct_reply'},'smalltalk':{'direct_reply'},
               'stock_read':{'domain_read','clarify'},'report_read':{'domain_read','clarify'},
               'supplier_read':{'domain_read','clarify'},'purchase_history_read':{'domain_read','clarify'},
               'existing_read':{'domain_read'},
               'purchase':{'agent','clarify'},'bill_processing':{'agent','domain_continuation','clarify'},
               'master_creation':{'domain_continuation','clarify'},
               'document_question':{'domain_document','clarify'},
               'task_reply':{'domain_continuation','clarify'},'correction':{'domain_continuation','clarify'},
               'unsupported':{'clarify'},'clarification':{'clarify'},'compound':{'agent','clarify'}}
        if self.handler not in legal[self.intent]:raise ValueError('Illegal route combination')
        if self.master_targets and self.intent!='master_creation':raise ValueError('Unexpected master targets')
        if 'no_master_creation' in self.restrictions and self.intent=='master_creation':
            raise ValueError('Master creation prohibited by restriction')
        if 'no_draft_mutation' in self.restrictions and self.intent in ('purchase','bill_processing','master_creation','correction'):
            raise ValueError('Draft mutation prohibited by restriction')
        if self.item_name and self.intent not in ('stock_read','supplier_read','purchase_history_read'):raise ValueError('Unexpected item name')
        if self.party_name and self.intent not in ('supplier_read','purchase_history_read'):raise ValueError('Unexpected party name')
        if self.detail_level and self.intent!='report_read':raise ValueError('Unexpected detail level')
        if self.target_draft_id and self.handler!='domain_document' and not (self.intent in ('bill_processing','master_creation') and self.handler=='domain_continuation'):raise ValueError('Unexpected document target')
        if self.document_fields and self.intent!='document_question':raise ValueError('Unexpected document fields')
        if self.handler=='domain_document' and not self.document_fields:raise ValueError('Document fields required')
        continuation=self.handler=='domain_continuation'
        if continuation != (self.relation=='continue_current'):
            raise ValueError('Continuation relation mismatch')
        if continuation and not self.target_task_id:raise ValueError('Missing continuation task')
        if not continuation and self.target_task_id:raise ValueError('Unexpected task target')
        if self.handler=='domain_read' and self.intent=='report_read' and not self.report:
            raise ValueError('Missing report')
        if self.explicit_fields and self.intent not in ('purchase','correction','task_reply'):
            raise ValueError('Unexpected accounting fields')
        if self.report_dates and self.intent not in ('report_read','purchase_history_read'):raise ValueError('Unexpected report dates')
        if len({d.field for d in self.report_dates})!=len(self.report_dates):raise ValueError('Duplicate report date')
        return self


_MONTH_MAP = {
    'january': 1, 'jan': 1, 'february': 2, 'feb': 2, 'march': 3, 'mar': 3,
    'april': 4, 'apr': 4, 'may': 5, 'june': 6, 'jun': 6, 'july': 7, 'jul': 7,
    'august': 8, 'aug': 8, 'september': 9, 'sep': 9, 'sept': 9,
    'october': 10, 'oct': 10, 'november': 11, 'nov': 11, 'december': 12, 'dec': 12,
}


def validate_report_dates(message, report_dates, *, today=None):
    ref_today = today if isinstance(today, date) else (
        date.fromisoformat(today) if isinstance(today, str) and today else datetime.now(ZoneInfo('Asia/Kolkata')).date()
    )
    dates = {}
    for item in report_dates:
        quote = (item.quote or '').strip()
        if not quote or quote.casefold() not in message.casefold():
            raise ValueError('Message evidence missing.')
        try:
            val = date.fromisoformat(item.value)
        except ValueError:
            raise ValueError('Date evidence mismatch.') from None
        ql = re.sub(r'\s+', ' ', quote.casefold()).strip('.,?! ')
        ql = re.sub(r'^(?:aur|and|or|for|of|from|since|to|ab|abhi|fir|phir|bhi)\s+', '', ql)
        ql = re.sub(r'\s+(?:ka|ke|ki|me|mein|mai|tak)$', '', ql)
        matched = False
        if ql in {'aaj', 'today', 'आज'}:
            if val != ref_today:
                raise ValueError('Date evidence mismatch.')
            matched = True
        elif ql in {'kal', 'yesterday', 'बीता कल', 'कल'}:
            if val != ref_today - timedelta(days=1):
                raise ValueError('Date evidence mismatch.')
            matched = True
        elif ql in {'is mahine', 'iss mahine', 'is mahina', 'iss mahina', 'this month', 'current month', 'इस महीने', 'इस माह'}:
            m_start = ref_today.replace(day=1)
            m_end = ref_today.replace(day=calendar.monthrange(ref_today.year, ref_today.month)[1])
            expected = {m_start} if item.field == 'from_date' else {ref_today, m_end}
            if val not in expected:
                raise ValueError('Date evidence mismatch.')
            matched = True
        elif ql in {'pichhle mahine', 'pichle mahine', 'pichhla mahina', 'pichla mahina', 'last month', 'previous month', 'पिछले महीने', 'पिछले माह'}:
            prev_end = ref_today.replace(day=1) - timedelta(days=1)
            prev_start = prev_end.replace(day=1)
            expected = prev_start if item.field == 'from_date' else prev_end
            if val != expected:
                raise ValueError('Date evidence mismatch.')
            matched = True
        elif ql in {'is hafte', 'iss hafte', 'is hafta', 'iss hafta', 'this week', 'current week', 'इस हफ्ते', 'इस सप्ताह'}:
            w_start = ref_today - timedelta(days=ref_today.weekday())
            expected = {w_start} if item.field == 'from_date' else {ref_today, w_start + timedelta(days=6)}
            if val not in expected:
                raise ValueError('Date evidence mismatch.')
            matched = True
        elif ql in {'pichhle hafte', 'pichle hafte', 'pichhla hafta', 'pichla hafta', 'last week', 'previous week', 'पिछले हफ्ते', 'पिछले सप्ताह'}:
            prev_w_end = ref_today - timedelta(days=ref_today.weekday() + 1)
            prev_w_start = prev_w_end - timedelta(days=6)
            expected = prev_w_start if item.field == 'from_date' else prev_w_end
            if val != expected:
                raise ValueError('Date evidence mismatch.')
            matched = True
        elif ql in {'is saal', 'iss saal', 'this year', 'current year', 'इस साल'}:
            y_start = date(ref_today.year, 1, 1)
            expected = {y_start} if item.field == 'from_date' else {ref_today, date(ref_today.year, 12, 31)}
            if val not in expected:
                raise ValueError('Date evidence mismatch.')
            matched = True
        elif ql in {'pichhle saal', 'pichle saal', 'pichhla saal', 'pichla saal', 'last year', 'previous year', 'पिछले साल'}:
            expected = date(ref_today.year - 1, 1, 1) if item.field == 'from_date' else date(ref_today.year - 1, 12, 31)
            if val != expected:
                raise ValueError('Date evidence mismatch.')
            matched = True
        elif ql in {'is fy', 'iss fy', 'this fy', 'current fy', 'this financial year', 'current financial year'}:
            fy_year = ref_today.year if ref_today.month >= 4 else ref_today.year - 1
            fy_start = date(fy_year, 4, 1)
            fy_end = date(fy_year + 1, 3, 31)
            expected = {fy_start} if item.field == 'from_date' else {ref_today, fy_end}
            if val not in expected:
                raise ValueError('Date evidence mismatch.')
            matched = True
        else:
            days_match = re.fullmatch(r'(?:last|past|pichhle|pichle|पिछले)\s+(\d{1,3})\s*(?:days?|din|दिन)', ql)
            month_match = re.fullmatch(r'([a-z]+)(?:\s+(\d{4}))?', ql)
            if days_match:
                n = int(days_match.group(1))
                if not 1 <= n <= 180:
                    raise ValueError('Date evidence mismatch.')
                if item.field == 'from_date':
                    if val not in {ref_today - timedelta(days=n), ref_today - timedelta(days=max(0, n - 1))}:
                        raise ValueError('Date evidence mismatch.')
                elif val != ref_today:
                    raise ValueError('Date evidence mismatch.')
                matched = True
            elif month_match and month_match.group(1) in _MONTH_MAP:
                m_num = _MONTH_MAP[month_match.group(1)]
                y = int(month_match.group(2)) if month_match.group(2) else (ref_today.year if m_num <= ref_today.month else ref_today.year - 1)
                m_start = date(y, m_num, 1)
                m_end = date(y, m_num, calendar.monthrange(y, m_num)[1])
                expected = {m_start} if item.field == 'from_date' else ({m_end, ref_today} if (y == ref_today.year and m_num == ref_today.month) else {m_end})
                if val not in expected:
                    raise ValueError('Date evidence mismatch.')
                matched = True
        if not matched:
            grounded(message, MessageFields(updates=[Mention(path='entry_date', value=item.value, quote=item.quote)], unsupported_reason=None))
        dates[item.field] = item.value
    if dates.get('from_date', '') > dates.get('to_date', '9999'):
        raise ValueError('Invalid report range')
    return dates


def validate_evidence(decision, message, context):
    if decision.handler=='domain_document' or (decision.intent in ('bill_processing','master_creation') and decision.target_draft_id):
        candidates=[d for source in context.get('attachment_index',[]) for d in source.get('drafts',[])]
        if context.get('draft_id'):candidates.append({'id':context['draft_id']})
        if decision.target_draft_id and decision.target_draft_id not in {d['id'] for d in candidates}:
            raise ValueError('Unlisted document draft')
    if decision.target_task_id and decision.target_task_id != context.get('task_id'):
        raise ValueError('Unlisted task target')
    if decision.handler=='domain_continuation' and not context.get('can_continue'):
        raise ValueError('Current task cannot accept answers')
    if decision.intent=='correction' and not context.get('draft_id'):
        raise ValueError('Correction needs current draft')
    last_read = context.get('last_read') or {}
    if decision.item_name and decision.item_name!='*':
        in_msg = decision.item_name.casefold() in message.casefold()
        in_ctx = (last_read.get('item_name') or '').casefold() == decision.item_name.casefold()
        if not (in_msg or in_ctx):
            raise ValueError('Item query lacks message evidence')
    if decision.party_name:
        in_msg = decision.party_name.casefold() in message.casefold()
        in_ctx = (last_read.get('party_name') or '').casefold() == decision.party_name.casefold()
        if not (in_msg or in_ctx):
            raise ValueError('Supplier query lacks message evidence')
    if decision.explicit_fields:
        grounded(message,MessageFields(updates=decision.explicit_fields,unsupported_reason=None))
    dates = validate_report_dates(message, decision.report_dates, today=context.get('today_date'))
    if decision.intent in ('report_read','purchase_history_read') and decision.handler=='domain_read':
        temporal=re.search(r'\b(?:today|yesterday|month|year|week|between|since|quarter|aaj|kal|mahine|mahina|hafte|hafta|saal|pichhle|pichle|pichhla|pichla|iss?\s+(?:mahin[ae]|haft[ae]|saal|fy)|(?:this|last|current|previous)\s+(?:month|week|year|fy|quarter)|january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b|\b(?:last|past|pichhle|pichle)\s+\d{1,3}\s*(?:days?|din)\b|\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}|आज|कल|महीन|माह|सप्ताह|हफ्त|साल|दिन|पिछल',message,re.I)
        if temporal and not dates:raise ValueError('Requested report period unresolved')
    return decision


def normalize_command(text: str) -> str:
    """Normalize informal Hinglish, phonetic typos, attached postpositions/particles and repeated characters."""
    t = text.lower().strip()
    t = re.sub(r'[\?!.,।/\\_~@#\$%\^&\*\(\)\[\]\{\}]+', ' ', t)
    t = re.sub(r'(.)\1{2,}', r'\1', t)
    t = re.sub(r'([^elos\s])\1+', r'\1', t)
    t = re.sub(r'\b([a-z]{2,})(ki|ka|ke|ko|se|mai|mein|mey|pe|par)\b', r'\1 \2', t)
    t = re.sub(r'\b(daal|dal|chadha|chada|charha|bana|kar|kr|punch|post|maar|mar)(de|do|krde|krdo|dena|karo|kro)\b', r'\1 \2', t)
    t = re.sub(r'\b(bil|invoic|invoce)\b', 'bill', t)
    t = re.sub(r'\b(enery|entri|antri|entree)\b', 'entry', t)
    t = re.sub(r'\b(taly|talley|talli|tali)\b', 'tally', t)
    t = re.sub(r'\b(mai|mein|mey)\b', 'me', t)
    t = re.sub(r'\b(kro|karo)\b', 'kar do', t)
    t = re.sub(r'\b(krde|karde)\b', 'kar de', t)
    t = re.sub(r'\b(chada|charha)\b', 'chadha', t)
    t = re.sub(r'\bdal\b', 'daal', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def is_bill_entry_intent(message: str) -> bool:
    """Retained strictly for attachment upload intake in chat_attachments.py; never used in fast_route()."""
    norm = normalize_command(message)
    if re.search(r'\b(?:what|kya|kiya|kitna|kitne|kaun|kaunsa|who|batao?|dikhao?|show|check|help|sukriya|thanks?|bye)\b', norm):
        return False
    if re.search(r'\b(?:aur|and|or)\b', norm):
        return False
    if re.search(r'\bprepare\b', norm):
        return False
    if re.search(r'\b(?:bina\s+puch\w*|without\s+ask\w*|saare|sare|sabhi|all\s+pending|pending\s+bills?|auto(?:matic|matically)?|khud\s+(?:hi|se))\b', norm):
        return False
    if re.search(r'\d+\s*(?:bags?|pcs?|nos?|kg|ton|box|boxes|rate|\/)', norm) or re.search(r'\brate\s*\d+', norm):
        return False
    has_entry_action = bool(re.search(r'\b(?:entry|enter|record|chadha(?:do|de|na)?|daal(?:do|de|na)?|punch(?:ing)?|post(?:ing)?|process(?:ing)?|maar(?:do|de|o)?|mar(?:do|de|o)?)\b', norm))
    has_make_voucher = bool(re.search(r'\b(?:bana(?:do|de|na|o)?)\b', norm) and re.search(r'\b(?:bill|voucher|entry)\b', norm))
    if not (has_entry_action or has_make_voucher):
        return False
    has_tally = bool(re.search(r'\btally\b', norm))
    has_bill = bool(re.search(r'\b(?:bill|invoice|voucher|parcha|challan|document|file|pdf)\b', norm))
    has_ref = bool(re.search(r'\b(?:is|isi|ye|yeh|yo|yahi|same|current|saved|uploaded|attached)\b', norm))
    has_verb = bool(re.search(r'\b(?:kar|kr|karo|kro|karna|krna|de|do|dena|kariye|kijiye|maar|maaro|mar|maro)\b', norm))
    return has_tally or has_bill or has_ref or (has_entry_action and has_verb)


def fast_route(message,context,*,selection=False,refresh=False):
    if selection or refresh:
        if not context.get('task_id') or not context.get('can_continue'):return None
        return RouteDecision(intent='task_reply',relation='continue_current',handler='domain_continuation',
                             target_task_id=context['task_id'],reason='typed_control')
    text=message.strip().casefold().rstrip('?!.।').strip()
    if text in {'hi','hii','hello','hey','hyy','namaste','नमस्ते'}:
        return RouteDecision(intent='greeting',relation='switch_topic' if context.get('task_id') else 'standalone',handler='direct_reply',reason='greeting')
    # Free-form supplier/history/purchase meaning belongs to the semantic
    # classifier. A supplier word alone cannot select a supplier-list operation.
    if re.fullmatch(r'(?:stock\s+(?:kitn[ae]\s+hai|batao?|dikhao)|(?:saare|sare|saara|sara|all)\s+(?:items?\s+ka\s+)?stock\s+(?:batao?|dikhao)|(?:show|check)\s+(?:all\s+)?(?:stock|inventory)|सभी सामान का स्टॉक बताओ)',text):
        return RouteDecision(intent='stock_read',relation='switch_topic' if context.get('task_id') else 'standalone',
                             handler='domain_read',item_name='*',reason='clear_stock_read')
    if context.get('can_continue') and context.get('focused'):
        choices=context.get('choices',[])
        matches=[v for v in choices if text==v.casefold()]
        if len(matches)==1:
            return RouteDecision(intent='task_reply',relation='continue_current',handler='domain_continuation',
                                 target_task_id=context['task_id'],reason='exact_current_offer')
        pending=re.fullmatch(r'(\d{1,2}):(rate|quantity)',context.get('pending_field') or '')
        if pending and context.get('draft_id') and re.fullmatch(r'\d+(?:\.\d+)?',text):
            return RouteDecision(intent='task_reply',relation='continue_current',handler='domain_continuation',
                target_task_id=context['task_id'],reason='typed_numeric_answer',explicit_fields=[Mention(
                    path=f'lines.{pending[1]}.{pending[2]}',value=text,quote=message.strip())])
        if context.get('draft_id'):
            from app.services.purchase_situation import extract as situation_facts
            if text in {'pata nahi','pata nhi','nahi pata','nhi pata','malum nahi','maloom nahi',"i don't know",'dont know','पता नहीं','पता नही'} or situation_facts(message):
                return RouteDecision(intent='task_reply',relation='continue_current',handler='domain_continuation',
                    target_task_id=context['task_id'],reason='purchase_situation_reply')
    if text in {'haan','han','yes','done','ok','okay','iska','जी','हाँ'}:
        return RouteDecision(intent='clarification',relation='standalone',handler='clarify',
            clarification='Kis saved task ya detail ke liye keh rahe hain? Current review se option chunein.',reason='ambiguous_acknowledgement')
    return None


def first_step(decision,context):
    """Only grounded draft operations; model cannot seed arbitrary tools/writes."""
    target_draft=decision.target_draft_id or context.get('draft_id')
    if decision.intent=='master_creation' and decision.handler=='domain_continuation' and target_draft and 'no_master_creation' not in decision.restrictions and 'no_draft_mutation' not in decision.restrictions:
        return {'kind':'tool','tool':'create_tally_masters',
                'arguments':{'draft_id':target_draft,
                             'create_supplier':(not decision.master_targets) or ('supplier' in decision.master_targets),
                             'create_items':(not decision.master_targets) or ('items' in decision.master_targets)},
                'summary':'Missing Tally masters ka preview prepare kar rahi hoon.'}
    if decision.intent=='bill_processing' and (decision.handler=='domain_continuation' or decision.handler=='agent') and target_draft and 'no_draft_mutation' not in decision.restrictions:
        return {'kind':'tool','tool':'purchase_context','arguments':{'draft_id':target_draft},'summary':'Saved bill ki purchase validation check kar rahi hoon.'}
    if not decision.explicit_fields:return None
    if decision.intent=='purchase' and context.get('company_id'):
        return {'kind':'tool','tool':'create_purchase_draft','arguments':{'message_index':0,
                'updates':[u.model_dump() for u in decision.explicit_fields]},'summary':'Purchase details se draft bana rahi hoon.'}
    if decision.handler=='domain_continuation' and context.get('draft_id'):
        return {'kind':'tool','tool':'apply_user_message','arguments':{'draft_id':context['draft_id'],
            'revision':context['draft_revision'],'message_index':context['message_count'],
            'updates':[u.model_dump() for u in decision.explicit_fields]},'summary':'Correction save kar rahi hoon.'}
    return None
