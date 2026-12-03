from overseas_costing.services import erp_sync_plan_service as plans
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(("previous", "times", "expected"), [
    ("2026-08-01 23:59:59", {}, "2026-08-01 23:59:59"),
    (None, {"R1": "2026-07-31 11:12:13", "R2": "2026-08-01 23:59:50"}, "2026-08-01 23:59:50"),
    (None, {"R1": "2026-08-01 23:59:50", "R2": None}, None),
    (None, {"R1": "2026-08-01 23:59:50"}, None),
])
def test_replaying_delivered_requests_does_not_move_the_batch_to_a_new_push_date(monkeypatch, previous, times, expected):
    saved = {}

    def get_value(doctype, filters, field):
        assert doctype == "Overseas Cost Batch" and field == "writeback_time"
        assert filters == {"name": "B1", "writeback_status": "Success"}
        return previous

    def get_receipts(doctype, *, filters, fields, limit_page_length):
        assert doctype == "Overseas Cost ERP Sync Request" and fields == ["name", "finished_at"]
        assert filters == {"batch": "B1", "name": ["in", ["R1", "R2"]], "status": "SUCCESS"}
        assert limit_page_length == 0
        return [{"name": name, "finished_at": stamp} for name, stamp in times.items()]

    db = SimpleNamespace(get_value=get_value, set_value=lambda dt, n, v, **kw: saved.update(v), commit=lambda: None)
    monkeypatch.setattr(plans, "frappe", SimpleNamespace(db=db, get_all=get_receipts))
    monkeypatch.setattr(plans.batch_service, "_insert_batch_audit_log", lambda **kw: None)
    execution = {"ok": True, "success_count": 0, "skipped_count": 2,
                 "results": [{"name": name, "status": "SUCCESS", "action": "SKIP"} for name in ("R1", "R2")]}
    plans._record_execution_summary({"batch_name": "B1", "version_name": "V1"}, execution)
    assert saved["writeback_status"] == "Success"
    assert saved["writeback_time"] == expected


def test_preview_site_sync_plan_blocks_before_reading_routes_when_batch_is_not_confirmed(monkeypatch) -> None:
    monkeypatch.setattr(
        plans.batch_service,
        "check_writeback_ready",
        lambda batch_name, version_name, **kwargs: {
            "ready": False,
            "batch_name": batch_name,
            "version_name": version_name,
            "blocking_reasons": ["当前批次还没有确认。"],
        },
    )
    monkeypatch.setattr(plans, "_active_routes", lambda: (_ for _ in ()).throw(AssertionError("must not read routes")))

    result = plans.preview_site_sync_plan("B1", "V1")

    assert result["ready"] is False
    assert result["blocking"] == [{"code": "WRITEBACK_READINESS_REQUIRED", "message": "当前批次还没有确认。"}]


def test_preview_loads_active_suppliers_once_for_group_validation(monkeypatch) -> None:
    monkeypatch.setattr(
        plans.batch_service,
        "check_writeback_ready",
        lambda *args, **kwargs: {"ready": True, "batch_name": "B1", "version_name": "V1"},
    )
    monkeypatch.setattr(plans.batch_service, "_build_review_remediation_gate", lambda *args, **kwargs: {"erp_blocked": False})
    monkeypatch.setattr(
        plans.batch_service,
        "_load_erp_push_context",
        lambda *args: {
            "ok": True,
            "batch": {"name": "B1", "confirm_status": "CONFIRMED"},
            "version": {"name": "V1"},
            "items": [],
            "batch_doc_name": "B1",
            "version_name": "V1",
        },
    )
    monkeypatch.setattr(plans, "_active_routes", lambda: [])
    monkeypatch.setattr(plans, "_enabled_sites", lambda: [])
    calls = []
    monkeypatch.setattr(plans, "_active_supplier_names", lambda: calls.append(True) or {"Supplier A"})
    captured = {}
    monkeypatch.setattr(
        plans,
        "build_site_sync_plan",
        lambda **kwargs: captured.update(kwargs) or {"ready": False, "blocking": []},
    )

    plans.preview_site_sync_plan("B1", "V1")

    assert calls == [True]
    assert captured["active_supplier_names"] == {"Supplier A"}


def test_save_site_sync_plan_only_saves_server_recomputed_ready_plan(monkeypatch) -> None:
    monkeypatch.setattr(
        plans,
        "preview_site_sync_plan",
        lambda *args: {"ready": True, "batch_name": "B1", "version_name": "V1", "request_specs": {"ready": True, "requests": []}},
    )
    from overseas_costing.services import erp_sync_ledger_service

    captured = {}
    monkeypatch.setattr(
        erp_sync_ledger_service,
        "save_sync_request_specs",
        lambda specs, version: captured.update({"specs": specs, "version": version}) or {"ok": True, "requests": []},
    )
    audit = {}
    monkeypatch.setattr(plans, "_insert_plan_audit_log", lambda plan, saved: audit.update({"plan": plan, "saved": saved}))

    result = plans.save_site_sync_plan("B1", "V1", "intent-1")

    assert result["saved"] is True
    assert captured == {"specs": {"ready": True, "requests": []}, "version": "V1"}
    assert audit["saved"]["ok"] is True


def test_save_site_sync_plan_never_calls_ledger_for_blocked_plan(monkeypatch) -> None:
    monkeypatch.setattr(plans, "preview_site_sync_plan", lambda *args: {"ready": False, "blocking": [{"code": "ITEM_ROUTE_REQUIRED"}]})
    from overseas_costing.services import erp_sync_ledger_service

    monkeypatch.setattr(
        erp_sync_ledger_service,
        "save_sync_request_specs",
        lambda *args: (_ for _ in ()).throw(AssertionError("must not save blocked plan")),
    )

    result = plans.save_site_sync_plan("B1", "V1")

    assert result["saved"] is False


def test_get_site_sync_requests_resolves_server_batch_before_listing(monkeypatch) -> None:
    monkeypatch.setattr(
        plans.batch_service,
        "_load_erp_push_context",
        lambda batch, version: {"ok": True, "batch_doc_name": "B-REAL", "version_name": "V-REAL"},
    )
    from overseas_costing.services import erp_sync_ledger_service

    monkeypatch.setattr(
        erp_sync_ledger_service,
        "list_sync_requests",
        lambda batch, version, limit: {"ok": True, "items": [{"batch": batch, "version": version}], "total": 1},
    )

    result = plans.get_site_sync_requests("B-alias", "V-alias", limit=20)

    assert result["batch_name"] == "B-REAL"
    assert result["items"] == [{"batch": "B-REAL", "version": "V-REAL"}]
    # 站点级状态与待办由服务端算，页面不再自己从账本行推一遍（认不出站点就是空投影）。
    assert result["erp_work"]["overall"] == "EMPTY"


def test_get_site_sync_requests_attaches_site_level_todos(monkeypatch) -> None:
    monkeypatch.setattr(
        plans.batch_service,
        "_load_erp_push_context",
        lambda batch, version: {"ok": True, "batch_doc_name": "B-REAL", "version_name": "V-REAL"},
    )
    from overseas_costing.services import erp_sync_ledger_service

    monkeypatch.setattr(
        erp_sync_ledger_service,
        "list_sync_requests",
        lambda batch, version, limit: {
            "ok": True,
            "total": 2,
            "items": [
                {"site_code": "PROD", "status": "FAILED", "creation": "2026-09-01 09:00:00.000000", "request_id": "R-1"},
                {"site_code": "ECOM", "status": "RUNNING", "creation": "2026-09-02 09:00:00.000000", "request_id": "R-2"},
            ],
        },
    )

    work = plans.get_site_sync_requests("B1", "V1")["erp_work"]

    assert work["overall"] == "ATTENTION_REQUIRED"
    by_site = {row["site_code"]: row for row in work["sites"]}
    assert by_site["PROD"]["todo"]["action"] == "reconcile_erp"
    assert by_site["ECOM"]["todo"] is None
    assert work["todo_count"] == 1


def test_ledger_failure_is_tolerated_by_the_preview_but_not_hidden_from_the_panel(monkeypatch) -> None:
    """账本读失败时预览仍要出得来（否则看不到为什么推不了），面板那次读取则照实抛。"""

    monkeypatch.setattr(
        plans.batch_service,
        "check_writeback_ready",
        lambda *args, **kwargs: {"ready": True, "batch_name": "B1", "version_name": "V1"},
    )
    monkeypatch.setattr(plans.batch_service, "_build_review_remediation_gate", lambda *args, **kwargs: {"erp_blocked": False})
    monkeypatch.setattr(
        plans.batch_service,
        "_load_erp_push_context",
        lambda *args: {
            "ok": True,
            "batch": {"name": "B1"},
            "version": {"name": "V1"},
            "items": [],
            "batch_doc_name": "B1",
            "version_name": "V1",
        },
    )
    monkeypatch.setattr(plans, "_active_routes", lambda: [])
    monkeypatch.setattr(plans, "_enabled_sites", lambda: [])
    monkeypatch.setattr(plans, "_active_supplier_names", lambda: set())
    monkeypatch.setattr(
        plans,
        "build_site_sync_plan",
        lambda **kwargs: {
            "ready": True,
            "complete": True,
            "blocking": [],
            "cost_result_hash": "H2",
            "request_specs": {"ready": True, "requests": [{"site_code": "PROD"}]},
        },
    )
    from overseas_costing.services import erp_sync_ledger_service

    def boom(*args, **kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(erp_sync_ledger_service, "list_sync_requests", boom)

    work = plans.preview_site_sync_plan("B1", "V1")["erp_work"]
    assert work["current_cost_result_hash"] == "H2"
    assert [row["site_code"] for row in work["sites"]] == ["PROD"]
    # 账本读不到不等于「推过了」，也不等于「同步到位」。
    assert work["sites"][0]["state"] == "NOT_PUSHED"

    with pytest.raises(RuntimeError):
        plans.get_site_sync_requests("B1", "V1")


def test_preview_carries_site_level_erp_work_with_the_current_hash(monkeypatch) -> None:
    """分站点预览要带上站点级待办：站点推的还是旧成本，只有这里才看得出来。"""

    monkeypatch.setattr(
        plans.batch_service,
        "check_writeback_ready",
        lambda *args, **kwargs: {"ready": True, "batch_name": "B1", "version_name": "V1"},
    )
    monkeypatch.setattr(plans.batch_service, "_build_review_remediation_gate", lambda *args, **kwargs: {"erp_blocked": False})
    monkeypatch.setattr(
        plans.batch_service,
        "_load_erp_push_context",
        lambda *args: {
            "ok": True,
            "batch": {"name": "B1", "confirm_status": "CONFIRMED"},
            "version": {"name": "V1"},
            "items": [],
            "batch_doc_name": "B1",
            "version_name": "V1",
        },
    )
    monkeypatch.setattr(plans, "_active_routes", lambda: [])
    monkeypatch.setattr(plans, "_enabled_sites", lambda: [])
    monkeypatch.setattr(plans, "_active_supplier_names", lambda: set())
    monkeypatch.setattr(
        plans,
        "build_site_sync_plan",
        lambda **kwargs: {
            "ready": True,
            "complete": True,
            "blocking": [],
            "cost_result_hash": "H2",
            "request_specs": {"ready": True, "requests": [{"site_code": "PROD"}, {"site_code": "ECOM"}]},
        },
    )
    from overseas_costing.services import erp_sync_ledger_service

    monkeypatch.setattr(
        erp_sync_ledger_service,
        "list_sync_requests",
        lambda batch, version, limit: {
            "ok": True,
            "total": 1,
            "items": [
                {
                    "site_code": "PROD",
                    "status": "SUCCESS",
                    "cost_result_hash": "H1",
                    "creation": "2026-09-01 09:00:00.000000",
                    "request_id": "R-1",
                }
            ],
        },
    )

    work = plans.preview_site_sync_plan("B1", "V1")["erp_work"]

    assert work["current_cost_result_hash"] == "H2"
    by_site = {row["site_code"]: row for row in work["sites"]}
    assert by_site["PROD"]["state"] == "UPDATE_REQUIRED"
    # 本次会推到的站点里，账本没有请求的那个就是「从没推过」。
    assert by_site["ECOM"]["state"] == "NOT_PUSHED"
    assert work["overall"] == "PARTIAL"
    assert work["todo_count"] == 2


def test_project_route_options_use_batch_candidates_and_return_revision_token(monkeypatch) -> None:
    monkeypatch.setattr(
        plans,
        "_active_routes",
        lambda: [
            {"project_collection": "P1", "subsidiary_code": "COMPANY-1", "erp_site": "", "revision": 2},
            {"project_collection": "P2", "subsidiary_code": "COMPANY-2", "erp_site": "S2", "revision": 1},
            {"project_collection": "P2", "subsidiary_code": "COMPANY-X", "erp_site": "S2"},
            {"project_collection": "P3", "subsidiary_code": "COMPANY-3", "erp_site": "", "revision": 4, "ai_match_hint": "宠物用品"},
        ],
    )
    seen = []
    monkeypatch.setattr(
        plans,
        "_batch_project_candidate_names",
        lambda batch_name: seen.append(batch_name) or ["P3"],
    )

    result = plans.list_project_route_options("BATCH-1")

    assert seen == ["BATCH-1"]
    assert [row["project_collection"] for row in result["options"]] == ["P3", "P1"]
    assert result["options"][0] == {
        "project_collection": "P3",
        "subsidiary_code": "COMPANY-3",
        "site_code": "DEEPLINKERP",
        "revision": 4,
        "ai_match_hint": "宠物用品",
        "is_approval_candidate": True,
    }
    assert result["options"][1]["is_approval_candidate"] is False
    assert result["conflicts"] == ["P2"]
    assert len(result["route_revision"]) == 64


def test_project_route_revision_changes_with_hint(monkeypatch) -> None:
    route = {
        "project_collection": "LatinGo拉丁购",
        "subsidiary_code": "LATIN",
        "erp_site": "",
        "revision": 3,
        "ai_match_hint": "宠物用品",
    }
    monkeypatch.setattr(plans, "_active_routes", lambda: [dict(route)])
    monkeypatch.setattr(plans, "_batch_project_candidate_names", lambda _batch: ["LatinGo拉丁购"])
    before = plans.list_project_route_options("B1")["route_revision"]
    route["ai_match_hint"] = "宠物用品、户外用品"
    after = plans.list_project_route_options("B1")["route_revision"]

    assert before != after


def test_batch_project_candidates_read_only_current_version_rows(monkeypatch) -> None:
    calls = []

    class DB:
        def get_value(self, doctype, name, fieldname):
            calls.append((doctype, name, fieldname))
            return "VERSION-2"

    def get_all(doctype, **kwargs):
        calls.append((doctype, kwargs["filters"], tuple(kwargs["fields"])))
        return [
            {"extra_json": '{"project_candidates":[{"id":"D1","name":"P2"},{"id":"D2","name":"P1"}]}'},
            {"extra_json": '{"project_candidates":[{"id":"D3","name":"P2"}]}'},
        ]

    monkeypatch.setattr(plans.batch_service, "_resolve_batch_name", lambda name: "BATCH-REAL")
    monkeypatch.setattr(plans, "frappe", SimpleNamespace(db=DB(), get_all=get_all))

    assert plans._batch_project_candidate_names("BATCH-ALIAS") == ["P2", "P1"]
    assert calls[1][1] == {
        "batch": "BATCH-REAL",
        "version": "VERSION-2",
        "is_excluded": 0,
    }


def test_insert_plan_audit_log_records_created_reused_and_sites(monkeypatch) -> None:
    captured = {}
    monkeypatch.setattr(
        plans.batch_service,
        "_insert_batch_audit_log",
        lambda **values: captured.update(values),
    )

    plans._insert_plan_audit_log(
        {
            "batch_name": "B1",
            "version_name": "V1",
            "request_specs": {
                "requests": [
                    {"site_code": "DEEPLINKERP"},
                    {"site_code": "MEXICO"},
                ]
            },
        },
        {
            "requests": [
                {"action": "CREATE"},
                {"action": "REUSE"},
            ]
        },
    )

    assert captured["batch_doc_name"] == "B1"
    assert captured["field_name"] == "erp_site_sync_plan"
    assert '"created_count": 1' in captured["new_value"]
    assert '"reused_count": 1' in captured["new_value"]
    assert '"sites": ["DEEPLINKERP", "MEXICO"]' in captured["new_value"]


def test_partial_group_execution_never_marks_the_whole_batch_success(monkeypatch) -> None:
    monkeypatch.setattr(plans, "frappe", None)
    monkeypatch.setattr(
        plans,
        "save_site_sync_plan",
        lambda *args, **kwargs: {
            "saved": True,
            "ready": True,
            "complete": False,
            "blocking": [{"code": "ITEM_SUPPLIER_REQUIRED", "stable_line_key": "L2"}],
            "ledger": {"requests": [{"name": "REQ-1"}]},
        },
    )
    from overseas_costing.services import erp_sync_ledger_service

    monkeypatch.setattr(
        erp_sync_ledger_service,
        "execute_saved_sync_requests",
        lambda _requests: {
            "ok": True,
            "success_count": 1,
            "failed_count": 0,
            "uncertain_count": 0,
            "skipped_count": 0,
        },
    )
    recorded = {}
    monkeypatch.setattr(
        plans,
        "_record_execution_summary",
        lambda plan, execution, **kwargs: recorded.update(kwargs),
    )

    result = plans.execute_site_sync_plan("B1", "V1")

    assert result["ok"] is False
    assert result["pushed"] is False
    assert result["queued"] is True
    assert result["retryable"] is True
    assert result["writeback_status"] == "Failed"
    assert "1 个物料组未推送" in result["message"]
    assert recorded["status"] == "Failed"


def test_grouped_push_rows_keep_the_cost_formula_used_by_the_purchase_order() -> None:
    """分组链路的报文行必须带上 cost_formula，否则采购单数量/单价归零。"""

    from overseas_costing.services.erp_client import _build_purchase_order_body
    from overseas_costing.services.erp_sync_service import build_site_sync_plan

    prepared = plans._prepared_items(
        [
            {
                "name": "ITEM-1",
                "stable_line_key": "logistics:abc",
                "material_code": "CW000214",
                "product_name": "狗牌Dog tag",
                "project_collection": "AmigoMart",
                "supplier": "Tiffany",
                "quantity": 1700,
                "actual_shipped_qty": 1700,
                "unit_price": 1.2,
                "purchase_currency": "USD",
                "erp_stock_uom": "PCS",
                "goods_value": 2040,
                "total_cost_rmb": "4795.57",
                "freight_alloc_rmb": 2385.37,
            }
        ]
    )

    assert prepared[0]["cost_formula"]["quantity"] == 1700
    assert prepared[0]["stable_line_key"] == "logistics:abc"
    assert prepared[0]["erp_stock_uom"] == "PCS"

    plan = build_site_sync_plan(
        batch={"name": "B1", "confirm_status": "CONFIRMED"},
        version={"name": "V1"},
        items=prepared,
        routes=[
            {
                "project_collection": "AmigoMart",
                "subsidiary_code": "AmigoMart",
                "erp_site": "",
                "warehouse": "Stores - AMIG",
                "enabled": 1,
                "valid_from": None,
                "valid_to": None,
                "revision": 1,
            }
        ],
        site_configs=[],
        active_supplier_names={"Tiffany"},
    )
    requests = plan["request_specs"]["requests"]
    assert len(requests) == 1
    assert requests[0]["payload"]["warehouse"] == "Stores - AMIG"

    body = _build_purchase_order_body(requests[0]["payload"], {})
    row = body["items"][0]

    assert row["qty"] == 1700
    assert row["rate"] == 1.2
    assert row["warehouse"] == "Stores - AMIG"
    assert row["custom_overseas_comprehensive_amount"] == 4795.57
    assert row["custom_overseas_clearance_alloc_amount"] >= 0
    assert row["custom_overseas_stable_line_key"] == "logistics:abc"


def test_get_site_sync_requests_carries_the_remote_document_links(monkeypatch) -> None:
    """站点账本同时要给出「这批建到了 ERP 的哪张单、点哪里看」。

    远端单号在关联表里、打开地址要按站点接口配置拼，两件事都归服务端；
    这里只守住「按本次账本行的业务键去取」这一个契约。
    """

    monkeypatch.setattr(
        plans.batch_service,
        "_load_erp_push_context",
        lambda batch, version: {"ok": True, "batch_doc_name": "B-REAL", "version_name": "V-REAL"},
    )
    from overseas_costing.services import erp_sync_ledger_service

    monkeypatch.setattr(
        erp_sync_ledger_service,
        "list_sync_requests",
        lambda batch, version, limit: {
            "ok": True,
            "total": 2,
            "items": [
                {"site_code": "PROD", "status": "SUCCESS", "business_key": "BK-1", "creation": "2026-09-01 09:00:00.000000"},
                {"site_code": "PROD", "status": "FAILED", "business_key": "BK-2", "creation": "2026-09-02 09:00:00.000000"},
            ],
        },
    )
    seen = []

    def _remote_documents(batch, *, business_keys=None):
        seen.append((batch, list(business_keys or [])))
        return [
            {
                "site_code": "PROD",
                "documents": [
                    {"name": "PO-1", "doctype": "Purchase Order", "docstatus": 1, "line_count": 3,
                     "url": "https://prod.example.com/desk/purchase-order/PO-1"}
                ],
            }
        ]

    monkeypatch.setattr(erp_sync_ledger_service, "list_remote_documents", _remote_documents)

    result = plans.get_site_sync_requests("B-alias", "V-alias", limit=20)

    assert seen == [("B-REAL", ["BK-1", "BK-2"])]
    assert result["remote_documents"] == [
        {
            "site_code": "PROD",
            "documents": [
                {"name": "PO-1", "doctype": "Purchase Order", "docstatus": 1, "line_count": 3,
                 "url": "https://prod.example.com/desk/purchase-order/PO-1"}
            ],
        }
    ]


def test_get_site_sync_requests_without_push_context_reports_no_remote_documents(monkeypatch) -> None:
    """拿不到推送上下文时按「没有远端单据」返回，页面据此不显示跳转按钮。"""

    monkeypatch.setattr(
        plans.batch_service,
        "_load_erp_push_context",
        lambda batch, version: {"ok": False, "message": "批次不存在"},
    )

    result = plans.get_site_sync_requests("B1", "V1")

    assert result["remote_documents"] == []
    assert result["items"] == []
