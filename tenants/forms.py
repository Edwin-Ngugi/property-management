from django import forms
from django.contrib.auth import get_user_model
from django.db import transaction

from properties.models import Lease, Property, Tenant, Unit

User = get_user_model()


class TenantSelfRegistrationForm(forms.ModelForm):
    EMPLOYMENT_CHOICES = [
        ("EMPLOYED", "Employed"),
        ("SELF_EMPLOYED", "Self-Employed"),
        ("UNEMPLOYED", "Unemployed"),
        ("STUDENT", "Student"),
    ]

    # ==========================================================
    # USER INFORMATION
    # ==========================================================

    first_name = forms.CharField(
        max_length=50,
        required=True,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "First Name",
            "autocomplete": "given-name",
        }),
    )

    last_name = forms.CharField(
        max_length=50,
        required=True,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "Last Name",
            "autocomplete": "family-name",
        }),
    )

    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={
            "class": "form-control",
            "placeholder": "Email Address",
            "autocomplete": "email",
        }),
    )

    # ==========================================================
    # TENANT KYC & EMPLOYMENT DETAILS
    # ==========================================================

    kra_pin = forms.CharField(
        max_length=20,
        required=True,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "KRA PIN (e.g. A001234567Z)",
        }),
    )

    employment_status = forms.ChoiceField(
        choices=EMPLOYMENT_CHOICES,
        required=True,
        widget=forms.Select(attrs={
            "class": "form-control",
        }),
    )

    employer_name = forms.CharField(
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "Employer / Business / School (if applicable)",
        }),
    )

    id_document = forms.FileField(
        required=True,
        widget=forms.ClearableFileInput(attrs={
            "class": "form-control",
            "accept": ".pdf,.jpg,.jpeg,.png",
        }),
    )

    next_of_kin_phone = forms.CharField(
        max_length=20,
        required=True,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "Next of Kin Phone Number",
            "autocomplete": "tel",
        }),
    )

    # ==========================================================
    # PROPERTY
    # ==========================================================

    property_obj = forms.ModelChoiceField(
        queryset=Property.objects.all(),
        required=True,
        empty_label="Select Property",
        widget=forms.Select(attrs={
            "class": "form-control",
        }),
    )

    class Meta:
        model = Tenant
        fields = [
            "national_id",
            "phone",
            "unit",
            "unit_type",
            "emergency_contact_name",
            "emergency_contact_phone",
        ]
        widgets = {
            "national_id": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "National ID / Passport Number",
            }),
            "phone": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Phone Number",
                "autocomplete": "tel",
            }),
            "unit": forms.Select(attrs={
                "class": "form-control",
            }),
            "unit_type": forms.Select(attrs={
                "class": "form-control",
            }),
            "emergency_contact_name": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Emergency Contact / Next of Kin Name",
            }),
            "emergency_contact_phone": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Emergency Contact Phone",
            }),
        }

    # ==========================================================
    # INITIALIZATION
    # ==========================================================

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if "emergency_contact_phone" in self.fields:
            self.fields["emergency_contact_phone"].required = False

        self.fields["unit"].queryset = Unit.objects.none()
        self.fields["unit"].empty_label = "Select Unit"

        property_id = self.data.get("property_obj")

        if property_id:
            try:
                self.fields["unit"].queryset = Unit.objects.filter(
                    property_id=property_id,
                    status=Unit.Status.VACANT,
                ).order_by("unit_number")
            except (ValueError, TypeError):
                self.fields["unit"].queryset = Unit.objects.none()

    # ==========================================================
    # FIELD VALIDATIONS
    # ==========================================================

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()

    def clean_national_id(self):
        return self.cleaned_data["national_id"].strip()

    def clean_kra_pin(self):
        return self.cleaned_data["kra_pin"].strip().upper()

    def clean_id_document(self):
        uploaded_file = self.cleaned_data.get("id_document")
        if uploaded_file:
            max_size_bytes = 5 * 1024 * 1024  # 5 MB
            if uploaded_file.size > max_size_bytes:
                raise forms.ValidationError("ID copy must be 5 MB or smaller.")
        return uploaded_file

    # ==========================================================
    # PROPERTY / UNIT / EMPLOYMENT / DUPLICATE VALIDATION
    # ==========================================================

    def clean(self):
        cleaned_data = super().clean()

        email = (cleaned_data.get("email") or "").strip().lower()
        national_id = (cleaned_data.get("national_id") or "").strip()
        property_obj = cleaned_data.get("property_obj")
        unit = cleaned_data.get("unit")
        employment_status = cleaned_data.get("employment_status")
        employer_name = (cleaned_data.get("employer_name") or "").strip()

        existing_user = User.objects.filter(email__iexact=email).first() if email else None
        existing_tenant_by_user = (
            Tenant.objects.filter(user=existing_user).first() if existing_user else None
        )
        existing_tenant_by_id = (
            Tenant.objects.filter(national_id__iexact=national_id).first()
            if national_id
            else None
        )

        if existing_tenant_by_user:
            has_active_lease = Lease.objects.filter(
                tenant=existing_tenant_by_user,
                status=Lease.Status.ACTIVE,
            ).exists()
            if has_active_lease or (
                existing_tenant_by_user.occupancy_status == Tenant.OccupancyStatus.ACTIVE
                and existing_tenant_by_user.unit_id is not None
            ):
                self.add_error(
                    "email",
                    "A tenant with this email already has an active tenancy.",
                )

        if existing_tenant_by_id:
            same_user = (
                existing_tenant_by_user is not None
                and existing_tenant_by_id.pk == existing_tenant_by_user.pk
            )
            if not same_user:
                self.add_error(
                    "national_id",
                    "A tenant with this National ID already exists under another account.",
                )

        if employment_status == "EMPLOYED" and not employer_name:
            self.add_error(
                "employer_name",
                "Please enter your employer name when status is Employed.",
            )

        if property_obj and unit and unit.property_id != property_obj.id:
            self.add_error(
                "unit",
                "The selected unit does not belong to the selected property.",
            )

        if unit and unit.status != Unit.Status.VACANT:
            self.add_error(
                "unit",
                "This unit is no longer vacant. Please select another unit.",
            )

        return cleaned_data

    # ==========================================================
    # SAVE
    # ==========================================================

    @transaction.atomic
    def save(self, commit=True):
        email = self.cleaned_data["email"]
        property_obj = self.cleaned_data["property_obj"]
        unit = self.cleaned_data["unit"]
        kin_phone = self.cleaned_data["next_of_kin_phone"].strip()
        emergency_phone = (
            self.cleaned_data.get("emergency_contact_phone") or kin_phone
        ).strip()

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            base_username = email.split("@")[0][:25] or "tenant"
            username = base_username
            counter = 1
            while User.objects.filter(username=username).exists():
                username = f"{base_username}{counter}"
                counter += 1

            user_kwargs = {
                "username": username,
                "email": email,
                "first_name": self.cleaned_data["first_name"],
                "last_name": self.cleaned_data["last_name"],
            }
            if hasattr(User, "role"):
                user_kwargs["role"] = "TENANT"
            if hasattr(User, "company"):
                user_kwargs["company"] = property_obj.company

            user = User.objects.create_user(**user_kwargs)
            user.set_unusable_password()
            user.save()
        else:
            user.first_name = self.cleaned_data["first_name"]
            user.last_name = self.cleaned_data["last_name"]
            update_fields = ["first_name", "last_name"]
            if hasattr(User, "role") and getattr(user, "role", None) != "TENANT":
                user.role = "TENANT"
                update_fields.append("role")
            if hasattr(User, "company") and property_obj and not getattr(user, "company_id", None):
                user.company = property_obj.company
                update_fields.append("company")
            user.save(update_fields=update_fields)

        tenant = Tenant.objects.filter(user=user).first()
        unit_type = self.cleaned_data.get("unit_type") or (unit.unit_type if unit else None)

        if tenant:
            tenant.company = property_obj.company
            tenant.unit = unit
            tenant.unit_type = unit_type
            tenant.national_id = self.cleaned_data["national_id"]
            tenant.phone = self.cleaned_data["phone"].strip()
            tenant.emergency_contact_name = self.cleaned_data.get("emergency_contact_name", "")
            tenant.emergency_contact_phone = emergency_phone
            tenant.occupancy_status = Tenant.OccupancyStatus.ACTIVE
            tenant.vacated_at = None

            if hasattr(Tenant, "kra_pin"):
                tenant.kra_pin = self.cleaned_data["kra_pin"]
            if hasattr(Tenant, "employment_status"):
                tenant.employment_status = self.cleaned_data["employment_status"]
            if hasattr(Tenant, "employer_name"):
                tenant.employer_name = self.cleaned_data.get("employer_name", "").strip()
            if hasattr(Tenant, "id_document") and self.cleaned_data.get("id_document"):
                tenant.id_document = self.cleaned_data.get("id_document")
            if hasattr(Tenant, "next_of_kin_phone"):
                tenant.next_of_kin_phone = kin_phone

            tenant.save()
        else:
            tenant_kwargs = {
                "user": user,
                "company": property_obj.company,
                "unit": unit,
                "unit_type": unit_type,
                "national_id": self.cleaned_data["national_id"],
                "phone": self.cleaned_data["phone"].strip(),
                "emergency_contact_name": self.cleaned_data.get("emergency_contact_name", ""),
                "emergency_contact_phone": emergency_phone,
                "occupancy_status": Tenant.OccupancyStatus.ACTIVE,
            }

            if hasattr(Tenant, "kra_pin"):
                tenant_kwargs["kra_pin"] = self.cleaned_data["kra_pin"]
            if hasattr(Tenant, "employment_status"):
                tenant_kwargs["employment_status"] = self.cleaned_data["employment_status"]
            if hasattr(Tenant, "employer_name"):
                tenant_kwargs["employer_name"] = self.cleaned_data.get("employer_name", "").strip()
            if hasattr(Tenant, "id_document"):
                tenant_kwargs["id_document"] = self.cleaned_data.get("id_document")
            if hasattr(Tenant, "next_of_kin_phone"):
                tenant_kwargs["next_of_kin_phone"] = kin_phone

            tenant = Tenant.objects.create(**tenant_kwargs)

        if unit:
            unit.status = Unit.Status.OCCUPIED
            unit.save(update_fields=["status"])

            Lease.objects.create(
                tenant=tenant,
                unit=unit,
                start_date=timezone.localdate(),
                end_date=timezone.localdate().replace(year=timezone.localdate().year + 1),
                monthly_rent=unit.monthly_rent,
                status=Lease.Status.ACTIVE,
            )

        return user