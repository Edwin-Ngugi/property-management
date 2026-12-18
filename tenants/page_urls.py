
from django.contrib.auth.views import LogoutView
from django.urls import path

from .views import (
    # HTML views
    tenant_login_page,
    TenantRegisterView,
    tenant_dashboard_page,
    tenant_lease_page,
    tenant_payments_page,
    tenant_payment_page,
    tenant_maintenance_page,
    tenant_report_maintenance_page,
    tenant_registration_checkout_page,
    tenant_request_vacate_page,
    tenant_request_vacate_submit,
    tenant_logout_view,
)

urlpatterns = [
    # =====================================================
    # TENANT HOME, AUTHENTICATION & REGISTRATION
    # =====================================================

    # Default tenant page - opens login automatically
    path(
        "",
        tenant_login_page,
        name="tenant-home",
    ),

    path(
        "login/",
        tenant_login_page,
        name="tenant-login",
    ),



    path(
        "logout/",
        tenant_logout_view,
        name="tenant-logout",
    ),

    # =====================================================
    # TENANT PORTAL HTML PAGES
    # =====================================================

    path(
        "dashboard/",
        tenant_dashboard_page,
        name="tenant-dashboard-page",
    ),

    path(
        "lease/",
        tenant_lease_page,
        name="tenant-lease-page",
    ),

    path(
        "payments/",
        tenant_payments_page,
        name="tenant-payments-page",
    ),

    path(
        "payment/",
        tenant_payment_page,
        name="tenant-payment-page",
    ),

    # =====================================================
    # MAINTENANCE
    # =====================================================

    path(
        "maintenance/",
        tenant_maintenance_page,
        name="tenant-maintenance-page",
    ),

    path(
        "maintenance/report/",
        tenant_report_maintenance_page,
        name="tenant-report-maintenance-page",
    ),

    # =====================================================
    # BACKWARD-COMPATIBILITY URL NAMES
    # Keep these to avoid breaking existing templates.
    # =====================================================

    path(
        "dashboard/",
        tenant_dashboard_page,
        name="tenant_dashboard",
    ),

    path(
        "lease/",
        tenant_lease_page,
        name="tenant_lease",
    ),

    path(
        "payments/",
        tenant_payments_page,
        name="tenant_payments",
    ),

    # =====================================================
    # TENANT VACATE REQUESTS
    # =====================================================

    path(
        "lease/request-vacate/",
        tenant_request_vacate_page,
        name="tenant-request-vacate-page",
    ),

    path(
        "lease/request-vacate/submit/",
        tenant_request_vacate_submit,
        name="tenant-request-vacate-submit",
    ), 
]
