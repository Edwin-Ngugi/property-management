from properties.models import Property


def sidebar_flags(request):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {"has_excluded_water_property": False}

    # Checks whether at least one property has water excluded from rent
    has_excluded_water = Property.objects.exclude(
        water_billing_mode__in=["INCLUDED_IN_RENT", "NONE"]
    ).exists()

    return {"has_excluded_water_property": has_excluded_water}