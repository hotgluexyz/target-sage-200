from hotglue_singer_sdk.exceptions import FatalAPIError

from target_sage_200.client import RecordMappingError, Sage200Sink, odata_string_literal


def _as_datetime(value):
    """Sage rejects bare dates on document fields, so widen them to midnight UTC."""
    if value and "T" not in str(value):
        return f"{value}T00:00:00Z"
    return value


class ProductCategoriesSink(Sage200Sink):
    name = "ProductCategories"
    endpoint = "/product_groups"
    identity_fields = ("code", "description")

    def preprocess_record(self, record, context):
        code = self.require(record, "code")
        return self.clean_payload({
            "code": code,
            "description": record.get("description") or code,
        })

    def upsert_record(self, record, context):
        """Look up only: this Sage build returns 404 for POST/PUT on product_groups."""
        existing = self.find_by_field(self.endpoint, "code", record["code"])
        if existing:
            return existing["id"], True, {}
        self.logger.warning(
            "Product group %s not found and cannot be created via API; "
            "products will use default_product_group if configured",
            record.get("code"),
        )
        return None, True, {"is_skipped": True}


class ProductsSink(Sage200Sink):
    name = "Products"
    endpoint = "/products"
    identity_fields = ("code", "name")

    def require_product_group(self, record):
        """Resolve the record's product group, explaining the config fix if it fails."""
        code = record.get("product_group")
        group = self.resolve_product_group(code)
        if group:
            return group
        described = f"{code!r}" if code else "(field 'product_group' not set)"
        raise RecordMappingError(
            f"{self.name} record ({self.record_label(record)}): product group "
            f"{described} does not exist in Sage and cannot be created through the "
            "API; set default_product_group in the connector config to an existing "
            "Sage product group code"
        )

    def preprocess_record(self, record, context):
        return self.clean_payload({
            "code": self.require(record, "code"),
            "name": self.require(record, "name"),
            "product_group_id": self.require_product_group(record)["id"],
            "tax_code_id": self.get_tax_code_id(record.get("tax_code")),
            "allow_sales_order": True,
            "warehouse_holdings": [{
                "warehouse_id": self.get_warehouse_id(),
                "reorder_level": 0,
                "minimum_level": 0,
                "maximum_level": 0,
            }],
        })

    def upsert_record(self, record, context):
        return self.upsert_by_field(record, "code")


class CustomersSink(Sage200Sink):
    name = "Customers"
    endpoint = "/customers"
    identity_fields = ("reference", "name")

    def preprocess_record(self, record, context):
        # Sage rejects 30.0 for this integer field, and Singer sources often send
        # whole numbers as floats (pandas turns a column with gaps into floats).
        days = record.get("payment_term_days")
        payload = {
            "reference": self.require(record, "reference"),
            "name": self.require(record, "name"),
            "vat_number": record.get("vat_number"),
            "telephone_subscriber_number": record.get("telephone"),
            "payment_terms_days": int(days) if days is not None else None,
            "payment_terms_basis": (
                "PaymentDueFromEndOfMonth"
                if record.get("payment_term_option") == "DAYS_AFTER_BILL_MONTH"
                else "PaymentDueFromDocumentDate"
            ),
        }
        if record.get("contact_name"):
            contact = {"name": record["contact_name"], "is_default": True}
            if record.get("email"):
                contact["email"] = record["email"]
            payload["contacts"] = [contact]
        return self.clean_payload(payload)

    def upsert_record(self, record, context):
        return self.upsert_by_field(record, "reference")


class SuppliersSink(CustomersSink):
    """Suppliers take the same fields as customers, on their own endpoint."""

    name = "Suppliers"
    endpoint = "/suppliers"


class DocumentSink(Sage200Sink):
    """Shared customer resolution for the streams that post a document."""

    identity_fields = ("order_number", "ref", "customer_reference")

    def require_customer(self, record):
        return self.require_by_field(
            "/customers",
            "reference",
            self.require(record, "customer_reference"),
            "Customer",
            hint="the Customers stream creates it earlier in the same job, so check "
            "that stream for errors",
        )


class SopDocumentSink(DocumentSink):
    """Shared mapping for the SOP documents (sales orders and sales returns).

    Both endpoints take an identical body of real product lines, each resolved to
    a Sage ``product_id``. Direction lives in the document type rather than the
    sign of the quantities, so a return posts the same positive figures as an
    order and only the endpoint differs.
    """

    def line_product_id(self, line, position, record):
        """Resolve a line's product code to a Sage product_id, naming the bad line."""
        label = f"record ({self.record_label(record)}) line {position}"
        if line.get("description"):
            label += f" ({line['description']!r})"
        code = self.require(line, "product_code", label)
        return self.require_by_field(
            "/products",
            "code",
            code,
            "Product",
            hint="the Products stream creates it earlier in the same job, so check "
            "that stream for errors",
        )["id"]

    def build_line(self, line, position, record):
        sop_line = {
            "line_type": "EnumLineTypeStandard",
            "product_id": self.line_product_id(line, position, record),
            "line_quantity": line.get("quantity"),
            "tax_code_id": self.get_tax_code_id(line.get("tax_code")),
        }
        if line.get("unit_price") is not None:
            sop_line["selling_unit_price"] = line.get("unit_price")
        if line.get("discount_percent") is not None:
            sop_line["unit_discount_percent"] = line.get("discount_percent")
        return sop_line

    def preprocess_record(self, record, context):
        customer = self.require_customer(record)
        lines = [
            self.build_line(line, position, record)
            for position, line in enumerate(record.get("lines") or [], start=1)
        ]
        # Analysis codes come from the ETL (order_number_analysis_code /
        # ref_analysis_code → analysis_code_N). Pass them through as-is.
        payload = {
            "customer_id": customer["id"],
            "document_date": _as_datetime(record.get("invoice_date")),
            "customer_document_no": record.get("ref"),
            "lines": lines,
        }
        for key, value in record.items():
            if key.startswith("analysis_code_") and value is not None:
                payload[key] = value
        payload = self.clean_payload(payload)
        if record.get("id") is not None:
            payload["id"] = record["id"]
        return payload

    def upsert_record(self, record, context):
        """Skip create when a snapshot id or matching order-number analysis code exists."""
        if record.get("id") is not None:
            return record["id"], True, {"existing": True}
        analysis_code_slot = int(self.config.get("order_number_analysis_code") or 1)
        sage_field = f"analysis_code_{analysis_code_slot}"
        value = record.get(sage_field)
        if value:
            existing = self.find_by_field(self.endpoint, sage_field, value)
            if existing:
                return existing["id"], True, {"existing": True}
        response = self.request_api("POST", request_data=record)
        body = response.json()
        return body.get("id"), response.ok, {}


class SalesOrdersSink(SopDocumentSink):
    name = "SalesOrders"
    endpoint = "/sop_orders"


class SalesReturnsSink(SopDocumentSink):
    name = "SalesReturns"
    endpoint = "/sop_returns"


class LedgerDocumentSink(DocumentSink):
    """Shared mapping for the sales ledger documents (invoices and credit notes).

    Unlike sales orders, the ledger endpoints post a financial summary rather than
    product lines, so the ETL's lines are collapsed into a single goods and tax
    total. When lines carry a nominal code (with optional cost centre and
    department), they are also sent as nominal analysis, one item per account.
    """

    # Value of the posted transaction's trader_transaction_type for this sink's
    # POST endpoint (/sales_invoices vs /sales_credit_notes).
    posted_transaction_type = None
    # Where posted documents are listed, and the account they post to.
    posted_transactions_endpoint = "/sales_posted_transactions"
    account_id_field = "customer_id"

    @staticmethod
    def goods_value(lines):
        """Prefer the discounted totals the source supplies, else quantity x price."""
        discounted = sum(float(line.get("discounted_line_total") or 0) for line in lines)
        if discounted:
            return abs(discounted)
        return abs(sum(
            float(line.get("quantity") or 0) * float(line.get("unit_price") or 0)
            for line in lines
        ))

    def nominal_analysis(self, record, account):
        """One analysis item per nominal account, with lines on it summed.

        A line without a nominal code posts to ``default_nominal_code`` when set,
        else to the customer's or supplier's default nominal account.
        """
        if self.config.get("default_nominal_code"):
            default = (self.config["default_nominal_code"], None, None)
        else:
            default = (
                account.get("default_nominal_code_reference"),
                account.get("default_nominal_code_cost_centre") or None,
                account.get("default_nominal_code_department") or None,
            )
        totals = {}
        for position, line in enumerate(record.get("lines") or [], start=1):
            if line.get("nominal_code"):
                key = (
                    line["nominal_code"],
                    line.get("cost_centre") or None,
                    line.get("department") or None,
                )
            elif default[0]:
                key = default
            else:
                raise RecordMappingError(
                    f"{self.name} record ({self.record_label(record)}) line {position} "
                    "has no nominal code, and the account has no default nominal account"
                )
            totals[key] = totals.get(key, 0) + self.goods_value([line])
        # clean_payload does not reach into lists, and Sage rejects nulls.
        return [
            {
                key: value
                for key, value in (
                    ("code", code),
                    ("cost_centre", cost_centre),
                    ("department", department),
                    ("value", total),
                )
                if value is not None
            }
            for (code, cost_centre, department), total in totals.items()
        ]

    def preprocess_record(self, record, context):
        lines = record.get("lines") or []
        goods = self.goods_value(lines)
        tax = sum(float(line.get("tax") or 0) for line in lines)
        customer = self.require_customer(record)
        payload = {
            "customer_id": customer["id"],
            "reference": record.get("order_number"),
            "second_reference": record.get("ref"),
            "transaction_date": _as_datetime(record.get("invoice_date")),
            "document_goods_value": goods,
            "document_tax_value": tax,
        }
        # Do not send tax_analysis_items on create: Sage rejects them without an id
        # (SageNullFieldException). A goods/tax total alone is enough to post.
        # Without any coding, Sage posts to the customer's default nominal account.
        if self.config.get("default_nominal_code") or any(
            line.get("nominal_code") for line in lines
        ):
            payload["nominal_analysis_items"] = self.nominal_analysis(record, customer)
        payload = self.clean_payload(payload)
        if record.get("id") is not None:
            payload["id"] = record["id"]
        return payload

    def upsert_record(self, record, context):
        """Skip create when a snapshot id or matching posted transaction exists."""
        if record.get("id") is not None:
            return record["id"], True, {"existing": True}
        reference = record.get("reference")
        account_id = record.get(self.account_id_field)
        if reference and account_id is not None:
            existing = self.lookup(
                self.posted_transactions_endpoint,
                (
                    f"reference eq {odata_string_literal(reference)} and "
                    f"{self.account_id_field} eq {account_id} and "
                    f"trader_transaction_type eq "
                    f"{odata_string_literal(self.posted_transaction_type)}"
                ),
            )
            if existing:
                return existing.get("urn") or existing["id"], True, {"existing": True}
        body = self.request_api("POST", request_data=record).json()
        return body.get("urn") or body.get("id"), True, {}


class InvoicesSink(LedgerDocumentSink):
    name = "Invoices"
    endpoint = "/sales_invoices"
    posted_transaction_type = "TradingAccountEntryTypeInvoice"


class CreditNotesSink(LedgerDocumentSink):
    name = "CreditNotes"
    endpoint = "/sales_credit_notes"
    posted_transaction_type = "TradingAccountEntryTypeCreditNote"


class PurchaseLedgerDocumentSink(LedgerDocumentSink):
    """Shared mapping for purchase invoices and credit notes.

    Like the sales ledger documents, these post goods and tax totals, here to a
    supplier account. Each line's nominal account is also sent as nominal
    analysis, so costs land where the source coded them. A line without a
    nominal code posts to the supplier's default nominal account, cost centre and
    department.
    """

    identity_fields = ("reference", "supplier_reference")
    posted_transactions_endpoint = "/purchase_posted_transactions"
    account_id_field = "supplier_id"

    def preprocess_record(self, record, context):
        supplier = self.require_by_field(
            "/suppliers",
            "reference",
            self.require(record, "supplier_reference"),
            "Supplier",
            hint="the Suppliers stream creates it earlier in the same job, so check "
            "that stream for errors",
        )
        lines = record.get("lines") or []
        payload = {
            "supplier_id": supplier["id"],
            "reference": record.get("reference"),
            "second_reference": record.get("second_reference"),
            "transaction_date": _as_datetime(record.get("transaction_date")),
            "document_goods_value": self.goods_value(lines),
            "document_tax_value": abs(sum(float(line.get("tax") or 0) for line in lines)),
            "nominal_analysis_items": self.nominal_analysis(record, supplier),
        }
        payload = self.clean_payload(payload)
        # With Purchase Ledger authorisation on, Sage posts an unauthorised
        # document to Unauthorised Purchases instead of its nominal analysis.
        payload["is_authorised"] = self.config.get("authorise_purchase_documents", True)
        if record.get("id") is not None:
            payload["id"] = record["id"]
        return payload


class PurchaseInvoicesSink(PurchaseLedgerDocumentSink):
    name = "PurchaseInvoices"
    endpoint = "/purchase_invoices"
    posted_transaction_type = "TradingAccountEntryTypeInvoice"


class PurchaseCreditNotesSink(PurchaseLedgerDocumentSink):
    name = "PurchaseCreditNotes"
    endpoint = "/purchase_credit_notes"
    posted_transaction_type = "TradingAccountEntryTypeCreditNote"
