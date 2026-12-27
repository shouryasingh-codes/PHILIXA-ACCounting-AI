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
    analytics_schema,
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
    schema = analytics_schema()
    assert schema["type"] == "object"
    assert set(schema["required"]) == {"action", "query", "patch", "clarification"}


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
    from app.services.routing.business_router import _purchase_history_analytics_spec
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
    assert latest_filtered.parties == ["TimeNet"]
    assert latest_filtered.limit == 25

    top_sup = _purchase_history_analytics_spec(_dec("top_supplier"))
    assert top_sup.metrics == ["total_spend", "voucher_count"]
    assert top_sup.dimensions == ["party_name"]
    assert top_sup.order_by == "total_spend"
    assert top_sup.limit == 25

    top_sup_item = _purchase_history_analytics_spec(_dec("top_supplier", item="Cement"))
    assert top_sup_item.metrics == ["total_spend", "total_qty", "voucher_count"]
    assert top_sup_item.dimensions == ["party_name"]
    assert top_sup_item.items == ["Cement"]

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
    assert unranked.parties == ["Sharma Traders"]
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
async def test_dispatch_report_read_item_wise_sales_uses_warehouse_first(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.purchase import purchase_draft_service as drafts
    from app.services.routing import business_router
    from app.services.routing.intent_router import RouteDecision
    from app.services.tally import semantic_query, tally_mcp_service

    company = SimpleNamespace(id="c1", name="Philixa Test")
    principal = SimpleNamespace(organization_id="org-1", user_id="u1")
    decision = RouteDecision(
        intent="report_read",
        relation="standalone",
        handler="domain_read",
        report="get_sales_register",
        detail_level="item_wise",
        reason="test",
    )

    monkeypatch.setattr(drafts, "company_for", AsyncMock(return_value=company))
    monkeypatch.setattr(
        tally_mcp_service,
        "read_report",
        AsyncMock(side_effect=AssertionError("MCP must not be called when warehouse is ready")),
    )
    exec_mock = AsyncMock(
        return_value={
            "warehouse_ready": True,
            "needs_clarification": False,
            "entity_resolutions": [],
            "query": {
                "dataset": "sales_items",
                "metrics": ["total_qty", "total_sales"],
                "dimensions": ["item_name", "unit"],
                "filters": [],
                "order_by": "total_sales",
                "order_dir": "desc",
                "limit": 25,
            },
            "dimensions": ["item_name", "unit"],
            "metrics": ["total_qty", "total_sales"],
            "rows": [{"item_name": "Cement", "unit": "bags", "total_qty": "10.0000", "total_sales": "4500.00"}],
            "totals": {"total_qty": "10.0000", "total_sales": "4500.00"},
            "watermark": {"last_synced_at": "2026-12-22T18:00:00+05:30", "last_voucher_alter_id": 38},
        }
    )
    monkeypatch.setattr(semantic_query, "execute_semantic_query", exec_mock)

    res = await business_router._dispatch_report_read(
        object(),
        principal,
        decision,
        {"company_id": "c1", "company_name": "Philixa Test", "today_date": "2026-12-22"},
    )
    assert res["data_source"] == "warehouse_rls"
    assert res["status"] == "completed"
    assert "Cement" in res["response"]
    assert "₹4,500" in res["response"]
    assert "available nahi hai" not in res["response"]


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
    from app.services.routing import business_router
    from app.services.routing.intent_router import RouteDecision
    from app.services.tally import semantic_query, tally_suppliers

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
        semantic_query,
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
            monkeypatch.setattr(semantic_query, "execute_semantic_query", AsyncMock(side_effect=err))
        else:
            monkeypatch.setattr(
                semantic_query,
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
