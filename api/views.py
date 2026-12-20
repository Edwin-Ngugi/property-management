from datetime import date
from decimal import Decimal
import hashlib
import hmac
import re
import traceback

from django.conf import settings
from django.contrib.auth import authenticate
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.authentication import TokenAuthentication
from rest_framework.authtoken.models import Token
from rest_framework.decorators import (
    action,
    api_view,
    permission_classes,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from properties.models import (
    Company,
    EquityConfiguration,
    EquityTransactionLog,
    Lease,
    Payment,
    Property,
    Receipt,
    RentInvoice,
    Tenant,
    Unit,
    issue_receipt_for_paid_invoice,
)
from properties.receipt_notifications import notify_tenant_payment_and_receipt

from .equity import EquityService, normalize_phone_number
from .permissions import IsAccountant, IsManagement
from .serializers import (
    CompanySerializer,
    EquityConfigurationSerializer,
    EquityTransactionLogSerializer,
    LeaseSerializer,
    PaymentSerializer,
    PropertySerializer,
    RentInvoiceSerializer,
    TenantSerializer,
    UnitSerializer,
)


def _is_admin_user(user):
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and (getattr(user, "role", None) == "ADMIN" or getattr(user, "is_superuser", False))
    )


def _verify_equity_webhook_signature(request) -> bool:
    secret = getattr(settings, "EQUITY_WEBHOOK_SECRET", "")
    if not secret:
        return True
    provided_sig = (
        request.headers.get("X-Signature")
        or request.headers.get("Signature")
        or ""
    ).strip()
    if not provided_sig:
        return False
    computed = hmac.new(
        secret.encode("utf-8"),
        request.body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(computed, provided_sig)


def _extract_equity_callback_fields(data: dict) -> dict:
    tx = data.get("transaction") if isinstance(data.get("transaction"), dict) else data
    raw_amount = (
        tx.get("amount")
        or tx.get("transactionAmount")
        or data.get("amount")
        or Decimal("0.00")
    )
    try:
        amount = Decimal(str(raw_amount)).quantize(Decimal("0.01"))
    except Exception:
        amount = Decimal("0.00")

    raw_phone = str(
        tx.get("phoneNumber")
        or tx.get("payerPhone")
        or tx.get("mobileNumber")
        or tx.get("mobile")
        or ""
    ).strip()
    phone_number = ""
    if raw_phone:
        try:
            phone_number = normalize_phone_number(raw_phone)
        except ValueError:
            phone_number = raw_phone

    return {
        "bank_reference": str(
            tx.get("reference")
            or tx.get("transactionReference")
            or tx.get("receiptNumber")
            or tx.get("receipt_number")
            or tx.get("transactionId")
            or tx.get("id")
            or ""
        ).strip(),
        "account_number": str(
            tx.get("accountNumber")
            or tx.get("account_number")
            or data.get("accountNumber")
            or ""
        ).strip(),
        "bill_reference": str(
            tx.get("billReferenceNumber")
            or tx.get("paymentRef")
            or tx.get("accountReference")
            or tx.get("transactionNarration")
            or tx.get("narrative")
            or tx.get("description")
            or ""
        ).strip(),
        "payer_name": str(
            tx.get("customerName")
            or tx.get("payerName")
            or tx.get("debitPartyName")
            or ""
        ).strip(),
        "payer_phone": phone_number,
        "amount": amount,
        "channel": str(
            tx.get("channel")
            or tx.get("paymentMethod")
            or tx.get("transferType")
            or "EQUITY"
        ).strip().upper(),
    }


def _parse_account_unit_reference(bill_reference: str, fallback_account: str = ""):
    raw = (bill_reference or "").strip().upper()
    account_ref = (fallback_account or "").strip()
    unit_token = ""

    # Matches patterns like "123456#A4", "123456#UNIT-A4", "123456/A4", "123456:A4"
    match = re.search(r"([A-Z0-9_-]{3,})\s*[#:/]\s*([A-Z0-9_-]+)", raw)
    if match:
        account_ref = match.group(1)
        unit_token = match.group(2).removeprefix("UNIT-").strip()

    return account_ref, unit_token


def _find_matching_invoice(bill_reference: str, payer_phone: str, account_number: str):
    ref_upper = (bill_reference or "").strip().upper()

    # 1. Exact invoice number (e.g., INV-000042)
    if ref_upper:
        inv_match = re.search(r"\b(INV-\d+)\b", ref_upper)
        if inv_match:
            invoice = (
                RentInvoice.objects.select_related(
                    "lease__tenant__user",
                    "lease__unit__property",
                )
                .filter(invoice_number__iexact=inv_match.group(1))
                .order_by("-id")
                .first()
            )
            if invoice:
                return invoice

    # 2. Deterministic account#unit matching (e.g., 123456#A4, 123456#UNIT-A4)
    parsed_account, unit_token = _parse_account_unit_reference(
        bill_reference=bill_reference,
        fallback_account=account_number,
    )
    if unit_token:
        leases_qs = Lease.objects.select_related(
            "tenant__user",
            "unit__property",
        ).filter(status=Lease.Status.ACTIVE)

        if parsed_account:
            scoped = leases_qs.filter(
                unit__property__equity_configuration__account_number__iexact=parsed_account
            )
            if not scoped.exists():
                return None
            leases_qs = scoped

        candidates = list(
            leases_qs.filter(
                Q(unit__unit_number__iexact=unit_token)
                | Q(unit__unit_number__iexact=f"UNIT-{unit_token}")
            )
        )
        if len(candidates) == 1:
            lease = candidates[0]
            open_inv = (
                RentInvoice.objects.filter(lease=lease)
                .exclude(status=RentInvoice.Status.PAID)
                .order_by("due_date", "id")
                .first()
            )
            return open_inv
        return None

    # 3. Fallback: phone number scoped by account_number when provided
    if payer_phone:
        tenant_qs = Tenant.objects.filter(phone__icontains=payer_phone[-9:])
        open_inv_qs = (
            RentInvoice.objects.select_related("lease__tenant__user", "lease__unit__property")
            .filter(lease__tenant__in=tenant_qs, lease__status=Lease.Status.ACTIVE)
            .exclude(status=RentInvoice.Status.PAID)
        )
        if account_number:
            scoped_inv = open_inv_qs.filter(
                lease__unit__property__equity_configuration__account_number__iexact=account_number
            )
            if scoped_inv.exists():
                open_inv_qs = scoped_inv

        candidates = list(open_inv_qs.order_by("due_date", "id")[:2])
        if len(candidates) == 1:
            return candidates[0]

    return None


def _recalculate_invoice_totals(invoice_id):
    invoice = RentInvoice.objects.select_for_update().get(pk=invoice_id)
    total_paid = (
        invoice.payments.filter(status=Payment.Status.COMPLETED)
        .aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )
    total_paid = Decimal(total_paid)
    invoice.amount_paid = total_paid

    balance = max(Decimal(invoice.amount_due) - total_paid, Decimal("0.00"))
    if balance <= Decimal("0.00"):
        invoice.status = RentInvoice.Status.PAID
    elif total_paid > Decimal("0.00"):
        invoice.status = RentInvoice.Status.PARTIAL
    else:
        invoice.status = RentInvoice.Status.UNPAID

    invoice.save(update_fields=["amount_paid", "status", "updated_at"])
    return invoice, balance


def _dispatch_payment_notifications(payment_id, invoice_id, receipt_id):
    payment = (
        Payment.objects.select_related(
            "tenant__user",
            "invoice__lease__unit__property__company",
        )
        .filter(pk=payment_id)
        .first()
    )
    invoice = (
        RentInvoice.objects.select_related(
            "lease__tenant__user",
            "lease__unit__property__company",
        )
        .filter(pk=invoice_id)
        .first()
    )
    receipt = (
        Receipt.objects.select_related(
            "tenant__user",
            "invoice__lease__unit__property__company",
        )
        .filter(pk=receipt_id)
        .first()
        if receipt_id
        else None
    )

    if payment and invoice:
        notify_tenant_payment_and_receipt(payment, invoice, receipt=receipt)


# =========================================================
# LOGIN
# =========================================================

class LoginAPIView(APIView):

    permission_classes = []

    def post(self, request):

        username = request.data.get("username")
        password = request.data.get("password")

        user = authenticate(
            username=username,
            password=password
        )

        if user is None:

            return Response(
                {
                    "error": "Invalid username or password."
                },
                status=status.HTTP_401_UNAUTHORIZED
            )

        token, created = Token.objects.get_or_create(
            user=user
        )

        return Response(
            {
                "token": token.key,

                "user": {
                    "id": user.id,
                    "username": user.username,
                    "email": user.email,
                    "role": user.role,
                    "company": user.company_id,
                }
            }
        )


# =========================================================
# COMPANY
# =========================================================

class CompanyViewSet(viewsets.ModelViewSet):

    serializer_class = CompanySerializer
    permission_classes = [IsManagement]

    def get_queryset(self):

        user = self.request.user

        if user.role == "ADMIN":
            return Company.objects.all()

        return Company.objects.filter(
            id=user.company_id
        )


# =========================================================
# PROPERTY
# =========================================================

class PropertyViewSet(viewsets.ModelViewSet):

    serializer_class = PropertySerializer
    permission_classes = [IsManagement]

    def get_queryset(self):

        user = self.request.user

        queryset = Property.objects.select_related(
            "company"
        )

        if user.role == "ADMIN":
            return queryset.all()

        return queryset.filter(
            company=user.company
        )

    @action(
        detail=True,
        methods=["get", "put", "patch"],
        url_path="equity-config",
    )
    def equity_config(self, request, pk=None):
        property_obj = self.get_object()
        config = EquityConfiguration.objects.filter(property=property_obj).first()

        if request.method == "GET":
            if config is None:
                return Response(
                    {"configured": False, "detail": "No Equity account has been configured for this property."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            return Response(EquityConfigurationSerializer(config).data)

        if not _is_admin_user(request.user):
            return Response(
                {"detail": "Only ADMIN users can create or update Equity configuration."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = EquityConfigurationSerializer(
            instance=config,
            data=request.data,
            partial=(request.method == "PATCH"),
            context={"request": request, "property": property_obj},
        )
        serializer.is_valid(raise_exception=True)
        config = serializer.save()
        return Response(EquityConfigurationSerializer(config).data, status=status.HTTP_200_OK)


# =========================================================
# UNIT
# =========================================================

class UnitViewSet(viewsets.ModelViewSet):

    serializer_class = UnitSerializer
    permission_classes = [IsManagement]

    def get_queryset(self):

        user = self.request.user

        queryset = Unit.objects.select_related(
            "property"
        )

        if user.role == "ADMIN":
            return queryset.all()

        return queryset.filter(
            property__company=user.company
        )


# =========================================================
# TENANT
# =========================================================

class TenantViewSet(viewsets.ModelViewSet):

    serializer_class = TenantSerializer
    permission_classes = [IsManagement]

    def get_queryset(self):

        user = self.request.user

        queryset = Tenant.objects.select_related(
            "user",
            "company"
        )

        if user.role == "ADMIN":
            return queryset.all()

        return queryset.filter(
            company=user.company
        )


# =========================================================
# LEASE
# =========================================================

class LeaseViewSet(viewsets.ModelViewSet):

    serializer_class = LeaseSerializer
    permission_classes = [IsManagement]

    def get_queryset(self):

        user = self.request.user

        queryset = Lease.objects.select_related(
            "tenant__user",
            "unit__property",
        )

        if user.role == "ADMIN":
            return queryset.all()

        return queryset.filter(
            unit__property__company=user.company
        )


# =========================================================
# RENT INVOICE
# =========================================================

class RentInvoiceViewSet(viewsets.ModelViewSet):

    serializer_class = RentInvoiceSerializer
    permission_classes = [
        IsManagement | IsAccountant
    ]

    def get_queryset(self):

        user = self.request.user

        queryset = RentInvoice.objects.select_related(
            "lease__tenant__user",
            "lease__unit__property",
        )

        if user.role == "ADMIN":
            return queryset.all()

        return queryset.filter(
            lease__unit__property__company=user.company
        )


# =========================================================
# ACCOUNTING DASHBOARD
# =========================================================

class AccountingDashboardAPIView(APIView):

    permission_classes = [IsAccountant]

    def get(self, request):

        company = request.user.company

        invoices = RentInvoice.objects.filter(
            lease__unit__property__company=company
        )

        total_billed = invoices.aggregate(
            total=Sum("amount_due")
        )["total"] or Decimal("0.00")

        total_collected = invoices.aggregate(
            total=Sum("amount_paid")
        )["total"] or Decimal("0.00")

        outstanding = max(
            Decimal(total_billed) -
            Decimal(total_collected),
            Decimal("0.00")
        )

        paid_count = invoices.filter(
            status=RentInvoice.Status.PAID
        ).count()

        partial_count = invoices.filter(
            status=RentInvoice.Status.PARTIAL
        ).count()

        overdue_count = invoices.filter(
            status=RentInvoice.Status.OVERDUE
        ).count()

        unpaid_count = invoices.filter(
            status=RentInvoice.Status.UNPAID
        ).count()

        return Response(
            {
                "total_billed": total_billed,
                "total_collected": total_collected,
                "outstanding": outstanding,
                "paid_invoices": paid_count,
                "partial_invoices": partial_count,
                "overdue_invoices": overdue_count,
                "unpaid_invoices": unpaid_count,
            }
        )


# =========================================================
# GENERATE INVOICES
# =========================================================

class GenerateInvoicesAPIView(APIView):

    authentication_classes = [
        TokenAuthentication
    ]

    permission_classes = [
        IsAuthenticated
    ]

    def post(self, request):

        billing_month = request.data.get(
            "billing_month"
        )

        if not billing_month:

            return Response(
                {
                    "error": (
                        "billing_month is required."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        try:

            year, month = map(
                int,
                billing_month.split("-")
            )

            billing_date = date(
                year,
                month,
                1
            )

        except (ValueError, TypeError):

            return Response(
                {
                    "error": (
                        "Invalid billing_month. "
                        "Use YYYY-MM format."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        leases = Lease.objects.filter(
            status=Lease.Status.ACTIVE,
            start_date__lte=billing_date,
            end_date__gte=billing_date,
            unit__property__company=request.user.company
        ).select_related(
            "tenant",
            "unit",
            "unit__property"
        )

        generated = []
        skipped = []

        with transaction.atomic():

            for lease in leases:

                existing_invoice = (
                    RentInvoice.objects.filter(
                        lease=lease,
                        billing_month=billing_date
                    ).first()
                )

                if existing_invoice:

                    skipped.append(
                        existing_invoice.invoice_number
                    )

                    continue

                invoice_number = (
                    generate_invoice_number()
                )

                due_date = date(
                    year,
                    month,
                    5
                )

                invoice = RentInvoice.objects.create(
                    lease=lease,
                    invoice_number=invoice_number,
                    billing_month=billing_date,
                    due_date=due_date,
                    amount_due=lease.monthly_rent,
                    amount_paid=Decimal("0.00"),
                    status=RentInvoice.Status.UNPAID
                )

                generated.append(
                    invoice.invoice_number
                )

        return Response(
            {
                "message": (
                    "Invoice generation completed."
                ),
                "billing_month": billing_date,
                "generated_count": len(generated),
                "skipped_count": len(skipped),
                "generated_invoices": generated,
                "skipped_invoices": skipped,
            },
            status=status.HTTP_201_CREATED
        )


# =========================================================
# GENERATE INVOICE NUMBER
# =========================================================

def generate_invoice_number():

    last_invoice = (
        RentInvoice.objects
        .order_by("-id")
        .first()
    )

    if last_invoice is None:

        next_number = 1

    else:

        next_number = (
            last_invoice.id + 1
        )

    return f"INV-{next_number:06d}"


# =========================================================
# EQUITY BANK / JENGA CALLBACK
# =========================================================

@api_view(["POST"])
@permission_classes([AllowAny])
def equity_callback(request):
    if not _verify_equity_webhook_signature(request):
        return Response(
            {"detail": "Invalid webhook signature."},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    payload = request.data if isinstance(request.data, dict) else {}
    parsed = _extract_equity_callback_fields(payload)
    bank_ref = parsed["bank_reference"]
    amount = parsed["amount"]

    if not bank_ref or amount <= Decimal("0.00"):
        return Response(
            {"status": "error", "detail": "Missing bank reference or valid positive amount."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    receipt = None

    try:
        with transaction.atomic():
            log_entry, created = EquityTransactionLog.objects.select_for_update().get_or_create(
                bank_reference=bank_ref,
                defaults={
                    "account_number": parsed["account_number"],
                    "bill_reference": parsed["bill_reference"],
                    "payer_name": parsed["payer_name"],
                    "payer_phone": parsed["payer_phone"],
                    "amount": amount,
                    "channel": parsed["channel"],
                    "raw_payload": payload,
                },
            )

            if not created and log_entry.status == EquityTransactionLog.Status.RECONCILED:
                existing_receipt = (
                    Receipt.objects.filter(invoice=log_entry.invoice).first()
                    if log_entry.invoice_id
                    else None
                )
                return Response(
                    {
                        "status": "ok",
                        "detail": "Transaction already reconciled.",
                        "bank_reference": bank_ref,
                        "receipt_number": existing_receipt.receipt_number if existing_receipt else None,
                    },
                    status=status.HTTP_200_OK,
                )

            invoice = _find_matching_invoice(
                bill_reference=parsed["bill_reference"],
                payer_phone=parsed["payer_phone"],
                account_number=parsed["account_number"],
            )

            if not invoice:
                log_entry.status = EquityTransactionLog.Status.UNMATCHED
                log_entry.notes = "No matching RentInvoice, active Unit, or Tenant phone found."
                log_entry.processed_at = timezone.now()
                log_entry.save(update_fields=["status", "notes", "processed_at"])
                return Response(
                    {
                        "status": "unmatched",
                        "detail": "Logged for manual reconciliation.",
                        "bank_reference": bank_ref,
                    },
                    status=status.HTTP_200_OK,
                )

            invoice = RentInvoice.objects.select_for_update().get(pk=invoice.pk)

            payment = Payment.objects.filter(transaction_reference=bank_ref).first()
            if not payment:
                payment = Payment.objects.create(
                    invoice=invoice,
                    tenant=invoice.lease.tenant,
                    amount=amount,
                    method=Payment.Method.EQUITY,
                    status=Payment.Status.COMPLETED,
                    transaction_reference=bank_ref,
                    equity_account_number=parsed["account_number"],
                    phone_number=parsed["payer_phone"],
                    payment_date=timezone.now(),
                    notes=f"Equity callback ({parsed['bill_reference'] or bank_ref})",
                )
            elif payment.status != Payment.Status.COMPLETED:
                payment.invoice = invoice
                payment.tenant = invoice.lease.tenant
                payment.amount = amount
                payment.method = Payment.Method.EQUITY
                payment.status = Payment.Status.COMPLETED
                payment.equity_account_number = parsed["account_number"] or payment.equity_account_number
                payment.phone_number = parsed["payer_phone"] or payment.phone_number
                payment.payment_date = payment.payment_date or timezone.now()
                payment.save()

            invoice, balance = _recalculate_invoice_totals(invoice.pk)
            receipt = issue_receipt_for_paid_invoice(payment, invoice)

            log_entry.invoice = invoice
            log_entry.payment = payment
            log_entry.status = EquityTransactionLog.Status.RECONCILED
            log_entry.notes = (
                f"Matched to {invoice.invoice_number}"
                + (f" (Receipt {receipt.receipt_number})" if receipt else "")
            )
            log_entry.processed_at = timezone.now()
            log_entry.save(
                update_fields=["invoice", "payment", "status", "notes", "processed_at"]
            )

            transaction.on_commit(
                lambda p_id=payment.id, i_id=invoice.id, r_id=(receipt.id if receipt else None): _dispatch_payment_notifications(p_id, i_id, r_id)
            )

    except IntegrityError:
        return Response(
            {"status": "ok", "detail": "Duplicate reference ignored.", "bank_reference": bank_ref},
            status=status.HTTP_200_OK,
        )

    return Response(
        {
            "status": "ok",
            "bank_reference": bank_ref,
            "payment_id": payment.id,
            "invoice_number": invoice.invoice_number,
            "amount_paid": invoice.amount_paid,
            "balance": balance,
            "invoice_status": invoice.status,
            "receipt_number": receipt.receipt_number if receipt else None,
        },
        status=status.HTTP_200_OK,
    )


# =========================================================
# EQUITY TRANSACTION LOG VIEWSET
# =========================================================

class EquityTransactionLogViewSet(viewsets.ReadOnlyModelViewSet):

    serializer_class = EquityTransactionLogSerializer
    permission_classes = [IsManagement | IsAccountant]

    def get_queryset(self):
        user = self.request.user
        queryset = EquityTransactionLog.objects.select_related(
            "invoice",
            "invoice__lease__unit__property",
            "payment",
        )
        if _is_admin_user(user):
            return queryset.all()
        return queryset.filter(
            invoice__lease__unit__property__company=user.company
        )


# =========================================================
# PAYMENT VIEWSET
# =========================================================

class PaymentViewSet(
    viewsets.ModelViewSet
):

    serializer_class = PaymentSerializer
    permission_classes = [IsAccountant]

    def get_queryset(self):

        user = self.request.user

        queryset = (
            Payment.objects
            .select_related(
                "invoice",
                "invoice__lease",
                "invoice__lease__tenant",
                "invoice__lease__tenant__user",
                "invoice__lease__unit",
                "invoice__lease__unit__property",
                "tenant",
                "tenant__user",
            )
        )

        if user.role == "ADMIN":

            return queryset.all()

        return queryset.filter(
            invoice__lease__unit__property__company=(
                user.company
            )
        )

    def perform_create(
        self,
        serializer
    ):

        invoice = (
            serializer.validated_data[
                "invoice"
            ]
        )

        tenant = (
            invoice.lease.tenant
        )

        serializer.save(
            tenant=tenant
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="complete"
    )
    def complete_payment(
        self,
        request,
        pk=None
    ):

        with transaction.atomic():

            payment = (
                Payment.objects
                .select_for_update()
                .select_related(
                    "invoice"
                )
                .get(
                    pk=pk
                )
            )

            if payment.status == (
                Payment.Status.COMPLETED
            ):

                return Response(
                    {
                        "message": (
                            "Payment is already "
                            "completed."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            if payment.status in [
                Payment.Status.FAILED,
                Payment.Status.REVERSED
            ]:

                return Response(
                    {
                        "error": (
                            f"Cannot complete a "
                            f"{payment.status.lower()} "
                            f"payment."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            invoice = (
                RentInvoice.objects
                .select_for_update()
                .get(
                    pk=payment.invoice_id
                )
            )

            total_paid = (
                invoice.payments
                .filter(
                    status=Payment.Status.COMPLETED
                )
                .exclude(
                    pk=payment.pk
                )
                .aggregate(
                    total=Sum("amount")
                )["total"]
                or Decimal("0.00")
            )

            total_paid = Decimal(
                total_paid
            )

            outstanding_balance = max(
                Decimal(invoice.amount_due)
                - total_paid,
                Decimal("0.00")
            )

            if Decimal(
                payment.amount
            ) > outstanding_balance:

                return Response(
                    {
                        "error": (
                            "Payment cannot exceed "
                            "the remaining invoice "
                            "balance."
                        ),
                        "payment_amount": (
                            payment.amount
                        ),
                        "outstanding_balance": (
                            outstanding_balance
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            payment.status = (
                Payment.Status.COMPLETED
            )

            payment.payment_date = (
                timezone.now()
            )

            payment.save(
                update_fields=[
                    "status",
                    "payment_date",
                    "updated_at",
                ]
            )

            invoice, balance = _recalculate_invoice_totals(invoice.pk)
            receipt = issue_receipt_for_paid_invoice(payment, invoice)

            transaction.on_commit(
                lambda p_id=payment.id, i_id=invoice.id, r_id=(receipt.id if receipt else None): _dispatch_payment_notifications(p_id, i_id, r_id)
            )

        return Response(
            {
                "message": (
                    "Payment completed successfully."
                ),

                "payment": PaymentSerializer(
                    payment,
                    context={
                        "request": request
                    }
                ).data,

                "invoice_status": (
                    invoice.status
                ),

                "amount_paid": (
                    invoice.amount_paid
                ),

                "balance": balance,

                "receipt_number": (
                    receipt.receipt_number if receipt else None
                ),
            },
            status=status.HTTP_200_OK
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="equity-stk"
    )
    def equity_stk_payment(
        self,
        request,
        pk=None
    ):

        payment = self.get_object()

        if payment.status == Payment.Status.COMPLETED:
            return Response(
                {"error": "This payment is already completed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        phone_number = (
            request.data.get("phone_number")
            or payment.phone_number
        )

        if not phone_number:
            return Response(
                {"error": "Phone number is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            phone_number = normalize_phone_number(phone_number)
        except ValueError as error:
            return Response(
                {"error": str(error)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            amount = Decimal(str(payment.amount))
        except (TypeError, ValueError):
            return Response(
                {"error": "Invalid payment amount."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if amount <= 0:
            return Response(
                {"error": "Payment amount must be greater than zero."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        invoice = payment.invoice

        completed_total = (
            invoice.payments
            .filter(status=Payment.Status.COMPLETED)
            .exclude(pk=payment.pk)
            .aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )
        completed_total = Decimal(completed_total)
        outstanding_balance = max(
            Decimal(invoice.amount_due) - completed_total,
            Decimal("0.00"),
        )

        if outstanding_balance <= 0:
            return Response(
                {
                    "error": "This invoice has no outstanding balance.",
                    "invoice": invoice.invoice_number,
                    "balance": 0,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if amount > outstanding_balance:
            return Response(
                {
                    "error": "Payment amount cannot be greater than the outstanding invoice balance.",
                    "payment_amount": amount,
                    "outstanding_balance": outstanding_balance,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        property_obj = invoice.lease.unit.property
        try:
            equity_config = property_obj.equity_configuration
        except EquityConfiguration.DoesNotExist:
            return Response(
                {"error": f"No Equity account is configured for {property_obj.name}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not equity_config.is_active or not equity_config.has_credentials:
            return Response(
                {"error": f"The Equity account for {property_obj.name} is inactive or incompletely configured."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        account_reference = equity_config.build_account_reference(invoice)

        payment.phone_number = phone_number
        payment.method = Payment.Method.EQUITY
        payment.status = Payment.Status.PENDING
        payment.external_request_id = None
        payment.equity_account_number = equity_config.account_number
        payment.save(
            update_fields=[
                "phone_number",
                "method",
                "status",
                "external_request_id",
                "equity_account_number",
                "updated_at",
            ]
        )

        try:
            equity_response = EquityService.initiate_mpesa_stk_to_account(
                phone_number=phone_number,
                amount=amount,
                account_reference=account_reference,
                equity_config=equity_config,
                callback_url=equity_config.callback_url,
            )
        except Exception as error:
            traceback.print_exc()
            payment.status = Payment.Status.FAILED
            payment.save(update_fields=["status", "updated_at"])
            return Response(
                {
                    "error": "Unable to initiate Equity payment request.",
                    "details": str(error),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        request_id = (
            equity_response.get("requestId")
            or equity_response.get("transactionId")
            or equity_response.get("reference")
            or ""
        )
        if request_id:
            payment.external_request_id = str(request_id)
            payment.save(update_fields=["external_request_id", "updated_at"])

        return Response(
            {
                "message": "Equity payment request sent successfully.",
                "payment_id": payment.id,
                "invoice": invoice.invoice_number,
                "account_reference": account_reference,
                "equity_account_number": equity_config.account_number,
                "amount": amount,
                "phone_number": phone_number,
                "external_request_id": payment.external_request_id,
                "equity_response": equity_response,
                "outstanding_balance": outstanding_balance,
            },
            status=status.HTTP_200_OK,
        )
