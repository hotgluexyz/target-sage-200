import json

import numpy
import pytest
from hotglue_singer_sdk.exceptions import FatalAPIError

from tests.test_core import SAMPLE_CONFIG
from target_sage_200.client import (
    PROFESSIONAL_BASE_URL,
    STANDARD_BASE_URL,
    RecordMappingError,
    Sage200Sink,
    UnsupportedEndpointError,
    odata_string_literal,
)
from target_sage_200.sinks import (
    CreditNotesSink,
    CustomersSink,
    InvoicesSink,
    ProductCategoriesSink,
    ProductsSink,
    PurchaseCreditNotesSink,
    PurchaseInvoicesSink,
    SalesOrdersSink,
    SalesReturnsSink,
    SuppliersSink,
)
from target_sage_200.target import TargetSage200

SCHEMA = {"type": "object", "properties": {}}


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = str(payload)

    def json(self):
        return self._payload


@pytest.fixture
def target():
    Sage200Sink._cache = {}
    Sage200Sink._tax_codes = {}
    # Copy: the target keeps the dict it is handed, so tests that tweak config
    # would otherwise mutate SAMPLE_CONFIG for every later test.
    return TargetSage200(config=dict(SAMPLE_CONFIG))


def test_odata_string_literal():
    assert odata_string_literal("OSO21") == "'OSO21'"
    assert odata_string_literal("O'Brien") == "'O''Brien'"


def base_url_for(config):
    target = TargetSage200(config={**SAMPLE_CONFIG, **config})
    return ProductCategoriesSink(target, "ProductCategories", SCHEMA, []).base_url


def test_base_url_defaults_to_professional():
    """Every tenant predating the flag was pointed at Professional."""
    assert base_url_for({}) == PROFESSIONAL_BASE_URL


def test_base_url_follows_is_standard():
    assert base_url_for({"is_standard": True}) == STANDARD_BASE_URL
    assert base_url_for({"is_standard": False}) == PROFESSIONAL_BASE_URL


def test_base_url_honors_legacy_is_professional_false():
    assert base_url_for({"is_professional": False}) == STANDARD_BASE_URL
    assert base_url_for({"is_professional": True}) == PROFESSIONAL_BASE_URL


def test_base_url_override_wins_over_the_flag():
    override = "https://api.columbus.sage.com/ie/sage200extra/accounts/v1"
    assert base_url_for({"base_url": override, "is_standard": True}) == override


def test_blank_base_url_falls_back_to_the_flag():
    """Existing connector configs carry base_url as an empty string."""
    assert base_url_for({"base_url": ""}) == PROFESSIONAL_BASE_URL
    assert base_url_for({"base_url": "", "is_standard": True}) == STANDARD_BASE_URL


ON_PREM_BASE_URL = "https://afl-sage01:10443/Sage200NativeAPI/api/v1"


class RouteMissResponse:
    status_code = 404
    text = (
        '{"Message":"No HTTP resource was found that matches the request URI '
        f"'{ON_PREM_BASE_URL}/sop_returns'.\"}}"
    )

    def __init__(self, base_url):
        self.url = f"{base_url}/sop_returns?%24filter=analysis_code_8+eq+%27F1%27"


def route_miss_message(config):
    target = TargetSage200(config={**SAMPLE_CONFIG, **config})
    sink = SalesReturnsSink(target, "SalesReturns", SCHEMA, [])
    with pytest.raises(UnsupportedEndpointError) as excinfo:
        sink.validate_response(RouteMissResponse(sink.base_url))
    return str(excinfo.value)


def test_route_miss_on_professional_points_at_installed_version():
    message = route_miss_message({})
    assert "Professional may not support this endpoint: sop_returns" in message
    assert "check your Professional installation version" in message


def test_route_miss_on_standard_keeps_the_sage_message():
    message = route_miss_message({"is_standard": True})
    assert message == RouteMissResponse.text


def test_route_miss_on_prem_base_url_is_professional():
    message = route_miss_message({"base_url": ON_PREM_BASE_URL})
    assert "Professional may not support this endpoint: sop_returns" in message


def test_empty_schema_timestamp_parse_skips_unknown_keys(target):
    """ETL SCHEMA messages use empty properties; must not KeyError on record keys."""
    sink = ProductCategoriesSink(target, "ProductCategories", SCHEMA, [])
    record = {"code": "599iPhone", "description": "599iPhone", "invoice_date": "2024-10-01"}
    sink._parse_timestamps_in_record(record, SCHEMA, None)
    assert record["code"] == "599iPhone"
    assert record["invoice_date"] == "2024-10-01"


def test_customer_lookup_miss_posts(target):
    sink = CustomersSink(target, "Customers", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET":
            return FakeResponse({"value": []})
        return FakeResponse({"id": 42}, 201)

    sink.request_api = fake_request
    record = sink.preprocess_record(
        {
            "reference": "599Fresh",
            "name": "599 Freshodemo",
            "contact_name": "Bruce Wayne",
            "telephone": "(599) 456 7890",
            "email": "demo@fresho.com",
            "vat_number": "DE123456599",
            "payment_term_days": 0,
            "payment_term_option": "DAYS_AFTER_BILL_MONTH",
        },
        {},
    )
    record_id, success, state = sink.upsert_record(record, {})
    assert success
    assert record_id == 42
    assert calls[0][0] == "GET"
    assert calls[1][0] == "POST"
    assert calls[1][1] == "/customers"


def test_customer_lookup_hit_leaves_sage_record_alone(target):
    """Default is create-only: a name maintained in Sage must survive the sync."""
    sink = CustomersSink(target, "Customers", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET":
            return FakeResponse({"value": [{"id": 7, "reference": "599Fresh"}]})
        return FakeResponse({}, 200)

    sink.request_api = fake_request
    record = {"reference": "599Fresh", "name": "599 Freshodemo"}
    record_id, success, state = sink.upsert_record(record, {})
    assert success
    assert record_id == 7
    assert state.get("existing")
    assert not state.get("is_updated")
    assert [c[0] for c in calls] == ["GET"]


def test_customer_lookup_hit_puts_when_updates_enabled(target):
    target._config["update_existing_records"] = True
    sink = CustomersSink(target, "Customers", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET":
            return FakeResponse({"value": [{"id": 7, "reference": "599Fresh"}]})
        return FakeResponse({}, 200)

    sink.request_api = fake_request
    record = {"reference": "599Fresh", "name": "599 Freshodemo"}
    record_id, success, state = sink.upsert_record(record, {})
    assert success
    assert record_id == 7
    assert state.get("is_updated")
    assert calls[0][0] == "GET"
    assert calls[1][0] == "PUT"
    assert calls[1][1] == "/customers/7"
    assert calls[1][3] == {"name": "599 Freshodemo"}


def test_product_lookup_hit_leaves_sage_record_alone(target):
    sink = ProductsSink(target, "Products", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET":
            return FakeResponse({"value": [{"id": 55, "code": "599IphoneX"}]})
        return FakeResponse({}, 200)

    sink.request_api = fake_request
    record = {"code": "599IphoneX", "name": "599 IPhone X"}
    record_id, success, state = sink.upsert_record(record, {})
    assert success
    assert record_id == 55
    assert state.get("existing")
    assert [c[0] for c in calls] == ["GET"]


def test_product_lookup_miss_posts(target):
    sink = ProductsSink(target, "Products", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET" and endpoint == "/product_groups":
            return FakeResponse([{"id": 10, "code": "599iPhone"}])
        if http_method == "GET" and endpoint == "/tax_codes":
            return FakeResponse([{"id": 99, "code": 0}])
        if http_method == "GET" and endpoint == "/warehouses":
            return FakeResponse([{"id": 5, "use_for_sales_trading": True}])
        if http_method == "GET":
            return FakeResponse([])
        return FakeResponse({"id": 55}, 201)

    sink.request_api = fake_request
    record = sink.preprocess_record(
        {
            "code": "599IphoneX",
            "name": "599 IPhone X",
            "product_group": "599iPhone",
            "tax_code": "0",
        },
        {},
    )
    assert record["product_group_id"] == 10
    assert record["tax_code_id"] == 99
    assert record["warehouse_holdings"][0]["warehouse_id"] == 5
    record_id, success, _ = sink.upsert_record(record, {})
    assert success
    assert record_id == 55
    methods = [c[0] for c in calls]
    assert "POST" in methods
    assert "PUT" not in methods


def test_product_falls_back_to_default_product_group(target):
    target._config["default_product_group"] = "ACCESSORIES"
    sink = ProductsSink(target, "Products", SCHEMA, [])

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        if http_method == "GET" and endpoint == "/product_groups":
            filt = (params or {}).get("$filter", "")
            if "599iPhone" in filt:
                return FakeResponse([])
            if "ACCESSORIES" in filt:
                return FakeResponse([{"id": 22, "code": "ACCESSORIES"}])
            return FakeResponse([])
        if http_method == "GET" and endpoint == "/tax_codes":
            return FakeResponse([{"id": 99, "code": 0}])
        if http_method == "GET" and endpoint == "/warehouses":
            return FakeResponse([{"id": 5, "use_for_sales_trading": True}])
        return FakeResponse([])

    sink.request_api = fake_request
    record = sink.preprocess_record(
        {"code": "599IphoneX", "name": "599 IPhone X", "product_group": "599iPhone", "tax_code": "0"},
        {},
    )
    assert record["product_group_id"] == 22


def test_product_category_lookup_only_on_hit(target):
    sink = ProductCategoriesSink(target, "ProductCategories", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint))
        if http_method == "GET":
            return FakeResponse([{"id": 3, "code": "599iPhone"}])
        return FakeResponse({}, 200)

    sink.request_api = fake_request
    record = sink.preprocess_record({"code": "599iPhone", "description": "599iPhone"}, {})
    record_id, success, state = sink.upsert_record(record, {})
    assert success
    assert record_id == 3
    assert calls == [("GET", "/product_groups")]
    assert not state.get("is_skipped")


def test_product_category_skips_create_when_missing(target):
    sink = ProductCategoriesSink(target, "ProductCategories", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append(http_method)
        return FakeResponse([])

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record({"code": "599iPhone"}, {})
    assert success
    assert record_id is None
    assert state.get("is_skipped")
    assert calls == ["GET"]


def test_invoice_lookup_miss_posts(target):
    sink = InvoicesSink(target, "Invoices", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET" and endpoint == "/customers":
            return FakeResponse({"value": [{"id": 21, "reference": "599Fresh"}]})
        if http_method == "GET" and endpoint == "/tax_codes":
            return FakeResponse({"value": [{"id": 99, "code": 0}]})
        if http_method == "GET" and endpoint == "/sales_posted_transactions":
            return FakeResponse({"value": []})
        if http_method == "POST":
            return FakeResponse({"urn": 1327}, 201)
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record = sink.preprocess_record(
        {
            "order_number": "599ONum",
            "ref": "P0599",
            "invoice_date": "2024-10-01",
            "customer_reference": "599Fresh",
            "lines": [
                {
                    "product_code": "599IphoneX",
                    "quantity": 1.0,
                    "unit_price": 699.99,
                    "tax": 0.0,
                    "tax_code": "0",
                    "discount_percent": 10.0,
                    "discounted_line_total": 17.85,
                },
                {
                    "product_code": "599IphoneSE",
                    "quantity": 2.0,
                    "unit_price": 599.99,
                    "tax": 0.0,
                    "tax_code": "0",
                    "discount_percent": 10.0,
                    "discounted_line_total": 17.85,
                },
            ],
        },
        {},
    )
    assert record["customer_id"] == 21
    assert record["document_goods_value"] == 35.7
    assert "tax_analysis_items" not in record
    record_id, success, _ = sink.upsert_record(record, {})
    assert success
    assert record_id == 1327
    assert any(c[0] == "GET" and c[1] == "/sales_posted_transactions" for c in calls)
    assert any(c[0] == "POST" for c in calls)
    posted = next(c[3] for c in calls if c[0] == "POST")
    assert "tax_analysis_items" not in (posted or {})


def test_invoice_skips_post_when_snapshot_id_present(target):
    sink = InvoicesSink(target, "Invoices", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint))
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record(
        {"id": 1327, "reference": "599ONum", "customer_id": 21},
        {},
    )
    assert success
    assert record_id == 1327
    assert state.get("existing")
    assert calls == []


def test_snapshot_id_state_serializes(target):
    """The SDK reads snapshot ids with pandas, so a rerun hands sinks numpy ids."""
    sink = InvoicesSink(target, "Invoices", SCHEMA, [])
    sink.init_state()
    state = {"success": True, "hash": "h", "id": numpy.int64(1327), "externalId": "jl-1"}
    sink.update_state(state, is_duplicate=True)
    saved = json.loads(json.dumps(sink.latest_state))
    assert saved["bookmarks"]["Invoices"][-1]["id"] == 1327


def test_invoice_skips_post_when_posted_transaction_matches(target):
    sink = InvoicesSink(target, "Invoices", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params))
        if http_method == "GET" and endpoint == "/sales_posted_transactions":
            return FakeResponse({"value": [{"id": 88, "urn": 1327, "reference": "599ONum"}]})
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record(
        {"reference": "599ONum", "customer_id": 21},
        {},
    )
    assert success
    assert record_id == 1327
    assert state.get("existing")
    assert [c[0] for c in calls] == ["GET"]
    assert calls[0][1] == "/sales_posted_transactions"
    filter_expr = calls[0][2]["$filter"]
    assert "reference eq '599ONum'" in filter_expr
    assert "customer_id eq 21" in filter_expr
    assert "trader_transaction_type eq 'TradingAccountEntryTypeInvoice'" in filter_expr


def test_invoice_posts_when_posted_transaction_lookup_misses(target):
    sink = InvoicesSink(target, "Invoices", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET" and endpoint == "/sales_posted_transactions":
            return FakeResponse({"value": []})
        if http_method == "POST":
            return FakeResponse({"urn": 1328}, 201)
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record(
        {"reference": "599ONum", "customer_id": 21},
        {},
    )
    assert success
    assert record_id == 1328
    assert not state.get("existing")
    assert any(c[0] == "POST" for c in calls)


def test_credit_note_lookup_uses_credit_note_transaction_type(target):
    sink = CreditNotesSink(target, "CreditNotes", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params))
        if http_method == "GET" and endpoint == "/sales_posted_transactions":
            return FakeResponse({"value": [{"id": 99, "urn": 27023, "reference": "599ONum"}]})
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record(
        {"reference": "599ONum", "customer_id": 21},
        {},
    )
    assert success
    assert record_id == 27023
    assert state.get("existing")
    filter_expr = calls[0][2]["$filter"]
    assert "customer_id eq 21" in filter_expr
    assert "trader_transaction_type eq 'TradingAccountEntryTypeCreditNote'" in filter_expr

def test_credit_note_posts_positive_goods_value(target):
    sink = CreditNotesSink(target, "CreditNotes", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET" and endpoint == "/customers":
            return FakeResponse({"value": [{"id": 21, "reference": "599Fresh"}]})
        if http_method == "GET" and endpoint == "/tax_codes":
            return FakeResponse({"value": [{"id": 99, "code": 0}]})
        if http_method == "POST":
            return FakeResponse({"urn": 27023}, 201)
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record = sink.preprocess_record(
        {
            "order_number": "599ONum",
            "ref": "P0599",
            "invoice_date": "2024-10-01",
            "customer_reference": "599Fresh",
            "lines": [
                {
                    "product_code": "599IphoneX",
                    "quantity": 1.0,
                    "unit_price": 699.99,
                    "tax": 0.0,
                    "tax_code": "0",
                    "discount_percent": 10.0,
                    "discounted_line_total": -17.85,
                },
                {
                    "product_code": "599IphoneSE",
                    "quantity": 2.0,
                    "unit_price": 599.99,
                    "tax": 0.0,
                    "tax_code": "0",
                    "discount_percent": 10.0,
                    "discounted_line_total": -17.85,
                },
            ],
        },
        {},
    )
    assert record["document_goods_value"] == 35.7
    record_id, success, _ = sink.upsert_record(record, {})
    assert success
    assert record_id == 27023
    assert sink.endpoint == "/sales_credit_notes"
    assert any(c[0] == "POST" for c in calls)


def test_sales_order_includes_pricing(target):
    sink = SalesOrdersSink(target, "SalesOrders", SCHEMA, [])

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        if http_method == "GET" and endpoint == "/customers":
            return FakeResponse([{"id": 21, "reference": "599Fresh"}])
        if http_method == "GET" and endpoint == "/products":
            return FakeResponse([{"id": 55, "code": "599IphoneX"}])
        if http_method == "GET" and endpoint == "/tax_codes":
            return FakeResponse([{"id": 99, "code": 0}])
        return FakeResponse([])

    sink.request_api = fake_request
    record = sink.preprocess_record(
        {
            "order_number": "599ONum",
            "ref": "P0599",
            "invoice_date": "2024-10-01",
            "customer_reference": "599Fresh",
            "analysis_code_1": "599ONum",
            "analysis_code_2": "P0599",
            "lines": [{
                "product_code": "599IphoneX",
                "quantity": 1.0,
                "unit_price": 699.99,
                "tax_code": "0",
                "discount_percent": 10.0,
            }],
        },
        {},
    )
    line = record["lines"][0]
    assert line["selling_unit_price"] == 699.99
    assert line["unit_discount_percent"] == 10.0
    assert record["analysis_code_1"] == "599ONum"
    assert record["analysis_code_2"] == "P0599"
    assert record["customer_document_no"] == "P0599"


def test_sales_order_skips_post_when_snapshot_id_present(target):
    sink = SalesOrdersSink(target, "SalesOrders", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint))
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record(
        {"id": 901, "analysis_code_1": "599ONum", "customer_id": 21, "lines": []},
        {},
    )
    assert success
    assert record_id == 901
    assert state.get("existing")
    assert calls == []


def test_sales_order_skips_post_when_analysis_code_lookup_hits(target):
    sink = SalesOrdersSink(target, "SalesOrders", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET" and endpoint == "/sop_orders":
            return FakeResponse({"value": [{"id": 901, "analysis_code_1": "599ONum"}]})
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record(
        {"analysis_code_1": "599ONum", "customer_id": 21, "lines": []},
        {},
    )
    assert success
    assert record_id == 901
    assert state.get("existing")
    assert [c[0] for c in calls] == ["GET"]
    assert calls[0][1] == "/sop_orders"


def test_sales_order_skips_post_when_configured_analysis_code_slot_hits(target):
    target._config["order_number_analysis_code"] = 8
    sink = SalesOrdersSink(target, "SalesOrders", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET" and endpoint == "/sop_orders":
            assert "analysis_code_8" in (params or {}).get("$filter", "")
            return FakeResponse({"value": [{"id": 901, "analysis_code_8": "599ONum"}]})
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record(
        {"analysis_code_8": "599ONum", "customer_id": 21, "lines": []},
        {},
    )
    assert success
    assert record_id == 901
    assert state.get("existing")
    assert [c[0] for c in calls] == ["GET"]


def test_sales_order_lookup_miss_posts(target):
    sink = SalesOrdersSink(target, "SalesOrders", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET" and endpoint == "/sop_orders":
            return FakeResponse({"value": []})
        if http_method == "POST":
            return FakeResponse({"id": 902}, 201)
        return FakeResponse({"value": []})

    sink.request_api = fake_request
    record_id, success, state = sink.upsert_record(
        {"analysis_code_1": "599ONum", "customer_id": 21, "lines": []},
        {},
    )
    assert success
    assert record_id == 902
    assert not state.get("existing")
    assert [c[0] for c in calls] == ["GET", "POST"]


def test_unit_selling_price_permission_error_rewrites_message(target):
    sink = SalesOrdersSink(target, "SalesOrders", SCHEMA, [])
    sink.init_state()
    sink.update_state({
        "success": False,
        "hash": "abc",
        "error": (
            "The user does not have permissions to amend the Unit Selling Price"
        ),
    })
    bookmark = sink.latest_state["bookmarks"]["SalesOrders"][-1]
    assert bookmark["error"] == Sage200Sink.UNIT_SELLING_PRICE_PERMISSION_MESSAGE
    assert sink.latest_state["summary"]["SalesOrders"]["fail"] == 1


def test_sales_return_posts_positive_lines_to_sop_returns(target):
    sink = SalesReturnsSink(target, "SalesReturns", SCHEMA, [])
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "GET" and endpoint == "/customers":
            return FakeResponse([{"id": 21, "reference": "599Fresh"}])
        if http_method == "GET" and endpoint == "/products":
            return FakeResponse([{"id": 55, "code": "599IphoneX"}])
        if http_method == "GET" and endpoint == "/tax_codes":
            return FakeResponse([{"id": 99, "code": 0}])
        return FakeResponse([])

    sink.request_api = fake_request
    record = sink.preprocess_record(
        {
            "order_number": "599ONum",
            "ref": "P0599",
            "invoice_date": "2024-10-01",
            "customer_reference": "599Fresh",
            "lines": [{
                "product_code": "599IphoneX",
                "quantity": 1.0,
                "unit_price": 699.99,
                "tax_code": "0",
                "discount_percent": 10.0,
            }],
        },
        {},
    )
    assert sink.endpoint == "/sop_returns"
    assert record["customer_id"] == 21
    assert record["document_date"] == "2024-10-01T00:00:00Z"
    line = record["lines"][0]
    assert line["product_id"] == 55
    assert line["line_quantity"] == 1.0
    assert line["line_type"] == "EnumLineTypeStandard"
    assert line["selling_unit_price"] == 699.99
    assert line["unit_discount_percent"] == 10.0


def test_product_without_code_names_the_stream_and_record(target):
    """A source line with no product code must not surface as KeyError: 'code'."""
    sink = ProductsSink(target, "Products", SCHEMA, [])
    with pytest.raises(RecordMappingError) as excinfo:
        sink.preprocess_record({"name": "599 IPhone X", "product_group": "599iPhone"}, {})
    message = str(excinfo.value)
    assert "Products" in message
    assert "'code'" in message
    assert "599 IPhone X" in message


def test_product_without_group_explains_the_config_fix(target):
    sink = ProductsSink(target, "Products", SCHEMA, [])
    sink.request_api = lambda *args, **kwargs: FakeResponse([])
    with pytest.raises(RecordMappingError) as excinfo:
        sink.preprocess_record({"code": "599IphoneX", "name": "599 IPhone X"}, {})
    message = str(excinfo.value)
    assert "code='599IphoneX'" in message
    assert "'product_group' not set" in message
    assert "default_product_group" in message


def test_customer_without_reference_names_the_missing_field(target):
    sink = CustomersSink(target, "Customers", SCHEMA, [])
    with pytest.raises(RecordMappingError) as excinfo:
        sink.preprocess_record({"name": "599 Freshodemo"}, {})
    message = str(excinfo.value)
    assert "Customers" in message
    assert "'reference'" in message
    assert "name='599 Freshodemo'" in message


def test_sop_line_without_product_code_names_the_document_and_line(target):
    sink = SalesOrdersSink(target, "SalesOrders", SCHEMA, [])

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        if endpoint == "/customers":
            return FakeResponse([{"id": 21, "reference": "599Fresh"}])
        if endpoint == "/products":
            return FakeResponse([{"id": 55, "code": "599IphoneX"}])
        if endpoint == "/tax_codes":
            return FakeResponse([{"id": 99, "code": 0}])
        return FakeResponse([])

    sink.request_api = fake_request
    with pytest.raises(RecordMappingError) as excinfo:
        sink.preprocess_record(
            {
                "order_number": "599ONum",
                "customer_reference": "599Fresh",
                "lines": [
                    {"product_code": "599IphoneX", "quantity": 1.0},
                    {"quantity": 2.0, "description": "599 IPhone SE"},
                ],
            },
            {},
        )
    message = str(excinfo.value)
    assert "order_number='599ONum'" in message
    assert "line 2" in message
    assert "599 IPhone SE" in message
    assert "'product_code'" in message


def test_document_with_unknown_customer_says_which_reference_is_missing(target):
    sink = InvoicesSink(target, "Invoices", SCHEMA, [])
    sink.request_api = lambda *args, **kwargs: FakeResponse([])
    with pytest.raises(RecordMappingError) as excinfo:
        sink.preprocess_record(
            {"order_number": "599ONum", "customer_reference": "599Fresh", "lines": []},
            {},
        )
    message = str(excinfo.value)
    assert "Customer '599Fresh' does not exist in Sage" in message
    assert "/customers" in message


def test_sop_line_with_unknown_product_points_at_the_products_stream(target):
    sink = SalesOrdersSink(target, "SalesOrders", SCHEMA, [])

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        if endpoint == "/customers":
            return FakeResponse([{"id": 21, "reference": "599Fresh"}])
        return FakeResponse([])

    sink.request_api = fake_request
    with pytest.raises(RecordMappingError) as excinfo:
        sink.preprocess_record(
            {
                "order_number": "599ONum",
                "customer_reference": "599Fresh",
                "lines": [{"product_code": "599IphoneX", "quantity": 1.0}],
            },
            {},
        )
    message = str(excinfo.value)
    assert "Product '599IphoneX' does not exist in Sage" in message
    assert "Products stream" in message


def test_sales_return_is_registered_on_target():
    assert SalesReturnsSink in TargetSage200.SINK_TYPES
    assert "import_credits_as_sales_returns" in TargetSage200.config_jsonschema["properties"]
    assert "order_number_analysis_code" in TargetSage200.config_jsonschema["properties"]
    assert "ref_analysis_code" in TargetSage200.config_jsonschema["properties"]
    assert "allow_sop_pricing" not in TargetSage200.config_jsonschema["properties"]


def test_purchase_invoice_posts_nominal_analysis_to_new_supplier(target):
    """A supplier created earlier in the run supplies its Sage default nominal."""
    calls = []

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        calls.append((http_method, endpoint, params, request_data))
        if http_method == "POST" and endpoint == "/suppliers":
            # Sage returns the created supplier with the defaults it filled in.
            return FakeResponse(
                {
                    "id": 55,
                    "reference": "SUP01",
                    "default_nominal_code_reference": "44100",
                    "default_nominal_code_cost_centre": "SAL",
                    "default_nominal_code_department": "",
                },
                201,
            )
        if http_method == "POST":
            return FakeResponse({"urn": 901}, 201)
        return FakeResponse({"value": []})

    suppliers = SuppliersSink(target, "Suppliers", SCHEMA, [])
    suppliers.request_api = fake_request
    payload = suppliers.preprocess_record({"reference": "SUP01", "name": "Supplier 1"}, {})
    assert suppliers.upsert_record(payload, {})[0] == 55

    sink = PurchaseInvoicesSink(target, "PurchaseInvoices", SCHEMA, [])
    sink.request_api = fake_request
    record = sink.preprocess_record(
        {
            "reference": "INV-9",
            "second_reference": "PO7",
            "supplier_reference": "SUP01",
            "transaction_date": "2026-12-15",
            "lines": [
                {"discounted_line_total": 30.0, "tax": 6.0},
                {"discounted_line_total": 12.5, "tax": 0.0, "nominal_code": "41100"},
                {"discounted_line_total": 7.5, "tax": 1.5, "nominal_code": "41100"},
            ],
        },
        {},
    )
    assert record["supplier_id"] == 55
    assert record["document_goods_value"] == 50.0
    assert record["document_tax_value"] == 7.5
    assert record["nominal_analysis_items"] == [
        {"code": "44100", "cost_centre": "SAL", "value": 30.0},
        {"code": "41100", "value": 20.0},
    ]
    assert record["is_authorised"] is True
    assert sink.upsert_record(record, {})[0] == 901
    lookup = next(c for c in calls if c[0] == "GET" and c[1] == "/purchase_posted_transactions")
    assert "supplier_id eq 55" in lookup[2]["$filter"]
    assert "TradingAccountEntryTypeInvoice" in lookup[2]["$filter"]


def test_purchase_credit_note_without_any_nominal_account_names_the_line(target):
    sink = PurchaseCreditNotesSink(target, "PurchaseCreditNotes", SCHEMA, [])
    sink.request_api = lambda *a, **k: FakeResponse({"value": [{"id": 7, "reference": "SUP02"}]})
    with pytest.raises(RecordMappingError, match="line 2 has no nominal code"):
        sink.preprocess_record(
            {
                "reference": "CR-1",
                "supplier_reference": "SUP02",
                "lines": [
                    {"discounted_line_total": 5.0, "nominal_code": "41100"},
                    {"discounted_line_total": 2.0},
                ],
            },
            {},
        )


def test_sales_ledger_lines_post_their_cost_centre_and_department(target):
    """Coded lines keep their account; uncoded ones fall back to the customer's."""

    def fake_request(http_method, endpoint=None, params=None, request_data=None, headers=None):
        if endpoint == "/customers":
            return FakeResponse(
                {
                    "value": [
                        {
                            "id": 21,
                            "reference": "ABB001",
                            "default_nominal_code_reference": "31100",
                            "default_nominal_code_cost_centre": "SAL",
                            "default_nominal_code_department": "ADM",
                        }
                    ]
                }
            )
        return FakeResponse({"value": []})

    sink = CreditNotesSink(target, "CreditNotes", SCHEMA, [])
    sink.request_api = fake_request
    coded = {
        "discounted_line_total": 20.0,
        "tax": 4.0,
        "nominal_code": "31100",
        "cost_centre": "SAL",
        "department": "BES",
    }
    uncoded = {"discounted_line_total": 5.0, "tax": 1.0}
    record = sink.preprocess_record(
        {"order_number": "CN1", "customer_reference": "ABB001", "lines": [coded, uncoded, coded]},
        {},
    )
    assert record["nominal_analysis_items"] == [
        {"code": "31100", "cost_centre": "SAL", "department": "BES", "value": 40.0},
        {"code": "31100", "cost_centre": "SAL", "department": "ADM", "value": 5.0},
    ]
    assert record["document_goods_value"] == 45.0

    # Without any coding Sage applies the customer's default itself.
    record = sink.preprocess_record(
        {"order_number": "CN2", "customer_reference": "ABB001", "lines": [uncoded]}, {}
    )
    assert "nominal_analysis_items" not in record


def test_customer_payment_terms_sent_as_whole_days(target):
    """Sage rejects 30.0; sources built with pandas send whole numbers as floats."""
    sink = CustomersSink(target, "Customers", SCHEMA, [])
    record = sink.preprocess_record(
        {"reference": "HAR001", "name": "Harbourside", "payment_term_days": 30.0}, {}
    )
    assert record["payment_terms_days"] == 30
    assert isinstance(record["payment_terms_days"], int)
