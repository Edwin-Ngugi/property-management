from django.urls import path
from django.views.generic import RedirectView
from django.contrib.auth import views as auth_views
from .views import (
    AdminDashboardView,
    AdminAddPropertyView,
    AdminPropertyListView,
    AdminPropertyDetailView,
    AdminUserListView,
    AdminAssignRoleView,
    AdminLoginView,
    delete_user,
    AdminLogoutView,
    admin_property_edit,
    admin_unit_edit,
    admin_add_unit,
)

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="admin_dashboard", permanent=False), name="admin_root"),
    path("dashboard/", AdminDashboardView.as_view(), name="admin_dashboard"),
    path("properties/", AdminPropertyListView.as_view(), name="admin_properties_list"),
    path("properties/add/", AdminAddPropertyView.as_view(), name="admin_add_property"),
    path("properties/<int:pk>/", AdminPropertyDetailView.as_view(), name="admin_property_detail"),
    path("properties/<int:pk>/edit/", admin_property_edit, name="admin_property_edit"),
    path("properties/<int:property_pk>/units/add/", admin_add_unit, name="admin_add_unit"),
    path("units/<int:pk>/edit/", admin_unit_edit, name="admin_unit_edit"),
    path("users/", AdminUserListView.as_view(), name="admin_user_list"),
    path("users/<int:pk>/assign-role/", AdminAssignRoleView.as_view(), name="admin_assign_role"),
    path("users/<int:pk>/delete/", delete_user, name="admin_delete_user"),
    path("login/", AdminLoginView.as_view(), name="admin-login"),
    path("logout/", auth_views.LogoutView.as_view(next_page="admin-login"), name="admin-logout"),
    path("portal-logout/", AdminLogoutView.as_view(), name="admin_logout"),
]