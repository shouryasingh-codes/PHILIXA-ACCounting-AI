"""Authenticated server-owned dispatch, persistent decisions and task focus."""
import copy
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import time
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from sqlalchemy import select,text
from sqlalchemy.dialects.postgresql import insert
from app.models.business_route import BusinessRoute
from app.models.agent_task import AgentTask,AgentRun
from app.services.agent import task_agent_service as tasks
from app.services.purchase import purchase_draft_service as drafts
from app.services.routing.intent_router import VERSION,RouteDecision,fast_route,validate_evidence,first_step

logger = logging.getLogger(__name__)

_LEDGER_STATEMENT_CANDIDATE_RE = re.compile(
    r'^\s*(.+?)\s+(?:ka|ke|ki|of|for)\s+(?:ledger\s+(?:statement|vouchers?|transactions?|entries|report|account|hisab)|statement|khata|ledger|vouchers?|account\s+statement)\b',
    re.I,
)
_LIVE_STOCK_VERIFY_RE = re.compile(
    r'\b(?:live|real[- ]?time|verify|fresh\s+(?:stock|tally|read|data|check))\b|\babhi\s+(?:live|tally\s+se)\b',
    re.I,
)

LEGACY_READS={'supplier_list','supplier_read','customer_list','customer_read','task_list',
              'customer_history','portfolio_history','mcp_read'}


def enabled():return os.getenv('PHILIXA_INTENT_ROUTER_ENABLED','0')=='1'


def frontdoor_enabled():
    # An enabled task agent must never treat unclassified conversation as a
    # verified-entry task. Full context/seed rollout remains a separate gate.
    return enabled() or os.getenv('PHILIXA_TASK_AGENT_ENABLED','0')=='1'



def clarification(message,code='clarification'):
    return {'response':message,'status':'needs_input','response_kind':'routing_clarification',
            'issues':[{'code':code,'message':message}],'can_resume':False}


async def context_for(db,principal,request,conversation=None):
    from app.services.routing.business_conversation_service import scoped_conversation
    if request.conversation_id:
        if conversation is None or conversation.id!=request.conversation_id:
            conversation=await scoped_conversation(db,principal,request.conversation_id)
        if request.conversation_revision is not None and conversation.revision!=request.conversation_revision:
            raise HTTPException(409,'Chat changed; reload before sending.')
    latest=None;last_read=None
    if conversation:
        completed_routes=(await db.scalars(select(BusinessRoute).where(BusinessRoute.organization_id==principal.organization_id,
            BusinessRoute.user_id==principal.user_id,BusinessRoute.conversation_id==conversation.id,
            BusinessRoute.status=='completed').order_by(BusinessRoute.created_at.desc()).limit(5))).all()
        latest=completed_routes[0] if completed_routes else None
        if latest is not None:
            lr=(latest.context_data or {}).get('last_read')
            if lr:
                lr_fresh=True
                updated_ts=getattr(latest,'updated_at',None)
                if updated_ts is not None:
                    now_ts=tasks.now()
                    if updated_ts.tzinfo is None:
                        updated_ts=updated_ts.replace(tzinfo=now_ts.tzinfo)
                    if now_ts-updated_ts>timedelta(minutes=30):
                        lr_fresh=False
                if lr_fresh:
                    last_read=lr
    prior=(latest.context_data if latest else {})
    # Authoritative attachment links, never transcript JSON task references.
    from app.models.chat_attachment import ChatBillMessage
    attachment_message=await db.scalar(select(ChatBillMessage).where(
        ChatBillMessage.conversation_id==conversation.id,
        ChatBillMessage.organization_id==principal.organization_id,
        ChatBillMessage.user_id==principal.user_id).order_by(ChatBillMessage.created_at.desc(),ChatBillMessage.id.desc()).limit(1)) if conversation else None
    attachment_task=await tasks.scoped(db,principal,attachment_message.task_id) if attachment_message else None
    task_id=request.task_id or (attachment_task.id if attachment_task and (not latest or attachment_message.created_at>latest.created_at)
        else prior.get('foreground_task_id')) or (attachment_task.id if attachment_task else None) or request.candidate_task_id
    task=await tasks.scoped(db,principal,task_id) if task_id else None
    explicit_control=bool(request.selection or request.context_refresh)
    if request.task_id and explicit_control and request.expected_revision is None:raise HTTPException(422,'Task revision required.')
    if request.task_id and request.expected_revision is not None and task.revision!=request.expected_revision:raise HTTPException(409,'Task changed; reload current task.')
    company_id=request.fields.company_id or (task.company_id if task else None)
    if not company_id:
        companies=(await drafts.list_companies(db,principal))['companies']
        if len(companies)==1:company_id=companies[0]['id']
    company=await drafts.company_for(db,principal,company_id) if company_id else None
    if task and task.company_id and company_id!=task.company_id and request.task_id and explicit_control:
        raise HTTPException(409,'Task company changed; start a separate task.')
    if task and task.company_id and company_id!=task.company_id:
        # Explicit new company without a task reference starts a separate context.
        task=None
    if task and task.state.get('company_identity') and company and task.state['company_identity']!=company.identity:
        raise HTTPException(409,'Task native company identity changed; start a fresh task.')
    if not attachment_task and task and task.state.get('attachment_document_ids'):attachment_task=task
    attachment_index=[];attachment_documents=[];attachment_complete=True
    if attachment_task and attachment_task.company_id==company_id:
        from app.services.purchase.chat_attachments import source_context
        ids=attachment_task.state.get('attachment_document_ids',[])
        attachment_documents=ids[:10];attachment_complete=len(ids)<=10
        sources=await source_context(db,principal,{'attachment_document_ids':attachment_documents},company_id)
        remaining=20
        for source in sources:
            if remaining<=0:
                attachment_complete=False
                break
            take=min(remaining,len(source['drafts']))
            attachment_index.append({'document_id':source['document_id'],'filename':source['filename'][:200],
                'status':source['extraction_status'],'generation':source['extraction_generation'],
                'drafts':[{'id':d['id'],'revision':d['revision'],'invoice_number':d.get('content',{}).get('invoice_number'),
                           'pages':(d.get('extraction_metadata') or {}).get('source_pages',[])} for d in source['drafts'][:take]]})
            remaining-=take
            attachment_complete=attachment_complete and len(source['drafts'])<=take
    state=task.state if task else {}
    draft=None;draft_unavailable=False
    if state.get('draft_id'):
        try:draft=await drafts.scoped_draft(db,principal,state['draft_id'])
        except HTTPException as exc:
            if exc.status_code!=404:raise
            draft_unavailable=True
    if draft and draft.company_id!=task.company_id:raise HTTPException(409,'Draft company changed.')
    from app.services.agent.task_agent_selection import offers
    # Native offer labels are data only; selection service revalidates at dispatch.
    choices=[o['value'] for o in offers(task) if o['kind']=='identity'] if task else []
    focused=bool(task and (not latest or latest.result.get('task_id')==task.id))
    last_observation=(state.get('observations') or [{}])[-1].get('data',{})
    question=(last_observation.get('purchase_assistant') or {}).get('field')
    today_date=tasks.now().astimezone(ZoneInfo('Asia/Kolkata')).date().isoformat()
    # Keep last_read aligned with the effective company_id if company resolved above after loop.
    if last_read and last_read.get('company_id')!=company_id:
        last_read=None
    context={'conversation_id':conversation.id if conversation else None,
        'prior_route_id':latest.id if latest else None,
        'conversation_revision':conversation.revision if conversation else None,
        'task_id':task.id if task else None,'task_revision':task.revision if task else None,
        'task_status':task.status if task else None,'focused':focused,
        'foreground_task_id':task.id if task else None,
        'can_continue':bool(task and not draft_unavailable and task.status in ('needs_input','queued','waiting_context','needs_approval')),
        'draft_unavailable':draft_unavailable,
        'company_id':company_id,'company_name':company.name if company else None,'company_identity':company.identity if company else None,
        'today_date':today_date,'last_read':last_read,
        'draft_id':draft.id if draft else None,'draft_revision':draft.revision if draft else None,
        'draft_lines':[{k:line.get(k) for k in ('item_name','quantity','unit','rate')} for line in (draft.content.get('lines') or [])[:20]] if draft else [],
        'choices':choices[:30],'pending_field':question,'message_count':len(state.get('messages',[])),
        'recent_messages':[{'role':m['role'],'text':m.get('text','')[:1000]} for m in conversation.messages[-6:]] if conversation else
            [{'role':'user','text':m[:1000]} for m in state.get('messages',[])[-3:]],
        'attachment_index':attachment_index,'attachment_index_complete':attachment_complete,
        'attachment_document_ids':attachment_documents}

    return context


async def reserve_model(db,row):
    """Shares the agent's daily cap with O(1) SQL aggregation; no HTTP while locked."""
    from app.jobs.task_agent_jobs import billing_limits
    from app.ai.groq_gateway import QuotaDeferred
    from app.ai.engine_manager import get_active_engine
    provider=await get_active_engine()
    mode,cap,reserve=billing_limits()
    day_start=tasks.now().astimezone(ZoneInfo('Asia/Kolkata')).replace(hour=0,minute=0,second=0,microsecond=0)
    dialect_name = ''
    try:
        bind = db.get_bind() if hasattr(db, 'get_bind') else None
        if bind is not None:
            dialect_name = getattr(getattr(bind, 'dialect', None), 'name', '') or ''
    except Exception:
        dialect_name = ''
    if dialect_name == 'postgresql':
        agg = (await db.execute(text("""
            SELECT
                COALESCE(SUM(used), 0) AS total_used,
                COALESCE(SUM(calls), 0) AS total_calls
            FROM (
                SELECT
                    CASE WHEN (state->>'reserved_usd') ~ '^[0-9]+(\\.[0-9]+)?$' THEN (state->>'reserved_usd')::numeric ELSE 0 END AS used,
                    CASE WHEN lower(COALESCE(state->>'free_call', '')) = 'true' AND COALESCE(state->>'provider', 'groq') = 'groq' THEN 1 ELSE 0 END AS calls
                FROM agent_runs
                WHERE created_at >= :day_start
                UNION ALL
                SELECT
                    CASE WHEN (telemetry->>'reserved_usd') ~ '^[0-9]+(\\.[0-9]+)?$' THEN (telemetry->>'reserved_usd')::numeric ELSE 0 END AS used,
                    CASE WHEN lower(COALESCE(telemetry->>'free_call', '')) = 'true' AND COALESCE(telemetry->>'provider', 'groq') = 'groq' THEN 1 ELSE 0 END AS calls
                FROM business_routes
                WHERE created_at >= :day_start
            ) q
        """), {'day_start': day_start})).first()
        used = Decimal(str(agg[0] or 0)) if agg else Decimal(0)
        calls = int(agg[1] or 0) if agg else 0
    else:
        run_states=(await db.scalars(select(AgentRun.state).where(AgentRun.created_at>=day_start))).all()
        route_telemetries=(await db.scalars(select(BusinessRoute.telemetry).where(BusinessRoute.created_at>=day_start))).all()
        used=sum((Decimal(str((s or {}).get('reserved_usd','0'))) for s in run_states),Decimal(0))
        used+=sum((Decimal(str((t or {}).get('reserved_usd','0'))) for t in route_telemetries),Decimal(0))
        calls=sum(bool((s or {}).get('free_call')) for s in run_states if (s or {}).get('provider','groq')=='groq')+sum(bool((t or {}).get('free_call')) for t in route_telemetries if (t or {}).get('provider','groq')=='groq')
    from app.ai.groq_gateway import free_call_limit
    local_limit=free_call_limit()
    if provider=='groq' and mode=='free' and local_limit is not None and calls>=local_limit:raise QuotaDeferred('local_cap')
    if mode=='paid' and used+reserve>cap:raise QuotaDeferred('local_cap')
    row.telemetry={**row.telemetry,'provider':provider,'reserved_usd':str(reserve),'free_call':mode=='free','model_attempts':1}
    row.status='classifying';await db.commit()


async def assert_fresh(db,principal,request,context,check_task=True,*,lock_conversation=True):
    from types import SimpleNamespace
    from app.jobs.task_agent_jobs import principal_for
    await principal_for(db,SimpleNamespace(user_id=principal.user_id,organization_id=principal.organization_id,
        company_id=context.get('company_id'),state={'session_id':principal.session_id,
        'company_identity':context.get('company_identity')}))
    if context.get('conversation_id'):
        from app.services.routing.business_conversation_service import scoped_conversation
        conv=await scoped_conversation(db,principal,context['conversation_id'],lock=lock_conversation)
        if conv.revision!=context['conversation_revision']:raise HTTPException(409,'Chat changed during routing; reload.')
        latest=await db.scalar(select(BusinessRoute).where(BusinessRoute.organization_id==principal.organization_id,
            BusinessRoute.user_id==principal.user_id,BusinessRoute.conversation_id==conv.id,
            BusinessRoute.status=='completed').order_by(BusinessRoute.created_at.desc()).limit(1))
        if (latest.id if latest else None)!=context.get('prior_route_id'):
            raise HTTPException(409,'Conversation focus changed; reload.')
    if check_task and context.get('task_id'):
        task=await tasks.scoped(db,principal,context['task_id'],True)
        if task.revision!=context['task_revision']:raise HTTPException(409,'Task changed during routing; reload.')
    if context.get('company_id'):
        company=await drafts.company_for(db,principal,context['company_id'])
        if company.identity!=context['company_identity']:raise HTTPException(409,'Native company identity changed.')
    if check_task and context.get('draft_id'):
        draft=await drafts.scoped_draft(db,principal,context['draft_id'],lock=True)
        if draft.revision!=context['draft_revision']:raise HTTPException(409,'Draft changed during routing; reload.')


async def _dispatch_report_read(db, principal, decision, context, message=''):
    from datetime import date as _date
    if (
        decision.report == 'get_stock_summary'
        and not decision.report_dates
        and not _LIVE_STOCK_VERIFY_RE.search(message or '')
        and context.get('company_id')
    ):
        from app.services.tally.tally_stock import (
            _read_warehouse_stock_fast,
            _trigger_background_stock_refresh,
            stock_warehouse_ttl_seconds,
        )
        wh_ttl = stock_warehouse_ttl_seconds()
        if wh_ttl > 0:
            company_obj = await drafts.company_for(db, principal, context['company_id'])
            wh = await _read_warehouse_stock_fast(
                principal.organization_id, company_obj, wh_ttl, include_values=True
            )
            if wh is not None:
                if wh.get('stale'):
                    await _trigger_background_stock_refresh(db, company_obj.id)
                from app.services.tally.tally_mcp_reports import _fmt_inr_indian
                summary_rows = []
                for it in wh['items']:
                    qty_txt = it['raw_quantity'] or (
                        f"{it['quantity']} {it['unit']}".strip() if it.get('quantity') is not None else ''
                    )
                    val_txt = ''
                    raw_val = it.get('closing_value')
                    if raw_val not in (None, ''):
                        try:
                            dec = Decimal(str(raw_val)).copy_abs()
                            is_int = dec == dec.to_integral_value()
                            val_txt = _fmt_inr_indian(
                                dec.quantize(Decimal('1')) if is_int else dec,
                                show_sign='abs',
                                min_decimals=0 if is_int else 2,
                            )
                        except Exception:
                            val_txt = str(raw_val)
                    summary_rows.append([it['item'], qty_txt, val_txt])
                is_stale = bool(wh.get('stale'))
                src_tag = (
                    f"Source: Warehouse (stale · synced {wh['synced_at']})"
                    if is_stale
                    else f"Source: Warehouse (synced {wh['synced_at']})"
                )
                note_parts = [wh['note'], 'Stock closing values are displayed in INR (positive asset magnitude).']
                analytics_rep = {
                    'company': company_obj.name,
                    'title': 'Stock summary',
                    'dataset': 'stock_balances',
                    'columns': ['Stock Item', 'Closing Qty', 'Closing Value'],
                    'rows': summary_rows,
                    'total_rows': len(summary_rows),
                    'truncated': False,
                    'synced_at': wh['synced_at'],
                    'alter_id': wh.get('alter_id'),
                    'stale': is_stale,
                    'period': None,
                    'note': ' '.join(p for p in note_parts if p),
                }
                lines = [
                    f"Stock summary — Company: {company_obj.name} | {src_tag}",
                    f"Warehouse mein {len(summary_rows)} stock items mile (closing stock aur value neeche hai):",
                ]
                for r in summary_rows[:20]:
                    parts = [f"{c}: {v}" for c, v in zip(analytics_rep['columns'], r) if str(v).strip()]
                    if parts:
                        lines.append('- ' + ' | '.join(parts))
                if is_stale:
                    lines.append('Note: Warehouse snapshot stale hai; background refresh queued hai.')
                return {
                    'response': '\n'.join(lines),
                    'analytics_report': analytics_rep,
                    'period': {'default': True},
                    'data_source': 'warehouse_rls',
                    'stale': is_stale,
                    'synced_at': wh['synced_at'],
                    'status': 'completed',
                    'response_kind': 'domain_read',
                    'can_resume': False,
                }
    from app.services.tally.tally_mcp import CONTRACTS
    from app.services.tally.tally_mcp_service import read_report
    from app.services.routing.business_command_service import ParsedCommand
    schema = CONTRACTS[decision.report]['inputSchema']
    required = set(schema.get('required', []))
    props = schema.get('properties', {})
    dates = {d.field: d.value for d in decision.report_dates}
    default_period = False
    default_period_label = ''
    today = _date.fromisoformat(context['today_date']) if context.get('today_date') else tasks.now().astimezone(ZoneInfo('Asia/Kolkata')).date()
    if not dates:
        if 'from' in required and 'to' in required:
            if decision.report == 'get_vouchers':
                dates = {'from_date': today.isoformat(), 'to_date': today.isoformat()}
                default_period_label = ' (default today)'
            else:
                fy_start = today.year if today.month >= 4 else today.year - 1
                dates = {'from_date': _date(fy_start, 4, 1).isoformat(), 'to_date': today.isoformat()}
                default_period_label = f' (default FY {fy_start}-{str(fy_start + 1)[-2:]} to date)'
            default_period = True
        elif 'asOf' in required:
            dates = {'as_of': today.isoformat()}
            default_period = True
    mcp_arguments = {}
    for src, target in (('from_date', 'from'), ('to_date', 'to'), ('as_of', 'asOf')):
        if dates.get(src) and target in props:
            mcp_arguments[target] = _date.fromisoformat(dates[src]).strftime('%d-%m-%Y')
    if 'asOf' in props and 'asOf' not in mcp_arguments and dates.get('to_date'):
        mcp_arguments['asOf'] = _date.fromisoformat(dates['to_date']).strftime('%d-%m-%Y')
    if decision.report == 'get_ledger_vouchers' and 'ledgerName' in props:
        candidate = (decision.party_name or '').strip()
        if not candidate and message:
            m_cand = _LEDGER_STATEMENT_CANDIDATE_RE.match(message)
            if m_cand:
                candidate = m_cand.group(1).strip(' ,.:;-"\'')
        if not candidate:
            lr = context.get('last_read') or {}
            lr_party = (lr.get('party_name') or '').strip()
            if not lr_party:
                sem_filters = (lr.get('semantic_query') or {}).get('filters') or []
                party_vals = [
                    str(f.get('value')).strip()
                    for f in sem_filters
                    if isinstance(f, dict) and f.get('field') == 'party_name' and f.get('op') == 'eq' and f.get('value')
                ]
                if len(party_vals) == 1:
                    lr_party = party_vals[0]
            if lr_party and (not message or lr_party.casefold() in message.casefold()):
                candidate = lr_party
        if candidate:
            resolved_name = None
            try:
                from app.services.tally.semantic_query import resolve_ledger_fuzzy
                f_res = await resolve_ledger_fuzzy(principal.organization_id, context['company_id'], candidate)
                if f_res.get('matched') and f_res['matched'].get('name'):
                    resolved_name = f_res['matched']['name']
                elif f_res.get('ambiguous'):
                    resolved_name = None
                elif decision.party_name:
                    resolved_name = decision.party_name
            except Exception:
                if decision.party_name:
                    resolved_name = decision.party_name
            if resolved_name:
                mcp_arguments['ledgerName'] = resolved_name
    elif decision.party_name:
        if 'ledgerName' in props:
            mcp_arguments['ledgerName'] = decision.party_name
        elif 'query' in props:
            mcp_arguments['query'] = decision.party_name
    result = await read_report(
        db,
        principal,
        ParsedCommand(
            intent='mcp_read',
            company_id=context['company_id'],
            company_scope='named',
            mcp_tool=decision.report,
            mcp_arguments=mcp_arguments,
        ),
    )
    capability = result.get('capability')
    period_info = {**dates, 'default': default_period}
    if 'from' in mcp_arguments and 'to' in mcp_arguments:
        period_str = f"{mcp_arguments['from']} to {mcp_arguments['to']}" + (default_period_label if default_period else '')
    elif 'asOf' in mcp_arguments:
        period_str = mcp_arguments['asOf'] + (' (default today)' if default_period else '')
    else:
        period_str = 'Not specified'
    item_sales_limitation = decision.report == 'get_sales_register' and decision.detail_level == 'item_wise'
    company_label = (result.get('mcp_report') or {}).get('company') or context.get('company_name') or context.get('company_identity') or 'Selected company'
    if capability == 'read_result':
        view = result.get('mcp_report') or {}
        cols = list(view.get('columns') or [])
        rows = list(view.get('rows') or [])

        if decision.report == 'get_company_info' and rows and cols:
            try:
                from app.services.tally.semantic_query import get_company_gst_profile_warehouse
                prof = await get_company_gst_profile_warehouse(principal.organization_id, context['company_id'])
                if prof and (prof.get('is_gst_on') is not None or prof.get('company_gstin')):
                    gst_flag = 'Yes' if prof.get('is_gst_on') is True else ('No' if prof.get('is_gst_on') is False else 'Unknown')
                    extras = [('ISGSTON', gst_flag)]
                    if prof.get('company_gstin'):
                        extras.append(('COMPANYGSTIN', prof['company_gstin']))
                    if prof.get('gst_registrations'):
                        reg_txt = ', '.join(
                            f"{r.get('name', 'Reg')}: {r.get('gstin')}"
                            for r in prof['gst_registrations']
                            if r.get('gstin')
                        )
                        if reg_txt:
                            extras.append(('GSTREGISTRATIONS', reg_txt))
                    for col_name, col_val in extras:
                        if col_name not in cols:
                            cols.append(col_name)
                            rows[0] = list(rows[0]) + [col_val]
                    view = {**view, 'columns': cols, 'rows': rows}
                    result = {**result, 'mcp_report': view}
            except Exception:
                pass

        if decision.report == 'get_ledgers' and not rows and mcp_arguments.get('query'):
            try:
                from app.services.tally.semantic_query import resolve_ledger_fuzzy
                f_res = await resolve_ledger_fuzzy(principal.organization_id, context['company_id'], mcp_arguments['query'])
                if f_res.get('ambiguous') and f_res.get('candidates'):
                    cands = f_res['candidates']
                    return {
                        'response': f"**{mcp_arguments['query']}** se milte hue ek se zyada ledgers mile. Kya aap inmein se koi ledger dekhna chahte hain?",
                        'tally_choices': [{'name': c, 'command': {'text': f"{c} ledger details dikhao"}} for c in cands],
                        'needs_clarification': True,
                        'period': period_info,
                        'data_source': 'warehouse_rls',
                        'status': 'needs_input',
                        'response_kind': 'domain_read',
                        'can_resume': False,
                    }
                if f_res.get('matched'):
                    m = f_res['matched']
                    analytics_rep = {
                        'company': company_label,
                        'title': 'Ledger Details (Matched)',
                        'dataset': 'ledger_balances',
                        'columns': ['Ledger', 'Group', 'GSTIN', 'State', 'GST Reg Type', 'Closing Balance'],
                        'rows': [[
                            m['name'],
                            m.get('parent_group') or 'Primary',
                            m.get('gstin') or 'N/A',
                            m.get('state') or 'N/A',
                            m.get('gst_registration_type') or 'N/A',
                            m.get('closing_balance') or '0.00',
                        ]],
                        'total_rows': 1,
                        'synced_at': f_res.get('synced_at'),
                        'period': None,
                        'note': f"Matched query '{mcp_arguments['query']}' -> '{m['name']}'.",
                    }
                    summary = (
                        f"Ledger list — Company: {company_label} | Source: Warehouse (Matched `{mcp_arguments['query']}` -> **{m['name']}**)\n"
                        f"- NAME: {m['name']} | PARENT: {m.get('parent_group') or 'Primary'} | "
                        f"GSTIN: {m.get('gstin') or 'N/A'} | STATE: {m.get('state') or 'N/A'} | "
                        f"GSTREG: {m.get('gst_registration_type') or 'N/A'} | CLOSINGBALANCE: {m.get('closing_balance') or '0.00'}"
                    )
                    return {
                        'response': summary,
                        'analytics_report': analytics_rep,
                        'period': period_info,
                        'data_source': 'warehouse_rls',
                        'status': 'completed',
                        'response_kind': 'domain_read',
                        'can_resume': False,
                    }
            except Exception:
                pass

        nearest_hint = None
        if decision.report == 'get_vouchers' and not rows and mcp_arguments.get('from') and mcp_arguments.get('from') == mcp_arguments.get('to') and dates.get('from_date'):
            try:
                from app.services.tally.semantic_query import get_nearest_voucher_dates
                hint_info = await get_nearest_voucher_dates(principal.organization_id, context['company_id'], dates['from_date'])
                if hint_info:
                    hint_parts = []
                    if hint_info.get('inactive_on_day'):
                        hint_parts.append(f"Is date par {hint_info['inactive_on_day']} Optional/Cancelled voucher hai")
                    near = [d for d in (hint_info.get('prev_date'), hint_info.get('next_date')) if d]
                    if near:
                        hint_parts.append('Sabse nazdeek posted voucher dates: ' + ', '.join(near))
                    if hint_parts:
                        nearest_hint = ' · '.join(hint_parts) + '.'
            except Exception:
                pass

        if decision.report == 'get_profit_and_loss':
            try:
                from app.services.tally.semantic_query import get_receipt_note_summary_warehouse
                from app.services.tally.supplier_purchase_read import _fmt_inr
                rn = await get_receipt_note_summary_warehouse(
                    principal.organization_id,
                    context['company_id'],
                    dates.get('from_date'),
                    dates.get('to_date'),
                )
                if rn and int(rn.get('count') or 0) > 0:
                    rn_note = (
                        f"Warehouse shows {rn['count']} posted Receipt Note voucher(s) totaling "
                        f"₹{_fmt_inr(Decimal(rn['total_amount']))} in this period — any unbilled "
                        "Receipt Notes ('Purchase Bills to Come') appear in Trial Balance / Balance Sheet "
                        "rather than $IsRevenue P&L ledgers."
                    )
                    existing_note = (view.get('note') or '').strip()
                    if rn_note not in existing_note:
                        view = {**view, 'note': f'{existing_note} {rn_note}'.strip()}
                        result = {**result, 'mcp_report': view}
            except Exception:
                pass

        lines = []
        if item_sales_limitation:
            lines.append('Item-wise sales breakdown is Tally connector mein available nahi hai (`get_sales_register` sirf monthly overall sales totals deta hai; item ke naam aur sold quantity return nahi hote).')
        source_label = 'Source: Live Tally (cached)' if result.get('cache_hit') else 'Source: Live Tally'
        lines.append(f"{view.get('title') or decision.report} — Company: {company_label} | Period: {period_str} | {source_label}")
        if rows and cols:
            preview_lines = []
            for row in rows[:20]:
                parts = [f"{c}: {v}" for c, v in zip(cols, row) if str(v).strip() != '']
                if parts:
                    preview_lines.append('- ' + ' | '.join(parts))
            if preview_lines:
                lines.append('Verified report totals:')
                lines.extend(preview_lines)
            else:
                lines.append('Selected period mein koi non-zero record nahi mila.')
            for srow in (view.get('summary_rows') or []):
                s_parts = [f"{c}: {v}" for c, v in zip(cols, srow) if str(v).strip() != '']
                if s_parts:
                    lines.append('- ' + ' | '.join(s_parts))
        else:
            lines.append('Selected period mein report mein koi record nahi mila.')
            if nearest_hint:
                lines.append(nearest_hint)
        payload = {
            **result,
            'response': '\n'.join(lines),
            'period': period_info,
            'data_source': 'live',
            'status': 'completed',
            'response_kind': 'domain_read',
            'can_resume': False,
        }
        if item_sales_limitation:
            payload['detail_limitation'] = 'item_wise_sales_unavailable'
            payload['supported_granularity'] = 'monthly_overall_totals'
        return payload
    lines = []
    if item_sales_limitation:
        lines.append('Item-wise sales breakdown is Tally connector mein available nahi hai (`get_sales_register` sirf monthly overall sales totals deta hai; item-wise quantity unavailable hai).')
    lines.append(f"Company: {company_label} | Period: {period_str}")
    lines.append(result.get('response', 'Tally report abhi available nahi hai.'))
    payload = {
        **result,
        'response': '\n'.join(lines),
        'period': period_info,
        'data_source': 'unavailable' if capability in ('unavailable', 'unverified_result', 'update_required') else 'none',
        'status': 'needs_input',
        'response_kind': 'domain_read',
        'can_resume': False,
    }
    if item_sales_limitation:
        payload['detail_limitation'] = 'item_wise_sales_unavailable'
        payload['supported_granularity'] = 'monthly_overall_totals'
    return payload


def _provider_label(exc, telemetry: dict | None) -> str:
    eff = getattr(exc, 'provider', None) or (telemetry or {}).get('provider')
    return 'Gemini' if eff == 'gemini' else 'Groq' if eff == 'groq' else 'AI'


def _attach_provider_telemetry(payload: dict, telemetry: dict | None) -> dict:
    tel = telemetry or {}
    provider = tel.get('provider')
    selected = tel.get('selected_provider')
    failover_from = tel.get('failover_from')
    failover_reason = tel.get('failover_reason')
    if provider:
        payload['provider'] = provider
        payload['provider_label'] = 'Gemini' if provider == 'gemini' else 'Groq' if provider == 'groq' else 'AI'
    if selected:
        payload['selected_provider'] = selected
    if failover_from:
        payload['failover_from'] = failover_from
        if failover_reason:
            payload['failover_reason'] = failover_reason
    return payload


async def dispatch(db,principal,request,row,decision,context):
    from app.services.routing.business_help import reply
    if decision.handler=='direct_reply':
        answer=(decision.conversational_reply if decision.conversational_reply else
            'Namaste! Batao, kya kaam karna hai?')
        return {**reply(answer),'response_kind':'smalltalk' if decision.intent=='smalltalk' else 'product_help'}
    if decision.handler=='clarify':
        if decision.intent=='unsupported' and decision.conversational_reply:
            return {**reply(decision.conversational_reply),'response_kind':'capability_limitation'}
        return clarification(decision.clarification or 'Aap kya poochhna ya karwana chahte hain? Thoda clear bata dein.')
    if decision.handler=='domain_read':
        if decision.intent=='existing_read':
            if request.intent not in LEGACY_READS:raise HTTPException(422,'Typed read control required.')
            from app.services.routing.portfolio_copilot_service import run_business_graph
            return await run_business_graph(request,principal,db)
        if not context.get('company_id'):
            return clarification('Kis connected company ka data dekhna hai? Company select karein.','company_required')
        if decision.intent=='analytics_query':
            from app.services.routing.query_orchestrator import run_analytics_query
            return await run_analytics_query(
                db, principal, context['company_id'], request.text, context=context,
                analytics_spec=decision.analytics,
                report_dates=[d.model_dump() for d in decision.report_dates],
            )
        if decision.intent=='purchase_history_read':
            from app.services.routing.query_orchestrator import _purchase_history_analytics_spec, run_analytics_query
            return await run_analytics_query(
                db, principal, context['company_id'], request.text, context=context,
                analytics_spec=_purchase_history_analytics_spec(decision),
                report_dates=[d.model_dump() for d in decision.report_dates],
                fallback_ranking=decision.ranking,
            )
        if decision.intent=='supplier_read':
            from app.services.routing.intent_router import AnalyticsSpec, SemanticFilter
            from app.services.routing.query_orchestrator import run_analytics_query
            sup_filters = [SemanticFilter(field='party_name', op='eq', value=decision.party_name)] if decision.party_name else []
            if decision.item_name:
                sup_filters.append(SemanticFilter(field='item_name', op='eq', value=decision.item_name))
                sup_spec = AnalyticsSpec(
                    op='query',
                    dataset='purchase_items',
                    metrics=['total_qty', 'total_spend'],
                    dimensions=['party_name', 'item_name'],
                    filters=sup_filters,
                    order_by='total_spend',
                    order_dir='desc',
                    limit=25,
                )
            else:
                sup_filters.append(SemanticFilter(field='is_supplier', op='eq', value='true'))
                sup_spec = AnalyticsSpec(
                    op='query',
                    dataset='ledger_balances',
                    metrics=['closing_balance'],
                    dimensions=['party_name', 'parent_group', 'gstin', 'state'],
                    filters=sup_filters,
                    order_by='party_name',
                    order_dir='asc',
                    limit=100,
                )
            wh_res = await run_analytics_query(
                db, principal, context['company_id'], request.text, context=context,
                analytics_spec=sup_spec,
            )
            if wh_res.get('data_source') == 'warehouse_rls' or wh_res.get('needs_clarification'):
                if not decision.party_name and not decision.item_name and wh_res.get('data_source') == 'warehouse_rls':
                    company = await drafts.company_for(db, principal, context['company_id'])
                    count = (wh_res.get('analytics_report') or {}).get('total_rows', 0)
                    wh_res['response'] = (
                        f"**{company.name}** — Aapke paas kul **{count} suppliers** (Sundry Creditors) hain."
                        if count
                        else f"**{company.name}** mein koi supplier ledger nahi mila."
                    )
                    wh_res['tally_choices'] = []
                return wh_res
            from app.services.tally.tally_suppliers import read_suppliers
            from app.services.routing.business_command_service import ParsedCommand
            parsed = ParsedCommand(intent='supplier_read' if decision.party_name else 'supplier_list',
                                   party_name=decision.party_name, item_name=decision.item_name, company_id=context['company_id'])
            result = await read_suppliers(db, principal, parsed)
            if not decision.party_name:
                result = {**result, 'tally_choices': []}
            return {**result, 'status': 'completed', 'response_kind': 'domain_read', 'can_resume': False}
        if decision.intent=='report_read':
            return await _dispatch_report_read(db, principal, decision, context, message=request.text)
        from app.services.agent.task_agent_tools import registry
        tool=next(t for t in registry(db,principal,context['company_id'],{}) if t.name=='read_stock')
        stock_args={'item_name':decision.item_name or '*'}
        if _LIVE_STOCK_VERIFY_RE.search(request.text or ''):
            stock_args['live_verify']=True
        arguments=tool.arguments.model_validate(stock_args).model_dump()
        await tool.authorize(arguments)
        await db.commit()
        result=await tool.execute(arguments)
        return {**result.data,'response':result.data.get('response','Current data nahi mil saka.'),
            'status':'completed' if result.verified else 'needs_input','response_kind':'domain_read',
            'can_resume':False}
    if decision.handler=='domain_document':
        from app.services.purchase.chat_attachments import source_context,referenced_bill_ids
        state={'attachment_document_ids':context.get('attachment_document_ids',[]),'draft_id':context.get('draft_id'),'messages':[request.text]}
        sources=await source_context(db,principal,state,context.get('company_id'))
        current_index={d['id']:(d['revision'],source['extraction_generation']) for source in sources for d in source['drafts']}
        for source in context.get('attachment_index',[]):
            for d in source['drafts']:
                if current_index.get(d['id'])!=(d['revision'],source['generation']):
                    raise HTTPException(409,'Bill changed during routing; ask again using current bill.')
        choices=[(source,draft) for source in sources for draft in source['drafts']]
        matching=referenced_bill_ids(request.text,choices)
        target=decision.target_draft_id
        if not choices and context.get('draft_id'):
            if target not in (None,context['draft_id']):
                return {**clarification('Kaunsa bill check karun? Invoice number ya pehla/doosra bill batayein.','document_reference_required'),
                    'bill_choices':[]}
            matching=[context['draft_id']]
        else:
            if len(choices)==1 and not matching:matching=[choices[0][1]['id']]
            if len(matching)!=1 or (target and target!=matching[0]):
                return {**clarification('Kaunsa bill check karun? Invoice number ya pehla/doosra bill batayein.','document_reference_required'),
                    'bill_choices':[{'filename':source['filename'],'invoice_number':draft.get('content',{}).get('invoice_number')} for source,draft in choices]}
        from app.services.agent.task_agent_tools import registry
        tool=next(t for t in registry(db,principal,context['company_id'],state) if t.name=='read_bill_fields')
        args=tool.arguments.model_validate({'draft_id':matching[0],'fields':decision.document_fields}).model_dump()
        await tool.authorize(args);await db.commit()
        result=await tool.execute(args)
        return {**result.data,'status':'completed' if result.verified else 'needs_input',
            'response_kind':'document_answer','can_resume':False}
    # Compatibility rollout: existing domain agent still owns the business
    # workflow. New grounded seeds stay OFF until the full evaluation gate passes.
    # Social/help/read turns have already returned and cannot create such tasks.
    routing_decision={'intent':decision.intent,'handler':decision.handler,'relation':decision.relation,
        'reason':decision.reason,'restrictions':list(decision.restrictions),'master_targets':list(decision.master_targets)}
    seed=first_step(decision,context) if enabled() or decision.intent in ('bill_processing','master_creation') else None
    if decision.handler=='domain_continuation':
        if request.fields.company_id and request.fields.company_id!=context.get('company_id'):
            raise HTTPException(409,'Correction company mismatch.')
        # If the last turn changed topic, typed choices or explicit corrections are
        # required; a generic acknowledgement cannot implicitly approve anything.
        return await tasks.resume(db,principal,context['task_id'],tasks.TaskResume(
            expected_revision=context['task_revision'],request_id=row.id,message=request.text,
            company_id=context.get('company_id'),selection=request.selection,context_refresh=request.context_refresh),
            routing_seed=seed,routing_decision=routing_decision)
    request_create=tasks.TaskCreate(message=request.text,request_id=row.id,company_id=context.get('company_id'),
        outcome='answer' if decision.intent in ('stock_read','report_read','supplier_read','purchase_history_read') else 'verified_entry')
    return await tasks.create(db,principal,request_create,routing_seed=seed,provider=row.telemetry.get('provider'),routing_decision=routing_decision)


async def route(db,principal,request):
    from app.services.tally.tally_business import admin
    admin(principal)
    if not request.request_id:raise HTTPException(422,'Routing request ID required.')
    if request.selection:
        try:tasks.TaskSelection.model_validate(request.selection)
        except ValueError:raise HTTPException(422,'Invalid selection reference.') from None
    started=time.monotonic()
    db_ms=0; cache_ms=0; llm_ms=0; dispatch_ms=0
    data=request.model_dump(mode='json')
    digest=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
    # Replays are looked up before current revision validation: their own edit may
    # have advanced the task. Recheck ownership/permissions before returning data.
    t_db=time.monotonic()
    existing=await db.scalar(select(BusinessRoute).where(BusinessRoute.organization_id==principal.organization_id,
        BusinessRoute.user_id==principal.user_id,BusinessRoute.request_id==request.request_id))
    db_ms+=round((time.monotonic()-t_db)*1000)
    if existing:
        if existing.input_hash!=digest:raise HTTPException(409,'Request ID reused with changed message.')
        return await replay(db,principal,existing)
    locked_conv=None
    if request.conversation_id:
        from app.services.routing.business_conversation_service import scoped_conversation
        t_db=time.monotonic()
        locked_conv=await scoped_conversation(db,principal,request.conversation_id,lock=True)
        active=await db.scalar(select(BusinessRoute).where(BusinessRoute.organization_id==principal.organization_id,
            BusinessRoute.user_id==principal.user_id,BusinessRoute.conversation_id==request.conversation_id,
            BusinessRoute.status.in_(['routing','classifying','dispatching'])).order_by(BusinessRoute.created_at.desc()).limit(1))
        db_ms+=round((time.monotonic()-t_db)*1000)
        if active:
            if tasks.now()-active.updated_at<timedelta(seconds=30):
                raise HTTPException(409,'Previous message is still routing; wait for its result.')
            # Never let another request overtake an uncertain domain dispatch.
            if active.status=='dispatching':raise HTTPException(409,'Previous dispatch needs status reconciliation.')
            active.status='failed';active.result=clarification('Pichhli routing interrupt hui. Koi task success assume nahi ki.','routing_interrupted')
    t_db=time.monotonic()
    context=await context_for(db,principal,request,conversation=locked_conv)
    if (request.selection or request.context_refresh) and not context.get('can_continue'):
        raise HTTPException(409,'Open the saved task before selecting or refreshing.')
    stamp=tasks.now();ident=secrets.token_hex(16)
    await db.execute(insert(BusinessRoute).values(id=ident,organization_id=principal.organization_id,
        user_id=principal.user_id,conversation_id=request.conversation_id,request_id=request.request_id,
        input_hash=digest,status='routing',version=VERSION,context_revision=context.get('conversation_revision'),
        context_data={**{k:v for k,v in context.items() if k not in ('recent_messages','draft_lines','choices')},'request':data},
        decision={},result={},telemetry={},created_at=stamp,updated_at=stamp).on_conflict_do_nothing())
    await db.commit()
    row=await db.scalar(select(BusinessRoute).where(BusinessRoute.organization_id==principal.organization_id,
        BusinessRoute.user_id==principal.user_id,BusinessRoute.request_id==request.request_id))
    db_ms+=round((time.monotonic()-t_db)*1000)
    if row.id!=ident:
        if row.input_hash!=digest:raise HTTPException(409,'Request ID conflict.')
        return await replay(db,principal,row)
    decision=fast_route(request.text,context,selection=bool(request.selection),refresh=request.context_refresh)
    if request.intent in LEGACY_READS:
        decision=RouteDecision(intent='existing_read',relation='standalone',handler='domain_read',reason='typed_legacy_read')
    elif request.intent=='stock_read' and not request.selection:
        item=request.fields.item_name or '*'
        # Explicit typed UI read is still a read request, never write authority.
        decision=RouteDecision(intent='stock_read',relation='standalone',handler='domain_read',item_name=item,reason='typed_stock_read')
    in_read_dispatch=False
    try:
        if request.intent=='create_masters' and not request.selection:
            if not (context.get('can_continue') and context.get('task_id') and context.get('draft_id')):
                raise HTTPException(409,'Open the saved purchase draft before creating missing masters.')
            decision=RouteDecision(intent='master_creation',relation='continue_current',handler='domain_continuation',
                target_task_id=context['task_id'],target_draft_id=context['draft_id'],
                master_targets=['supplier','items'],reason='typed_create_masters')
        route_cache_hit=False
        if not decision:
            from app.services.routing.route_cache import get_cached_route
            t_cache=time.monotonic()
            cached_decision=await get_cached_route(principal.organization_id,request,context)
            cache_ms+=round((time.monotonic()-t_cache)*1000)
            if cached_decision is not None:
                decision=cached_decision
                route_cache_hit=True
                row.telemetry={**row.telemetry,'route_cache_hit':True,'model_attempts':0}
            else:
                # Defer warehouse group fetch strictly to LLM cache misses so fast_route
                # and L1 route_cache hits skip the extra FORCE RLS round-trip.
                if context.get('company_id') and 'known_ledger_groups' not in context:
                    t_grp=time.monotonic()
                    try:
                        from app.services.tally.semantic_query import get_known_ledger_groups_warehouse
                        known_grps=await get_known_ledger_groups_warehouse(principal.organization_id, context['company_id'])
                        if known_grps:
                            context['known_ledger_groups']=known_grps
                    except Exception:
                        pass
                    db_ms+=round((time.monotonic()-t_grp)*1000)
                # No database lock/transaction remains held during provider I/O.
                from app.services.routing.intent_router_model import classify
                from app.ai.engine_manager import get_active_engine,provider_scope
                async with asyncio.timeout(30):
                    selected_provider=await get_active_engine()
                    row.telemetry={**row.telemetry,'provider':selected_provider}
                    with provider_scope(selected_provider):
                        t_db=time.monotonic()
                        await reserve_model(db,row)
                        db_ms+=round((time.monotonic()-t_db)*1000)
                        t_llm=time.monotonic()
                        decision,usage=await classify(request.text,context,row.id)
                        llm_ms+=round((time.monotonic()-t_llm)*1000)
                actual_provider=(usage or {}).get('provider') or selected_provider
                failover_from=(usage or {}).get('failover_from')
                failover_reason=(usage or {}).get('failover_reason')
                tel_update={
                    'usage':usage,
                    'selected_provider':(usage or {}).get('selected_provider') or selected_provider,
                    'provider':actual_provider,
                }
                if failover_from:
                    tel_update['failover_from']=failover_from
                    if failover_reason:
                        tel_update['failover_reason']=failover_reason
                    tel_update['free_call']=(actual_provider=='groq' and bool(row.telemetry.get('free_call')))
                row.telemetry={**row.telemetry,**tel_update}
        path_label='route_cache' if route_cache_hit else ('model' if row.telemetry.get('model_attempts') else 'deterministic')
        row.telemetry={**row.telemetry,'path':path_label,
                       'classification_ms':round((time.monotonic()-started)*1000)}
        if decision.intent=='existing_read' and request.intent not in LEGACY_READS:
            raise ValueError('Model cannot request a legacy control')
        if decision.reason=='typed_create_masters' and request.intent!='create_masters':
            raise ValueError('Model cannot spoof a typed master control')
        if decision.reason=='typed_stock_read' and request.intent=='stock_read':
            validate_evidence(decision.model_copy(update={'item_name':'*'}),request.text,context)
        else:validate_evidence(decision,request.text,context)
        if (not route_cache_hit) and row.telemetry.get('model_attempts'):
            from app.services.routing.route_cache import store_cached_route
            t_cache=time.monotonic()
            await store_cached_route(principal.organization_id,request,context,decision)
            cache_ms+=round((time.monotonic()-t_cache)*1000)
        is_read_only=decision.handler in ('domain_read','direct_reply','clarify')
        skip_pre_dispatch_commit=is_read_only and path_label in ('route_cache','deterministic') and llm_ms==0
        t_db=time.monotonic()
        if skip_pre_dispatch_commit:
            if path_label=='deterministic':
                # Preserve direct-call authority revocation check (tested by
                # test_business_router.py:134 on 'hi') while skipping duplicate
                # conversation/company/status queries and the intermediate WAL commit.
                from types import SimpleNamespace
                from app.jobs.task_agent_jobs import principal_for
                await principal_for(db,SimpleNamespace(user_id=principal.user_id,organization_id=principal.organization_id,
                    company_id=context.get('company_id'),state={'session_id':principal.session_id,
                    'company_identity':context.get('company_identity')}))
            row.decision=decision.model_dump(mode='json');row.status='dispatching'
        else:
            await assert_fresh(db,principal,request,context,check_task=(not is_read_only) and decision.handler=='domain_continuation',lock_conversation=not is_read_only)
            current_status=await db.scalar(select(BusinessRoute.status).where(BusinessRoute.id==row.id))
            if current_status not in ('routing','classifying'):raise HTTPException(409,'Routing request no longer current.')
            row.decision=decision.model_dump(mode='json');row.status='dispatching'
            if not is_read_only:
                await db.commit()
                # Recheck after the commit boundary. Domain services own any mutation.
                await assert_fresh(db,principal,request,context,decision.handler=='domain_continuation')
            await db.commit()
        db_ms+=round((time.monotonic()-t_db)*1000)
        t_disp=time.monotonic()
        in_read_dispatch=is_read_only and decision.handler=='domain_read'
        result=await dispatch(db,principal,request,row,decision,context)
        in_read_dispatch=False
        dispatch_ms=round((time.monotonic()-t_disp)*1000)
        sub_timing=result.get('timing') if isinstance(result,dict) else None
        if isinstance(sub_timing,dict):
            db_ms+=int(sub_timing.get('db_ms') or 0)
            cache_ms+=int(sub_timing.get('cache_ms') or 0)
        dates={d.field:d.value for d in decision.report_dates}
        next_context_data={**row.context_data,'foreground_task_id':result.get('task_id') or context.get('task_id')}
        if decision.handler=='domain_read' and decision.intent in ('purchase_history_read','report_read','stock_read','supplier_read','analytics_query'):
            if result.get('status')=='completed' or result.get('detail_limitation'):
                period=result.get('period') or {}
                seed_semantic = result.get('semantic_query')
                if not seed_semantic and decision.intent=='purchase_history_read':
                    seed_filters=[]
                    if result.get('supplier') or decision.party_name:
                        seed_filters.append({'field':'party_name','op':'eq','value':result.get('supplier') or decision.party_name})
                    if result.get('item_name') or decision.item_name:
                        seed_filters.append({'field':'item_name','op':'eq','value':result.get('item_name') or decision.item_name})
                    seed_semantic={
                        'dataset':'purchase_items',
                        'metrics':['total_qty','total_spend','voucher_count'] if decision.ranking=='top_qty' else ['total_spend','total_qty','voucher_count'],
                        'dimensions':['party_name'] if decision.ranking=='top_supplier' else ['item_name'],
                        'filters':seed_filters,
                        'order_by':'total_qty' if decision.ranking=='top_qty' else 'total_spend',
                        'order_dir':'desc',
                        'limit':25,
                        'from_date':period.get('from_date') or dates.get('from_date'),
                        'to_date':period.get('to_date') or dates.get('to_date') or dates.get('as_of'),
                    }
                next_context_data['last_read']={
                    'intent':decision.intent,
                    'company_id':context.get('company_id'),
                    'party_name':result.get('supplier') or decision.party_name,
                    'item_name':result.get('item_name') if 'item_name' in result else decision.item_name,
                    'report':decision.report,
                    'detail_level':decision.detail_level,
                    'ranking':decision.ranking,
                    'from_date':period.get('from_date') or dates.get('from_date'),
                    'to_date':period.get('to_date') or dates.get('to_date') or dates.get('as_of'),
                    **({'semantic_query': seed_semantic} if seed_semantic else {}),
                }
        else:
            next_context_data.pop('last_read', None)
        row.context_data=next_context_data
        row.status='completed';row.result={**result,'route_id':row.id,'router_version':VERSION,'routing_mode':'full' if enabled() else 'conversation_guard'}
    except HTTPException as exc:
        await db.rollback()
        row=await db.get(BusinessRoute,ident,populate_existing=True)
        row.status='failed';row.result={'http_status':exc.status_code,'detail':exc.detail}
        await db.commit()
        raise
    except asyncio.CancelledError:
        async def _release_cancelled():
            await db.rollback()
            stale=await db.get(BusinessRoute,ident,populate_existing=True)
            if stale and stale.status in ('routing','classifying'):
                stale.status='failed'
                stale.result={**clarification('Pichhla request cancel hua. Dobara try kar sakte hain.','routing_cancelled'),'can_retry_routing':True}
                stale.telemetry={**(stale.telemetry or {}),'failure_type':'CancelledError'}
                stale.updated_at=tasks.now()
                await db.commit()
        try:await asyncio.shield(_release_cancelled())
        except BaseException:pass
        raise
    except Exception as exc:
        # Provider failures never silently enter a write workflow or wait loop.
        await db.rollback()
        row=await db.get(BusinessRoute,ident,populate_existing=True)
        if row.status=='dispatching' or in_read_dispatch:
            if (row.decision or {}).get('handler')=='domain_read' or in_read_dispatch:
                if not row.decision and decision is not None:
                    row.decision=decision.model_dump(mode='json')
                row.status='failed'
                row.result={**clarification('Read query abhi process nahi ho paayi. Sawal thoda clear likhkar dubara try karein.','read_dispatch_failed'),'can_retry_routing':True}
                row.telemetry={**row.telemetry,'failure_type':type(exc).__name__}
                row.updated_at=tasks.now();await db.commit()
                return row.result
            # Keep uncertain dispatch distinguishable from classifier failure.
            # Stable route ID lets replay reconcile committed task creation/resume.
            row.result=clarification('Task ka result confirm nahi hua. Status dobara check karein; naya task repeat nahi kiya.','dispatch_uncertain')
            row.telemetry={**row.telemetry,'failure_type':type(exc).__name__}
            row.updated_at=tasks.now();await db.commit()
            return row.result
        reason=getattr(exc,'reason','routing_unavailable')
        from app.ai.groq_gateway import QuotaDeferred
        from app.services.routing.intent_router_model import RoutingNotSent,RoutingOutputError
        if (isinstance(exc,QuotaDeferred) and not exc.sent) or isinstance(exc,RoutingNotSent):
            row.telemetry={**row.telemetry,'reserved_usd':'0','free_call':False,'model_attempts':0}
        message='Message samajhne wali service abhi available nahi hai. Kaam start hua nahi maana gaya; dobara try karein.'
        if isinstance(exc,RoutingOutputError):
            reason='routing_unclear'
            row.telemetry={**row.telemetry,'routing_diagnostic':exc.diagnostic}
            message='Is message ka jawab reliably taiyar nahi hua. Retry karein; koi accounting action nahi hua.'
        elif isinstance(exc,QuotaDeferred):
            p_label=_provider_label(exc,row.telemetry)
            source=f'{p_label} ne request limit ki wajah se roki hai.' if exc.sent else 'Philixa ne available AI quota bachane ke liye request abhi nahi bheji.'
            detail={'minute_quota':'Minute ki capacity busy hai; thodi der baad Retry karein.',
                'daily_quota':'Daily capacity khatam hai; provider reset ke baad Retry karein.',
                'local_cap':'Configured local budget/call cap poora ho gaya hai.',
                'request_too_large':'Message aur context available token capacity se bade hain.',
                'quota_ledger_unavailable':'Quota tracking service abhi available nahi hai.'}.get(reason,'AI service abhi available nahi hai; baad mein Retry karein.')
            message=source+' '+detail+' Koi naya accounting kaam start nahi hua.'
            row.telemetry={**row.telemetry,'quota_source':'provider' if exc.sent else 'local_admission',
                'retry_at':exc.retry_at.isoformat() if exc.retry_at else None}
        elif getattr(exc.__cause__,'code',None) in (401,403):
            status=exc.__cause__.code
            p_label=_provider_label(exc,row.telemetry)
            reason='provider_access_denied' if status==403 else 'provider_authentication_failed'
            message=(f'{p_label} access reject hua (403). Network/VPN ya provider access check karein; details badalne ki zaroorat nahi. Koi accounting action nahi hua.' if status==403 else
                f'{p_label} authentication fail hui (401). Server ki API configuration check karni hogi; koi accounting action nahi hua.')
            row.telemetry={**row.telemetry,'provider_http_status':status}
        elif isinstance(exc,TimeoutError):
            from app.ai.engine_manager import EngineTimeout
            reason='routing_timeout'
            message='Message samajhne mein time limit lag gayi. Koi naya kaam start nahi kiya; dobara try kar sakte hain.'
            if isinstance(exc,EngineTimeout):
                p_label=_provider_label(exc,row.telemetry)
                reason='provider_response_timeout'
                message=f'{p_label} se jawab time limit mein nahi aaya. Retry karein; koi accounting action nahi hua.'
                row.telemetry={**row.telemetry,'provider_timing':exc.diagnostic}
        elif isinstance(exc,RoutingNotSent):
            reason='routing_initializing'
            message='AI routing setup abhi ready nahi hai. Clear help/stock options available hain; naya kaam start nahi kiya.'
        else:
            from app.ai.engine_manager import EngineRequestError
            if isinstance(exc,EngineRequestError):
                reason=exc.code
                row.telemetry={**row.telemetry,'provider_http_status':exc.status,'provider_timing':exc.diagnostic}
                provider_label=_provider_label(exc,row.telemetry)
                message='Selected AI provider abhi available nahi hai. Koi naya accounting kaam start nahi hua; dobara try karein.'
                if exc.status in (502,503,504):
                    reason='provider_temporarily_unavailable'
                    message=f'{provider_label} service abhi temporary available nahi hai ({exc.status}). Thodi der baad Retry karein; koi accounting action nahi hua.'
                elif exc.status==429:
                    reason='provider_rate_limited'
                    message=f'{provider_label} ne request limit ki wajah se roki (429). Baad mein Retry karein; koi accounting action nahi hua.'
        row.status='failed';row.result={**clarification(message,reason),'can_retry_routing':True}
        row.telemetry={**row.telemetry,'failure_type':type(exc).__name__}
    row.updated_at=tasks.now()
    route_ms=round((time.monotonic()-started)*1000)
    row.telemetry={**row.telemetry,'total_ms':route_ms,'route_ms':route_ms,'db_ms':db_ms,'cache_ms':cache_ms,'llm_ms':llm_ms,'dispatch_ms':dispatch_ms}
    await db.commit()
    logger.info(
        'business_route_timing path=%s intent=%s route_ms=%d db_ms=%d cache_ms=%d llm_ms=%d dispatch_ms=%d cache_hit=%s',
        row.telemetry.get('path','unknown'),
        (row.decision or {}).get('intent','unknown'),
        route_ms,db_ms,cache_ms,llm_ms,dispatch_ms,
        bool(row.telemetry.get('route_cache_hit')),
    )
    payload={**row.result,'route_id':row.id,'router_version':VERSION,'routing_mode':'full' if enabled() else 'conversation_guard'}
    return _attach_provider_telemetry(payload,row.telemetry)


async def replay(db,principal,row):
    from app.services.routing.business_conversation_service import scoped_conversation
    if row.conversation_id:await scoped_conversation(db,principal,row.conversation_id)
    if row.context_data.get('company_id'):
        company=await drafts.company_for(db,principal,row.context_data['company_id'])
        if company.identity!=row.context_data.get('company_identity'):raise HTTPException(409,'Native company identity changed.')
    task_id=row.result.get('task_id')
    if task_id:await tasks.scoped(db,principal,task_id)
    if row.status in ('completed','failed'):
        if row.result.get('http_status'):raise HTTPException(row.result['http_status'],row.result['detail'])
        payload={**row.result,'route_id':row.id,'router_version':VERSION,'routing_mode':'full' if enabled() else 'conversation_guard'}
        return _attach_provider_telemetry(payload,row.telemetry)
    # Recover committed task creation by the stable internal route identity.
    task=await db.scalar(select(AgentTask).where(AgentTask.organization_id==principal.organization_id,
        AgentTask.user_id==principal.user_id,AgentTask.request_id==row.id))
    if not task and row.context_data.get('task_id'):
        candidate=await tasks.scoped(db,principal,row.context_data['task_id'])
        if row.id in candidate.state.get('resume_requests',{}):task=candidate
    if task:
        result=tasks.view(task)
        row.result={**result,'route_id':row.id,'router_version':VERSION,'routing_mode':'full' if enabled() else 'conversation_guard'};row.status='completed'
        row.context_data={**row.context_data,'foreground_task_id':task.id}
        await db.commit();return _attach_provider_telemetry(dict(row.result),row.telemetry)
    if row.status!='dispatching' and tasks.now()-row.updated_at>timedelta(seconds=30):
        row.status='failed';row.result=clarification('Pichhli routing complete nahi hui. Koi success assume nahi ki. Naya message bhejein.','routing_interrupted')
        await db.commit();return {**row.result,'route_id':row.id,'router_version':VERSION,'routing_mode':'full' if enabled() else 'conversation_guard'}
    return {**clarification('Ye message process ho raha hai. Is request ko dobara execute nahi kiya.','routing_in_progress'),
            'route_id':row.id,'router_version':VERSION,'routing_mode':'full' if enabled() else 'conversation_guard'}


async def status(db,principal,ident):
    from app.services.tally.tally_business import admin
    admin(principal)
    row=await db.scalar(select(BusinessRoute).where(BusinessRoute.id==ident,
        BusinessRoute.organization_id==principal.organization_id,BusinessRoute.user_id==principal.user_id))
    if not row:raise HTTPException(404,'Routing request unavailable.')
    return await replay(db,principal,row)


async def retry(db,principal,ident,request_id):
    """Explicit retry of classifier failure only. Dispatch is never replayed blindly."""
    from app.services.tally.tally_business import admin
    from app.services.routing.business_command_service import CommandRequest
    admin(principal)
    if not frontdoor_enabled():raise HTTPException(409,'Conversation routing is disabled; send a new message through the current flow.')
    row=await db.scalar(select(BusinessRoute).where(BusinessRoute.id==ident,
        BusinessRoute.organization_id==principal.organization_id,BusinessRoute.user_id==principal.user_id))
    if not row:raise HTTPException(404,'Routing request unavailable.')
    if row.status!='failed' or not row.result.get('can_retry_routing'):
        raise HTTPException(409,'Use status for this request; automatic execution retry is not allowed.')
    original=copy.deepcopy(row.context_data.get('request'))
    if not original:raise HTTPException(409,'Send the message again; legacy request has no retry snapshot.')
    if request_id==original['request_id']:raise HTTPException(422,'Retry needs its own stable request ID.')
    existing=await db.scalar(select(BusinessRoute).where(BusinessRoute.organization_id==principal.organization_id,
        BusinessRoute.user_id==principal.user_id,BusinessRoute.request_id==request_id))
    if existing:
        if existing.context_data.get('request',{}).get('routing_retry_of')!=ident:
            raise HTTPException(409,'Retry ID belongs to another message.')
        return await replay(db,principal,existing)
    original['request_id']=request_id
    original['routing_retry_of']=ident
    if original.get('conversation_id'):
        from app.services.routing.business_conversation_service import scoped_conversation
        conv=await scoped_conversation(db,principal,original['conversation_id'])
        original['conversation_revision']=conv.revision
    # Replay lookup happens inside route before checking current revisions.
    return await route(db,principal,CommandRequest.model_validate(original))
