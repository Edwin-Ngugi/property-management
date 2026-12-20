from django.urls import path

from .views import (
    generate_bulk_invoices_view,
    generate_financial_pdf,
    generate_single_invoice_view,
    invoice_detail,
    invoice_list_view,
    management_dashboard,
    management_expense_create,
    management_leases,
    management_login_view,
    management_logout_view,
    management_maintenance_list,
    management_payments,
    management_properties,
    management_send_reminder,
    management_tenants,
    management_units,
    management_update_maintenance_status,
    management_vacation_requests,
    process_vacation_request,
    property_analysis_list_view,
    property_detail,
    property_financial_analysis_view,
    property_financial_report,
    send_tenant_receipt_view,
    tenant_statement_view,
    property_statement_view,
    arrears_report_view,
    expenses_report_view,
    month_on_month_report_view,
    year_on_year_report_view,
    property_grouping_report_view,
    deleted_tenants_report_view,
    property_water_readings_view,
    report_deposits_view,
    report_payment_statement_view,
    kra_mri_report_view,
    management_utilities_view,
    payments_list_view,
    reconcile_equity_log_view,
    management_leases,
    management_lease_detail,
)

from .reminders import send_arrears_reminder_view
from tenants.views import TenantRegisterView


urlpatterns = [
    # =====================================================
    # AUTHENTICATION
    # =====================================================
    path("login/", management_login_view, name="management-login"),
    path("logout/", management_logout_view, name="management-logout"),

    # =====================================================
    # DASHBOARD
    # =====================================================
    path("", management_dashboard, name="management-dashboard"),
    path("dashboard/", management_dashboard, name="management-dashboard-page"),

    # =====================================================
    # PROPERTIES & UNITS
    # =====================================================
    path("properties/", management_properties, name="management-properties"),
    path("properties/<int:pk>/", property_detail, name="management-property-detail"),
    path("units/", management_units, name="management-units"),

    # =====================================================
    # TENANTS & LEASES
    # =====================================================
    path("tenants/", management_tenants, name="management-tenants"),
    path("tenants/register/", TenantRegisterView.as_view(), name="management-tenant-register"),
    path(
        "tenants/<int:tenant_id>/send-reminder/",
        management_send_reminder,
        name="management-send-reminder",
    ),
    path("leases/", management_leases, name="management-leases"),

    # =====================================================
    # INVOICES & PAYMENTS
    # =====================================================
    path("invoices/", invoice_list_view, name="management-invoices-list"),
    path("invoices/<int:pk>/", invoice_detail, name="management-invoice-detail"),
    path("invoices/create/", generate_single_invoice_view, name="management-create-invoice"),
    path(
        "invoices/generate-bulk/",
        generate_bulk_invoices_view,
        name="management-generate-bulk-invoices",
    ),
    path(
        "invoices/<int:invoice_id>/send-receipt/",
        send_tenant_receipt_view,
        name="send-receipt",
    ),
    path("payments/", management_payments, name="management-payments"),

    # =====================================================
    # MAINTENANCE, EXPENSES & VACATION REQUESTS
    # =====================================================
    path("maintenance/", management_maintenance_list, name="management-maintenance"),
    path(
        "maintenance/<int:pk>/update/",
        management_update_maintenance_status,
        name="management-maintenance-update",
    ),
    path(
        "analysis/<int:property_id>/expenses/create/",
        management_expense_create,
        name="management-expense-create-property",
    ),
    path(
        "expenses/create/<int:property_id>/",
        management_expense_create,
        name="management-expense-create",
    ),
    path("vacation-requests/", management_vacation_requests, name="management_vacation_requests"),
    path(
        "vacation-requests/<int:pk>/process/",
        process_vacation_request,
        name="process_vacation_request",
    ),

    path("utilities/", management_utilities_view, name="management-utilities"),

    path(
        "properties/<int:pk>/water-readings/",
        property_water_readings_view,
        name="property-water-readings",
    ),

    # =====================================================
    # ANALYSIS & REPORTS
    # =====================================================
    path("analysis/", property_analysis_list_view, name="property-analysis-list"),
    path(
        "analysis/<int:property_id>/",
        property_financial_analysis_view,
        name="property-analysis-detail",
    ),
    path(
        "analysis/<int:property_id>/report/",
        property_financial_report,
        name="property-financial-report",
    ),
    path(
        "report/pdf/<int:property_id>/",
        generate_financial_pdf,
        name="property-financial-report-pdf",
    ),

    path("payments/", payments_list_view, name="management-payments-list"),
    path(
        "payments/equity/<int:log_id>/reconcile/",
        reconcile_equity_log_view,
        name="management-reconcile-equity-log",
    ),

    path("reports/kra-mri/", kra_mri_report_view, name="management-kra-mri-report"),
    path("leases/", management_leases, name="management-leases"),
    path("leases/<int:lease_id>/", management_lease_detail, name="management-lease-detail"),

    # =====================================================
    # REPORTS
    # =====================================================
    path("reports/tenant-statement/", tenant_statement_view, name="report-tenant-statement"),
    path("reports/property-statements/", property_statement_view, name="report-property-statements"),
    path("reports/arrears/", arrears_report_view, name="report-arrears"),
    path(
        "reports/arrears/remind/<int:tenant_id>/",
        send_arrears_reminder_view,
        name="report-arrears-remind",
    ),
    path("reports/expenses/", expenses_report_view, name="report-expenses"),
    path("reports/month-on-month/", month_on_month_report_view, name="report-month-on-month"),
    path("reports/year-on-year/", year_on_year_report_view, name="report-year-on-year"),
    path("reports/property-grouping/", property_grouping_report_view, name="report-property-grouping"),
    path("reports/deleted-tenants/", deleted_tenants_report_view, name="report-deleted-tenants"),
    path("reports/deposits/", report_deposits_view, name="report-deposits"),
    path("reports/payment-statement/", report_payment_statement_view, name="report-payment-statement"),
]
