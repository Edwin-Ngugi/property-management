from functools import wraps
from django.shortcuts import redirect, render

MANAGEMENT_ROLES = {
    "ADMIN",
    "COMPANY_ADMIN",
    "MANAGER",
    "PROPERTY_MANAGER",
    "ACCOUNTANT",
    "CARETAKER",
    "STAFF",
}

def get_accessible_properties(request):
    """Return Property queryset scoped to the authenticated management user."""
    from properties.models import Property

    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return Property.objects.none()

    if getattr(user, "is_superuser", False):
        return Property.objects.all()

    role = str(getattr(user, "role", "")).upper()
    if role in {"ADMIN", "COMPANY_ADMIN"}:
        company = getattr(user, "company", None)
        if company is not None:
            return Property.objects.filter(company=company)
        return Property.objects.all()

    # Adjust relation names if your Property/Manager/Staff model uses different M2M/FK fields
    filters = Q(managers=user) | Q(company__users=user)
    try:
        return Property.objects.filter(filters).distinct()
    except Exception:
        return Property.objects.none()

def is_management_user(user):
    """Utility function to verify management permissions."""
    if not user or not user.is_authenticated:
        return False
    role = str(getattr(user, "role", "")).upper()
    return bool(
        role in MANAGEMENT_ROLES
        or getattr(user, "is_staff", False)
        or getattr(user, "is_superuser", False)
    )


def management_access_required(view_func):
    """Decorator enforcing management authentication and role access."""

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("/management/login/?expired=1")

        if not is_management_user(request.user):
            return render(
                request,
                "management/login.html",
                status=403,
            )

        return view_func(request, *args, **kwargs)

    return wrapper