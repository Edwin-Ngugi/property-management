"""
URL configuration for project project.
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

urlpatterns = [
    path("", RedirectView.as_view(url="/management/login/", permanent=False)),
    path("admin/", admin.site.urls),
    path("", include("accounts.urls")),
    path("api/", include("api.urls")),
    path("accounting/", include("accounting.urls")),
    path("tenant/", include("tenants.page_urls")),
    path("api/tenant/", include("tenants.urls")),
    path("management/", include("management.urls")),
    path("portal_admin/", include("portal_admin.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)