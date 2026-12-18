import csv
from decimal import Decimal
from functools import wraps

from django.apps import apps
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.views import (
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views import View

from properties.models import Property, RentInvoice
from .models import EmployeeExpense

User = get_user_model()


# -------------------------------------------------------------------
# Custom Decorator
# -------------------------------------------------------------------
def accountant_required(view_func):
    """Restrict access to authenticated ADMIN and ACCOUNTANT roles."""
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("accountant-login")

        user_role = getattr(request.user, "role", None)

        if request.user.is_superuser or user_role in ["ADMIN", "ACCOUNTANT"]:
            return view_func(request, *args, **kwargs)

        logout(request)
        messages.error(request, "Access denied. Insufficient privileges.")
        return redirect("accountant-login")

    return _wrapped_view


# -------------------------------------------------------------------
# Login View
# -------------------------------------------------------------------
class AccountantLoginView(View):
    template_name = "accounting/login.html"

    def get(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            user_role = getattr(request.user, "role", None)
            if request.user.is_superuser or request.user.is_staff or user_role in ["ADMIN", "ACCOUNTANT"]:
                return redirect("accounting-dashboard")
        return render(request, self.template_name)

    def post(self, request, *args, **kwargs):
        username_val = request.POST.get("username", "").strip()
        password_val = request.POST.get("password", "")

        user = authenticate(request, username=username_val, password=password_val)

        if user is not None:
            user_role = getattr(user, "role", None)
            if user.is_superuser or user.is_staff or user_role in ["ADMIN", "ACCOUNTANT"]:
                login(request, user)
                messages.success(request, f"Welcome back, {user.get_full_name() or user.username}.")
                return redirect("accounting-dashboard")
            else:
                messages.error(request, "Access restricted. Account lacks Accountant privileges.")
        else:
            messages.error(request, "Invalid username or password.")

        return render(request, self.template_name, {"username": username_val})


# -------------------------------------------------------------------
# Password Reset Views
# -------------------------------------------------------------------
class AdminPasswordResetView(PasswordResetView):
    template_name = "accounting/password_reset.html"
    email_template_name = "portal_admin/password_reset_email.html"
    subject_template_name = "portal_admin/password_reset_subject.txt"
    success_url = reverse_lazy("admin_password_reset_done")


class AdminPasswordResetDoneView(PasswordResetDoneView):
    template_name = "accounting/password_reset_done.html"


class AdminPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = "portal_admin/password_reset_confirm.html"
    success_url = reverse_lazy("admin_password_reset_complete")


class AdminPasswordResetCompleteView(PasswordResetCompleteView):
    template_name = "portal_admin/password_reset_complete.html"


# -------------------------------------------------------------------
# Dashboard & Protected Views
# -------------------------------------------------------------------
@accountant_required
def dashboard(request):
    return render(request, "accounting/dashboard.html")


@accountant_required
def invoice_list(request):
    invoices_qs = RentInvoice.objects.select_related(
        "lease",
        "lease__tenant",
        "lease__unit",
        "lease__unit__property",
    ).order_by("-due_date")

    return render(
        request,
        "accounting/invoices.html",
        {"invoices": invoices_qs},
    )


@accountant_required
def payment_list(request):
    return render(request, "accounting/payments.html")


@accountant_required
def expense_list(request):
    if request.method == "POST":
        action = request.POST.get("action", "create")

        if action == "mark_paid":
            expense_id = request.POST.get("expense_id")
            expense = EmployeeExpense.objects.filter(pk=expense_id).first()
            if expense:
                expense.status = "PAID"
                expense.save(update_fields=["status"])
                messages.success(request, f"{expense.reference} marked as Paid.")
            return redirect("accounting-expenses")

        employee_id = request.POST.get("employee")
        property_id = request.POST.get("property") or None
        category = request.POST.get("category", "SALARY")
        amount = request.POST.get("amount")
        payment_method = request.POST.get("payment_method", "MPESA")
        transaction_code = request.POST.get("transaction_code", "").strip()
        payment_date = request.POST.get("payment_date") or None
        status = request.POST.get("status", "PAID")
        notes = request.POST.get("notes", "").strip()

        if employee_id and amount:
            EmployeeExpense.objects.create(
                employee_id=employee_id,
                property_id=property_id,
                category=category,
                amount=Decimal(amount),
                payment_method=payment_method,
                transaction_code=transaction_code,
                payment_date=parse_date(payment_date) if payment_date else timezone.localdate(),
                status=status,
                notes=notes,
                allocated_by=request.user,
            )
            messages.success(request, "Employee expense / payment allocated successfully.")
            return redirect("accounting-expenses")

        messages.error(request, "Please select an employee and enter a valid amount.")

    expenses_qs = EmployeeExpense.objects.select_related("employee", "property").all()

    search = request.GET.get("q", "").strip()
    category_filter = request.GET.get("category", "").strip()
    status_filter = request.GET.get("status", "").strip()
    property_filter = request.GET.get("property", "").strip()

    if search:
        expenses_qs = expenses_qs.filter(
            Q(reference__icontains=search)
            | Q(transaction_code__icontains=search)
            | Q(notes__icontains=search)
            | Q(employee__username__icontains=search)
            | Q(employee__first_name__icontains=search)
            | Q(employee__last_name__icontains=search)
        )
    if category_filter:
        expenses_qs = expenses_qs.filter(category=category_filter)
    if status_filter:
        expenses_qs = expenses_qs.filter(status=status_filter)
    if property_filter:
        expenses_qs = expenses_qs.filter(property_id=property_filter)

    total_paid = expenses_qs.filter(status="PAID").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    total_pending = expenses_qs.filter(status="PENDING").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    payroll_total = (
        expenses_qs.filter(status="PAID", category="SALARY").aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )

    employees = User.objects.exclude(role="TENANT").order_by("first_name", "username")

    context = {
        "expenses": expenses_qs,
        "total_count": expenses_qs.count(),
        "total_paid": total_paid,
        "total_pending": total_pending,
        "payroll_total": payroll_total,
        "employees": employees,
        "properties": Property.objects.order_by("name"),
        "category_choices": EmployeeExpense.CATEGORY_CHOICES,
        "method_choices": EmployeeExpense.METHOD_CHOICES,
        "filters": {
            "q": search,
            "category": category_filter,
            "status": status_filter,
            "property": property_filter,
        },
    }
    return render(request, "accounting/expenses.html", context)


# -------------------------------------------------------------------
# Money-Based Accounting Reports
# -------------------------------------------------------------------
def _get_payment_model():
    """Locate the Payment model across installed apps without hardcoding app label."""
    for app_label in ("properties", "accounting", "payments", "tenants"):
        try:
            return apps.get_model(app_label, "Payment")
        except LookupError:
            continue
    return None


def _build_money_report(request):
    report_type = request.GET.get("report_type", "collections")
    property_id = request.GET.get("property", "").strip()
    start_str = request.GET.get("start_date", "").strip()
    end_str = request.GET.get("end_date", "").strip()

    start_date = parse_date(start_str) if start_str else None
    end_date = parse_date(end_str) if end_str else None

    invoices_qs = RentInvoice.objects.select_related(
        "lease",
        "lease__tenant",
        "lease__unit",
        "lease__unit__property",
    )

    if property_id:
        invoices_qs = invoices_qs.filter(lease__unit__property_id=property_id)
    if start_date:
        invoices_qs = invoices_qs.filter(due_date__gte=start_date)
    if end_date:
        invoices_qs = invoices_qs.filter(due_date__lte=end_date)

    total_billed = Decimal("0.00")
    total_collected_from_invoices = Decimal("0.00")
    property_totals = {}

    for inv in invoices_qs:
        billed = Decimal(str(getattr(inv, "amount", 0) or 0))
        paid = Decimal(str(getattr(inv, "amount_paid", getattr(inv, "paid_amount", 0)) or 0))
        bal = max(billed - paid, Decimal("0.00"))

        total_billed += billed
        total_collected_from_invoices += paid

        unit_obj = getattr(inv.lease, "unit", None)
        prop_obj = getattr(unit_obj, "property", None) if unit_obj else None
        prop_name = getattr(prop_obj, "name", "Unassigned Property")

        if prop_name not in property_totals:
            property_totals[prop_name] = {
                "property_name": prop_name,
                "billed": Decimal("0.00"),
                "collected": Decimal("0.00"),
                "balance": Decimal("0.00"),
            }
        property_totals[prop_name]["billed"] += billed
        property_totals[prop_name]["collected"] += paid
        property_totals[prop_name]["balance"] += bal

    PaymentModel = _get_payment_model()
    rows = []

    if report_type == "collections" and PaymentModel is not None:
        payments_qs = PaymentModel.objects.select_related(
            "invoice",
            "invoice__lease",
            "invoice__lease__tenant",
            "invoice__lease__unit",
            "invoice__lease__unit__property",
        ).order_by("-id")

        if property_id:
            payments_qs = payments_qs.filter(invoice__lease__unit__property_id=property_id)

        for p in payments_qs:
            status_val = str(getattr(p, "status", "") or "").strip()
            if status_val.lower() not in ("completed", "paid", "success", "successful"):
                continue

            p_date = getattr(p, "paid_at", None) or getattr(p, "created_at", None) or getattr(p, "date", None)
            p_day = None
            if p_date:
                p_day = p_date.date() if hasattr(p_date, "date") else p_date
                if start_date and p_day < start_date:
                    continue
                if end_date and p_day > end_date:
                    continue

            amount_received = Decimal(str(getattr(p, "amount", 0) or 0))
            if amount_received <= Decimal("0.00"):
                continue

            inv = getattr(p, "invoice", None)
            lease = getattr(inv, "lease", None) if inv else None
            tenant_obj = getattr(lease, "tenant", None)
            tenant_name = (
                tenant_obj.get_full_name() or tenant_obj.username
                if tenant_obj and hasattr(tenant_obj, "username")
                else str(tenant_obj or "-")
            )
            unit_obj = getattr(lease, "unit", None)
            prop_obj = getattr(unit_obj, "property", None) if unit_obj else None

            ref = (
                getattr(p, "mpesa_receipt_number", None)
                or getattr(p, "transaction_id", None)
                or getattr(p, "reference", None)
                or f"PAY-{p.id}"
            )
            method = getattr(p, "payment_method", None) or getattr(p, "method", "M-Pesa")
            inv_billed = Decimal(str(getattr(inv, "amount", amount_received) or amount_received))
            inv_paid = Decimal(str(getattr(inv, "amount_paid", amount_received) or amount_received))

            rows.append({
                "reference": ref,
                "property_name": getattr(prop_obj, "name", "-"),
                "unit": getattr(unit_obj, "unit_number", "-"),
                "tenant": tenant_name,
                "date": p_day.strftime("%Y-%m-%d") if p_day else "-",
                "method": method,
                "billed": inv_billed,
                "collected": amount_received,
                "balance": max(inv_billed - inv_paid, Decimal("0.00")),
                "status": "Received",
            })
    else:
        for inv in invoices_qs.order_by("-due_date", "-id"):
            billed = Decimal(str(getattr(inv, "amount", 0) or 0))
            collected = Decimal(str(getattr(inv, "amount_paid", getattr(inv, "paid_amount", 0)) or 0))
            balance = max(billed - collected, Decimal("0.00"))

            if report_type == "collections" and collected <= Decimal("0.00"):
                continue
            if report_type == "arrears" and balance <= Decimal("0.00"):
                continue

            tenant_obj = getattr(inv.lease, "tenant", None)
            tenant_name = (
                tenant_obj.get_full_name() or tenant_obj.username
                if tenant_obj and hasattr(tenant_obj, "username")
                else str(tenant_obj or "-")
            )
            unit_obj = getattr(inv.lease, "unit", None)
            prop_obj = getattr(unit_obj, "property", None) if unit_obj else None
            ref = getattr(inv, "invoice_number", None) or f"INV-{inv.id}"

            if balance == Decimal("0.00") and billed > Decimal("0.00"):
                status_label = "Paid"
            elif collected > Decimal("0.00"):
                status_label = "Partial"
            else:
                status_label = "Unpaid"

            rows.append({
                "reference": ref,
                "property_name": getattr(prop_obj, "name", "-"),
                "unit": getattr(unit_obj, "unit_number", "-"),
                "tenant": tenant_name,
                "date": inv.due_date.strftime("%Y-%m-%d") if getattr(inv, "due_date", None) else "-",
                "method": "Invoice",
                "billed": billed,
                "collected": collected,
                "balance": balance,
                "status": status_label,
            })

    total_balance = max(total_billed - total_collected_from_invoices, Decimal("0.00"))
    collection_rate = (
        round((total_collected_from_invoices / total_billed) * 100, 1)
        if total_billed > Decimal("0.00")
        else 0.0
    )

    property_summary = []
    for item in property_totals.values():
        rate = round((item["collected"] / item["billed"]) * 100, 1) if item["billed"] > Decimal("0.00") else 0.0
        item["rate"] = rate
        property_summary.append(item)

    filters = {
        "report_type": report_type,
        "property_id": property_id,
        "start_str": start_str,
        "end_str": end_str,
    }

    summary = {
        "total_billed": total_billed,
        "total_collected": total_collected_from_invoices,
        "total_balance": total_balance,
        "collection_rate": collection_rate,
        "row_collected_sum": sum((r["collected"] for r in rows), Decimal("0.00")),
    }
    return rows, property_summary, summary, filters


@accountant_required
def accounting_reports(request):
    rows, property_summary, summary, filters = _build_money_report(request)

    context = {
        "rows": rows,
        "property_summary": property_summary,
        "total_billed": summary["total_billed"],
        "total_collected": summary["total_collected"],
        "total_balance": summary["total_balance"],
        "collection_rate": summary["collection_rate"],
        "row_collected_sum": summary["row_collected_sum"],
        "record_count": len(rows),
        "filters": filters,
        "properties": Property.objects.order_by("name"),
    }
    return render(request, "accounting/reports.html", context)


@accountant_required
def export_accounting_report_csv(request):
    rows, _, _, filters = _build_money_report(request)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="money_{filters["report_type"]}_report.csv"'
    )

    writer = csv.writer(response)
    writer.writerow([
        "Reference",
        "Property",
        "Unit",
        "Tenant",
        "Date",
        "Channel",
        "Billed (KSh)",
        "Money Received (KSh)",
        "Uncollected Balance (KSh)",
        "Status",
    ])

    for r in rows:
        writer.writerow([
            r["reference"],
            r["property_name"],
            r["unit"],
            r["tenant"],
            r["date"],
            r["method"],
            f'{r["billed"]:.2f}',
            f'{r["collected"]:.2f}',
            f'{r["balance"]:.2f}',
            r["status"],
        ])

    return response


def accountant_logout(request):
    logout(request)
    return redirect("accountant-login")