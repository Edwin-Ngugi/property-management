from django import forms
from properties.models import Property, PropertyCategory


class PropertyForm(forms.ModelForm):
    category = forms.ChoiceField(
        choices=PropertyCategory.choices,
        widget=forms.Select(attrs={"class": "form-select"}),
        required=True,
    )

    class Meta:
        model = Property
        fields = [
            "name",
            "category",
            "address",
            "city",
            "water_billing_mode",
            "water_rate_per_unit",
            "description",
            "image",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. Sunrise Apartments"}),
            "address": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. 104 Ring Road, Westlands"}),
            "city": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. Nairobi"}),
            "water_billing_mode": forms.Select(attrs={"class": "form-select"}),
            "water_rate_per_unit": forms.NumberInput(
                attrs={"class": "form-control", "step": "0.01", "min": "0", "placeholder": "e.g. 150.00"}
            ),
            "description": forms.Textarea(
                attrs={"class": "form-control", "rows": 3, "placeholder": "Brief details about property amenities or features..."}
            ),
            "image": forms.FileInput(attrs={"class": "form-control", "accept": "image/*"}),
        }