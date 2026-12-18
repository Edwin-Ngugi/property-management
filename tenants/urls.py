
from django.urls import path

from .views import (
    TenantDashboardAPIView,
    TenantProfileAPIView,
    TenantLeaseAPIView,
    TenantInvoicesAPIView,
    TenantPaymentsAPIView,
    load_units,
)

urlpatterns = [
    # Tenant dashboard API
    path(
        "dashboard/",
        TenantDashboardAPIView.as_view(),
        name="tenant-dashboard-api",
    ),

    # Tenant profile API
    path(
        "profile/",
        TenantProfileAPIView.as_view(),
        name="tenant-profile-api",
    ),

    # Tenant lease API
    path(
        "lease/",
        TenantLeaseAPIView.as_view(),
        name="tenant-lease-api",
    ),

    # Tenant invoices API
    path(
        "invoices/",
        TenantInvoicesAPIView.as_view(),
        name="tenant-invoices-api",
    ),

    # Tenant payments API
    path(
        "payments/",
        TenantPaymentsAPIView.as_view(),
        name="tenant-payments-api",
    ),

    # AJAX: Load available units
    path(
        "ajax/load-units/",
        load_units,
        name="ajax_load_units",
    ),
]
