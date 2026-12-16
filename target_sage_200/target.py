from hotglue_singer_sdk import typing as th
from hotglue_singer_sdk.target_sdk.target import TargetHotglue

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

# Hotglue connect UI often stores typed number fields as strings.
_INTEGER_CONFIG_KEYS = (
    "company_id",
    "warehouse_id",
    "order_number_analysis_code",
    "ref_analysis_code",
)


def _coerce_int_config(config: dict) -> None:
    """In-place: coerce stringy integer config values before JSON Schema validation."""
    for key in _INTEGER_CONFIG_KEYS:
        value = config.get(key)
        if not isinstance(value, str):
            continue
        if value.strip() == "":
            config[key] = None
        else:
            config[key] = int(value)


class TargetSage200(TargetHotglue):
    name = "target-sage-200"
    MAX_PARALLELISM = 1
    SINK_TYPES = [
        ProductCategoriesSink,
        ProductsSink,
        CustomersSink,
        SuppliersSink,
        SalesOrdersSink,
        SalesReturnsSink,
        InvoicesSink,
        CreditNotesSink,
        PurchaseInvoicesSink,
        PurchaseCreditNotesSink,
    ]
    config_jsonschema = th.PropertiesList(
        th.Property("client_id", th.StringType, required=True),
        th.Property("client_secret", th.StringType, required=True),
        th.Property("refresh_token", th.StringType, required=True),
        th.Property("access_token", th.StringType),
        th.Property("site_id", th.StringType, required=True),
        th.Property("company_id", th.IntegerType, required=True),
        th.Property(
            "is_standard",
            th.BooleanType,
            default=False,
            description=(
                "Connect UI option. When true, use Sage 200 Standard API URL "
                "when false/absent, use Professional. "
            ),
        ),
        th.Property(
            "base_url",
            th.StringType,
            description=(
                "Explicit API root, overriding is_standard. Only needed outside "
                "the UK, where the region segment differs from both defaults."
            ),
        ),
        th.Property("default_nominal_code", th.StringType),
        th.Property(
            "default_product_group",
            th.StringType,
            description=(
                "Existing Sage product group code used when the ETL group cannot "
                "be created (product_groups POST is unavailable on some sites). "
                "Product type (Stock / Service / Miscellaneous) is inherited from "
                "this group — use a Misc or Service group for non-stock items."
            ),
        ),
        th.Property(
            "warehouse_id",
            th.IntegerType,
            description="Warehouse id for product warehouse_holdings; defaults to first sales warehouse",
        ),
        th.Property(
            "update_existing_records",
            th.BooleanType,
            description=(
                "When true, customers and products that already exist in Sage have "
                "their scalar fields refreshed from the source feed. Off by default "
                "so details maintained in Sage (customer name, VAT number, payment "
                "terms) are not overwritten; matched records are left untouched and "
                "only new ones are created."
            ),
        ),
        th.Property(
            "authorise_purchase_documents",
            th.BooleanType,
            description=(
                "When Purchase Ledger authorisation is on in Sage, purchase invoices "
                "and credit notes are posted as authorised, so they reach their "
                "nominal accounts. Defaults to true; set false to leave them in "
                "Unauthorised Purchases for approval in Sage."
            ),
        ),
        th.Property(
            "import_as_sales_orders",
            th.BooleanType,
            description=(
                "Connect UI option. When true, the ETL emits SalesOrders (with product "
                "lines) instead of Invoices. Sales ledger invoices are financial "
                "postings only — Sage has no API for SOP invoices with line items. "
                "Credit notes are controlled separately by "
                "import_credits_as_sales_returns."
            ),
        ),
        th.Property(
            "import_credits_as_sales_returns",
            th.BooleanType,
            description=(
                "Connect UI option, independent of import_as_sales_orders. When true, "
                "the ETL emits SalesReturns (SOP returns, with product lines) instead "
                "of CreditNotes. A SOP return does not credit the customer account "
                "until it is processed in Sage, whereas a sales ledger credit note "
                "posts immediately."
            ),
        ),
        th.Property(
            "order_number_analysis_code",
            th.IntegerType,
            description=(
                "Connect UI option. Sage analysis code slot (1-20) that receives the "
                "Fresho order number on SOP documents. Maps to analysis_code_N. "
                "Defaults to 1."
            ),
        ),
        th.Property(
            "ref_analysis_code",
            th.IntegerType,
            description=(
                "Connect UI option. Sage analysis code slot (1-20) that receives the "
                "Fresho PO ref on SOP documents. Maps to analysis_code_N. Defaults to 2."
            ),
        ),
    ).to_dict()

    def _validate_config(self, raise_errors=True, warnings_as_errors=False):
        _coerce_int_config(self._config)
        return super()._validate_config(
            raise_errors=raise_errors,
            warnings_as_errors=warnings_as_errors,
        )


if __name__ == "__main__":
    TargetSage200.cli()
