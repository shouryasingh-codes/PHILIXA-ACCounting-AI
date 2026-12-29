"""Unit & security tests for SemanticQuery DSL compiler, mixed-unit safety, and multi-turn QueryPatch."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.ai import groq_gateway
from app.services.routing import intent_router_model
from app.services.routing.intent_router import AnalyticsSpec, TimePeriod
from app.services.routing.query_orchestrator import (
    _fallback_purchase_ranking,
    _sanitize_filter_grounding,
    compile_analytics_spec,
    run_analytics_query,
)
from app.services.tally.semantic_query import (
    QueryPatch,
    SemanticFilter,
    SemanticQuery,
    _normalize_business_name,
    _score_group_match,
    apply_query_patch,
    compile_semantic_query,
)


def test_router_payload_stays_under_3000_groq_tokens_with_analytics_query():
    payload = intent_router_model.payload(
        "GST rate wise purchase breakup dikhao",
        {"recent_messages": [], "company_id": "c1", "today_date": "2026-12-14"},
    )
    est = groq_gateway.estimate(payload)
    assert est < 2900, f"Router payload estimated {est} tokens (>= 2900 Phase 2 budget)"


def test_compiler_binds_filters_and_blocks_sql_injection():
    evil = "TimeNet'; DROP TABLE fact_tally_vouchers; --"
    q = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend", "voucher_count"],
        dimensions=["item_name"],
        filters=[SemanticFilter(field="party_name", op="eq", value=evil)],
        from_date="2026-10-01",
        to_date="2026-12-02",
        limit=10,
    )
    sql, params, dims, forced_unit = compile_semantic_query(q)
    assert "DROP TABLE" not in sql
    assert "; --" not in sql
    assert ":p_0" in sql
    assert params["p_0"] == evil.lower()
    assert "v.is_cancelled = FALSE" in sql
    assert "v.is_optional = FALSE" in sql
    assert "v.is_deleted = FALSE" in sql
    assert forced_unit is False
    assert dims == ["item_name"]


def test_mixed_unit_guard_forces_unit_dimension_when_querying_qty():
    q = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_qty", "total_spend"],
        dimensions=["item_name"],
        order_by="total_qty",
    )
    sql, _, eff_dims, forced_unit = compile_semantic_query(q)
    assert forced_unit is True
    assert eff_dims == ["item_name", "unit"]
    assert "COALESCE(i.unit, s.base_unit) AS dim_unit" in sql


def test_invalid_metric_dimension_filter_rejected():
    with pytest.raises(ValidationError):
        SemanticQuery(dataset="stock_balances", metrics=["total_spend"], dimensions=["item_name"])
    with pytest.raises(ValidationError):
        SemanticQuery(dataset="vouchers", metrics=["total_amount"], dimensions=["gst_rate"])
    with pytest.raises(ValidationError):
        SemanticQuery(
            dataset="purchase_items",
            metrics=["total_spend"],
            order_by="total_qty",
        )
    with pytest.raises(ValidationError):
        SemanticFilter(field="party_name", op="in", value="TimeNet")
    with pytest.raises(ValidationError):
        SemanticFilter(field="is_supplier", op="eq", value="not_bool")


def test_multi_turn_apply_query_patch_chain():
    # Turn 1: Top purchased items by spend
    q1 = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend", "total_qty", "voucher_count"],
        dimensions=["item_name"],
        order_by="total_spend",
        limit=10,
    )
    # Turn 2: "Aur pichhle mahine?" (server today = 2026-12-14 -> 2026-11-01..2026-11-30)
    q2 = apply_query_patch(
        q1,
        QueryPatch(set_time_period=TimePeriod(kind="previous_month", quote="pichhle mahine")),
        today_date="2026-12-14",
        message="Aur pichhle mahine?",
    )
    assert q2.from_date == "2026-11-01"
    assert q2.to_date == "2026-11-30"
    assert q2.dimensions == ["item_name"]

    # Turn 3: "Ab sirf TimeNet ka dikhao"
    q3 = apply_query_patch(
        q2,
        QueryPatch(add_or_replace_filters=[SemanticFilter(field="party_name", op="eq", value="TimeNet")]),
        today_date="2026-12-14",
        message="Ab sirf TimeNet ka dikhao",
    )
    assert q3.from_date == "2026-11-01"
    assert len(q3.filters) == 1 and q3.filters[0].value == "TimeNet"

    # Turn 4: Switch dimension to gst_rate and remove party filter
    q4 = apply_query_patch(
        q3,
        QueryPatch(set_dimensions=["gst_rate"], remove_filter_fields=["party_name"]),
        today_date="2026-12-14",
        message="GST rate wise breakup dikhao",
    )
    assert q4.dimensions == ["gst_rate"]
    assert q4.filters == []
    assert q4.from_date == "2026-11-01"


def test_filter_grounding_blocks_unmentioned_entity():
    q = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["item_name"],
        filters=[SemanticFilter(field="party_name", op="eq", value="Secret Competitor")],
    )
    with pytest.raises(ValueError):
        _sanitize_filter_grounding(q, "Sabse zyada kharch kis item pe hua?", None)


def test_analytics_schema_strict_shape():
    schema = intent_router_model.routing_schema()
    assert schema["type"] == "object"
    analytics_def = schema["$defs"]["AnalyticsSpec"]
    assert "filters" in analytics_def["properties"]
    assert "having" in analytics_def["properties"]
    assert set(analytics_def["required"]) == set(analytics_def["properties"])
    for legacy_field in ("parties", "items", "ledger_group", "party_role"):
        assert legacy_field not in analytics_def["properties"]


def test_compile_analytics_spec_and_multi_turn_patch():
    q1 = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend"],
            dimensions=["item_name"],
            order_by="nonexistent_col",
            limit=1,
        )
    )
    assert q1.order_by == "total_spend"
    assert q1.limit == 1

    # Turn 2 follow-up: Aur pichhle mahine?
    q2 = compile_analytics_spec(
        AnalyticsSpec(op="patch"),
        report_dates=[
            {"field": "from_date", "value": "2026-11-01"},
            {"field": "to_date", "value": "2026-11-30"},
        ],
        prior_query=q1,
    )
    assert q2.from_date == "2026-11-01"
    assert q2.to_date == "2026-11-30"
    assert q2.dimensions == ["item_name"]

    # Turn 3 follow-up: Ab sirf TimeNet ka dikhao
    q3 = compile_analytics_spec(
        AnalyticsSpec(op="patch", parties=["TimeNet"]),
        report_dates=[
            {"field": "from_date", "value": "2026-11-01"},
            {"field": "to_date", "value": "2026-11-30"},
        ],
        prior_query=q2,
    )
    assert len(q3.filters) == 1
    assert q3.filters[0].field == "party_name" and q3.filters[0].value == "TimeNet"

    # Top 3 suppliers with party_role='supplier' on purchase_items + multi-party compare
    q_top3 = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend"],
            dimensions=["party_name"],
            party_role="supplier",
            limit=3,
        )
    )
    assert q_top3.filters[0].field == "is_supplier" and q_top3.filters[0].value == "true"

    q_cmp = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend"],
            dimensions=["party_name"],
            parties=["TimeNet", "Sharma Traders"],
        )
    )
    assert q_cmp.filters[0].op == "in"
    assert q_cmp.filters[0].values == ["TimeNet", "Sharma Traders"]

    q_latest = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["voucher_date", "party_name", "item_name"],
        order_by="voucher_date",
        order_dir="desc",
        limit=5,
    )
    sql_latest, _, _, _ = compile_semantic_query(q_latest)
    assert "ORDER BY dim_voucher_date DESC NULLS LAST, met_total_spend DESC NULLS LAST, MAX(v.alter_id) DESC" in sql_latest


def test_phase2_company_profile_ledger_metadata_and_lineage_compilation():
    q_co = compile_analytics_spec(AnalyticsSpec(op="query", dataset="company_profile"))
    assert q_co.dimensions == ["is_gst_on", "gstin", "state", "books_from"]
    sql_co, _, dims_co, _ = compile_semantic_query(q_co)
    assert "FROM tally_sync_watermarks w" in sql_co
    assert "w.company_gstin AS dim_gstin" in sql_co
    assert dims_co == ["is_gst_on", "gstin", "state", "books_from"]

    q_led = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="ledger_balances",
            dimensions=["party_name", "gstin", "state", "gst_registration_type"],
            ledger_group="Fixed Assets",
        )
    )
    sql_led, params_led, _, _ = compile_semantic_query(q_led)
    assert "l.gstin AS dim_gstin" in sql_led
    assert "l.state AS dim_state" in sql_led
    assert "l.gst_registration_type AS dim_gst_registration_type" in sql_led
    assert "COALESCE(l.group_lineage, '') LIKE '%|' || :p_0 || '|%'" in sql_led
    assert params_led["p_0"] == "fixed assets"


def test_phase2_business_name_and_group_fuzzy_scoring():
    assert _normalize_business_name("M/s Ramesh Garments Pvt. Ltd.") == "ramesh garments"
    assert _normalize_business_name("TimeNet Co.") == "timenet"
    assert _score_group_match("fix asset", "fixed assets") >= 0.85
    assert _score_group_match("sundry debetor", "sundry debtors") >= 0.80
    assert _score_group_match("fixed assets", "sundry creditors") < 0.50


def test_fallback_purchase_ranking_preserves_latest_and_earliest():
    q_latest = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_amount", "total_qty"],
        dimensions=["voucher_date", "party_name", "item_name"],
        order_by="voucher_date",
        order_dir="desc",
    )
    assert _fallback_purchase_ranking(q_latest) == "latest"

    q_earliest = q_latest.model_copy(update={"order_dir": "asc"})
    assert _fallback_purchase_ranking(q_earliest) == "earliest"

    q_qty = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_qty"],
        dimensions=["item_name"],
        order_by="total_qty",
        order_dir="desc",
    )
    assert _fallback_purchase_ranking(q_qty) == "top_qty"

    q_sup = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["party_name"],
        order_by="total_spend",
        order_dir="desc",
    )
    assert _fallback_purchase_ranking(q_sup) == "top_supplier"

    q_spend = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["item_name"],
        order_by="total_spend",
        order_dir="desc",
    )
    assert _fallback_purchase_ranking(q_spend) == "top_spend"


def test_compute_purchase_rankings_latest_and_earliest():
    from app.services.tally.supplier_purchase_read import _compute_purchase_rankings

    records = [
        {
            "voucher_id": "v1",
            "entry_date": "2026-08-01",
            "alteration_id": "10",
            "supplier": "TimeNet",
            "item": "Monitor",
            "quantity": "12",
            "unit": "Nos",
            "amount": "326100",
        },
        {
            "voucher_id": "v2",
            "entry_date": "2026-12-10",
            "alteration_id": "25",
            "supplier": "Sharma Traders",
            "item": "Cement",
            "quantity": "5",
            "unit": "bags",
            "amount": "1750",
        },
    ]

    latest = _compute_purchase_rankings(records, "latest")
    assert latest is not None
    assert "Sabse latest purchase" in latest["headline"]
    assert "Sharma Traders" in latest["headline"]
    assert "TimeNet" not in latest["headline"]

    earliest = _compute_purchase_rankings(records, "earliest")
    assert earliest is not None
    assert "Sabse pehli purchase" in earliest["headline"]
    assert "TimeNet" in earliest["headline"]
    assert "Sharma Traders" not in earliest["headline"]


@pytest.mark.asyncio
async def test_run_analytics_query_fallback_passes_latest_ranking(monkeypatch):
    from types import SimpleNamespace
    from app.services.routing import query_orchestrator
    from app.services.tally import supplier_purchase_read

    captured: dict = {}

    async def fake_company_for(_db, _principal, company_id):
        return SimpleNamespace(id=company_id, name="Philixa Test")

    async def fake_execute(_org_id, _company_id, _query, *, today_date=None):
        return {"warehouse_ready": False}

    async def fake_history_read(db, principal, company_id, party, *, item_name=None, from_date=None, to_date=None, ranking=None):
        captured["ranking"] = ranking
        return {
            "response": "Sabse latest purchase (**2026-12-10**) **Sharma Traders** se hui.",
            "data_source": "live",
            "response_kind": "purchase_history",
            "ranking": ranking,
        }

    monkeypatch.setattr(query_orchestrator.drafts, "company_for", fake_company_for)
    monkeypatch.setattr(query_orchestrator, "execute_semantic_query", fake_execute)
    monkeypatch.setattr(supplier_purchase_read, "read", fake_history_read)

    spec = AnalyticsSpec(
        op="query",
        dataset="purchase_items",
        metrics=["total_amount", "total_qty"],
        dimensions=["voucher_date", "party_name", "item_name"],
        order_by="voucher_date",
        order_dir="desc",
        limit=5,
    )
    principal = SimpleNamespace(organization_id="org-1")
    result = await run_analytics_query(
        db=None,
        principal=principal,
        company_id="comp-1",
        message="last stock hamne kis se kharida thaa",
        context={"today_date": "2026-12-19"},
        analytics_spec=spec,
    )
    assert captured["ranking"] == "latest"
    assert result["ranking"] == "latest"
    assert result["status"] == "completed"


def test_resolve_strips_stray_document_fields_for_non_document_intent():
    wire = intent_router_model.WireRoute(
        intent="purchase",
        context_relation="standalone",
        document_fields=["lines"],
    )
    decision = intent_router_model.resolve(
        wire,
        {"today_date": "2026-12-19", "company_id": "c1"},
        "maine cement ke 5bags or kharide per bag 350rs",
    )
    assert decision.intent == "purchase"
    assert decision.handler == "agent"
    assert decision.document_fields == []


def test_compact_context_strips_empty_and_trims_recent_messages():
    ctx = {
        "company_id": "c1",
        "today_date": "2026-12-19",
        "can_continue": False,
        "focused": False,
        "task_id": None,
        "draft_id": "",
        "choices": [],
        "pending_field": None,
        "last_read": {"intent": "analytics_query"},
        "attachment_index": [{"document_id": "d1"}],
        "recent_messages": [
            {"role": "user", "text": f"msg-{i}-" + ("x" * 400)}
            for i in range(6)
        ],
    }
    compacted = intent_router_model._compact_context(ctx)
    assert compacted["company_id"] == "c1"
    assert compacted["can_continue"] is False
    assert compacted["focused"] is False
    assert compacted["last_read"] == {"intent": "analytics_query"}
    assert compacted["attachment_index"] == [{"document_id": "d1"}]
    assert "task_id" not in compacted
    assert "draft_id" not in compacted
    assert "choices" not in compacted
    assert "pending_field" not in compacted
    assert len(compacted["recent_messages"]) == 4
    assert compacted["recent_messages"][0]["text"].startswith("msg-2-")
    assert len(compacted["recent_messages"][0]["text"]) == 300


def test_complete_stock_timeout_separated_from_single_item_timeout(monkeypatch):
    from app.services.tally import tally_stock

    monkeypatch.delenv("PHILIXA_STOCK_READ_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("PHILIXA_COMPLETE_STOCK_TIMEOUT_SECONDS", raising=False)
    assert tally_stock.read_timeout() == 8
    assert tally_stock.complete_stock_timeout() == 22

    monkeypatch.setenv("PHILIXA_COMPLETE_STOCK_TIMEOUT_SECONDS", "30")
    assert tally_stock.complete_stock_timeout() == 30
    assert tally_stock.read_timeout() == 8


def test_format_analytics_response_single_item_avg_rate_headline():
    from app.services.routing.query_orchestrator import _format_analytics_response

    q_single = SemanticQuery(
        dataset="purchase_items",
        metrics=["avg_rate"],
        dimensions=["item_name", "unit"],
        filters=[SemanticFilter(field="item_name", op="eq", value="Cement")],
        order_by="avg_rate",
        order_dir="desc",
        limit=1,
    )
    headline_single, _ = _format_analytics_response(
        "Philixa Test",
        q_single,
        {
            "rows": [{"item_name": "Cement", "unit": "bags", "avg_rate": "350.00"}],
            "dimensions": ["item_name", "unit"],
            "metrics": ["avg_rate"],
            "totals": {},
            "watermark": {"last_synced_at": "2026-12-17T12:11:42+05:30", "last_voucher_alter_id": 38},
        },
    )
    assert headline_single == "**Philixa Test** — **Cement** (Avg Rate): **₹350 / bags**."
    assert "Top " not in headline_single

    q_rank = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_spend"],
        dimensions=["item_name"],
        order_by="total_spend",
        order_dir="desc",
        limit=5,
    )
    headline_rank, _ = _format_analytics_response(
        "Philixa Test",
        q_rank,
        {
            "rows": [
                {"item_name": "Monitor", "total_spend": "91200.00"},
                {"item_name": "Cement", "total_spend": "8750.00"},
            ],
            "dimensions": ["item_name"],
            "metrics": ["total_spend"],
            "totals": {"total_spend": "99950.00"},
            "watermark": {"last_synced_at": "2026-12-17T12:11:42+05:30", "last_voucher_alter_id": 38},
        },
    )
    assert "Top **Monitor**: **₹91,200**" in headline_rank


def test_purchase_history_analytics_spec_all_modes():
    from app.services.routing.query_orchestrator import _purchase_history_analytics_spec
    from app.services.routing.intent_router import RouteDecision

    def _dec(ranking=None, party=None, item=None):
        return RouteDecision(
            intent="purchase_history_read",
            relation="standalone",
            handler="domain_read",
            ranking=ranking,
            party_name=party,
            item_name=item,
            reason="test",
        )

    latest = _purchase_history_analytics_spec(_dec("latest"))
    assert latest.dataset == "purchase_items"
    assert latest.metrics == ["total_amount", "total_qty"]
    assert latest.dimensions == ["voucher_date", "party_name", "item_name"]
    assert latest.order_by == "voucher_date"
    assert latest.order_dir == "desc"
    assert latest.limit == 5

    latest_filtered = _purchase_history_analytics_spec(_dec("latest", party="TimeNet"))
    assert any(f.field == "party_name" and f.op == "eq" and f.value == "TimeNet" for f in latest_filtered.filters)
    assert latest_filtered.limit == 25

    top_sup = _purchase_history_analytics_spec(_dec("top_supplier"))
    assert top_sup.metrics == ["total_spend", "voucher_count"]
    assert top_sup.dimensions == ["party_name"]
    assert top_sup.order_by == "total_spend"
    assert top_sup.limit == 25

    top_sup_item = _purchase_history_analytics_spec(_dec("top_supplier", item="Cement"))
    assert top_sup_item.metrics == ["total_spend", "total_qty", "voucher_count"]
    assert top_sup_item.dimensions == ["party_name"]
    assert any(f.field == "item_name" and f.op == "eq" and f.value == "Cement" for f in top_sup_item.filters)

    top_spend = _purchase_history_analytics_spec(_dec("top_spend"))
    assert top_spend.metrics == ["total_spend", "total_qty"]
    assert top_spend.dimensions == ["item_name", "party_name"]
    assert top_spend.order_by == "total_spend"

    top_qty = _purchase_history_analytics_spec(_dec("top_qty"))
    assert top_qty.metrics == ["total_qty", "total_spend"]
    assert top_qty.dimensions == ["item_name", "party_name"]
    assert top_qty.order_by == "total_qty"

    unranked = _purchase_history_analytics_spec(_dec(None, party="Sharma Traders"))
    assert unranked.metrics == ["total_qty", "total_spend"]
    assert unranked.dimensions == ["party_name", "item_name"]
    assert any(f.field == "party_name" and f.op == "eq" and f.value == "Sharma Traders" for f in unranked.filters)
    assert unranked.order_by == "total_spend"


@pytest.mark.asyncio
async def test_run_analytics_query_preserves_fallback_ranking_on_oserror(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.purchase import purchase_draft_service as drafts
    from app.services.routing import query_orchestrator
    from app.services.tally import supplier_purchase_read

    company = SimpleNamespace(id="c1", name="Philixa Test")
    principal = SimpleNamespace(organization_id="org-1", user_id="u1")
    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=company))
    monkeypatch.setattr(
        query_orchestrator,
        "execute_semantic_query",
        AsyncMock(side_effect=OSError("db unreachable")),
    )

    for expected_ranking in ("top_spend", None):
        hist_mock = AsyncMock(
            return_value={
                "response": "Live fallback ok",
                "data_source": "live",
                "response_kind": "purchase_history",
                "status": "completed",
            }
        )
        monkeypatch.setattr(supplier_purchase_read, "read", hist_mock)
        spec = AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_qty", "total_spend"],
            dimensions=["party_name", "item_name"],
            order_by="total_spend",
            order_dir="desc",
            limit=25,
        )
        res = await run_analytics_query(
            object(),
            principal,
            "c1",
            "sabse jada stock kis se se kharida",
            context={"today_date": "2026-12-22"},
            analytics_spec=spec,
            fallback_ranking=expected_ranking,
        )
        assert res["response_kind"] == "purchase_history"
        assert res["data_source"] == "live"
        assert hist_mock.await_args.kwargs["ranking"] == expected_ranking


@pytest.mark.asyncio
async def test_dispatch_purchase_history_top_supplier_uses_warehouse_first(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.purchase import purchase_draft_service as drafts
    from app.services.routing import business_router, query_orchestrator
    from app.services.routing.intent_router import RouteDecision
    from app.services.tally import supplier_purchase_read

    company = SimpleNamespace(id="c1", name="Philixa Test")
    principal = SimpleNamespace(organization_id="org-1", user_id="u1")
    request = SimpleNamespace(text="sabse jada stock kis se se kharida")
    decision = RouteDecision(
        intent="purchase_history_read",
        relation="standalone",
        handler="domain_read",
        ranking="top_supplier",
        reason="test",
    )

    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=company))
    monkeypatch.setattr(
        supplier_purchase_read,
        "read",
        AsyncMock(side_effect=AssertionError("Live fallback must not run when warehouse is ready")),
    )
    monkeypatch.setattr(
        query_orchestrator,
        "execute_semantic_query",
        AsyncMock(
            return_value={
                "warehouse_ready": True,
                "needs_clarification": False,
                "entity_resolutions": [],
                "query": {
                    "dataset": "purchase_items",
                    "metrics": ["total_spend", "voucher_count"],
                    "dimensions": ["party_name"],
                    "filters": [],
                    "order_by": "total_spend",
                    "order_dir": "desc",
                    "limit": 25,
                },
                "dimensions": ["party_name"],
                "metrics": ["total_spend", "voucher_count"],
                "rows": [{"party_name": "TimeNet", "total_spend": "326100.00", "voucher_count": "1"}],
                "totals": {"total_spend": "326100.00", "voucher_count": "1"},
                "watermark": {"last_synced_at": "2026-12-22T17:53:13+05:30", "last_voucher_alter_id": 38},
            }
        ),
    )

    res = await business_router.dispatch(
        object(),
        principal,
        request,
        object(),
        decision,
        {"company_id": "c1", "today_date": "2026-12-22"},
    )
    assert res["data_source"] == "warehouse_rls"
    assert res["status"] == "completed"
    assert "TimeNet" in res["response"]
    assert "₹3,26,100" in res["response"]


@pytest.mark.asyncio
async def test_dispatch_report_read_item_wise_sales_uses_honest_mcp_disclosure(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.routing import business_router
    from app.services.routing.intent_router import RouteDecision
    from app.services.tally import tally_mcp_service

    principal = SimpleNamespace(organization_id="org-1", user_id="u1")
    decision = RouteDecision(
        intent="report_read",
        relation="standalone",
        handler="domain_read",
        report="get_sales_register",
        detail_level="item_wise",
        reason="test",
    )
    mcp_mock = AsyncMock(
        return_value={
            "capability": "read_result",
            "response": "Sales register — monthly summary",
            "mcp_report": {"title": "Sales register", "columns": ["Month"], "rows": []},
        }
    )
    monkeypatch.setattr(tally_mcp_service, "read_report", mcp_mock)

    res = await business_router._dispatch_report_read(
        object(),
        principal,
        decision,
        {"company_id": "1" * 32, "company_name": "Philixa Test", "today_date": "2026-12-22"},
    )
    assert res["detail_limitation"] == "item_wise_sales_unavailable"
    assert res["period"]["from_date"] == "2026-04-01"
    assert res["period"]["to_date"] == "2026-12-22"
    mcp_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_report_read_item_wise_sales_falls_back_to_mcp(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.routing import business_router
    from app.services.routing.intent_router import RouteDecision
    from app.services.tally import semantic_query, tally_mcp_service

    principal = SimpleNamespace(organization_id="org-1", user_id="u1")
    decision = RouteDecision(
        intent="report_read",
        relation="standalone",
        handler="domain_read",
        report="get_sales_register",
        detail_level="item_wise",
        reason="test",
    )

    mcp_mock = AsyncMock(
        return_value={
            "capability": "unavailable",
            "response": "MCP report unavailable; no live result verified.",
        }
    )
    monkeypatch.setattr(tally_mcp_service, "read_report", mcp_mock)

    for side_effect in (OSError("db down"), None):
        if side_effect is not None:
            monkeypatch.setattr(semantic_query, "execute_semantic_query", AsyncMock(side_effect=side_effect))
        else:
            monkeypatch.setattr(
                semantic_query,
                "execute_semantic_query",
                AsyncMock(return_value={"warehouse_ready": False, "reason": "not_synced"}),
            )
        res = await business_router._dispatch_report_read(
            object(),
            principal,
            decision,
            {"company_id": "1" * 32, "company_name": "Philixa Test", "today_date": "2026-12-22"},
        )
        assert res["detail_limitation"] == "item_wise_sales_unavailable"
        assert res["data_source"] == "unavailable"
        assert res["status"] == "needs_input"
    assert mcp_mock.await_count == 2


@pytest.mark.asyncio
async def test_dispatch_supplier_read_uses_warehouse_first_and_falls_back(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.purchase import purchase_draft_service as drafts
    from app.services.routing import business_router, query_orchestrator
    from app.services.routing.intent_router import RouteDecision
    from app.services.tally import tally_suppliers

    company = SimpleNamespace(id="1" * 32, name="Philixa Test")
    principal = SimpleNamespace(organization_id="org-1", user_id="u1")
    request = SimpleNamespace(text="hamare suppliers kaun hain")
    decision = RouteDecision(
        intent="supplier_read",
        relation="standalone",
        handler="domain_read",
        reason="test",
    )

    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=company))
    monkeypatch.setattr(
        tally_suppliers,
        "read_suppliers",
        AsyncMock(side_effect=AssertionError("Live supplier read must not run when warehouse is ready")),
    )
    monkeypatch.setattr(
        query_orchestrator,
        "execute_semantic_query",
        AsyncMock(
            return_value={
                "warehouse_ready": True,
                "needs_clarification": False,
                "entity_resolutions": [],
                "query": {
                    "dataset": "ledger_balances",
                    "metrics": ["closing_balance"],
                    "dimensions": ["party_name", "parent_group", "gstin", "state"],
                    "filters": [{"field": "is_supplier", "op": "eq", "value": "true"}],
                    "order_by": "party_name",
                    "order_dir": "asc",
                    "limit": 100,
                },
                "dimensions": ["party_name", "parent_group", "gstin", "state"],
                "metrics": ["closing_balance"],
                "rows": [
                    {"party_name": "Sharma Traders", "parent_group": "Sundry Creditors", "gstin": None, "state": "UP", "closing_balance": "8750.00"},
                    {"party_name": "TimeNet", "parent_group": "Sundry Creditors", "gstin": "32AACCT0612L1ZP", "state": None, "closing_balance": "384798.00"},
                ],
                "totals": {"closing_balance": "393548.00"},
                "watermark": {"last_synced_at": "2026-12-26T18:00:00+05:30", "last_voucher_alter_id": 38},
            }
        ),
    )

    res = await business_router.dispatch(
        object(),
        principal,
        request,
        object(),
        decision,
        {"company_id": "1" * 32, "today_date": "2026-12-26"},
    )
    assert res["data_source"] == "warehouse_rls"
    assert res["status"] == "completed"
    assert "2 suppliers" in res["response"]
    assert res["analytics_report"]["total_rows"] == 2

    # Verify fallback when warehouse raises OSError or is not synced
    fallback_mock = AsyncMock(return_value={"response": "Tally live suppliers", "tally_choices": []})
    monkeypatch.setattr(tally_suppliers, "read_suppliers", fallback_mock)
    for err in (OSError("db down"), None):
        if err is not None:
            monkeypatch.setattr(query_orchestrator, "execute_semantic_query", AsyncMock(side_effect=err))
        else:
            monkeypatch.setattr(
                query_orchestrator,
                "execute_semantic_query",
                AsyncMock(return_value={"warehouse_ready": False, "reason": "not_synced"}),
            )
        fb = await business_router.dispatch(
            object(),
            principal,
            request,
            object(),
            decision,
            {"company_id": "1" * 32, "today_date": "2026-12-26"},
        )
        assert fb["response"] == "Tally live suppliers"
    assert fallback_mock.await_count == 2


def test_compile_semantic_query_qty_tie_breaker_uses_spend():
    q = SemanticQuery(
        dataset="purchase_items",
        metrics=["total_qty", "total_spend"],
        dimensions=["item_name"],
        order_by="total_qty",
        order_dir="desc",
        limit=10,
    )
    sql, _, _, _ = compile_semantic_query(q)
    assert "ORDER BY met_total_qty DESC NULLS LAST, met_total_spend DESC NULLS LAST" in sql


def test_format_analytics_response_gst_rate_headline_includes_percent():
    from app.services.routing.query_orchestrator import _format_analytics_response

    q = SemanticQuery(
        dataset="stock_balances",
        metrics=["closing_value", "closing_qty"],
        dimensions=["item_name", "hsn_code", "gst_rate"],
        filters=[SemanticFilter(field="item_name", op="eq", value="Philixa GST TEST Goods18")],
        order_by="closing_value",
        order_dir="desc",
        limit=5,
    )
    headline, _ = _format_analytics_response(
        "Philixa Test",
        q,
        {
            "rows": [{"item_name": "Philixa GST TEST Goods18", "hsn_code": "2523", "gst_rate": "18", "closing_value": "13065.00", "closing_qty": "145.0000"}],
            "dimensions": ["item_name", "hsn_code", "gst_rate"],
            "metrics": ["closing_value", "closing_qty"],
            "totals": {},
            "watermark": {"last_synced_at": "2026-12-26T18:00:00+05:30", "last_voucher_alter_id": 38},
        },
    )
    assert "HSN: **2523**" in headline
    assert "GST Rate: **18%**" in headline


def test_stock_summary_mcp_report_formats_negative_closing_value_as_inr():
    import json
    from app.services.tally import tally_mcp_reports

    payload = {
        "rows": [
            {"NAME": "LED Monitor", "CLOSINGBALANCE": "12 Nos", "CLOSINGVALUE": "-91200"},
            {"NAME": "Processor", "CLOSINGBALANCE": "12 Nos", "CLOSINGVALUE": "-119400.50"},
            {"NAME": "BlankItem", "CLOSINGBALANCE": "0 Nos", "CLOSINGVALUE": ""},
        ]
    }
    res = tally_mcp_reports.display(
        {"content": [{"type": "text", "text": json.dumps(payload)}]},
        "get_stock_summary",
    )
    val_col = res["columns"].index("CLOSINGVALUE")
    assert res["rows"][0][val_col] == "₹91,200"
    assert res["rows"][1][val_col] == "₹1,19,400.50"
    assert res["rows"][2][val_col] == ""
    assert "positive asset magnitude" in (res["note"] or "")


@pytest.mark.asyncio
async def test_sync_tick_skips_periodic_snapshot_when_tally_closed(monkeypatch):
    import json
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.database import session as db_session
    from app.services.tally import tally_sync

    tally_sync._SNAPSHOT_COOLDOWN_UNTIL.clear()
    company = SimpleNamespace(id="c-closed", enabled=True, device_id="dev-1", refresh_requested=False)

    class _FakeDB:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def scalars(self, stmt):
            return SimpleNamespace(all=lambda: ["c-closed"])
        async def get(self, model, ident, populate_existing=False):
            if model is tally_sync.TallyReadCompany:
                return company
            return None
        async def rollback(self): pass
        async def commit(self): pass

    @asynccontextmanager
    async def _fake_lock(_cid):
        yield True

    fake_redis = SimpleNamespace(
        exists=AsyncMock(return_value=1),
        get=AsyncMock(return_value=json.dumps({"tally_state": "closed"})),
        aclose=AsyncMock(),
    )
    capture_mock = AsyncMock(side_effect=AssertionError("capture_snapshot must not run when Tally is closed"))
    monkeypatch.setattr(db_session, "AsyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(tally_sync, "company_lock", _fake_lock)
    monkeypatch.setattr(tally_sync, "capture_snapshot", capture_mock)
    monkeypatch.setattr("app.core.redis.get_redis_client", AsyncMock(return_value=fake_redis))

    # Avoid real scalars returning actions list by patching DB scalars per call
    call_n = {"i": 0}
    orig_scalars = _FakeDB.scalars
    async def _seq_scalars(self, stmt):
        call_n["i"] += 1
        return SimpleNamespace(all=lambda: ["c-closed"] if call_n["i"] == 1 else [])
    _FakeDB.scalars = _seq_scalars

    await tally_sync.sync_tick({})
    capture_mock.assert_not_called()


def test_pr1_gstin_sanitize_state_derivation_and_due_date():
    import xml.etree.ElementTree as ET
    from datetime import date
    from app.services.tally import tally_warehouse_sync as ws

    assert ws._sanitize_gstin(": 08AAACJ1234A1Z5 ") == "08AAACJ1234A1Z5"
    assert ws._sanitize_gstin("  :  ") is None
    assert ws._derive_state_from_gstin("32AACCT0612L1ZP") == "Kerala"
    assert ws._derive_state_from_gstin(": 08AAACJ1234A1Z5") == "Rajasthan"
    assert ws._derive_state_from_gstin("INVALID") is None

    led = ET.fromstring(
        "<LEDGER><GUID>g1</GUID><NAME>TimeNet</NAME><PARENT>Sundry Creditors</PARENT>"
        "<PARTYGSTIN>: 32AACCT0612L1ZP</PARTYGSTIN><CLOSINGBALANCE>-100</CLOSINGBALANCE></LEDGER>"
    )
    norm = ws.normalize_ledger_xml(led)
    assert norm["gstin"] == "32AACCT0612L1ZP"
    assert norm["state"] == "Kerala"

    led_explicit = ET.fromstring(
        "<LEDGER><GUID>g2</GUID><NAME>Override</NAME><PARENT>Sundry Creditors</PARENT>"
        "<PARTYGSTIN>32AACCT0612L1ZP</PARTYGSTIN><STATENAME>Maharashtra</STATENAME></LEDGER>"
    )
    assert ws.normalize_ledger_xml(led_explicit)["state"] == "Maharashtra"

    vdate = date(2026, 11, 2)
    assert ws._parse_due_date(ET.fromstring("<B><BILLCREDITPERIOD>On Demand</BILLCREDITPERIOD></B>"), vdate) == "2026-11-02"
    assert ws._parse_due_date(ET.fromstring("<B><BILLCREDITPERIOD>0 Days</BILLCREDITPERIOD></B>"), vdate) == "2026-11-02"
    assert ws._parse_due_date(ET.fromstring("<B><DUEDATE>20261202</DUEDATE></B>"), vdate) == "2026-12-02"
    assert ws._parse_due_date(ET.fromstring("<B></B>"), vdate) is None


def test_pr1_bills_outstanding_cte_and_excl_gst_headers():
    from datetime import date
    from app.services.routing.query_orchestrator import _METRIC_LABELS, _format_analytics_response
    from app.services.tally.semantic_query import SemanticQuery, compile_semantic_query

    q_bills = SemanticQuery(
        dataset="bills_outstanding",
        metrics=["total_amount", "overdue_amount", "voucher_count"],
        dimensions=["party_name", "bill_ref"],
        from_date="2026-10-01",
        to_date="2026-12-27",
    )
    sql, params, dims, _ = compile_semantic_query(q_bills, today_date="2026-12-27")
    assert "WITH bill_meta AS (" in sql
    assert "effective_due_date" in sql
    assert "bm.bill_date >= :from_date" in sql
    assert "BOOL_OR(bm.has_assumed_due_date) AS _meta_has_assumed_due_date" in sql
    assert isinstance(params["today_date"], date)
    assert params["today_date"] == date(2026, 12, 27)
    assert dims == ["party_name", "bill_ref"]

    _, bill_report = _format_analytics_response(
        "Philixa Test",
        q_bills,
        {
            "rows": [{"party_name": "TimeNet", "bill_ref": "INV-1", "total_amount": "100", "overdue_amount": "100", "voucher_count": "1"}],
            "dimensions": ["party_name", "bill_ref"],
            "metrics": ["total_amount", "overdue_amount", "voucher_count"],
            "totals": {},
            "has_assumed_due_date": True,
            "watermark": {"last_synced_at": "2026-12-27T10:00:00+05:30", "last_voucher_alter_id": 1},
        },
    )
    assert "On-Demand due date" in (bill_report["note"] or "")

    assert _METRIC_LABELS["avg_rate"] == "Avg Rate"
    q_pur = SemanticQuery(dataset="purchase_items", metrics=["total_spend", "avg_rate"], dimensions=["item_name"])
    _, pur_report = _format_analytics_response(
        "Philixa Test",
        q_pur,
        {
            "rows": [{"item_name": "Monitor", "total_spend": "91200.00", "avg_rate": "7600.00"}],
            "dimensions": ["item_name"],
            "metrics": ["total_spend", "avg_rate"],
            "totals": {"total_spend": "91200.00"},
            "watermark": {"last_synced_at": "2026-12-27T10:00:00+05:30", "last_voucher_alter_id": 1},
        },
    )
    assert pur_report["title"] == "Purchase Analytics (excl. GST)"
    assert pur_report["columns"] == ["Item", "Total Spend (excl. GST)", "Avg Rate (excl. GST)"]
    assert "taxable value (excl. GST)" in (pur_report["note"] or "")


@pytest.mark.asyncio
async def test_pr1_sync_tick_post_rollback_backoff_and_kw_timeout(monkeypatch):
    import json
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.database import session as db_session
    from app.services.tally import tally_bridge, tally_sync
    from app.services.tally.tally_connector import TallyError

    # kw-only timeout_seconds must not leak into Redis job JSON
    captured_job = {}
    fake_pipe = SimpleNamespace(
        rpush=lambda *a: None,
        expire=lambda *a: None,
        execute=AsyncMock(),
    )
    @asynccontextmanager
    async def _fake_pipeline(transaction=True):
        yield fake_pipe
    async def _fake_set(k, v, ex=None):
        if k.startswith("tally:job:"):
            captured_job["payload"] = json.loads(v)
            captured_job["ex"] = ex
    fake_redis_bridge = SimpleNamespace(
        exists=AsyncMock(return_value=1),
        set=_fake_set,
        pipeline=_fake_pipeline,
        blpop=AsyncMock(return_value=(b"k", json.dumps({"data": {"ok": True}}).encode())),
        delete=AsyncMock(),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(tally_bridge, "get_redis_client", AsyncMock(return_value=fake_redis_bridge))
    dev = SimpleNamespace(id="d1", organization_id="org1", credential_hash="h1")
    await tally_bridge.request_job(dev, "stock", timeout_seconds=8, company="Co", identity="id1")
    assert "timeout_seconds" not in captured_job["payload"]
    assert captured_job["ex"] == 15

    # Post-rollback MissingGreenlet safety + exponential backoff
    tally_sync._SNAPSHOT_COOLDOWN_UNTIL.clear()
    tally_sync._SNAPSHOT_FAIL_COUNTS.clear()

    class _ExpiredCompany:
        def __init__(self):
            self.id = "c-exp"
            self.enabled = True
            self.device_id = "d1"
            self.refresh_requested = False
            self.expired = False
        def __getattribute__(self, name):
            if name == "id" and object.__getattribute__(self, "expired"):
                raise RuntimeError("MissingGreenlet simulated!")
            return object.__getattribute__(self, name)

    comp = _ExpiredCompany()
    call_n = {"i": 0}
    class _FakeDB:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def scalars(self, stmt):
            call_n["i"] += 1
            return SimpleNamespace(all=lambda: ["c-exp"] if call_n["i"] == 1 else [])
        async def get(self, model, ident, populate_existing=False):
            return comp if model is tally_sync.TallyReadCompany else None
        async def rollback(self):
            comp.expired = True
        async def commit(self): pass

    @asynccontextmanager
    async def _fake_lock(_cid): yield True
    fake_redis_ready = SimpleNamespace(
        exists=AsyncMock(return_value=1),
        get=AsyncMock(return_value=json.dumps({"tally_state": "available"})),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr(db_session, "AsyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(tally_sync, "company_lock", _fake_lock)
    monkeypatch.setattr(tally_sync, "capture_snapshot", AsyncMock(side_effect=TallyError("Helper read timeout")))
    monkeypatch.setattr("app.core.redis.get_redis_client", AsyncMock(return_value=fake_redis_ready))

    await tally_sync.sync_tick({})
    assert tally_sync._SNAPSHOT_FAIL_COUNTS["c-exp"] == 1
    assert "c-exp" in tally_sync._SNAPSHOT_COOLDOWN_UNTIL


@pytest.mark.asyncio
async def test_pr1_capture_snapshot_page_retry_and_stock_fastpath(monkeypatch):
    import hashlib, json
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services.tally import tally_stock, tally_sync
    from app.services.tally.tally_connector import TallyError

    comp = SimpleNamespace(id="c1", organization_id="org1", device_id="d1", name="Co", identity="id1", enabled=True)
    dev = SimpleNamespace(id="d1", organization_id="org1", credential_hash="h1", revoked=False)
    rec = [{"kind": "items", "row": "<STOCKITEM NAME='A'><BASEUNITS>Nos</BASEUNITS></STOCKITEM>"},
           {"kind": "stock", "row": {"item": "A", "unit": "Nos", "raw_quantity": "1 Nos", "quantity": "1"}}]
    h0 = hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest()
    from zoneinfo import ZoneInfo
    stamp = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    manifest = {"company": "Co", "identity": "id1", "as_of": stamp, "generation": "gen1", "hashes": [h0],
                "flags": {"non_gst": False, "cost_centres_enabled": False}, "collected_at": datetime.now(timezone.utc).isoformat()}
    calls = []
    async def _fake_op(db, c, kind, *, device=None, timeout_seconds=None, **params):
        calls.append((kind, timeout_seconds))
        if kind == "snapshot_start":
            return manifest
        if len([x for x in calls if x[0] == "snapshot_page"]) == 1:
            raise TallyError("Helper read timeout; stock unknown.")
        return {"generation": "gen1", "page": 0, "records": rec}

    class _DB:
        async def get(self, model, ident, populate_existing=False): return dev
        async def refresh(self, obj): pass

    monkeypatch.setattr(tally_sync, "operation", _fake_op)
    out = await tally_sync.capture_snapshot(_DB(), comp)
    assert out["items"][0]["item"] == "A"
    assert calls == [("snapshot_start", 18), ("snapshot_page", 8), ("snapshot_page", 8)]

    # Fast-path unit check
    monkeypatch.setattr(tally_stock, "_read_warehouse_stock_fast", AsyncMock(return_value={
        "company_id": "c1", "company": "Co", "status": "all",
        "items": [{"item": "A", "quantity": "5", "unit": "Nos", "raw_quantity": "5 Nos"}],
        "as_of": stamp, "data_source": "warehouse_rls",
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "last_synced_at": datetime.now(timezone.utc).isoformat(),
    }))
    monkeypatch.setattr(tally_stock, "resolve_scope", AsyncMock(return_value=[comp]))
    monkeypatch.setattr(tally_stock, "read_complete_stock", AsyncMock(side_effect=AssertionError("must not hit Tally")))
    monkeypatch.setattr(tally_sync, "saved_snapshot", AsyncMock(return_value=None))
    class _StockDB:
        async def get(self, model, ident): return dev
        async def refresh(self, obj): pass
    principal = SimpleNamespace(organization_id="org1", user_id="u1", role="owner")
    parsed = SimpleNamespace(unsupported_reason=None, godown=None, company_scope="all", company_query=None,
                             company_id=None, item_name="*", live_verify=False)
    res = await tally_stock.read_stock(_StockDB(), principal, parsed)
    assert res["data_source"] == "warehouse_rls"
    assert res["coverage"]["warehouse_checked"] == 1
    assert "Last synced warehouse stock" in res["response"]


def test_pr4_universal_filters_having_strict_compile_and_dates():
    from datetime import date
    from app.services.routing.intent_router import (
        AnalyticsSpec,
        HavingFilter,
        RouteDecision,
        SemanticFilter,
        TimePeriod,
        _extract_explicit_dates,
        resolve_time_period,
        validate_evidence,
    )
    from app.services.routing.query_orchestrator import _format_analytics_response, compile_analytics_spec
    from app.services.tally.semantic_query import SemanticQuery, compile_semantic_query
    from app.ai.engine_manager import gemini_wire_schema
    from app.services.routing.intent_router_model import routing_schema

    # 9 ops + IS NULL unwrapped + IS DISTINCT FROM + HAVING raw expr
    q_dup = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="vouchers",
            metrics=["voucher_count", "total_amount"],
            dimensions=["reference_no", "party_name"],
            filters=[
                SemanticFilter(field="voucher_type", op="eq", value="Purchase"),
                SemanticFilter(field="reference_no", op="is_not_null"),
            ],
            having=[HavingFilter(field="voucher_count", op="gt", value="1")],
        )
    )
    sql_dup, params_dup, _, _ = compile_semantic_query(q_dup)
    assert "(v.reference_no IS NOT NULL)" in sql_dup
    assert "HAVING COUNT(*) > :h_0" in sql_dup
    assert params_dup["h_0"] == 1

    # Empty duplicate check & negative stock headlines
    h_dup, _ = _format_analytics_response(
        "Philixa Test",
        q_dup,
        {"rows": [], "dimensions": ["reference_no", "party_name"], "metrics": ["voucher_count", "total_amount"], "totals": {}, "watermark": {}},
    )
    assert "koi duplicate invoice/reference number nahi mila" in h_dup

    q_neg = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="stock_balances",
            metrics=["closing_qty"],
            dimensions=["item_name"],
            filters=[SemanticFilter(field="closing_qty", op="lt", value="0")],
        )
    )
    h_neg, _ = _format_analytics_response(
        "Philixa Test",
        q_neg,
        {"rows": [], "dimensions": ["item_name", "unit"], "metrics": ["closing_qty"], "totals": {}, "watermark": {}},
    )
    assert "koi negative stock item nahi hai" in h_neg

    # NE uses IS DISTINCT FROM
    q_unreg = SemanticQuery(
        dataset="ledger_balances",
        metrics=["closing_balance"],
        dimensions=["party_name", "gst_registration_type"],
        filters=[SemanticFilter(field="gst_registration_type", op="ne", value="Regular")],
    )
    sql_unreg, _, _, _ = compile_semantic_query(q_unreg)
    assert "IS DISTINCT FROM :p_0" in sql_unreg

    # Strict compile_analytics_spec raises ValueError instead of silent stripping
    with pytest.raises(ValueError):
        compile_analytics_spec(
            AnalyticsSpec(
                op="query",
                dataset="ledger_balances",
                metrics=["closing_balance"],
                dimensions=["hsn_code"],
            )
        )

    # Month-year + FY parsing without _MONTH_MAP
    d_range = _extract_explicit_dates("April 2025 se March 2026")
    assert date(2025, 4, 1) in d_range and date(2026, 3, 31) in d_range
    d_fy = _extract_explicit_dates("FY 2025-26")
    assert date(2025, 4, 1) in d_fy and date(2026, 3, 31) in d_fy
    resolved_tp = resolve_time_period(
        TimePeriod(kind="explicit_range", from_date="2025-04-01", to_date="2026-03-31", quote="April 2025 se March 2026"),
        today="2026-12-27",
        message="April 2025 se  March 2026 ka purchase summary",
    )
    assert [(d.field, d.value) for d in resolved_tp] == [("from_date", "2025-04-01"), ("to_date", "2026-03-31")]

    # Deferred group check allows "unregistered suppliers" -> Sundry Creditors, while route_cache blocks ungrounded group
    dec_grp = RouteDecision(
        intent="analytics_query",
        relation="standalone",
        handler="domain_read",
        analytics=AnalyticsSpec(
            op="query",
            dataset="ledger_balances",
            metrics=["closing_balance"],
            dimensions=["party_name"],
            filters=[SemanticFilter(field="ledger_group", op="eq", value="Sundry Creditors")],
        ),
        reason="test",
    )
    assert validate_evidence(dec_grp, "unregistered suppliers kaun hain", {}) is dec_grp
    with pytest.raises(ValueError):
        validate_evidence(dec_grp, "unregistered suppliers kaun hain", {"_route_cache_check": True})

    # Recursive gemini_wire_schema() restores anyOf and strips None from non-null enum
    wire = routing_schema()
    assert "parties" not in wire["$defs"]["AnalyticsSpec"]["properties"]
    g_schema = gemini_wire_schema(wire)
    def _assert_no_null_in_nonnull_enum(node):
        if isinstance(node, list):
            for x in node: _assert_no_null_in_nonnull_enum(x)
        elif isinstance(node, dict):
            if "enum" in node and isinstance(node["enum"], list) and node.get("type") != "null":
                assert None not in node["enum"]
            for v in node.values(): _assert_no_null_in_nonnull_enum(v)
    _assert_no_null_in_nonnull_enum(g_schema)


@pytest.mark.asyncio
async def test_pr4_symmetric_failover_telemetry_and_dynamic_labels(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.ai import engine_manager, groq_gateway
    from app.services.routing import business_router, intent_router_model as irm

    # Dynamic provider_label & _attach_provider_telemetry
    tel = {"provider": "gemini", "selected_provider": "groq", "failover_from": "groq", "failover_reason": "timeout"}
    attached = business_router._attach_provider_telemetry({}, tel)
    assert attached == {
        "provider": "gemini",
        "provider_label": "Gemini",
        "selected_provider": "groq",
        "failover_from": "groq",
        "failover_reason": "timeout",
    }
    assert business_router._provider_label(engine_manager.EngineTimeout({}, provider="groq"), {"provider": "gemini"}) == "Groq"

    # groq -> gemini TimeoutError failover
    monkeypatch.setattr(irm, "ready", lambda: True)
    monkeypatch.setattr(engine_manager, "get_active_engine", AsyncMock(return_value="groq"))
    monkeypatch.setattr(irm, "get_settings", lambda: SimpleNamespace(gemini_api_key="gk", ai_api_key="k", groq_api_key="k", ai_economy_model="openai/gpt-oss-20b"))
    monkeypatch.setattr(irm, "_classify_groq", AsyncMock(side_effect=TimeoutError("slow")))
    monkeypatch.setattr(irm, "_classify_gemini", AsyncMock(return_value=(
        '{"intent":"help","context_relation":"standalone","conversational_reply":"OK"}',
        {"usage": {"input_tokens": 10}},
    )))
    monkeypatch.setenv("PHILIXA_CROSS_PROVIDER_FAILOVER", "1")
    decision, usage = await irm.classify("help me", {}, "r" * 32)
    assert decision.intent == "help"
    assert usage["provider"] == "gemini"
    assert usage["selected_provider"] == "groq"
    assert usage["failover_from"] == "groq"
    assert usage["failover_reason"] == "timeout"

    # json_validate_failed stays RoutingOutputError (never silently masked by Gemini)
    monkeypatch.setattr(irm, "_classify_groq", AsyncMock(side_effect=irm.RoutingOutputError([{"field": "provider_output", "type": "json_validate_failed"}])))
    gemini_mock = AsyncMock(side_effect=AssertionError("must not mask json_validate_failed"))
    monkeypatch.setattr(irm, "_classify_gemini", gemini_mock)
    with pytest.raises(irm.RoutingOutputError):
        await irm.classify("help me", {}, "r" * 32)


def test_pr41_semantic_filter_normalization_and_company_profile_redirect():
    # Redundant matching value+values on scalar op
    f_gst = SemanticFilter(field="gst_rate", op="eq", value="18", values=["18"])
    assert f_gst.value == "18" and f_gst.values is None

    # Trailing single '%' stripped on gst_rate
    f_gst_pct = SemanticFilter(field="gst_rate", op="eq", value="18%", values=["18"])
    assert f_gst_pct.value == "18" and f_gst_pct.values is None

    # Double '%%' still rejected
    with pytest.raises(ValidationError):
        SemanticFilter(field="gst_rate", op="eq", value="18%%")

    # Conflicting value vs values still rejected
    with pytest.raises(ValidationError):
        SemanticFilter(field="gst_rate", op="eq", value="18", values=["12"])

    # Multi-item values on scalar op still rejected
    with pytest.raises(ValidationError):
        SemanticFilter(field="gst_rate", op="eq", value="18", values=["18", "12"])

    # Empty string value and empty list values normalized for is_null
    f_null = SemanticFilter(field="gstin", op="is_null", value="", values=[])
    assert f_null.value is None and f_null.values is None

    # Non-empty value on is_null still rejected
    with pytest.raises(ValidationError):
        SemanticFilter(field="gstin", op="is_null", value="abc")

    # Redundant matching single-item value on 'in' op normalized
    f_in = SemanticFilter(field="party_name", op="in", value="TimeNet", values=["TimeNet"])
    assert f_in.value is None and f_in.values == ["TimeNet"]

    # company_profile + SemanticFilter(party_name) redirects to ledger_balances & prepends party_name
    q_party = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="company_profile",
            dimensions=["gstin", "state"],
            filters=[SemanticFilter(field="party_name", op="eq", value="TimeNet")],
        )
    )
    assert q_party.dataset == "ledger_balances"
    assert q_party.dimensions == ["party_name", "gstin", "state"]

    # ledger_balances + SemanticFilter(ledger_group) defaults dimensions=['party_name']
    q_grp = compile_analytics_spec(
        AnalyticsSpec(
            op="query",
            dataset="ledger_balances",
            filters=[SemanticFilter(field="ledger_group", op="eq", value="Suspense Account")],
        )
    )
    assert q_grp.dataset == "ledger_balances"
    assert q_grp.dimensions == ["party_name"]


@pytest.mark.asyncio
async def test_pr42_in_filter_group_resolution_and_overdue_headline(monkeypatch):
    from app.services.routing.query_orchestrator import _format_analytics_response
    from app.services.tally import semantic_query as sq

    # Redundant matching value on multi-item 'in' op normalized cleanly
    f_in_multi = SemanticFilter(field="ledger_group", op="in", value="Cash-in-Hand", values=["Cash-in-Hand", "Bank Accounts"])
    assert f_in_multi.value is None and f_in_multi.values == ["Cash-in-Hand", "Bank Accounts"]

    f_in_joined = SemanticFilter(field="ledger_group", op="in", value="Cash-in-Hand, Bank Accounts", values=["Cash-in-Hand", "Bank Accounts"])
    assert f_in_joined.value is None

    # Conflicting unrelated value on 'in' op still rejected
    with pytest.raises(ValidationError):
        SemanticFilter(field="ledger_group", op="in", value="Unrelated", values=["Cash-in-Hand", "Bank Accounts"])

    # resolve_entities() resolves ledger_group with op='in'
    async def _fake_resolve_grp(_db, raw):
        return {"cash": "cash-in-hand", "bank": "bank accounts"}.get(raw.casefold(), raw.casefold())

    monkeypatch.setattr(sq, "_resolve_ledger_group", _fake_resolve_grp)
    q_cash_bank = SemanticQuery(
        dataset="ledger_balances",
        metrics=["closing_balance"],
        dimensions=["party_name"],
        filters=[SemanticFilter(field="ledger_group", op="in", values=["Cash", "Bank"])],
    )
    resolved_q, clar, resolutions = await sq.resolve_entities(None, q_cash_bank)
    assert clar is None
    assert resolved_q.filters[0].values == ["cash-in-hand", "bank accounts"]
    assert len(resolutions) == 2

    # Overdue bills ordered by overdue_days uses 'Oldest overdue' headline (not 'Top ')
    q_ov = SemanticQuery(
        dataset="bills_outstanding",
        metrics=["total_amount"],
        dimensions=["party_name", "overdue_days"],
        order_by="overdue_days",
        order_dir="desc",
    )
    headline_ov, _ = _format_analytics_response(
        "Philixa Test",
        q_ov,
        {
            "rows": [
                {"party_name": "Sharma Traders", "overdue_days": "87", "total_amount": "1750.00"},
                {"party_name": "TimeNet", "overdue_days": "55", "total_amount": "384798.00"},
            ],
            "dimensions": ["party_name", "overdue_days"],
            "metrics": ["total_amount"],
            "totals": {"total_amount": "386548.00"},
            "watermark": {"last_synced_at": "2026-12-22T19:05:44+05:30", "last_voucher_alter_id": 38},
        },
    )
    assert "Oldest overdue:" in headline_ov
    assert "87 days" in headline_ov
    assert "Top " not in headline_ov


@pytest.mark.asyncio
async def test_cl1_b01_group_fuzzy_boundaries_and_missing_group_notice():
    from types import SimpleNamespace
    from app.services.routing.query_orchestrator import _format_analytics_response
    from app.services.tally import semantic_query as sq

    # Distinct CoA groups must never cross-match via shared noise tokens ("accounts", "a/c", etc.)
    for bad_candidate in (
        "sales accounts",
        "purchase accounts",
        "capital account",
        "direct expenses",
        "sundry creditors",
        "sundry debtors",
        "loan accounts",
        "bank od a/c",
    ):
        assert _score_group_match("Bank Accounts", bad_candidate) < 0.72, f"Bank Accounts matched {bad_candidate}"
    assert _score_group_match("Sundry Debtors", "sundry creditors") < 0.72
    assert _score_group_match("Direct Expenses", "indirect expenses") < 0.72
    assert _score_group_match("accounts", "sales accounts") == 0.0

    # Legitimate abbreviations, typos, and noise-token equivalence must still pass
    assert _score_group_match("fix asset", "fixed assets") >= 0.85
    assert _score_group_match("sundry debetor", "sundry debtors") >= 0.80
    assert _score_group_match("debetor", "debtors") >= 0.80
    assert _score_group_match("cash", "cash-in-hand") >= 0.90
    assert _score_group_match("suspense account", "suspense a/c") >= 0.90

    # Real resolve_entities() against a company with Cash-in-Hand, Sales Accounts, Purchase Accounts (no Bank Accounts)
    class _FakeGroupDB:
        async def execute(self, _stmt):
            return SimpleNamespace(
                all=lambda: [
                    ("Cash-in-Hand", "|current assets|cash-in-hand|"),
                    ("Sales Accounts", "|sales accounts|"),
                    ("Purchase Accounts", "|purchase accounts|"),
                ]
            )

    q_cash_bank = SemanticQuery(
        dataset="ledger_balances",
        metrics=["closing_balance"],
        dimensions=["party_name", "parent_group"],
        filters=[SemanticFilter(field="ledger_group", op="in", values=["Cash-in-Hand", "Bank Accounts"])],
    )
    resolved_q, clar, resolutions = await sq.resolve_entities(_FakeGroupDB(), q_cash_bank)
    assert clar is None
    assert "sales accounts" not in resolved_q.filters[0].values
    assert "purchase accounts" not in resolved_q.filters[0].values
    assert "cash-in-hand" in resolved_q.filters[0].values
    assert {"field": "ledger_group", "query": "Bank Accounts", "status": "missing"} in resolutions

    # Mixed result (valid Cash row + missing Bank Accounts group) discloses missing group honestly
    headline_mixed, report_mixed = _format_analytics_response(
        "Philixa Test",
        resolved_q,
        {
            "rows": [{"party_name": "Cash", "parent_group": "Cash-in-Hand", "closing_balance": "0.00"}],
            "dimensions": ["party_name", "parent_group"],
            "metrics": ["closing_balance"],
            "total_rows": 1,
            "truncated": False,
            "totals": {"closing_balance": "0.00"},
            "entity_resolutions": resolutions,
            "missing_groups": ["Bank Accounts"],
            "watermark": {"last_synced_at": "2026-12-28T14:35:43+05:30", "last_voucher_alter_id": 38},
        },
    )
    assert "Bank Accounts group/ledger Tally mein nahi mila" in headline_mixed
    assert "Bank Accounts group/ledger Tally mein nahi mila" in (report_mixed["note"] or "")

    # Empty result for single missing group states explicit missing-group notice
    q_bank_only = SemanticQuery(
        dataset="ledger_balances",
        metrics=["closing_balance"],
        dimensions=["party_name"],
        filters=[SemanticFilter(field="ledger_group", op="eq", value="Bank Accounts")],
    )
    headline_empty, report_empty = _format_analytics_response(
        "Philixa Test",
        q_bank_only,
        {
            "rows": [],
            "dimensions": ["party_name"],
            "metrics": ["closing_balance"],
            "total_rows": 0,
            "truncated": False,
            "totals": {},
            "entity_resolutions": [{"field": "ledger_group", "query": "Bank Accounts", "status": "missing"}],
            "missing_groups": ["Bank Accounts"],
            "watermark": {"last_synced_at": "2026-12-28T14:35:43+05:30", "last_voucher_alter_id": 38},
        },
    )
    assert "Bank Accounts" in headline_empty and "nahi mila" in headline_empty
    assert "Bank Accounts" in (report_empty["note"] or "")


def test_cl1_b02_timeless_gst_items_route_to_stock_balances_not_sales():
    from decimal import Decimal
    from app.services.routing.intent_router import validate_evidence

    ctx = {"today_date": "2026-12-28", "company_id": "c1", "company_name": "Philixa Test"}

    # Exact audit #11 repro: LLM wrongly emits sales_items for timeless GST item catalog query
    wire_sales_mistake = intent_router_model.WireRoute(
        intent="analytics_query",
        analytics=AnalyticsSpec(
            op="query",
            dataset="sales_items",
            metrics=["total_sales"],
            dimensions=["item_name"],
            filters=[SemanticFilter(field="gst_rate", op="eq", value="18%")],
        ),
    )
    dec_fixed = intent_router_model.resolve(wire_sales_mistake, ctx, "18% GST wale items dikhao")
    validate_evidence(dec_fixed, "18% GST wale items dikhao", ctx)
    q_fixed = compile_analytics_spec(dec_fixed.analytics)
    assert q_fixed.dataset == "stock_balances"
    assert "item_name" in q_fixed.dimensions
    assert "gst_rate" in q_fixed.dimensions
    assert any(f.field == "gst_rate" and f.op == "eq" and f.value == "18" for f in q_fixed.filters)
    sql_fixed, params_fixed, _, _ = compile_semantic_query(q_fixed)
    assert "FROM dim_tally_stock_items s" in sql_fixed
    assert params_fixed["p_0"] == Decimal("18")

    # LLM already choosing stock_balances with filter-only dimensions still includes item_name + gst_rate
    wire_stock = intent_router_model.WireRoute(
        intent="analytics_query",
        analytics=AnalyticsSpec(
            op="query",
            dataset="stock_balances",
            metrics=["closing_value", "closing_qty"],
            dimensions=[],
            filters=[SemanticFilter(field="gst_rate", op="eq", value="18")],
        ),
    )
    dec_stock = intent_router_model.resolve(wire_stock, ctx, "18% GST wale items dikhao")
    q_stock = compile_analytics_spec(dec_stock.analytics)
    assert q_stock.dataset == "stock_balances"
    assert q_stock.dimensions == ["item_name", "gst_rate"]

    # HSN catalog query without sales/purchase wording -> stock_balances
    wire_hsn = intent_router_model.WireRoute(
        intent="analytics_query",
        analytics=AnalyticsSpec(
            op="query",
            dataset="sales_items",
            metrics=["total_sales"],
            dimensions=["item_name", "hsn_code"],
            filters=[SemanticFilter(field="hsn_code", op="is_not_null")],
        ),
    )
    dec_hsn = intent_router_model.resolve(wire_hsn, ctx, "HSN wale items dikhao")
    assert dec_hsn.analytics.dataset == "stock_balances"

    # Explicit sales query MUST remain sales_items
    wire_explicit_sales = intent_router_model.WireRoute(
        intent="analytics_query",
        analytics=AnalyticsSpec(
            op="query",
            dataset="sales_items",
            metrics=["total_sales"],
            dimensions=["item_name"],
            filters=[SemanticFilter(field="gst_rate", op="eq", value="18")],
        ),
    )
    dec_sales = intent_router_model.resolve(wire_explicit_sales, ctx, "18% GST wali sales dikhao")
    assert dec_sales.analytics.dataset == "sales_items"

    # Explicit purchase query MUST remain purchase_items
    wire_explicit_pur = intent_router_model.WireRoute(
        intent="analytics_query",
        analytics=AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend"],
            dimensions=["item_name"],
            filters=[SemanticFilter(field="gst_rate", op="eq", value="18")],
        ),
    )
    dec_pur = intent_router_model.resolve(wire_explicit_pur, ctx, "18% GST wali purchase dikhao")
    assert dec_pur.analytics.dataset == "purchase_items"


def test_cl1_b03_top_supplier_ranking_aggregates_by_party_name_only():
    from app.services.routing.query_orchestrator import (
        _format_analytics_response,
        _purchase_history_analytics_spec,
    )

    ctx = {"today_date": "2026-12-28", "company_id": "c1", "company_name": "Philixa Test"}
    msg = "Sabse zyada purchase kis supplier se hui hai?"

    # Path A: supplier_query with ranking="top_spend" -> normalized to "top_supplier"
    wire_sup = intent_router_model.WireRoute(
        intent="supplier_query",
        supplier_question={"data": "purchases", "ranking": "top_spend", "quote": "Sabse zyada purchase kis supplier"},
    )
    dec_sup = intent_router_model.resolve(wire_sup, ctx, msg)
    assert dec_sup.intent == "purchase_history_read"
    assert dec_sup.ranking == "top_supplier"
    spec_sup = _purchase_history_analytics_spec(dec_sup)
    assert spec_sup.dimensions == ["party_name"]
    assert spec_sup.order_by == "total_spend"
    q_sup = compile_analytics_spec(spec_sup)
    headline, report = _format_analytics_response(
        "Philixa Test",
        q_sup,
        {
            "rows": [
                {"party_name": "TimeNet", "total_spend": "326100.00", "voucher_count": "1"},
                {"party_name": "Sharma Traders", "total_spend": "8750.00", "voucher_count": "1"},
            ],
            "dimensions": ["party_name"],
            "metrics": ["total_spend", "voucher_count"],
            "total_rows": 2,
            "truncated": False,
            "totals": {"total_spend": "334850.00", "voucher_count": "2"},
            "watermark": {"last_synced_at": "2026-12-28T14:35:43+05:30", "last_voucher_alter_id": 38},
        },
    )
    assert "Top **TimeNet**: **₹3,26,100**" in headline
    assert "Processor Intel" not in headline
    assert "(excl. GST)" in report["title"]

    # Path B: analytics_query wrongly grouped by item_name + party_name -> normalized to ["party_name"] only
    wire_aq = intent_router_model.WireRoute(
        intent="analytics_query",
        analytics=AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend", "total_qty"],
            dimensions=["item_name", "party_name"],
            order_by="total_spend",
            order_dir="desc",
        ),
    )
    dec_aq = intent_router_model.resolve(wire_aq, ctx, msg)
    assert dec_aq.analytics.dimensions == ["party_name"]
    assert "total_qty" not in dec_aq.analytics.metrics
    assert dec_aq.analytics.order_by == "total_spend"

    # Control 1: item ranking MUST preserve item_name
    wire_item = intent_router_model.WireRoute(
        intent="analytics_query",
        analytics=AnalyticsSpec(
            op="query",
            dataset="purchase_items",
            metrics=["total_spend", "total_qty"],
            dimensions=["item_name", "party_name"],
            order_by="total_spend",
            order_dir="desc",
        ),
    )
    dec_item = intent_router_model.resolve(wire_item, ctx, "Sabse zyada kaunsa item kharida?")
    assert dec_item.analytics.dimensions == ["item_name", "party_name"]

    # Control 2: explicit item breakdown MUST preserve item_name
    dec_breakdown = intent_router_model.resolve(
        wire_item, ctx, "Sabse zyada supplier aur item wise purchase breakdown dikhao"
    )
    assert dec_breakdown.analytics.dimensions == ["item_name", "party_name"]


@pytest.mark.asyncio
async def test_cl1_b04_overdue_bills_true_total_truncation_tiebreak_and_aging_as_of(monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    from decimal import Decimal
    from types import SimpleNamespace
    from app.services.routing.query_orchestrator import _format_analytics_response
    from app.services.tally import semantic_query as sq

    q_ov = SemanticQuery(
        dataset="bills_outstanding",
        metrics=["total_amount", "overdue_amount"],
        dimensions=["party_name", "bill_ref", "overdue_days"],
        order_by="overdue_days",
        order_dir="desc",
        limit=20,
    )
    sql, params, _, _ = compile_semantic_query(q_ov, today_date="2026-12-28")
    assert "COUNT(*) OVER() AS _meta_total_rows" in sql
    assert "SUM(ABS(COALESCE(SUM(vl.amount), 0))) OVER() AS _meta_sum_total_amount" in sql
    assert (
        "ORDER BY dim_overdue_days DESC NULLS LAST, met_overdue_amount DESC NULLS LAST, "
        "dim_party_name ASC NULLS LAST, dim_bill_ref ASC NULLS LAST"
    ) in sql
    assert params["limit_n"] == 20

    # Simulate 20 returned rows out of 25 total (largest bill TimeNet ₹3,84,798 sits in truncated 5 rows)
    fake_rows = [
        {
            "dim_party_name": "Sharma Traders",
            "dim_bill_ref": "B-01",
            "dim_overdue_days": 88,
            "met_total_amount": Decimal("2800.00"),
            "met_overdue_amount": Decimal("2800.00"),
            "_meta_has_assumed_due_date": True,
            "_meta_total_rows": 25,
            "_meta_sum_total_amount": Decimal("411000.20"),
            "_meta_sum_overdue_amount": Decimal("411000.20"),
        },
        {
            "dim_party_name": "Sharma Traders",
            "dim_bill_ref": "B-02",
            "dim_overdue_days": 88,
            "met_total_amount": Decimal("1750.00"),
            "met_overdue_amount": Decimal("1750.00"),
            "_meta_has_assumed_due_date": True,
            "_meta_total_rows": 25,
            "_meta_sum_total_amount": Decimal("411000.20"),
            "_meta_sum_overdue_amount": Decimal("411000.20"),
        },
    ] + [
        {
            "dim_party_name": f"Vendor {i}",
            "dim_bill_ref": f"B-{i+3:02d}",
            "dim_overdue_days": 80 - i,
            "met_total_amount": Decimal("1202.89"),
            "met_overdue_amount": Decimal("1202.89"),
            "_meta_has_assumed_due_date": False,
            "_meta_total_rows": 25,
            "_meta_sum_total_amount": Decimal("411000.20"),
            "_meta_sum_overdue_amount": Decimal("411000.20"),
        }
        for i in range(18)
    ]

    wm = SimpleNamespace(
        last_synced_at=datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc),
        masters_synced_at=datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc),
        last_master_alter_id=10,
        last_voucher_alter_id=38,
    )

    class _FakeRODB:
        async def scalar(self, _stmt):
            return wm

        async def execute(self, _stmt, _params=None):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: fake_rows))

    @asynccontextmanager
    async def _fake_session(_org, _comp):
        yield _FakeRODB()

    monkeypatch.setattr(sq, "analytics_session", _fake_session)
    exec_res = await sq.execute_semantic_query("org-1", "comp-1", q_ov, today_date="2026-12-28")
    assert exec_res["warehouse_ready"] is True
    assert len(exec_res["rows"]) == 20
    assert exec_res["total_rows"] == 25
    assert exec_res["truncated"] is True
    assert exec_res["totals"]["total_amount"] == "411000.20"
    assert exec_res["aging_as_of"] == "2026-12-28"

    headline, report = _format_analytics_response("Philixa Test", q_ov, exec_res)
    assert "Oldest overdue:" in headline
    assert "₹2,800" in headline
    assert "Total (25 rows): **₹4,11,000.20** (showing top 20 of 25 — truncated)" in headline
    assert "Aging as of 2026-12-28" in headline
    assert report["total_rows"] == 25
    assert report["truncated"] is True
    assert report["as_of"] == "2026-12-28"
    assert report["period"] == "As of 2026-12-28 (IST)"
    assert "Showing 20 of 25 matching rows" in (report["note"] or "")
    assert "Overdue aging calculated as of 2026-12-28 (IST)" in (report["note"] or "")


@pytest.mark.asyncio
async def test_cl2_b08_groq_provider_uncertain_and_transport_failover_plus_case_insensitive_quote(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.ai import engine_manager, groq_gateway
    from app.ai.provider import AIExtractionError
    from app.services.purchase.purchase_message import Mention, MessageFields, grounded
    from app.services.routing import intent_router_model as irm

    monkeypatch.setattr(irm, "ready", lambda: True)
    monkeypatch.setattr(engine_manager, "get_active_engine", AsyncMock(return_value="groq"))
    monkeypatch.setattr(
        irm,
        "get_settings",
        lambda: SimpleNamespace(
            gemini_api_key="gk",
            ai_api_key="k",
            groq_api_key="k",
            ai_economy_model="openai/gpt-oss-20b",
        ),
    )
    monkeypatch.setenv("PHILIXA_CROSS_PROVIDER_FAILOVER", "1")
    monkeypatch.setattr(
        irm,
        "_classify_gemini",
        AsyncMock(
            return_value=(
                '{"intent":"help","context_relation":"standalone","conversational_reply":"OK"}',
                {"usage": {"input_tokens": 10}},
            )
        ),
    )

    for exc, expected_reason in (
        (groq_gateway.QuotaDeferred("provider_uncertain", sent=True), "provider_uncertain"),
        (groq_gateway.QuotaDeferred("quota_ledger_unavailable"), "quota_ledger_unavailable"),
        (AIExtractionError("AI provider timed out after 7 seconds."), "timeout"),
        (AIExtractionError("AI provider request failed: connection reset"), "provider_error"),
    ):
        monkeypatch.setattr(irm, "_classify_groq", AsyncMock(side_effect=exc))
        decision, usage = await irm.classify("Trial Balance dikhao", {}, "r" * 32)
        assert decision.intent == "help"
        assert usage["provider"] == "gemini"
        assert usage["selected_provider"] == "groq"
        assert usage["failover_from"] == "groq"
        assert usage["failover_reason"] == expected_reason

    # purchase_message.grounded() accepts case/whitespace differences while rejecting ungrounded quotes
    src_msg = "Sharma Traders se 10 bags Cement 350 ke rate se kharida"
    ok_res = grounded(
        src_msg,
        MessageFields(
            updates=[Mention(path="party_name", value="Sharma Traders", quote="sharma   traders")],
            unsupported_reason=None,
        ),
    )
    assert ok_res == [{"path": "party_name", "value": "Sharma Traders", "quote": "sharma   traders"}]

    with pytest.raises(ValueError, match="Message evidence missing"):
        grounded(
            src_msg,
            MessageFields(
                updates=[Mention(path="party_name", value="TimeNet", quote="TimeNet")],
                unsupported_reason=None,
            ),
        )


@pytest.mark.asyncio
async def test_cl3_b10_ledger_vouchers_auto_resolves_party_and_pnl_receipt_note_note(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services.routing import business_router as br
    from app.services.routing.intent_router import RouteDecision
    from app.services.tally import semantic_query as sq, tally_mcp_service

    captured_calls = []

    async def _fake_read_report(_db, _principal, parsed):
        captured_calls.append(parsed)
        if parsed.mcp_tool == "get_ledger_vouchers":
            return {
                "capability": "read_result",
                "cache_hit": True,
                "mcp_report": {
                    "company": "Philixa Test",
                    "title": "Ledger transactions",
                    "columns": ["Date", "Particulars", "Amount (Dr/Cr)", "Ref GUID"],
                    "rows": [["02-11-2026", "Purchases", "₹3,84,798.00 Cr", "g1"]],
                    "summary_rows": [["", "Net Period Movement", "₹3,84,798.00 Cr", ""]],
                    "total_rows": 1,
                    "note": "Net Period Movement: ₹3,84,798.00 Cr.",
                },
            }
        return {
            "capability": "read_result",
            "mcp_report": {
                "company": "Philixa Test",
                "title": "Profit and loss",
                "columns": ["Ledger", "Group", "Closing balance (Dr/Cr)"],
                "rows": [
                    ["Purchases", "Purchase Accounts", "₹3,49,865.00 Dr"],
                    ["Closing Stock", "Stock-in-Hand", "₹10,000.00 Cr"],
                ],
                "summary_rows": [
                    ["Gross Profit / (Loss) — ledgers + stock", "Trading Summary", "₹3,39,865.00 Dr"],
                ],
                "total_rows": 2,
                "note": "Tally Trading A/c sign convention.",
            },
        }

    monkeypatch.setattr(tally_mcp_service, "read_report", _fake_read_report)
    monkeypatch.setattr(
        sq,
        "resolve_ledger_fuzzy",
        AsyncMock(return_value={"warehouse_ready": True, "ambiguous": False, "matched": {"name": "TimeNet"}}),
    )
    monkeypatch.setattr(
        sq,
        "get_receipt_note_summary_warehouse",
        AsyncMock(return_value={"count": 3, "total_amount": "1950.00"}),
    )

    principal = SimpleNamespace(organization_id="org-1", user_id="u-1", role="owner")
    ctx = {"company_id": "a" * 32, "company_name": "Philixa Test", "company_identity": "id-1", "today_date": "2026-12-28"}

    # 1. party_name=None still auto-resolves "TimeNet ka ledger statement dikhao" with FY default
    d_lv = RouteDecision(intent="report_read", relation="standalone", handler="domain_read", report="get_ledger_vouchers", reason="test")
    res_lv = await br._dispatch_report_read(object(), principal, d_lv, ctx, message="TimeNet ka ledger statement dikhao")
    assert captured_calls[0].mcp_arguments == {"ledgerName": "TimeNet", "from": "01-04-2026", "to": "28-12-2026"}
    assert "Source: Live Tally (cached)" in res_lv["response"]
    assert "Net Period Movement" in res_lv["response"]

    # 2. P&L appends factual Receipt Note disclosure without altering row totals
    d_pl = RouteDecision(intent="report_read", relation="standalone", handler="domain_read", report="get_profit_and_loss", reason="test")
    res_pl = await br._dispatch_report_read(object(), principal, d_pl, ctx, message="Profit and Loss dikhao")
    note = res_pl["mcp_report"]["note"]
    assert "3 posted Receipt Note voucher(s)" in note
    assert "₹1,950" in note
    assert "Gross Profit / (Loss)" in res_pl["response"]
    assert res_pl["mcp_report"]["rows"][0][2] == "₹3,49,865.00 Dr"


@pytest.mark.asyncio
async def test_cl3_b13_route_timing_telemetry_and_deferred_ledger_groups(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services.purchase import purchase_draft_service as drafts
    from app.services.routing import business_router as br, route_cache
    from app.services.routing.business_command_service import CommandRequest
    from app.services.routing.intent_router import RouteDecision
    from app.services.tally import semantic_query as sq

    rows_by_id = {}

    class _FakeRouteDB:
        async def scalar(self, _stmt):
            if not rows_by_id:
                return None
            val = next(iter(rows_by_id.values()))
            return val.status if _FakeRouteDB._last_status_check else val

        _last_status_check = False

        async def execute(self, stmt, _params=None):
            nonlocal rows_by_id
            sql_txt = str(stmt)
            if "INSERT INTO business_routes" in sql_txt:
                p = stmt.compile().params
                r = SimpleNamespace(
                    id=p["id"],
                    organization_id=p["organization_id"],
                    user_id=p["user_id"],
                    conversation_id=p["conversation_id"],
                    request_id=p["request_id"],
                    input_hash=p["input_hash"],
                    status=p["status"],
                    context_data=p["context_data"],
                    decision={},
                    result={},
                    telemetry={},
                    updated_at=datetime.now(timezone.utc),
                )
                rows_by_id[p["id"]] = r
            return SimpleNamespace()

        async def commit(self):
            pass

        async def rollback(self):
            pass

    monkeypatch.setattr(drafts, "list_companies", AsyncMock(return_value={"companies": [{"id": "c" * 32}]}))
    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=SimpleNamespace(id="c" * 32, name="Philixa Test", identity="id-1")))
    monkeypatch.setattr(br, "assert_fresh", AsyncMock())
    monkeypatch.setattr(br, "validate_evidence", lambda *_a, **_k: None)
    monkeypatch.setattr(br, "dispatch", AsyncMock(return_value={"response": "OK", "status": "completed", "timing": {"db_ms": 11, "cache_ms": 3}}))

    grp_mock = AsyncMock(return_value=["Bank Accounts", "Cash-in-Hand"])
    monkeypatch.setattr(sq, "get_known_ledger_groups_warehouse", grp_mock)
    cached_dec = RouteDecision(intent="report_read", relation="standalone", handler="domain_read", report="get_funds_flow", reason="cache")
    monkeypatch.setattr(route_cache, "get_cached_route", AsyncMock(return_value=cached_dec))

    principal = SimpleNamespace(organization_id="org-1", user_id="u-1", session_id="s-1", role="owner")
    db = _FakeRouteDB()

    orig_scalar = db.scalar
    scalar_calls = {"n": 0}
    async def _smart_scalar(stmt):
        scalar_calls["n"] += 1
        s = str(stmt).strip()
        if s.startswith("SELECT business_routes.status") and rows_by_id:
            return next(iter(rows_by_id.values())).status
        return await orig_scalar(stmt)
    db.scalar = _smart_scalar

    req = CommandRequest(text="Funds Flow dikhao", request_id="r" * 32)
    await br.route(db, principal, req)

    # Route cache hit skips the extra FORCE RLS ledger group fetch!
    grp_mock.assert_not_called()
    saved_row = next(iter(rows_by_id.values()))
    tel = saved_row.telemetry
    for k in ("route_ms", "db_ms", "cache_ms", "llm_ms", "dispatch_ms"):
        assert k in tel, f"missing {k}"
    assert tel["db_ms"] >= 11
    assert tel["cache_ms"] >= 3
    assert tel["llm_ms"] == 0
    assert tel["path"] == "route_cache"

    # Now verify LLM cache-miss path DOES call get_known_ledger_groups_warehouse
    rows_by_id.clear()
    monkeypatch.setattr(route_cache, "get_cached_route", AsyncMock(return_value=None))
    monkeypatch.setattr(route_cache, "store_cached_route", AsyncMock(return_value=True))
    async def _fake_reserve(_db, r):
        r.telemetry = {**r.telemetry, "model_attempts": 1}
    monkeypatch.setattr(br, "reserve_model", _fake_reserve)
    from app.services.routing import intent_router_model as irm
    from app.ai import engine_manager
    monkeypatch.setattr(engine_manager, "get_active_engine", AsyncMock(return_value="gemini"))
    monkeypatch.setattr(irm, "classify", AsyncMock(return_value=(cached_dec, {"provider": "gemini"})))
    req2 = CommandRequest(text="Funds Flow dikhao", request_id="q" * 32)
    await br.route(db, principal, req2)
    grp_mock.assert_awaited_once_with("org-1", "c" * 32)
    assert next(iter(rows_by_id.values())).telemetry["path"] == "model"


def test_perf_cl1_groq_routing_schema_flat_strict_and_token_budget():
    from jsonschema import Draft202012Validator
    from app.ai import engine_manager, groq_gateway
    from app.services.routing import intent_router_model as irm

    schema = irm.groq_routing_schema()
    body = irm.payload("Trial Balance dikhao", {})
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["response_format"]["json_schema"]["schema"] == schema

    forbidden_keys = {
        "$defs",
        "$ref",
        "anyOf",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "format",
    }

    def _walk(node, path="root"):
        if isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
            return
        if not isinstance(node, dict):
            return
        for fk in forbidden_keys:
            assert fk not in node, f"forbidden key {fk!r} at {path}"
        t_val = node.get("type")
        is_obj = t_val == "object" or (isinstance(t_val, list) and "object" in t_val)
        if is_obj and isinstance(node.get("properties"), dict):
            assert node.get("additionalProperties") is False, f"additionalProperties missing/true at {path}"
            assert node.get("required") == list(node["properties"]), f"required mismatch at {path}"
        for k, v in node.items():
            _walk(v, f"{path}.{k}")

    _walk(schema)
    Draft202012Validator.check_schema(schema)

    props = schema["properties"]
    for arr_field in ("document_fields", "master_targets", "restrictions", "explicit_fields"):
        assert props[arr_field]["type"] == ["array", "null"], f"{arr_field} must allow null"

    for obj_field in ("supplier_question", "analytics", "time_period"):
        assert props[obj_field]["type"] == ["object", "null"], f"{obj_field} must be nullable object"
        assert isinstance(props[obj_field].get("properties"), dict)
        assert props[obj_field]["additionalProperties"] is False
        assert props[obj_field]["required"] == list(props[obj_field]["properties"])

    a_props = props["analytics"]["properties"]
    for arr_field in ("metrics", "dimensions", "filters", "having"):
        assert a_props[arr_field]["type"] == ["array", "null"], f"analytics.{arr_field} must allow null"
    for bool_field in ("clear_filters", "clear_period"):
        assert a_props[bool_field]["type"] == ["boolean", "null"], f"analytics.{bool_field} must allow null"
    assert a_props["filters"]["items"]["properties"]["values"]["type"] == ["array", "null"]

    # Chesterton's Fence: routing_schema() and gemini_wire_schema() stay untouched.
    base_schema = irm.routing_schema()
    assert "$defs" in base_schema
    g_schema = engine_manager.gemini_wire_schema(base_schema)
    assert g_schema["properties"]["explicit_fields"]["items"]["required"] == ["path", "value", "quote"]

    assert groq_gateway.estimate(body) < 2900


def test_perf_cl1_null_vs_empty_list_differential_equivalence():
    import json
    from jsonschema import Draft202012Validator
    from app.services.routing import intent_router as ir, intent_router_model as irm

    validator = Draft202012Validator(irm.groq_routing_schema())

    cases = [
        (
            "Trial Balance dikhao",
            {
                "intent": "report_read",
                "supplier_question": None,
                "context_relation": "standalone",
                "document_draft_id": None,
                "document_fields": None,
                "master_targets": None,
                "restrictions": None,
                "item_name": None,
                "party_name": None,
                "report": "get_trial_balance",
                "detail_level": None,
                "analytics": None,
                "explicit_fields": None,
                "time_period": None,
                "clarification": None,
                "conversational_reply": None,
            },
            {
                "intent": "report_read",
                "supplier_question": None,
                "context_relation": "standalone",
                "document_draft_id": None,
                "document_fields": [],
                "master_targets": [],
                "restrictions": [],
                "item_name": None,
                "party_name": None,
                "report": "get_trial_balance",
                "detail_level": None,
                "analytics": None,
                "explicit_fields": [],
                "time_period": None,
                "clarification": None,
                "conversational_reply": None,
            },
        ),
        (
            "Cement ka average purchase rate kya hai?",
            {
                "intent": "analytics_query",
                "supplier_question": None,
                "context_relation": "standalone",
                "document_draft_id": None,
                "document_fields": None,
                "master_targets": None,
                "restrictions": None,
                "item_name": None,
                "party_name": None,
                "report": None,
                "detail_level": None,
                "analytics": {
                    "op": "query",
                    "dataset": "purchase_items",
                    "metrics": ["avg_rate"],
                    "dimensions": ["item_name", "unit"],
                    "filters": [{"field": "item_name", "op": "eq", "value": "Cement", "values": None}],
                    "having": None,
                    "order_by": None,
                    "order_dir": None,
                    "limit": None,
                    "clear_filters": None,
                    "clear_period": None,
                },
                "explicit_fields": None,
                "time_period": None,
                "clarification": None,
                "conversational_reply": None,
            },
            {
                "intent": "analytics_query",
                "supplier_question": None,
                "context_relation": "standalone",
                "document_draft_id": None,
                "document_fields": [],
                "master_targets": [],
                "restrictions": [],
                "item_name": None,
                "party_name": None,
                "report": None,
                "detail_level": None,
                "analytics": {
                    "op": "query",
                    "dataset": "purchase_items",
                    "metrics": ["avg_rate"],
                    "dimensions": ["item_name", "unit"],
                    "filters": [{"field": "item_name", "op": "eq", "value": "Cement", "values": None}],
                    "having": [],
                    "order_by": None,
                    "order_dir": None,
                    "limit": None,
                    "clear_filters": False,
                    "clear_period": False,
                },
                "explicit_fields": [],
                "time_period": None,
                "clarification": None,
                "conversational_reply": None,
            },
        ),
    ]

    for prompt, payload_null, payload_empty in cases:
        assert list(validator.iter_errors(payload_null)) == [], f"null payload invalid for {prompt!r}"
        assert list(validator.iter_errors(payload_empty)) == [], f"empty payload invalid for {prompt!r}"

        wire_null = irm.WireRoute.model_validate_json(json.dumps(payload_null))
        wire_empty = irm.WireRoute.model_validate_json(json.dumps(payload_empty))

        dec_null = irm.resolve(wire_null, {}, prompt)
        dec_empty = irm.resolve(wire_empty, {}, prompt)
        ir.validate_evidence(dec_null, prompt, {})
        ir.validate_evidence(dec_empty, prompt, {})
        assert dec_null.model_dump() == dec_empty.model_dump()


@pytest.mark.asyncio
async def test_perf_cl1_bounded_failover_budget_and_sanitized_logging(monkeypatch, caplog):
    import json
    import logging
    import urllib.error
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.ai import engine_manager, groq_gateway
    from app.ai.provider import AIExtractionError
    from app.services.routing import intent_router_model as irm

    monkeypatch.setattr(irm, "ready", lambda: True)
    monkeypatch.setattr(engine_manager, "get_active_engine", AsyncMock(return_value="groq"))
    monkeypatch.setattr(groq_gateway, "enabled", lambda: True)
    monkeypatch.setattr(
        irm,
        "GroqProvider",
        lambda _s: SimpleNamespace(base_url="https://api.groq.com/openai/v1/chat/completions"),
    )
    monkeypatch.setenv("PHILIXA_CROSS_PROVIDER_FAILOVER", "1")
    monkeypatch.delenv("PHILIXA_ROUTER_GROQ_FAILOVER_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("PHILIXA_ROUTER_GROQ_TOTAL_BUDGET_SECONDS", raising=False)

    # Subtest A: Groq-only mode keeps timeout_seconds=7
    monkeypatch.setattr(
        irm,
        "get_settings",
        lambda: SimpleNamespace(
            ai_api_key="sk-secret-key",
            groq_api_key="",
            gemini_api_key="",
            ai_economy_model="openai/gpt-oss-20b",
        ),
    )
    seen_groq_timeouts = []

    def _fake_post_ok(url, payload, headers, timeout_seconds=None, max_attempts=None):
        seen_groq_timeouts.append(timeout_seconds)
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({"intent": "report_read", "report": "get_trial_balance"})
                    },
                }
            ],
            "usage": {"total_tokens": 50},
        }

    monkeypatch.setattr(irm, "_post_json", _fake_post_ok)
    dec_a, _ = await irm.classify("Trial Balance dikhao", {}, "a" * 32)
    assert dec_a.intent == "report_read"
    assert seen_groq_timeouts == [7]

    # Subtest B: Dual-provider failover uses tight budget and sanitized diagnostic log
    monkeypatch.setattr(
        irm,
        "get_settings",
        lambda: SimpleNamespace(
            ai_api_key="sk-secret-key",
            groq_api_key="",
            gemini_api_key="gk-secret",
            ai_economy_model="openai/gpt-oss-20b",
        ),
    )
    seen_groq_timeouts.clear()
    seen_gemini_timeouts = []

    def _fake_post_400(url, payload, headers, timeout_seconds=None, max_attempts=None):
        seen_groq_timeouts.append(timeout_seconds)
        err = AIExtractionError("Groq request rejected: HTTP 400")
        err.status_code = 400
        err.provider_code = "json_validate_failed"
        err.output_structure = {
            "json_valid": True,
            "schema_error_count": 1,
            "schema_errors": [{"path": ["analytics"], "validator": "type"}],
        }
        cause = urllib.error.HTTPError(url, 400, "Bad Request", {}, None)
        raise err from cause

    async def _fake_gemini(message, context, *, timeout_seconds=12):
        seen_gemini_timeouts.append(timeout_seconds)
        return (
            json.dumps({"intent": "report_read", "report": "get_trial_balance"}),
            {"usage": {"input_tokens": 10}},
        )

    monkeypatch.setattr(irm, "_post_json", _fake_post_400)
    monkeypatch.setattr(irm, "_classify_gemini", _fake_gemini)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.services.routing.intent_router_model"):
        dec_b, usage_b = await irm.classify("Trial Balance dikhao", {}, "b" * 32)

    assert dec_b.intent == "report_read"
    assert seen_groq_timeouts == [5]
    assert len(seen_gemini_timeouts) == 1
    assert 4.0 <= seen_gemini_timeouts[0] <= 8.0
    assert usage_b["provider"] == "gemini"
    assert usage_b["selected_provider"] == "groq"
    assert usage_b["failover_from"] == "groq"
    assert usage_b["failover_reason"] == "http_400"

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "groq_router_error" in joined_logs
    assert "status=400" in joined_logs
    assert "provider_code=json_validate_failed" in joined_logs
    assert "schema_errors" in joined_logs
    assert "Trial Balance" not in joined_logs
    assert "sk-secret" not in joined_logs
    assert "gk-secret" not in joined_logs

    # Subtest C: Slow Groq stall near 5.5s leaves remaining <= 6.6s (and >= 4.0s) for Gemini
    clock = {"t": 100.0}

    def _fake_monotonic():
        return clock["t"]

    def _fake_post_slow_400(url, payload, headers, timeout_seconds=None, max_attempts=None):
        clock["t"] += 5.5
        _fake_post_400(url, payload, headers, timeout_seconds=timeout_seconds, max_attempts=max_attempts)

    seen_gemini_timeouts.clear()
    monkeypatch.setattr(irm.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(irm, "_post_json", _fake_post_slow_400)
    await irm.classify("Trial Balance dikhao", {}, "c" * 32)
    assert len(seen_gemini_timeouts) == 1
    assert 4.0 <= seen_gemini_timeouts[0] <= 6.6


@pytest.mark.asyncio
async def test_perf_cl3_stock_warehouse_swr_fresh_stale_expired_and_live_verify(monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.tally import tally_stock, tally_sync, tally_warehouse_sync

    monkeypatch.setenv("PHILIXA_STOCK_WAREHOUSE_TTL_SECONDS", "300")
    monkeypatch.setenv("PHILIXA_STOCK_WAREHOUSE_STALE_TTL_SECONDS", "86400")
    monkeypatch.setenv("PHILIXA_STOCK_STALE_REFRESH_COOLDOWN_SECONDS", "60")
    tally_stock._STALE_REFRESH_LAST_TRIGGERED.clear()

    now_utc = datetime.now(timezone.utc)
    state = {"synced_at": now_utc - timedelta(seconds=60)}

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeRODB:
        async def scalar(self, stmt):
            return SimpleNamespace(
                masters_synced_at=state["synced_at"],
                last_synced_at=state["synced_at"],
                last_master_alter_id=263,
            )

        async def scalars(self, stmt):
            return _FakeScalars([
                SimpleNamespace(name="Cement", closing_qty=Decimal("25.0000"), base_unit="bags", closing_value=Decimal("-8750.00")),
                SimpleNamespace(name="LED Monitor", closing_qty=Decimal("12.0000"), base_unit="Nos", closing_value=Decimal("-91200.00")),
            ])

    @asynccontextmanager
    async def _fake_analytics_session(org_id, comp_id):
        yield _FakeRODB()

    comp = SimpleNamespace(
        id="c1" * 16,
        organization_id="org1",
        name="Philixa Test",
        identity="guid-1",
        device_id="dev1",
        enabled=True,
    )
    dev = SimpleNamespace(id="dev1", organization_id="org1", revoked=False, credential_hash="cred-1")
    update_calls = []

    class _FakeDB:
        async def get(self, model, ident):
            return dev

        async def refresh(self, obj):
            return None

        async def execute(self, stmt):
            update_calls.append(stmt)
            return SimpleNamespace(rowcount=1)

    stamp_ist = now_utc.astimezone(tally_stock.ZoneInfo("Asia/Kolkata")).date().isoformat()
    live_mock = AsyncMock(return_value={
        "company": comp.name,
        "identity": comp.identity,
        "as_of": stamp_ist,
        "items": [{"item": "Cement", "quantity": "30", "unit": "bags", "raw_quantity": "30 bags"}],
    })
    monkeypatch.setattr(tally_warehouse_sync, "analytics_session", _fake_analytics_session)
    monkeypatch.setattr(tally_stock, "resolve_scope", AsyncMock(return_value=[comp]))
    monkeypatch.setattr(tally_stock, "read_complete_stock", live_mock)
    monkeypatch.setattr(tally_sync, "saved_snapshot", AsyncMock(return_value=None))

    principal = SimpleNamespace(organization_id="org1", user_id="u1", role="owner")
    parsed = SimpleNamespace(
        unsupported_reason=None, godown=None, company_scope="all",
        company_query=None, company_id=None, item_name="*", live_verify=False,
    )

    # 1. Fresh (age = 60s <= 300s): warehouse_rls, stale=False, no live read, no refresh UPDATE
    fresh_iso = state["synced_at"].isoformat()
    r_fresh = await tally_stock.read_stock(_FakeDB(), principal, parsed)
    assert r_fresh["data_source"] == "warehouse_rls"
    assert r_fresh["stale"] is False
    assert r_fresh["stock_results"][0]["stale"] is False
    assert r_fresh["stock_results"][0]["synced_at"] == fresh_iso
    assert live_mock.await_count == 0
    assert len(update_calls) == 0

    # 2. Stale within SWR (age = 1800s): serves stale warehouse_rls honestly + 1 throttled refresh UPDATE
    state["synced_at"] = now_utc - timedelta(seconds=1800)
    stale_iso = state["synced_at"].isoformat()
    r_stale = await tally_stock.read_stock(_FakeDB(), principal, parsed)
    assert r_stale["data_source"] == "warehouse_rls"
    assert r_stale["stale"] is True
    assert r_stale["stock_results"][0]["stale"] is True
    assert r_stale["stock_results"][0]["synced_at"] == stale_iso
    assert stale_iso in r_stale["response"]
    assert "stale" in r_stale["response"].casefold()
    assert "fresh warehouse sync" not in r_stale["response"].casefold()
    assert "live tally" not in r_stale["response"].casefold()
    assert live_mock.await_count == 0
    assert len(update_calls) == 1

    # Immediate repeat within 60s cooldown STILL serves stale snapshot without 2nd UPDATE
    r_stale_2 = await tally_stock.read_stock(_FakeDB(), principal, parsed)
    assert r_stale_2["data_source"] == "warehouse_rls"
    assert r_stale_2["stale"] is True
    assert r_stale_2["stock_results"][0]["synced_at"] == stale_iso
    assert live_mock.await_count == 0
    assert len(update_calls) == 1

    # 3. Expired beyond SWR (age = 90000s > 86400s): falls through to live read_complete_stock
    state["synced_at"] = now_utc - timedelta(seconds=90000)
    r_exp = await tally_stock.read_stock(_FakeDB(), principal, parsed)
    assert r_exp["data_source"] == "live"
    assert live_mock.await_count == 1

    # 4. Explicit live_verify=True bypasses even fresh warehouse (age = 10s)
    state["synced_at"] = now_utc - timedelta(seconds=10)
    parsed_live = SimpleNamespace(**{**parsed.__dict__, "live_verify": True})
    r_lv = await tally_stock.read_stock(_FakeDB(), principal, parsed_live)
    assert r_lv["data_source"] == "live"
    assert live_mock.await_count == 2

    # 5. TTL=0 disables warehouse fast path completely
    monkeypatch.setenv("PHILIXA_STOCK_WAREHOUSE_TTL_SECONDS", "0")
    r_off = await tally_stock.read_stock(_FakeDB(), principal, parsed)
    assert r_off["data_source"] == "live"
    assert live_mock.await_count == 3


@pytest.mark.asyncio
async def test_perf_cl3_undated_vs_dated_get_stock_summary_warehouse_and_live(monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.purchase import purchase_draft_service as drafts
    from app.services.routing import business_router
    from app.services.routing.intent_router import ReportDate, RouteDecision
    from app.services.tally import tally_mcp_service, tally_stock, tally_warehouse_sync

    monkeypatch.setenv("PHILIXA_STOCK_WAREHOUSE_TTL_SECONDS", "300")
    monkeypatch.setenv("PHILIXA_STOCK_WAREHOUSE_STALE_TTL_SECONDS", "86400")
    tally_stock._STALE_REFRESH_LAST_TRIGGERED.clear()

    stale_ts = datetime.now(timezone.utc) - timedelta(seconds=1800)
    stale_iso = stale_ts.isoformat()
    state = {"has_data": True}

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeRODB:
        async def scalar(self, stmt):
            if not state["has_data"]:
                return None
            return SimpleNamespace(
                masters_synced_at=stale_ts,
                last_synced_at=stale_ts,
                last_master_alter_id=263,
            )

        async def scalars(self, stmt):
            return _FakeScalars([
                SimpleNamespace(name="LED Monitor", closing_qty=Decimal("12.0000"), base_unit="Nos", closing_value=Decimal("-91200.00")),
            ])

    @asynccontextmanager
    async def _fake_analytics_session(org_id, comp_id):
        yield _FakeRODB()

    comp = SimpleNamespace(
        id="c2" * 16,
        organization_id="org1",
        name="Philixa Test",
        identity="guid-2",
        device_id="dev1",
        enabled=True,
    )
    update_calls = []

    class _FakeDB:
        async def execute(self, stmt):
            update_calls.append(stmt)
            return SimpleNamespace(rowcount=1)

    read_report_mock = AsyncMock(return_value={
        "capability": "read_result",
        "mcp_report": {
            "company": "Philixa Test",
            "title": "Stock summary",
            "columns": ["NAME", "CLOSINGBALANCE", "CLOSINGVALUE"],
            "rows": [["LED Monitor", "12 Nos", "₹91,200"]],
            "total_rows": 1,
            "read_at": datetime.now(timezone.utc).isoformat(),
            "arguments": {"asOf": "28-12-2026"},
        },
    })
    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=comp))
    monkeypatch.setattr(tally_warehouse_sync, "analytics_session", _fake_analytics_session)
    monkeypatch.setattr(tally_mcp_service, "read_report", read_report_mock)

    principal = SimpleNamespace(organization_id="org1", user_id="u1", role="owner")
    ctx = {"company_id": comp.id, "company_name": comp.name, "today_date": "2026-12-28"}

    # 1. Undated get_stock_summary serves stale warehouse analytics_report honestly + triggers refresh
    d_undated = RouteDecision(
        intent="report_read", relation="standalone", handler="domain_read",
        report="get_stock_summary", reason="stock_summary",
    )
    res_wh = await business_router._dispatch_report_read(_FakeDB(), principal, d_undated, ctx, message="Tally stock dikhao")
    assert res_wh["data_source"] == "warehouse_rls"
    assert res_wh["stale"] is True
    assert res_wh["synced_at"] == stale_iso
    assert "analytics_report" in res_wh and "mcp_report" not in res_wh
    assert res_wh["analytics_report"]["stale"] is True
    assert res_wh["analytics_report"]["synced_at"] == stale_iso
    assert res_wh["analytics_report"]["rows"] == [["LED Monitor", "12 Nos", "₹91,200"]]
    assert "Source: Live Tally" not in res_wh["response"]
    assert read_report_mock.await_count == 0
    assert len(update_calls) == 1

    # 2. Dated get_stock_summary MUST stay live
    d_dated = RouteDecision(
        intent="report_read", relation="standalone", handler="domain_read",
        report="get_stock_summary",
        report_dates=[ReportDate(field="as_of", value="2026-12-28", quote="Aaj")],
        reason="dated_stock_summary",
    )
    res_dated = await business_router._dispatch_report_read(_FakeDB(), principal, d_dated, ctx, message="Aaj ki closing Stock Summary dikhao")
    assert res_dated["data_source"] == "live"
    assert "mcp_report" in res_dated
    assert read_report_mock.await_count == 1

    # 3. Explicit live-verify message MUST stay live
    res_live_msg = await business_router._dispatch_report_read(_FakeDB(), principal, d_undated, ctx, message="Abhi live Tally se stock summary verify karo")
    assert res_live_msg["data_source"] == "live"
    assert read_report_mock.await_count == 2

    # 4. Never-synced / empty warehouse falls through cleanly to live MCP read_report
    state["has_data"] = False
    res_empty = await business_router._dispatch_report_read(_FakeDB(), principal, d_undated, ctx, message="Tally stock dikhao")
    assert res_empty["data_source"] == "live"
    assert read_report_mock.await_count == 3


def test_perf_cl4_overdue_bills_grain_live_regex_and_cache_bust():
    from pathlib import Path
    from app.services.routing import business_router
    from app.services.routing.intent_router import AnalyticsSpec
    from app.services.routing.query_orchestrator import _format_analytics_response, compile_analytics_spec
    from app.services.tally.semantic_query import compile_semantic_query

    # 1. Overdue "bills" without party-summary wording deterministically includes bill_ref
    spec_party_days = AnalyticsSpec(
        op="query",
        dataset="bills_outstanding",
        metrics=["total_amount", "overdue_amount"],
        dimensions=["party_name", "overdue_days"],
        order_by="overdue_days",
        order_dir="desc",
        limit=20,
    )
    q_bills = compile_analytics_spec(spec_party_days, message="Kaunse bills overdue hain?")
    assert q_bills.dimensions == ["party_name", "bill_ref", "overdue_days"]
    sql, _, _, _ = compile_semantic_query(q_bills, today_date="2026-12-28")
    assert "bill_ref" in sql
    assert "COUNT(*) OVER() AS _meta_total_rows" in sql
    assert "SUM(ABS(COALESCE(SUM(vl.amount), 0))) OVER() AS _meta_sum_total_amount" in sql
    assert "dim_bill_ref ASC NULLS LAST" in sql

    spec_empty_dims = AnalyticsSpec(
        op="query",
        dataset="bills_outstanding",
        metrics=["total_amount", "overdue_amount"],
        dimensions=[],
        order_by="overdue_days",
        order_dir="desc",
        limit=20,
    )
    q_empty = compile_analytics_spec(spec_empty_dims, message="Kaunse bills overdue hain?")
    assert q_empty.dimensions == ["party_name", "bill_ref", "overdue_days"]

    # Formatted total remains exact ₹4,11,000.20 with total_rows=25 & truncated=True
    rows_20 = [
        {
            "party_name": f"Vendor {i}",
            "bill_ref": f"B-{i + 1:02d}",
            "overdue_days": str(88 - i),
            "total_amount": "1310.11",
            "overdue_amount": "1310.11",
        }
        for i in range(20)
    ]
    headline, report = _format_analytics_response(
        "Philixa Test",
        q_bills,
        {
            "rows": rows_20,
            "dimensions": list(q_bills.dimensions),
            "metrics": list(q_bills.metrics),
            "totals": {"total_amount": "411000.20", "overdue_amount": "411000.20"},
            "total_rows": 25,
            "truncated": True,
            "aging_as_of": "2026-12-28",
            "watermark": {"last_synced_at": "2026-12-28T09:00:00Z", "last_voucher_alter_id": 38},
        },
    )
    assert "₹4,11,000.20" in headline
    assert report["total_rows"] == 25
    assert report["truncated"] is True

    # 2. Party-summary wording keeps party-level grouping (no forced bill_ref)
    spec_party_only = AnalyticsSpec(
        op="query",
        dataset="bills_outstanding",
        metrics=["total_amount", "overdue_amount"],
        dimensions=["party_name"],
        order_by="overdue_amount",
        order_dir="desc",
    )
    for party_msg in (
        "Party-wise overdue bills dikhao",
        "Overdue bills by supplier",
        "Har supplier ke overdue bills total",
    ):
        q_p = compile_analytics_spec(spec_party_only, message=party_msg)
        assert q_p.dimensions == ["party_name"], f"Forced bill_ref for {party_msg!r}"

    # 3. Non-bill wording keeps party-level grouping
    q_non_bill = compile_analytics_spec(spec_party_only, message="Kaunse suppliers ka payment overdue hai?")
    assert q_non_bill.dimensions == ["party_name"]

    # 4. Omitting message remains backwards-compatible
    q_compat = compile_analytics_spec(spec_party_days)
    assert q_compat.dimensions == ["party_name", "overdue_days"]

    # 5. Narrowed _LIVE_STOCK_VERIFY_RE does not trigger on item names like "fresh atta"
    for should_not_match in ("fresh atta", "fresh atta kitna hai", "fresh milk stock"):
        assert not business_router._LIVE_STOCK_VERIFY_RE.search(should_not_match), should_not_match
    for should_match in (
        "fresh stock",
        "fresh tally",
        "fresh read",
        "fresh data",
        "fresh check",
        "live stock",
        "real-time stock",
        "verify stock",
        "abhi live",
        "abhi tally se",
    ):
        assert business_router._LIVE_STOCK_VERIFY_RE.search(should_match), should_match

    # 6. Cache-bust versions in app/web/index.html
    html = Path("app/web/index.html").read_text(encoding="utf-8")
    assert "business-chat.js?v=46" in html
    assert "business-tally.js?v=69" in html
    assert "business-chat.js?v=45" not in html
    assert "business-tally.js?v=68" not in html
