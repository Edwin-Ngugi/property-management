from django import forms
from django.db import models
from properties.models import RentInvoice, Lease, Property


class SingleInvoiceForm(forms.ModelForm):
    class Meta:
        model = RentInvoice
        fields = [
            "lease",
            "charge_type",
            "billing_month",
            "amount_due",
            "due_date",
            "status",
        ]
        widgets = {
            "lease": forms.Select(attrs={"class": "form-select"}),
            "charge_type": forms.Select(attrs={"class": "form-select"}),
            "billing_month": forms.DateInput(attrs={"class": "form-control", "type": "date"}),
            "units_consumed": forms.NumberInput(
                attrs={
                    "class": "form-control",
                    "step": "0.01",
                    "min": "0",
                    "placeholder": "Optional (e.g. water units)",
                }
            ),
            "amount_due": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "due_date": forms.DateInput(attrs={"class": "form-control", "type": "date"}),
            "status": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        user_properties = kwargs.pop("user_properties", None)
        model_field_names = {f.name for f in RentInvoice._meta.get_fields()}

        resolved_fields = [f for f in self._meta.fields if f in model_field_names]
        if "units_consumed" in model_field_names and "units_consumed" not in resolved_fields:
            insert_idx = (
                resolved_fields.index("amount_due")
                if "amount_due" in resolved_fields
                else len(resolved_fields)
            )
            resolved_fields.insert(insert_idx, "units_consumed")
        self._meta.fields = resolved_fields

        super().__init__(*args, **kwargs)

        if user_properties is not None:
            self.fields["lease"].queryset = (
                Lease.objects.filter(
                    unit__property__in=user_properties,
                    status=Lease.Status.ACTIVE,
                )
                .select_related("unit", "unit__property", "tenant", "tenant__user")
                .order_by("unit__property__name", "unit__unit_number")
            )


class BulkInvoiceGenerationForm(forms.Form):
    class ChargeMode(models.TextChoices):
        RENT = "RENT", "Monthly Rent Only"
        WATER = "WATER", "Water Invoices Only"
        BOTH = "BOTH", "Rent + Water Invoices"

    property = forms.ModelChoiceField(
        queryset=Property.objects.none(),
        widget=forms.Select(attrs={"class": "form-select"}),
        empty_label="Select Property",
    )
    charge_mode = forms.ChoiceField(
        choices=ChargeMode.choices,
        initial=ChargeMode.RENT,
        widget=forms.Select(attrs={"class": "form-select"}),
        help_text="Choose whether to generate rent, water, or both for the billing month.",
    )
    billing_date = forms.DateField(
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
        help_text="The start date of the billing cycle (e.g. 2026-12-01)",
    )
    due_date = forms.DateField(
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
        help_text="Invoice payment deadline",
    )

    def __init__(self, *args, **kwargs):
        user_properties = kwargs.pop("user_properties", None)
        super().__init__(*args, **kwargs)
        if user_properties is not None:
            self.fields["property"].queryset = user_properties.order_by("name")