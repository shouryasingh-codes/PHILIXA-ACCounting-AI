"""One bounded semantic routing request through the shared Groq ledger."""
import asyncio
import json
import logging
import os
import re
import time
from typing import Literal, get_args
from urllib.parse import urlparse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from app.ai.provider import GroqProvider, _post_json, AIExtractionError
from app.ai import groq_gateway
from app.core.config import get_settings
from app.services.routing.intent_router import AnalyticsSpec, RouteDecision, ReportDate, TimePeriod, resolve_time_period, validate_evidence, VERSION
from app.services.purchase.purchase_message import Mention

from app.services.routing.assistant_capabilities import conversation_capabilities

from app.ai.prompts_intent_router import SYSTEM

logger = logging.getLogger(__name__)


class SupplierQuestion(BaseModel):
    model_config=ConfigDict(extra='forbid')
    data:Literal['purchases','profile','list']
    ranking:Literal['top_spend','top_qty','top_supplier','latest']|None=None
    quote:str=Field(min_length=1,max_length=250)


class WireRoute(BaseModel):
    model_config=ConfigDict(extra='forbid')
    intent: RouteDecision.model_fields['intent'].annotation | Literal['supplier_query']
    supplier_question:SupplierQuestion|None=None
    context_relation: RouteDecision.model_fields['relation'].annotation = 'standalone'
    document_draft_id: str | None = Field(default=None,pattern=r'^[a-f0-9]{32}$')
    document_fields: RouteDecision.model_fields['document_fields'].annotation = Field(default_factory=list,max_length=6)
    master_targets: RouteDecision.model_fields['master_targets'].annotation = Field(default_factory=list,max_length=2)
    restrictions: RouteDecision.model_fields['restrictions'].annotation = Field(default_factory=list,max_length=3)
    item_name: str | None = Field(default=None,max_length=200)
    party_name: str | None = Field(default=None,max_length=200)
    report: RouteDecision.model_fields['report'].annotation = None
    detail_level: RouteDecision.model_fields['detail_level'].annotation = None
    analytics: AnalyticsSpec | None = None
    explicit_fields: list[Mention] = Field(default_factory=list,max_length=100)
    time_period: TimePeriod | None = None
    clarification: str | None = Field(default=None,max_length=250)
    conversational_reply: str | None = Field(default=None,min_length=1,max_length=600)

    @field_validator('document_fields', 'master_targets', 'restrictions', 'explicit_fields', mode='before')
    @classmethod
    def _coerce_none_lists(cls, v):
        return [] if v is None else v

    @field_validator('context_relation', mode='before')
    @classmethod
    def _coerce_none_relation(cls, v):
        return 'standalone' if v is None else v


_EXPLICIT_SALES_RE = re.compile(
    r"\b(?:sale|sales|sold|sell|selling|bika|bike|biki|bikri|becha|bechi|beche|revenue|turnover|outward|customer|customers)\b|बिक्री|बेचा|बिका|ग्राहक",
    re.I,
)
_EXPLICIT_PURCHASE_RE = re.compile(
    r"\b(?:purchase|purchased|purchases|bought|buy|kharida|kharide|kharidi|khareed|spend|kharch|inward|supplier|suppliers|vendor|vendors)\b|खरीद",
    re.I,
)
_SUPPLIER_RANK_CUE_RE = re.compile(
    r"\b(?:top|best|highest|largest|biggest|maximum|max|most|sabse\s+(?:zyada|jada|zyaada|jyada|bada|bade))\b",
    re.I,
)
_SUPPLIER_SUBJECT_RE = re.compile(
    r"\b(?:supplier|suppliers|party|parties|vendor|vendors|creditor|creditors|kis\s+se|kisse)\b",
    re.I,
)
_ITEM_BREAKDOWN_RE = re.compile(
    r"\b(?:item[\s-]?wise|product[\s-]?wise|kaun\s*sa\s+item|kaun\s*se\s+items?|which\s+items?|kis\s+item|item\s+breakdown|item\s+list|stock\s+item|kaun\s*sa\s+stock)\b",
    re.I,
)


def _is_supplier_ranking_question(message: str) -> bool:
    return bool(
        message
        and _SUPPLIER_RANK_CUE_RE.search(message)
        and _SUPPLIER_SUBJECT_RE.search(message)
        and not _ITEM_BREAKDOWN_RE.search(message)
    )


def _normalize_analytics_boundaries(analytics: AnalyticsSpec, report_dates: list, message: str) -> AnalyticsSpec:
    if not message or analytics.op != 'query':
        return analytics
    # B-02: Timeless GST/HSN item catalog questions belong in stock_balances, not sales_items.
    if analytics.dataset == 'sales_items' and not report_dates and not analytics.having:
        stock_valid_dims = {'item_name', 'parent_group', 'hsn_code', 'gst_rate', 'unit'}
        stock_valid_filters = {'item_name', 'parent_group', 'hsn_code', 'gst_rate', 'unit', 'closing_qty'}
        generic_sales_metrics = {'total_sales', 'total_amount', 'total_qty', 'voucher_count'}
        has_tax_catalog_cue = (
            any(f.field in ('gst_rate', 'hsn_code') for f in analytics.filters)
            or any(d in ('gst_rate', 'hsn_code') for d in analytics.dimensions)
        )
        if (
            has_tax_catalog_cue
            and all(d in stock_valid_dims for d in analytics.dimensions)
            and all(f.field in stock_valid_filters for f in analytics.filters)
            and not analytics.parties
            and not analytics.party_role
            and set(analytics.metrics) <= generic_sales_metrics
            and not _EXPLICIT_SALES_RE.search(message)
            and not _EXPLICIT_PURCHASE_RE.search(message)
        ):
            dims = ['item_name']
            for d in analytics.dimensions:
                if d in stock_valid_dims:
                    dims.append(d)
            for f in analytics.filters:
                if f.field in ('gst_rate', 'hsn_code'):
                    dims.append(f.field)
            dims = list(dict.fromkeys(dims))[:4]
            return analytics.model_copy(update={
                'dataset': 'stock_balances',
                'metrics': ['closing_value', 'closing_qty'],
                'dimensions': dims,
                'order_by': 'closing_value',
            })
    # B-03: Supplier-ranking questions without item breakdown aggregate strictly by party_name.
    if (
        analytics.dataset == 'purchase_items'
        and analytics.order_by in (None, 'total_spend', 'total_amount')
        and analytics.order_dir != 'asc'
        and 'item_name' in analytics.dimensions
        and not analytics.parties
        and not any(f.field == 'party_name' for f in analytics.filters)
        and _is_supplier_ranking_question(message)
    ):
        has_item_filter = bool(analytics.items) or any(f.field == 'item_name' for f in analytics.filters)
        if has_item_filter:
            metrics = list(analytics.metrics) if analytics.metrics else ['total_spend', 'total_qty', 'voucher_count']
        else:
            metrics = [m for m in analytics.metrics if m != 'total_qty'] or ['total_spend', 'voucher_count']
        return analytics.model_copy(update={
            'dimensions': ['party_name'],
            'metrics': metrics,
            'order_by': 'total_spend',
            'order_dir': 'desc',
        })
    return analytics


def resolve(wire,context,message=''):
    """Plumbing and authority are deterministic, not additional model guesses."""
    master_targets=list(dict.fromkeys(wire.master_targets))
    restrictions=list(dict.fromkeys(wire.restrictions))
    question=wire.supplier_question
    if wire.intent=='supplier_query':
        if question is None:
            if (context.get('last_read') or {}).get('intent')=='purchase_history_read' and wire.time_period:
                question=SupplierQuestion(data='purchases',quote=wire.time_period.quote)
            else:
                raise ValueError('Supplier data requirement missing')
        if question.data=='purchases':
            wire=wire.model_copy(update={'intent':'purchase_history_read'})
        elif question.data=='profile':
            if wire.party_name is None:
                return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
                    clarification='Kis supplier ki contact ya balance details dekhni hain?',reason='supplier_query_target_unclear')
            wire=wire.model_copy(update={'intent':'supplier_read'})
        else:
            if wire.party_name is not None:
                return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
                    clarification='Kya aap is supplier ki purchase history dekhna chahte hain ya supplier profile/list?',reason='supplier_query_target_unclear')
            wire=wire.model_copy(update={'intent':'supplier_read'})
    elif question is not None:raise ValueError('Unexpected supplier data requirement')
    if wire.intent!='master_creation':
        master_targets=[]
    if 'no_master_creation' in restrictions and wire.intent=='master_creation':
        raise ValueError('Master creation prohibited by restriction')
    if 'no_draft_mutation' in restrictions and wire.intent in ('purchase','bill_processing','master_creation','correction'):
        raise ValueError('Draft mutation prohibited by restriction')
    handlers={'help':'direct_reply','greeting':'direct_reply','smalltalk':'direct_reply','stock_read':'domain_read','purchase_history_read':'domain_read',
        'report_read':'domain_read','supplier_read':'domain_read','analytics_query':'domain_read','existing_read':'domain_read','purchase':'agent','compound':'agent',
        'bill_processing':'agent','master_creation':'domain_continuation','document_question':'domain_document','task_reply':'domain_continuation','correction':'domain_continuation',
        'unsupported':'clarify','clarification':'clarify'}
    handler=handlers[wire.intent]
    relation=wire.context_relation
    targets={d['id'] for source in context.get('attachment_index',[]) for d in source.get('drafts',[])}
    target=wire.document_draft_id or (next(iter(targets)) if len(targets)==1 else (context.get('draft_id') if not targets else None))
    valid_targets=set(targets)
    if context.get('draft_id'):valid_targets.add(context['draft_id'])
    if wire.intent=='master_creation':
        if relation=='unclear':
            return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
                clarification='Kis saved bill ya purchase draft ke liye missing Tally masters prepare karun?',reason='master_creation_target_unclear')
        if relation=='continue_current':
            if not (context.get('can_continue') and context.get('task_id') and target and target==context.get('draft_id') and target in valid_targets):
                return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
                    clarification='Kis saved bill ya purchase draft ke liye missing Tally masters prepare karun?',reason='master_creation_target_unclear')
            wire=wire.model_copy(update={'document_draft_id':target})
            handler='domain_continuation'
    if (wire.intent=='bill_processing' or (wire.intent=='purchase' and valid_targets)) and relation=='continue_current':
        if not (context.get('can_continue') and context.get('task_id') and target and target==context.get('draft_id') and target in valid_targets):
            return RouteDecision(intent='clarification',relation='unclear',handler='clarify',clarification='Kaunsa saved bill prepare karna hai? Current bill review se chunein.',reason='bill_action_target_unclear')
        wire=wire.model_copy(update={'intent':'bill_processing','document_draft_id':target})
        handler='domain_continuation'
    continuation=handler=='domain_continuation'
    # A related question is not a request to resume a mutation. Compile reads
    # as independently authorised handlers while preserving the model's relation
    # for audit. Exact document/party/item evidence is still validated below.
    if relation=='continue_current' and handler in ('domain_read','domain_document'):
        relation='switch_topic' if context.get('task_id') else 'standalone'
    if continuation and relation!='continue_current':raise ValueError('Continuation relation required')
    if not continuation and relation=='continue_current':raise ValueError('Unexpected continuation')
    if relation=='unclear':
        return RouteDecision(intent='clarification',relation='unclear',handler='clarify',
            clarification=wire.clarification or 'Kis bill ya saved task ki baat kar rahe hain?',reason='semantic_unclear')
    # The model chooses meaning (including whether this is a task answer). The
    # server compiles independent intents against actual task presence. A model's
    # standalone/switch label cannot bind or erase a candidate task. Preserve the
    # original label in the audit; mutation continuations remain strictly bound.
    if not continuation and relation in ('standalone','switch_topic'):
        relation='switch_topic' if context.get('task_id') else 'standalone'
    dump = wire.model_dump(exclude={'context_relation','document_draft_id','supplier_question','master_targets','restrictions','time_period'})
    report_dates = resolve_time_period(wire.time_period, today=context.get('today_date'), message=message) if wire.time_period is not None else []
    if wire.intent not in ('greeting','smalltalk','help','unsupported'):
        dump['conversational_reply'] = None
    if wire.intent not in ('supplier_read','purchase_history_read','report_read'):
        dump['party_name'] = None
    if wire.intent == 'supplier_read':
        if wire.party_name is not None or wire.item_name == '*' or (
            message and wire.item_name and wire.item_name.casefold() not in message.casefold()
        ):
            dump['item_name'] = None
    elif wire.intent == 'purchase_history_read':
        if wire.item_name == '*':
            dump['item_name'] = None
    elif wire.intent != 'stock_read':
        dump['item_name'] = None
    if wire.intent != 'report_read':
        dump['report'] = None
        dump['detail_level'] = None
    ranking = question.ranking if (wire.intent == 'purchase_history_read' and question is not None) else None
    if wire.intent == 'purchase_history_read' and ranking == 'top_spend' and dump.get('party_name') is None and _is_supplier_ranking_question(message):
        ranking = 'top_supplier'
    if wire.intent != 'analytics_query':
        dump['analytics'] = None
    elif wire.analytics is not None:
        dump['analytics'] = _normalize_analytics_boundaries(wire.analytics, report_dates, message).model_dump()
    if wire.intent != 'document_question':
        dump['document_fields'] = []
    if wire.intent in ('analytics_query', 'report_read', 'stock_read', 'supplier_read', 'purchase_history_read'):
        dump['explicit_fields'] = []
    target_draft_id=wire.document_draft_id if (handler=='domain_document' or wire.intent in ('bill_processing','master_creation')) else None
    return RouteDecision(**dump,report_dates=report_dates,ranking=ranking,target_draft_id=target_draft_id,master_targets=master_targets,
        restrictions=restrictions,handler=handler,relation=relation,
        reported_context_relation=wire.context_relation,reason='semantic_'+wire.intent,
        target_task_id=context.get('task_id') if continuation else None)



class RoutingNotSent(Exception):
    pass


class RoutingOutputError(Exception):
    def __init__(self,diagnostic):
        self.diagnostic=diagnostic
        super().__init__('Invalid routing output')


_ready=False


def ready():return _ready


def _warm_sync():
    global _ready
    # Tokenizer construction and database pool setup belong at startup, not in
    # the first user's 8-second classification deadline. No inference request.
    groq_gateway.estimate({'model':'openai/gpt-oss-20b','messages':[],'max_completion_tokens':1024})
    from sqlalchemy import text
    with groq_gateway.engine().connect() as connection:connection.execute(text('SELECT 1'))
    _ready=True


async def warm():
    if not _ready:await asyncio.wait_for(asyncio.to_thread(_warm_sync),timeout=30)


def routing_schema():
    omitted = ('title', 'default', 'maxLength', 'minLength', 'maxItems', 'minItems', 'pattern')
    legacy_analytics_fields = {'parties', 'items', 'ledger_group', 'party_role'}

    def _collapse_nullable(node):
        if isinstance(node, list):
            return [_collapse_nullable(v) for v in node]
        if not isinstance(node, dict):
            return node
        out = {k: _collapse_nullable(v) for k, v in node.items() if k not in omitted}
        any_of = out.get('anyOf')
        if isinstance(any_of, list) and len(any_of) == 2:
            null_idx = next((i for i, branch in enumerate(any_of) if isinstance(branch, dict) and branch.get('type') == 'null' and len(branch) == 1), None)
            if null_idx is not None:
                other = any_of[1 - null_idx]
                if isinstance(other, dict) and isinstance(other.get('type'), str):
                    collapsed = {k: v for k, v in other.items()}
                    collapsed['type'] = [other['type'], 'null']
                    if isinstance(collapsed.get('enum'), list) and None not in collapsed['enum']:
                        collapsed['enum'] = [*collapsed['enum'], None]
                    for k, v in out.items():
                        if k != 'anyOf':
                            collapsed[k] = v
                    return collapsed
        return out

    schema = _collapse_nullable(WireRoute.model_json_schema())
    # External models choose subject and requested data, not an ambiguous pair
    # of supplier-profile versus supplier-history handler names. Legacy internal
    # decisions remain parseable for audit/replay, never generated by this wire.
    schema['properties']['intent'] = {'type': 'string', 'enum': [
        v for v in get_args(RouteDecision.model_fields['intent'].annotation)
        if v not in ('supplier_read', 'purchase_history_read')] + ['supplier_query']}
    schema['required'] = list(schema['properties'])
    # Strip legacy AnalyticsSpec fields on wire ONLY (kept on Python model for replay/tests).
    analytics_def = schema.get('$defs', {}).get('AnalyticsSpec')
    if isinstance(analytics_def, dict) and isinstance(analytics_def.get('properties'), dict):
        for lf in legacy_analytics_fields:
            analytics_def['properties'].pop(lf, None)
    # Pydantic optional defaults do not make fields optional in strict wire JSON.
    for definition in schema.get('$defs', {}).values():
        if definition.get('type') == 'object' and isinstance(definition.get('properties'), dict):
            definition['required'] = list(definition['properties'])
    return schema


def groq_routing_schema():
    """Flat strict:true JSON schema for Groq openai/gpt-oss-20b constrained decoding."""
    base = routing_schema()
    defs = base.get('$defs', {})
    strip_keys = {'$defs', 'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf', 'format'}

    def _flatten(node, trail=()):
        if isinstance(node, list):
            return [_flatten(v, trail) for v in node]
        if not isinstance(node, dict):
            return node
        if '$ref' in node:
            ref = node['$ref']
            if not ref.startswith('#/$defs/') or ref in trail or ref[8:] not in defs:
                raise ValueError(f'Unsupported schema ref: {ref}')
            merged = {**defs[ref[8:]], **{k: v for k, v in node.items() if k != '$ref'}}
            return _flatten(merged, (*trail, ref))
        out = {k: _flatten(v, trail) for k, v in node.items() if k not in strip_keys}
        any_of = out.get('anyOf')
        if isinstance(any_of, list) and len(any_of) == 2:
            null_idx = next(
                (i for i, branch in enumerate(any_of) if isinstance(branch, dict) and branch.get('type') == 'null' and len(branch) == 1),
                None,
            )
            if null_idx is not None:
                other = any_of[1 - null_idx]
                if isinstance(other, dict) and 'type' in other:
                    collapsed = {k: v for k, v in other.items()}
                    t_other = collapsed['type']
                    if isinstance(t_other, list):
                        collapsed['type'] = t_other if 'null' in t_other else [*t_other, 'null']
                    elif isinstance(t_other, str):
                        collapsed['type'] = [t_other, 'null']
                    if isinstance(collapsed.get('enum'), list) and None not in collapsed['enum']:
                        collapsed['enum'] = [*collapsed['enum'], None]
                    for k, v in out.items():
                        if k != 'anyOf':
                            collapsed[k] = v
                    out = collapsed
        t_val = out.get('type')
        if t_val == 'array':
            out['type'] = ['array', 'null']
        elif t_val == 'boolean':
            out['type'] = ['boolean', 'null']
        is_obj = out.get('type') == 'object' or (isinstance(out.get('type'), list) and 'object' in out.get('type'))
        if is_obj and isinstance(out.get('properties'), dict):
            out['additionalProperties'] = False
            out['required'] = list(out['properties'])
        return out

    return _flatten(base)


def _compact_context(context: dict) -> dict:
    """Strip empty keys and cap recent history before sending to routing LLM."""
    if not isinstance(context, dict):
        return {}
    out = {}
    for k, v in context.items():
        if k == 'recent_messages' and isinstance(v, list):
            if v:
                trimmed = []
                for m in v[-4:]:
                    if isinstance(m, dict):
                        entry = dict(m)
                        if isinstance(entry.get('text'), str):
                            entry['text'] = entry['text'][:300]
                        trimmed.append(entry)
                    elif isinstance(m, str):
                        trimmed.append(m[:300])
                    else:
                        trimmed.append(m)
                out[k] = trimmed
            continue
        if isinstance(v, bool) or (v is not None and v != [] and v != ''):
            out[k] = v
    return out


def payload(message,context):
    schema=groq_routing_schema()
    return dict(model='openai/gpt-oss-20b',temperature=0,reasoning_effort='low',max_completion_tokens=1024,
        messages=[{'role':'system','content':SYSTEM},
                  {'role':'user','content':json.dumps({'product_capabilities':conversation_capabilities(),'context':_compact_context(context),'current_message':message},ensure_ascii=False)}],
        response_format={'type':'json_schema','json_schema':{'name':'intent_route','strict':True,'schema':schema}})


def gemini_routing_schema():
    """Compact Gemini wire schema omitting optional null root keys; nested $defs stay strict."""
    schema = routing_schema()
    schema['required'] = ['intent']
    return schema


async def _classify_gemini(message, context, *, timeout_seconds=12):
    from app.ai.engine_manager import call_gemini_json
    system_prompt = SYSTEM + '\nOmit null/empty root fields.'
    user_json = json.dumps({'product_capabilities':conversation_capabilities(),'context':_compact_context(context),'current_message':message},ensure_ascii=False)
    content, usage = await call_gemini_json(system_prompt, user_json, schema=gemini_routing_schema(), timeout_seconds=timeout_seconds)
    return content, {'usage': usage}


def _groq_failover_timeout() -> int:
    try:
        raw = int(os.getenv('PHILIXA_ROUTER_GROQ_FAILOVER_TIMEOUT_SECONDS', '5') or '5')
    except ValueError:
        raw = 5
    return max(2, min(7, raw))


def _groq_total_budget() -> float:
    try:
        raw = float(os.getenv('PHILIXA_ROUTER_GROQ_TOTAL_BUDGET_SECONDS', '12') or '12')
    except ValueError:
        raw = 12.0
    return max(6.0, min(18.0, raw))


def _failover_gemini_timeout(started: float) -> float:
    return max(4.0, min(8.0, _groq_total_budget() - (time.monotonic() - started)))


async def _classify_groq(message, context, route_id, settings, *, timeout_seconds=7):
    provider=GroqProvider(settings)
    key=settings.ai_api_key or settings.groq_api_key
    if not key or not groq_gateway.enabled() or urlparse(provider.base_url).hostname!='api.groq.com':
        raise RoutingNotSent('Configured shared Groq routing unavailable')
    if settings.ai_economy_model.replace('groq/','')!='openai/gpt-oss-20b':
        raise RoutingNotSent('Unexpected routing model')
    body=payload(message,context)
    if len(json.dumps(body))>40000:raise RoutingNotSent('Routing context too large; narrow task')
    try:
        with groq_gateway.context(task_id=route_id,route_version=VERSION):
            data=await asyncio.wait_for(asyncio.to_thread(_post_json,provider.base_url,body,
                {'Authorization':'Bearer '+key},timeout_seconds=timeout_seconds,max_attempts=1),timeout=timeout_seconds+1)
    except AIExtractionError as exc:
        status = getattr(exc, 'status_code', None) or getattr(exc.__cause__, 'code', None)
        provider_code = getattr(exc, 'provider_code', None)
        structure = getattr(exc, 'output_structure', None)
        logger.warning(
            'groq_router_error status=%s provider_code=%s structure=%s',
            status,
            provider_code,
            structure if isinstance(structure, dict) else None,
        )
        if getattr(exc.__cause__,'code',None)==400 and 'json_validate_failed' in str(exc):
            raise RoutingOutputError([{'field':'provider_output','type':'json_validate_failed'}]) from None
        raise
    wire=data['choices'][0]
    if wire.get('finish_reason')!='stop' or wire['message'].get('refusal'):
        raise ValueError('Incomplete routing output')
    return wire['message']['content'], data


async def classify(message,context,route_id):
    if not ready():raise RoutingNotSent('Routing tokenizer/ledger is initializing')
    from app.ai.engine_manager import get_active_engine, EngineRequestError, EngineTimeout
    engine = await get_active_engine()
    settings=get_settings()
    failover_enabled = os.getenv('PHILIXA_CROSS_PROVIDER_FAILOVER', '1') == '1'
    started = time.monotonic()

    actual_provider = engine
    failover_from = None
    failover_reason = None

    if engine == "gemini":
        try:
            router_timeout = max(6.0, min(25.0, float(os.getenv('PHILIXA_ROUTER_GEMINI_TIMEOUT_SECONDS', '16') or '16')))
            content, data = await _classify_gemini(message, context, timeout_seconds=router_timeout)
        except (EngineRequestError, EngineTimeout) as exc:
            failover_eligible = (
                isinstance(exc, EngineTimeout)
                or exc.status in (404, 429, 500, 502, 503, 504)
                or exc.code in ('provider_output_incomplete', 'provider_output_invalid', 'provider_transport_unavailable')
            )
            groq_ok = (failover_enabled and failover_eligible
                and bool(getattr(settings, 'ai_api_key', '') or getattr(settings, 'groq_api_key', ''))
                and groq_gateway.enabled())
            if not groq_ok:
                raise
            f_reason = 'timeout' if isinstance(exc, EngineTimeout) else (f'http_{exc.status}' if exc.status else exc.code)
            try:
                content, data = await _classify_groq(message, context, route_id, settings, timeout_seconds=_groq_failover_timeout())
                actual_provider = 'groq'
                failover_from = 'gemini'
                failover_reason = f_reason
            except Exception:
                setattr(exc, 'provider', 'gemini')
                setattr(exc, 'failover_from', 'gemini')
                setattr(exc, 'failover_reason', f_reason)
                raise exc from None
    else:
        has_gemini_failover = failover_enabled and bool(getattr(settings, 'gemini_api_key', ''))
        groq_timeout = _groq_failover_timeout() if has_gemini_failover else 7
        try:
            content, data = await _classify_groq(message, context, route_id, settings, timeout_seconds=groq_timeout)
        except groq_gateway.QuotaDeferred as exc:
            can_failover = (has_gemini_failover
                and exc.reason in ('minute_quota', 'daily_quota', 'provider_unavailable', 'local_cap', 'provider_uncertain', 'quota_ledger_unavailable'))
            if not can_failover:
                setattr(exc, 'provider', 'groq')
                raise
            try:
                content, data = await _classify_gemini(message, context, timeout_seconds=_failover_gemini_timeout(started))
                actual_provider = 'gemini'
                failover_from = 'groq'
                failover_reason = exc.reason
            except Exception:
                setattr(exc, 'provider', 'groq')
                setattr(exc, 'failover_from', 'groq')
                setattr(exc, 'failover_reason', exc.reason)
                raise exc from None
        except AIExtractionError as exc:
            status = getattr(exc, 'status_code', None) or getattr(exc.__cause__, 'code', None)
            msg_low = str(exc).casefold()
            is_transport = status is None and any(tok in msg_low for tok in ('timed out', 'timeout', 'request failed'))
            can_failover = (has_gemini_failover
                and (status in (400, 429, 500, 502, 503, 504) or is_transport))
            if not can_failover:
                setattr(exc, 'provider', 'groq')
                raise
            f_reason = f'http_{status}' if status else ('timeout' if 'timed out' in msg_low or 'timeout' in msg_low else 'provider_error')
            try:
                content, data = await _classify_gemini(message, context, timeout_seconds=_failover_gemini_timeout(started))
                actual_provider = 'gemini'
                failover_from = 'groq'
                failover_reason = f_reason
            except Exception:
                setattr(exc, 'provider', 'groq')
                setattr(exc, 'failover_from', 'groq')
                setattr(exc, 'failover_reason', f_reason)
                raise exc from None
        except TimeoutError as exc:
            if not has_gemini_failover:
                raise EngineTimeout({}, provider='groq') from None
            try:
                content, data = await _classify_gemini(message, context, timeout_seconds=_failover_gemini_timeout(started))
                actual_provider = 'gemini'
                failover_from = 'groq'
                failover_reason = 'timeout'
            except Exception:
                t_exc = EngineTimeout({}, provider='groq')
                setattr(t_exc, 'failover_from', 'groq')
                setattr(t_exc, 'failover_reason', 'timeout')
                raise t_exc from None
        except RoutingNotSent as exc:
            # Fail over ONLY when Groq gateway is disabled/unavailable (not uninitialized tokenizer).
            is_uninit = 'initializing' in str(exc).casefold()
            can_failover = (not is_uninit) and has_gemini_failover
            if not can_failover:
                raise
            try:
                content, data = await _classify_gemini(message, context, timeout_seconds=_failover_gemini_timeout(started))
                actual_provider = 'gemini'
                failover_from = 'groq'
                failover_reason = 'provider_unavailable'
            except Exception:
                raise exc from None
    try:
        parsed=WireRoute.model_validate_json(content)
        if parsed.intent in ('supplier_read','purchase_history_read'):
            raise ValueError('Legacy supplier wire route')
        if parsed.supplier_question and parsed.supplier_question.quote.casefold() not in message.casefold():
            is_read_date_followup = (
                (context.get('last_read') or {}).get('intent') in ('purchase_history_read', 'supplier_read')
                and parsed.time_period is not None
            )
            if not is_read_date_followup:
                raise ValueError('Supplier question evidence missing')
        decision=resolve(parsed,context,message)
        validate_evidence(decision,message,context)
    except ValidationError as exc:
        diagnostics=[{'field':'.'.join(map(str,e['loc'])),'type':e['type']} for e in exc.errors()]
        # Contract reasons are server-owned constants; never log provider prose.
        allowed={'Unexpected document target','Illegal route combination','Unexpected document fields','Continuation relation mismatch','Unexpected accounting fields','Unexpected conversational reply','Unexpected master targets','Master creation prohibited by restriction','Draft mutation prohibited by restriction'}
        for error in exc.errors():
            reason=str((error.get('ctx') or {}).get('error',''))
            if reason in allowed:diagnostics.append({'field':'route_contract','type':reason.lower().replace(' ','_')})
        raise RoutingOutputError(diagnostics) from None
    except ValueError as exc:
        # Static invariant names only: no quoted source values or provider output.
        reasons={'Item query lacks message evidence':'item_query_ungrounded',
                 'Unlisted document draft':'document_target_unlisted',
                 'Current task cannot accept answers':'task_not_continuable',
                 'Message evidence missing.':'source_quote_missing',
                 'Time period evidence missing.':'time_period_quote_missing',
                 'Report date evidence missing.':'report_date_quote_missing',
                 'Explicit field evidence missing.':'explicit_field_quote_missing',
                 'Analytics entity lacks message evidence':'analytics_entity_ungrounded',
                 'Analytics group lacks message evidence':'analytics_group_ungrounded',
                 'Analytics filter lacks message evidence':'analytics_filter_ungrounded',
                 'Unsupported extracted field.':'unsupported_update_path',
                 'Extracted name/reference missing from source.':'source_value_ungrounded',
                 'Continuation relation required':'continuation_relation_invalid',
                 'Unexpected continuation':'unexpected_continuation',
                 'Supplier data requirement missing':'supplier_data_missing',
                 'Unexpected supplier data requirement':'unexpected_supplier_data',
                 'Supplier question evidence missing':'supplier_question_ungrounded',
                 'Legacy supplier wire route':'legacy_supplier_wire_route',
                 'Master creation prohibited by restriction':'master_creation_prohibited',
                 'Draft mutation prohibited by restriction':'draft_mutation_prohibited',
                 'Unexpected master targets':'unexpected_master_targets',
                 'Unexpected ranking':'unexpected_ranking',
                 'Date evidence mismatch.':'date_evidence_mismatch',
                 'Invalid report range':'invalid_report_range',
                 'Requested report period unresolved':'report_period_unresolved',
                 'Supplier query lacks message evidence':'supplier_query_ungrounded',
                 'Unlisted task target':'task_target_unlisted',
                 'Correction needs current draft':'correction_draft_missing'}
        raise RoutingOutputError([{'field':'evidence','type':reasons.get(str(exc),'evidence_or_context_mismatch')}]) from None
    usage={**data.get('usage',{}),'provider':actual_provider,'selected_provider':engine}
    if failover_from:
        usage['failover_from']=failover_from
        if failover_reason:
            usage['failover_reason']=failover_reason
    if parsed.supplier_question:
        # Audit model-selected data separately from the compiled handler. No
        # source text/party label is added to the shared usage/quota ledger.
        usage={**usage,'route_contract':{'subject':'supplier',
            'requested_data':parsed.supplier_question.data,'has_explicit_party':bool(parsed.party_name)}}
    return decision,usage
