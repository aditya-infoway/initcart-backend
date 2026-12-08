# pos/views/salesentry_views.py

from datetime import datetime
from pos.models.bankpayment import BankPayment
from pos.models.cashpayment import CashPayment
from pos.models.purchaseentry import PurchaseItem
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from django.db.models import Q, Sum, Prefetch
from django.db import transaction
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pos.models.salesentry import SalesItem, SalesMaster, snapshot_purchase_price
from pos.models.branch import Branch
from pos.models.items import items, itemvariants
from pos.serializers.salesentry_serializers import SalesMasterSerializer
from pos.models.account import Account
from pos.models.cashreceipt import CashReceipt
from pos.models.bankreceipt import BankReceipt
from rest_framework.decorators import api_view
from pos.models.settings import setting
from pos.utils.pagination import StandardResultsSetPagination
from django.db.utils import IntegrityError
import time
from pos.utils.sales_bill_display import get_display_branch_for_sale

# ✅ ADD: Permission imports
from ecommerce.permissions import IsSuperAdminOrBranchOrPagePermittedEmployee
from pos.utils.default_tax_accounts import post_tax_to_accounts


def calculate_gst(taxable, tax_percent, branch_state, party_state):
    """
    Calculates CGST, SGST, IGST, and total tax.
    Tax-free if tax_percent <= 0.   
    """
    cgst = sgst = igst = Decimal("0.00")

    if tax_percent > 0:
        if branch_state == party_state:
            tax = (taxable * tax_percent) / 100
            cgst = tax / 2
            sgst = tax / 2
        else:
            igst = (taxable * tax_percent) / 100

    total_tax = cgst + sgst + igst
    return {
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "total_tax": total_tax
    }


def to_decimal(value, default=Decimal("0.00")):
    try:
        if value is None or value == "":
            return default
        return Decimal(str(value).replace("%", "").strip())
    except:
        return default


# ─────────────────────────────────────────────────────────────────────────────
# HELPER API — No permission gate
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET"])
def generate_voucher(request):
    # ✅ CHANGE: request.user.branch → get_effective_branch()
    branch = request.user.get_effective_branch()
    if not branch:
        return Response({
            "success": False,
            "error": "No branch linked to this user"
        }, status=status.HTTP_400_BAD_REQUEST)
    
    settings_obj = setting.objects.filter(branch=branch).first()
    prefix = getattr(settings_obj, "SI", "SI") if settings_obj else "SI"

    now = datetime.now()
    year = now.year
    if now.month >= 4:
        fy_start = year
        fy_end = year + 1
    else:
        fy_start = year - 1
        fy_end = year

    fy = f"{str(fy_start)[2:]}-{str(fy_end)[2:]}"
    pattern = f"{prefix}/{fy}/"

    last_sale = SalesMaster.objects.filter(
        branch=branch,
        bill_no__startswith=pattern
    ).order_by("-id").first()

    last_no = 0
    if last_sale and last_sale.bill_no:
        try:
            parts = last_sale.bill_no.split("/")
            if len(parts) >= 3:
                last_no = int(parts[-1])
        except:
            last_no = 0

    next_no = last_no + 1
    voucher_no = f"{pattern}{str(next_no).zfill(4)}"

    return Response({
        "voucher_no": voucher_no,
        "last_number": last_no,
        "next_number": next_no,
        "financial_year": fy,
        "prefix": prefix,
        "branch": branch.branch_name,
    })

# ─────────────────────────────────────────────────────────────────────────────
# SPLIT PAYMENT HELPERS
# ─────────────────────────────────────────────────────────────────────────────
TWO = Decimal("0.01")


class SaleValidationError(Exception):
    """Payment/items galat ho to raise hota hai -> 400 response."""


def _q2(v):
    return Decimal(str(v)).quantize(TWO, rounding=ROUND_HALF_UP)


def _next_receipt_voucher(model, branch, key):
    """key = 'CR' (cash receipt) ya 'BR' (bank receipt). Next voucher no deta hai."""
    settings_obj = setting.objects.filter(branch=branch).first()
    prefix = getattr(settings_obj, key, key) if settings_obj else key

    now = datetime.now()
    fy_start = now.year if now.month >= 4 else now.year - 1
    fy = f"{str(fy_start)[2:]}-{str(fy_start + 1)[2:]}"
    pattern = f"{prefix}/{fy}/"

    last = model.objects.filter(
        branch=branch, voucher_no__startswith=pattern
    ).order_by("-id").first()

    last_no = 0
    if last and last.voucher_no:
        try:
            last_no = int(last.voucher_no.split("/")[-1])
        except (ValueError, IndexError):
            last_no = 0

    next_no = last_no + 1
    voucher_no = f"{pattern}{str(next_no).zfill(4)}"
    while model.objects.filter(branch=branch, voucher_no=voucher_no).exists():
        next_no += 1
        voucher_no = f"{pattern}{str(next_no).zfill(4)}"
    return voucher_no


def _parse_payments(data, branch):
    """
    Naya payload:
      payments = [{"mode":"cash","account":5,"amount":500},
                  {"mode":"bank","account":9,"amount":300,"bank_mode":"UPI"}]
      (payments me jo nahi aaya = Credit/baki)
    Purana payload (payment_terms + cash_account/bank_account) bhi chalta hai.
    amount=None ka matlab "poora bill".
    """
    raw = data.get("payments")
    if raw is None:  # ---- purana (legacy) payload ----
        terms = str(data.get("payment_terms") or "").lower()
        if terms == "cash":
            raw = [{"mode": "cash", "account": data.get("cash_account"), "amount": None}]
        elif terms == "bank":
            raw = [{"mode": "bank", "account": data.get("bank_account"),
                    "amount": None, "bank_mode": "UPI"}]
        else:
            raw = []

    if not isinstance(raw, list):
        raise SaleValidationError("payments ek list honi chahiye")

    rows = []
    for i, p in enumerate(raw, 1):
        kind = str(p.get("mode") or "").lower()
        if kind not in ("cash", "bank"):
            raise SaleValidationError(f"Payment row {i}: mode cash ya bank hona chahiye")
        if not p.get("account"):
            raise SaleValidationError(f"Payment row {i}: account select karo")
        try:
            account_id = int(p["account"])
        except (TypeError, ValueError):
            raise SaleValidationError(f"Payment row {i}: account galat hai")

        amt = p.get("amount")
        amt = None if amt in (None, "") else _q2(amt)
        if amt is not None and amt <= 0:
            continue  # 0 amount wali row ignore

        rows.append({
            "kind": kind,
            "account": account_id,
            "amount": amt,
            "bank_mode": (p.get("bank_mode") or "UPI"),
        })

    if len(rows) > 1 and any(r["amount"] is None for r in rows):
        raise SaleValidationError("Multiple payment rows me har row ka amount dena zaruri hai")

    # accounts isi branch ke aur sahi type ke hone chahiye
    for kind, group in (("cash", "Case In Hand"), ("bank", "Bank Account")):
        ids = {r["account"] for r in rows if r["kind"] == kind}
        if ids:
            found = set(
                Account.objects.filter(id__in=ids, branch=branch, group=group)
                .values_list("id", flat=True)
            )
            if found != ids:
                raise SaleValidationError(f"Galat {kind} account select hua hai")
    return rows
# ─────────────────────────────────────────────────────────────────────────────
# MAIN CRUD VIEWS (with permission check)
# ─────────────────────────────────────────────────────────────────────────────

class SalesEntryCreateAPIView(APIView):
    """Create a new sales entry (Credit + multiple Cash + multiple Bank split supported)"""

    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/Addsalesitem"

    @transaction.atomic
    def post(self, request):
        try:
            branch = request.user.get_effective_branch()
            if not branch:
                return Response({
                    "success": False,
                    "error": "No branch linked to this user"
                }, status=status.HTTP_400_BAD_REQUEST)

            data = request.data
            items_data = data.get("items", [])
            if not items_data:
                raise SaleValidationError("Add at least one item")

            payments = _parse_payments(data, branch)

            dueDate = data.get("dueDate") or None
            settings_obj = setting.objects.filter(branch=branch).first()
            sales_gst_toggle = getattr(settings_obj, 'sales_gst_toggle', True)

            referral_code = (data.get("referral_code") or "").strip() or None
            referral_agent_id = data.get("referral_agent_id") or None
            freight = Decimal(str(data.get("frightcharge") or 0))
            other = Decimal(str(data.get("otherexpnse") or 0))
            rnd = Decimal(str(data.get("roundamount") or 0))

            # payment_terms abhi temporary — totals ke baad final hoga
            sales = SalesMaster.objects.create(
                branch=branch,
                date=data["date"],
                dueDate=dueDate,
                customer_id=data["customer"],
                payment_terms="Cash",
                narration=data.get("narration", ""),
                total_basic=Decimal("0"),
                total_discount=Decimal("0"),
                total_tax=Decimal("0"),
                grand_total=Decimal("0"),
                otherexpnse=other,
                frightcharge=freight,
                roundamount=rnd,
                referral_code=referral_code,
                referral_agent_id=referral_agent_id,
                created_by=request.user,
            )

            for it in items_data:
                SalesItem.objects.create(
                    sales=sales,
                    item_name_id=it["item_id"],
                    variant_id=it.get("variant_id") or None,
                    purchase_price=snapshot_purchase_price(it["item_id"], it.get("variant_id")),
                    hsn_code=it.get("hsn_code", ""),
                    qty=Decimal(str(it.get("qty", 0))),
                    price=Decimal(str(it.get("price", 0))),
                    unit=it.get("unit", ""),
                    discount_percent=Decimal(str(it.get("discount_percent", 0))),
                    tax_percent=Decimal(str(it.get("tax_percent", 0))),
                    basic_amount=Decimal(str(it.get("basic_amount", 0))),
                    discount_amount=Decimal(str(it.get("discount_amount", 0))),
                    tax_amount=Decimal(str(it.get("tax_amount", 0))),
                    net_amount=Decimal(str(it.get("net_amount", 0))),
                    cgst=Decimal(str(it.get("cgst", "0"))),
                    sgst=Decimal(str(it.get("sgst", "0"))),
                    igst=Decimal(str(it.get("igst", "0"))),
                    gst_toggle_status=sales_gst_toggle,
                )

            # ── Totals SERVER se ──
            agg = sales.items.aggregate(
                b=Sum("basic_amount"), d=Sum("discount_amount"),
                t=Sum("tax_amount"), n=Sum("net_amount"),
            )
            grand = (agg["n"] or Decimal("0")) + freight + other + rnd
            sales.total_basic = agg["b"] or Decimal("0")
            sales.total_discount = agg["d"] or Decimal("0")
            sales.total_tax = agg["t"] or Decimal("0")
            sales.grand_total = grand

            # ── Payment split: Cash/Bank jitna mila, baki = Credit ──
            for p in payments:
                if p["amount"] is None:          # legacy: poora bill
                    p["amount"] = _q2(grand)

            paid = sum((p["amount"] for p in payments), Decimal("0"))
            if paid - grand > TWO:
                raise SaleValidationError(
                    f"Received amount (₹{paid}) bill total (₹{grand}) se zyada hai"
                )
            if paid > grand and payments:        # paise ka rounding farak
                payments[-1]["amount"] -= (paid - grand)
                paid = grand

            credit = _q2(grand - paid)
            if credit < TWO:
                credit = Decimal("0.00")

            has_cash = any(p["kind"] == "cash" for p in payments)
            has_bank = any(p["kind"] == "bank" for p in payments)

            if credit > 0:
                terms = "Credit"
            elif has_cash and has_bank:
                terms = "Split"
            elif has_bank:
                terms = "Bank"
            else:
                terms = "Cash"

            sales.payment_terms = terms
            sales.case_account_id = next((p["account"] for p in payments if p["kind"] == "cash"), None)
            sales.bank_account_id = next((p["account"] for p in payments if p["kind"] == "bank"), None)
            sales.save(update_fields=[
                "total_basic", "total_discount", "total_tax", "grand_total",
                "payment_terms", "case_account", "bank_account",
            ])

            # Credit sale: customer Dr poore bill par (receipts isse apne aap kam karengi)
            if terms == "Credit":
                SalesMaster.update_balance(sales.customer, sales.grand_total, "Dr")

            post_tax_to_accounts(branch, "sales", sales.items.all())

            # ── Har row ki alag receipt ──
            narration = (
                f"Part payment received - Sale {sales.bill_no}" if terms == "Credit"
                else f"Auto receipt - Sale {sales.bill_no}"
            )
            receipts = []
            for p in payments:
                if p["kind"] == "cash":
                    voucher = _next_receipt_voucher(CashReceipt, branch, "CR")
                    r = CashReceipt.objects.create(
                        date=data["date"],
                        voucher_no=voucher,
                        cash_account_id=p["account"],
                        op_account_id=data["customer"],
                        branch=branch,
                        amount=p["amount"],
                        narration=narration,
                        type="SCR",
                        sales_entry=sales,
                        created_by=request.user,
                    )
                    receipts.append({"type": "SCR", "id": r.id,
                                     "voucher_no": voucher, "amount": float(p["amount"])})
                else:
                    voucher = _next_receipt_voucher(BankReceipt, branch, "BR")
                    r = BankReceipt.objects.create(
                        date=data["date"],
                        voucher_no=voucher,
                        bank_account_id=p["account"],
                        op_account_id=data["customer"],
                        branch=branch,
                        amount=p["amount"],
                        mode=p["bank_mode"],
                        narration=narration,
                        type="SBR",
                        sales_entry=sales,
                        created_by=request.user,
                    )
                    receipts.append({"type": "SBR", "id": r.id,
                                     "voucher_no": voucher, "amount": float(p["amount"])})

            response_data = {
                "message": "Sales Entry Created",
                "id": sales.id,
                "bill_no": sales.bill_no,
                "branch": branch.branch_name,
                "payment_terms": terms,
                "credit_amount": float(credit),
                "receipt_created": True,
                "receipts": receipts,
            }
            if receipts:
                response_data["receipt_id"] = receipts[0]["id"]
                response_data["receipt_voucher"] = receipts[0]["voucher_no"]

            return Response(response_data, status=201)

        except SaleValidationError as e:
            transaction.set_rollback(True)     # adha bana bill DB me na rahe
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            transaction.set_rollback(True)
            print(f"❌ FATAL ERROR: {e}")
            import traceback
            traceback.print_exc()
            return Response({"error": str(e)}, status=500)

class SalesEntryListAPIView(APIView):
    """List sales — server-side search/filter/pagination.

    Query params (sab optional): page, page_size, search, terms (Cash/Bank/Credit),
    date_from, date_to (YYYY-MM-DD), light=1 (items me purchase_price skip)
    Response me extra key: overall_total
    """
    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/Addsalesitem"

    def get(self, request):
        user = request.user
        is_superadmin = user.role == 'superadmin'
        is_employee = user.role == 'employee'

        branch = user.get_effective_branch()
        if not branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)

        branch_id_param = request.GET.get('branch_id')
        if branch_id_param and (is_superadmin or is_employee):
            try:
                branch = Branch.objects.get(id=branch_id_param)
            except Branch.DoesNotExist:
                return Response({'error': 'Branch not found'}, status=404)

        qs = SalesMaster.objects.filter(branch=branch)

        search = request.GET.get('search', '').strip()
        if search:
            qs = qs.filter(
                Q(bill_no__icontains=search) |
                Q(customer__account_name__icontains=search) |
                Q(narration__icontains=search)
            )

        terms = request.GET.get('terms', '').strip()
        if terms:
            qs = qs.filter(payment_terms__iexact=terms)

        date_from = request.GET.get('date_from', '').strip()
        if date_from:
            qs = qs.filter(date__gte=date_from)

        date_to = request.GET.get('date_to', '').strip()
        if date_to:
            qs = qs.filter(date__lte=date_to)

        overall_total = qs.aggregate(t=Sum('grand_total'))['t'] or Decimal('0')

        qs = (
            qs.select_related("customer", "created_by")
            .prefetch_related(
                Prefetch("items", queryset=SalesItem.objects.select_related("item_name", "variant"))
            )
            .order_by("-date", "-id")
        )

        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(qs, request)

        serializer = SalesMasterSerializer(
            page, many=True, context={"light": request.GET.get("light") == "1"}
        )
        response = paginator.get_paginated_response(serializer.data)
        response.data['overall_total'] = float(overall_total)
        return response
def _user_display_name(user):
    """User ka readable naam (name / full name / username / email)."""
    if not user:
        return ""
    for attr in ("name", "full_name"):
        val = getattr(user, attr, "")
        if val:
            return str(val)
    get_full = getattr(user, "get_full_name", None)
    if callable(get_full):
        val = get_full()
        if val:
            return val
    return getattr(user, "username", "") or getattr(user, "email", "") or ""


def _has_invoice_settings(s):
    """Settings row me bank ya terms me se kuch bhi bhara hai?"""
    if not s:
        return False
    return bool(
        s.sales_bank_name or s.sales_bank_account_number or s.sales_bank_ifsc
        or s.sales_bank_upi_id or s.sales_bank_account_holder
        or (s.sales_terms_conditions or "").strip()
    )


class SaleReceiptView(APIView):
    """Get sale receipt details (80mm receipt + A4 invoice dono isi se chalte hain)"""

    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/Addsalesitem"

    def get(self, request, sale_id):
        from django.shortcuts import get_object_or_404

        branch = request.user.get_effective_branch()
        if not branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            sale = get_object_or_404(
                SalesMaster.objects.select_related("customer", "branch", "created_by"),
                id=sale_id,
                branch=branch,
            )
            branch_obj = get_display_branch_for_sale(sale.branch)
            customer = sale.customer

            def pick(attr):
                """Display branch se value, na mile to actual sale branch se."""
                return (getattr(branch_obj, attr, "") or getattr(sale.branch, attr, "") or "")

            logo_url = ""
            try:
                if getattr(branch_obj, "branch_logo", None):
                    logo_url = request.build_absolute_uri(branch_obj.branch_logo.url)
            except Exception:
                logo_url = ""

            # ── Invoice settings (bank details + terms) ──
            inv = setting.objects.filter(branch_id=getattr(branch_obj, "pk", None)).first()
            if not _has_invoice_settings(inv):
                inv = setting.objects.filter(branch=sale.branch).first()
            inv_ok = _has_invoice_settings(inv)

            # ── Items + GST totals ──
            zero = Decimal("0")
            t_cgst = t_sgst = t_igst = t_qty = zero
            gst_toggle = None
            item_rows = []
                        # ── Payment breakdown (cash / bank / credit baki) ──
            pay_rows = []
            cash_total = bank_total = Decimal("0")

            for r in CashReceipt.objects.filter(sales_entry=sale).select_related("cash_account").order_by("date", "id"):
                cash_total += r.amount
                pay_rows.append({
                    "mode": "Cash", "method": "",
                    "account": r.cash_account.account_name,
                    "amount": float(r.amount),
                    "voucher_no": r.voucher_no,
                    "date": r.date.strftime("%d-%m-%Y"),
                })
            for r in BankReceipt.objects.filter(sales_entry=sale).select_related("bank_account").order_by("date", "id"):
                bank_total += r.amount
                pay_rows.append({
                    "mode": "Bank", "method": r.mode or "",
                    "account": r.bank_account.account_name,
                    "amount": float(r.amount),
                    "voucher_no": r.voucher_no,
                    "date": r.date.strftime("%d-%m-%Y"),
                })

            paid_total = cash_total + bank_total
            balance_due = Decimal("0")
            if (sale.payment_terms or "").lower() == "credit":
                balance_due = max(sale.grand_total - paid_total, Decimal("0"))

            parts = []
            if cash_total > 0:
                parts.append(f"Cash ₹{cash_total:.2f}")
            if bank_total > 0:
                parts.append(f"Bank ₹{bank_total:.2f}")
            if balance_due > 0:
                parts.append(f"Credit ₹{balance_due:.2f}")
            payment_summary = " + ".join(parts) or (sale.payment_terms or "").capitalize()

            for it in sale.items.select_related("item_name", "variant").all():
                v = it.variant
                t_cgst += it.cgst or zero
                t_sgst += it.sgst or zero
                t_igst += it.igst or zero
                t_qty += it.qty or zero
                if gst_toggle is None and it.gst_toggle_status is not None:
                    gst_toggle = it.gst_toggle_status

                item_rows.append({
                    # ── purani keys (80mm receipt inhi par chalti hai) ──
                    "name": it.item_name.itemName,
                    "qty": float(it.qty),
                    "price": float(it.price),
                    "amount": float(it.net_amount),
                    "basic": float(it.basic_amount),
                    "tax": float(it.tax_amount),
                    "discount": float(it.discount_amount),
                    # ── A4 invoice ke liye keys ──
                    "hsn_code": it.hsn_code or "",
                    "unit": it.unit or "",
                    "discount_percent": float(it.discount_percent or 0),
                    "tax_percent": float(it.tax_percent or 0),
                    "cgst": float(it.cgst or 0),
                    "sgst": float(it.sgst or 0),
                    "igst": float(it.igst or 0),
                    "size": (getattr(v, "size", "") or "") if v else "",
                    "color": (getattr(v, "color", "") or "") if v else "",
                })

            data = {
                # ── purani keys (as it is) ──
                "branch_name": branch_obj.branch_name,
                "address": branch_obj.address or "",
                "bill_no": sale.bill_no,
                "date": sale.date.strftime("%d-%m-%Y"),
                "time": sale.created_at.strftime("%H:%M:%S"),
                "customer_name": getattr(customer, "account_name", ""),
                "mobile": customer.mobile if customer else "",
                "payment_mode": sale.payment_terms.capitalize(),
                "payments": pay_rows,
                "paid_amount": float(paid_total),
                "balance_due": float(balance_due),
                "payment_summary": payment_summary,

                "total_basic": float(sale.total_basic),
                "total_discount": float(sale.total_discount),
                "tax_amount": float(sale.total_tax),
                "freight": float(sale.frightcharge or 0),
                "other_expense": float(sale.otherexpnse or 0),
                "round_off": float(sale.roundamount or 0),
                "grand_total": float(sale.grand_total),

                "total_amount": float(sale.total_basic),
                "discount": float(sale.total_discount),
                "net_amount": float(sale.grand_total),

                "items": item_rows,

                # ── A4 invoice ke liye ──
                "due_date": sale.dueDate.strftime("%d-%m-%Y") if sale.dueDate else "",
                "narration": sale.narration or "",
                "created_by_name": _user_display_name(sale.created_by),
                "branch_state": sale.branch.state or "",
                "customer_state": getattr(customer, "state", "") or "",
                "customer_gst_no": getattr(customer, "gst_no", "") or "",
                "gst_inclusive": gst_toggle is False,
                "is_igst": t_igst > 0,
                "total_qty": float(t_qty),
                "total_cgst": float(t_cgst),
                "total_sgst": float(t_sgst),
                "total_igst": float(t_igst),

                "branch_details": {
                    "name": branch_obj.branch_name,
                    "address": branch_obj.address or "",
                    "city": pick("city"),
                    "state": pick("state"),
                    "pincode": pick("pincode"),
                    "phone": pick("phone"),
                    "email": pick("email"),
                    "gst_number": pick("gst_number"),
                    "pan_number": pick("pan_number"),
                    "logo_url": logo_url,
                },
                "customer_details": {
                    "name": getattr(customer, "account_name", "") or "",
                    "address": getattr(customer, "address", "") or "",
                    "city": getattr(customer, "city", "") or "",
                    "state": getattr(customer, "state", "") or "",
                    "pincode": getattr(customer, "pincode", "") or "",
                    "phone": getattr(customer, "phone", "") or "",
                    "mobile": getattr(customer, "mobile", "") or "",
                    "email": getattr(customer, "email", "") or "",
                    "gst_no": getattr(customer, "gst_no", "") or "",
                    "pan_no": getattr(customer, "pan_card", "") or "",
                },

                # ── Settings se: bank details + terms & conditions ──
                "invoice_settings": {
                    "bank_account_holder": (inv.sales_bank_account_holder or "") if inv_ok else "",
                    "bank_name": (inv.sales_bank_name or "") if inv_ok else "",
                    "bank_account_number": (inv.sales_bank_account_number or "") if inv_ok else "",
                    "bank_ifsc": (inv.sales_bank_ifsc or "") if inv_ok else "",
                    "bank_branch": (inv.sales_bank_branch or "") if inv_ok else "",
                    "bank_upi_id": (inv.sales_bank_upi_id or "") if inv_ok else "",
                    "terms_conditions": (inv.sales_terms_conditions or "") if inv_ok else "",
                },
            }
            return Response(data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


# ─────────────────────────────────────────────────────────────────────────────
# HELPER/Lookup APIS — No permission gate (only IsAuthenticated)
# ─────────────────────────────────────────────────────────────────────────────

class CustomerListAPIView(APIView):
    """List all customers for dropdown"""
    
    # ✅ KEEP: IsAuthenticated (helper API, no page_key needed)
    permission_classes = [IsAuthenticated]

    def get(self, request):
        # ✅ CHANGE: request.user.branch → get_effective_branch()
        branch = request.user.get_effective_branch()
        if not branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)
            
        qs = Account.objects.filter(
            group="Customer",
            branch=branch
        )
        return Response(qs.values("id", "account_name", "state", "mobile"))


class DefaultCustomerAPIView(APIView):
    """Get or create default walk-in customer"""
    
    # ✅ KEEP: IsAuthenticated (helper API, no page_key needed)
    permission_classes = [IsAuthenticated]
    
    def get(self, request):
        # ✅ CHANGE: request.user.branch → get_effective_branch()
        branch = request.user.get_effective_branch()
        if not branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)
            
        default_customer, created = Account.objects.get_or_create(
            account_name="Default Customer",
            group="Customer",
            branch=branch,
            defaults={
                'state': branch.state or 'Maharashtra',
                'mobile': '9999999999',
                'current_balance': 0,
                'current_drcr': 'Dr'
            }
        )
        return Response({
            'id': default_customer.id,
            'account_name': default_customer.account_name
        })


class SalesItemTaxAPIView(APIView):
    """Calculate GST for sales item"""
    
    # ✅ KEEP: IsAuthenticated (helper API, no page_key needed)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        item_id          = request.data.get("item_id")
        customer_id      = request.data.get("customer_id")
        price            = to_decimal(request.data.get("price"))
        qty              = to_decimal(request.data.get("qty"), 1)
        discount_percent = to_decimal(request.data.get("discount_percent"), 0)

        # ✅ CHANGE: request.user.branch → get_effective_branch()
        branch = request.user.get_effective_branch()
        if not branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)

        settings_obj = setting.objects.filter(branch=branch).first()
        sales_gst_toggle = getattr(settings_obj, 'sales_gst_toggle', True)

        if not item_id or not customer_id:
            return Response({"error": "item_id and customer_id required"}, status=400)

        try:
            item = items.objects.select_related("branch").get(id=item_id)
        except items.DoesNotExist:
            return Response({"error": "Item not found"}, status=404)

        try:
            customer = Account.objects.get(id=customer_id, group="Customer")
        except Account.DoesNotExist:
            return Response({"error": "Customer not found"}, status=404)

        tax_percent    = to_decimal(item.taxSlab)
        branch_state   = item.branch.state or ""
        customer_state = customer.state or ""

        total_price = (price * qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        discount_amount = (total_price * discount_percent / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        amount_after_discount = (total_price - discount_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        cgst = sgst = igst = total_tax = Decimal("0.00")
        basic_amount = Decimal("0.00")
        net_amount = Decimal("0.00")

        if tax_percent > 0:
            if sales_gst_toggle:
                total_tax = (amount_after_discount * tax_percent / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                basic_amount = amount_after_discount
                net_amount = (basic_amount + total_tax).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            else:
                total_tax = (amount_after_discount * tax_percent / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                basic_amount = (amount_after_discount - total_tax).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                net_amount = amount_after_discount

            if branch_state == customer_state:
                half_tax = (total_tax / 2).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                cgst = half_tax
                sgst = half_tax
                if cgst + sgst != total_tax:
                    if total_tax - (cgst + sgst) > 0:
                        cgst += (total_tax - (cgst + sgst))
            else:
                igst = total_tax
        else:
            basic_amount = amount_after_discount
            net_amount = amount_after_discount

        return Response({
            "item_id":              item.id,
            "item_name":            item.itemName,
            "customer_id":          customer.id,
            "branch_state":         branch_state,
            "customer_state":       customer_state,
            "tax_percent":          float(tax_percent),
            "sales_gst_toggle":     sales_gst_toggle,
            "basic_amount":         float(basic_amount),
            "total_price":          float(total_price),
            "discount_percent":     float(discount_percent),
            "discount_amount":      float(discount_amount),
            "amount_after_discount":float(amount_after_discount),
            "cgst":                 float(cgst),
            "sgst":                 float(sgst),
            "igst":                 float(igst),
            "total_tax":            float(total_tax),
            "net_amount":           float(net_amount),
        }, status=200)


class SaleItemSearchAPIView(APIView):
    """Search sale variants.
    ?query=red shirt   -> multi-word search (har word kisi bhi field me)
    ?barcode=XXXX      -> exact barcode
    ?limit=50          -> max rows (0/absent = sab, purane jaisa)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user_branch = request.user.get_effective_branch()
        if not user_branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)

        search = request.GET.get("query", "").strip()
        barcode = request.GET.get("barcode", "").strip()
        try:
            limit = min(max(int(request.GET.get("limit", 50)), 1), 200)
        except (TypeError, ValueError):
            limit = 50
        try:
            offset = max(int(request.GET.get("offset", 0)), 0)
        except (TypeError, ValueError):
            offset = 0

        qs = (
            itemvariants.objects.filter(item__branch=user_branch)
            .select_related("item", "item__unit", "item__c_category")
            .order_by("id")
        )

        if barcode:
            qs = qs.filter(barcode__iexact=barcode)
        else:
            for tok in search.split():
                qs = qs.filter(
                    Q(item__itemName__icontains=tok) |
                    Q(item__hsnCode__icontains=tok) |
                    Q(size__icontains=tok) |
                    Q(color__icontains=tok) |
                    Q(barcode__icontains=tok) |
                    Q(srno__icontains=tok)
                )

        qs = qs[offset:offset + limit]

        variants = list(qs)

        # Jin variants ka current_stock 0 hai unka stock bulk me nikalo (2 queries, har variant pe nahi)
        zero_ids = [v.id for v in variants if not (v.current_stock or 0)]
        purchased, sold = {}, {}
        if zero_ids:
            purchased = {
                r["variant"]: r["t"] or 0
                for r in PurchaseItem.objects.filter(variant_id__in=zero_ids)
                .values("variant").annotate(t=Sum("quantity")).order_by()
            }
            sold = {
                r["variant"]: r["t"] or 0
                for r in SalesItem.objects.filter(variant_id__in=zero_ids)
                .values("variant").annotate(t=Sum("qty")).order_by()
            }

        result = []
        for variant in variants:
            item = variant.item

            unit_name = "-"
            unit_symbol = "pc"
            unit_supports_fractional = False
            if item.unit:
                unit_name = item.unit.name
                unit_symbol = item.unit.symbol or item.unit.name
                unit_supports_fractional = getattr(item.unit, "supports_fractional", False)

            current_stock = variant.current_stock or 0
            if current_stock == 0:
                opening = variant.opStock or 0
                current_stock = (
                    float(opening)
                    + float(purchased.get(variant.id, 0))
                    - float(sold.get(variant.id, 0))
                )

            sales_price = float(variant.salesPrice or variant.purchasePrice or 0)

            result.append({
                "id": variant.id,
                "itemId": item.id,
                "itemName": item.itemName,
                "hsnCode": item.hsnCode or "",
                "salesPrice": sales_price,
                "per_unit_price": sales_price,
                "current_stock": float(current_stock),
                "unit": unit_symbol,
                "unit_name": unit_name,
                "unit_supports_fractional": unit_supports_fractional,
                "taxSlab": item.taxSlab or "0",
                "size": variant.size or "-",
                "color": variant.color or "-",
                "srno": variant.srno or "-",
                "barcode": variant.barcode or "",
                "category_id": str(item.c_category_id) if item.c_category_id else (item.category or None),
                "category_name": item.c_category.name if item.c_category else (item.category or ""),
            })

        return Response(result)
class ReceiveSalesCreditBillCashAPIView(APIView):
    """Receive payment for a sales credit bill via cash receipt (creates SCR)"""
    
    # ✅ KEEP: IsAuthenticated (helper API, no page_key needed)
    permission_classes = [IsAuthenticated]
    
    @transaction.atomic
    def post(self, request):
        # ✅ CHANGE: request.user.branch → get_effective_branch()
        branch = request.user.get_effective_branch()
        if not branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)
            
        data = request.data
        sales_bill_id = data.get('sales_bill_id')
        cash_account_id = data.get('cash_account')
        amount = Decimal(str(data.get('amount', 0)))
        
        try:
            sales_bill = SalesMaster.objects.get(
                id=sales_bill_id,
                branch=branch,
                payment_terms__iexact='credit'
            )
            
            scr_voucher = self.generate_cash_receipt_voucher(branch)
            
            cash_receipt = CashReceipt.objects.create(
                date=data['date'],
                voucher_no=scr_voucher,
                cash_account_id=cash_account_id,
                op_account_id=sales_bill.customer.id,
                branch=branch,
                amount=amount,
                narration=f"Payment received against sales credit bill {sales_bill.bill_no}",
                type="SCR",
                sales_entry=sales_bill,
                created_by=request.user,
            )

            if cash_receipt.type != "SCR":
                cash_receipt.type = "SCR"
                cash_receipt.save(update_fields=["type"])
            
            from django.db.models import Sum as DjangoSum
            from pos.models.cashreceipt import CashReceipt as CR
            from pos.models.bankreceipt import BankReceipt as BR

            total_received = CR.objects.filter(
                sales_entry=sales_bill
            ).aggregate(total=DjangoSum('amount'))['total'] or Decimal('0')

            total_received += BR.objects.filter(
                sales_entry=sales_bill
            ).aggregate(total=DjangoSum('amount'))['total'] or Decimal('0')

            pending = sales_bill.grand_total - total_received

            if pending <= Decimal('0.005') and not sales_bill.mlm_commission_processed:
                try:
                    from utils.pos_profit_engine import distribute_pos_profit
                    from pos.models.pos_profit_settings import POSProfitSettings

                    walk_in_toggle = POSProfitSettings.get_toggle()
                    distribute_pos_profit(
                        pos_sale=sales_bill,
                        branch_user=sales_bill.branch.user,
                        purchaser_user=sales_bill.referral_agent,
                        walk_in_toggle=walk_in_toggle,
                        referral_code_given=bool(sales_bill.referral_code),
                    )
                    sales_bill.mlm_commission_processed = True
                    sales_bill.save(update_fields=["mlm_commission_processed"])
                except Exception as mlm_err:
                    pass

            return Response({
                'success': True,
                'message': 'Sales credit bill payment received successfully',
                'receipt': {
                    'id': cash_receipt.id,
                    'voucher_no': cash_receipt.voucher_no,
                    'amount': float(cash_receipt.amount),
                    'type': cash_receipt.type
                }
            }, status=status.HTTP_201_CREATED)
            
        except SalesMaster.DoesNotExist:
            return Response({'error': 'Sales bill not found'}, status=404)
    
    def generate_cash_receipt_voucher(self, branch):
        from datetime import datetime
        from pos.models.settings import setting

        settings_obj = setting.objects.filter(branch=branch).first()
        prefix = getattr(settings_obj, "CR", "CR") if settings_obj else "CR"

        now = datetime.now()
        year = now.year

        if now.month >= 4:
            fy_start = year
            fy_end = year + 1
        else:
            fy_start = year - 1
            fy_end = year

        fy = f"{str(fy_start)[2:]}-{str(fy_end)[2:]}"
        pattern = f"{prefix}/{fy}/"

        last_voucher = CashReceipt.objects.filter(
            branch=branch,
            voucher_no__startswith=pattern
        ).order_by("-id").first()

        last_no = 0
        if last_voucher and last_voucher.voucher_no:
            try:
                last_no = int(last_voucher.voucher_no.split("/")[-1])
            except (ValueError, IndexError):
                last_no = 0

        next_no = str(last_no + 1).zfill(4)
        voucher_no = f"{pattern}{next_no}"

        return voucher_no


class SalesCreditBillsAPIView(APIView):
    """Get sales credit bills with pending amount"""
    
    # ✅ KEEP: IsAuthenticated (helper API, no page_key needed)
    permission_classes = [IsAuthenticated]
 
    def get(self, request):
        from django.db.models import Q, Sum
        from decimal import Decimal
        from pos.models.salesreturn import SalesReturnMaster
 
        # ✅ CHANGE: request.user.branch → get_effective_branch()
        branch = request.user.get_effective_branch()
        if not branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)
 
        search = request.GET.get('query', '').strip()
 
        bills = SalesMaster.objects.filter(
            branch=branch,
            payment_terms__iexact='credit'
        )
 
        if search:
            bills = bills.filter(
                Q(bill_no__icontains=search) |
                Q(customer__account_name__icontains=search)
            )
 
        bills_data = []
        for bill in bills:
            total_paid = CashReceipt.objects.filter(
                sales_entry=bill
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0')
 
            total_paid += BankReceipt.objects.filter(
                sales_entry=bill
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0')
 
            all_returns = SalesReturnMaster.objects.filter(
                branch=branch,
                original_bill_no=bill.bill_no,
            )
            total_all_returned = all_returns.aggregate(
                total=Sum('grand_total')
            )['total'] or Decimal('0')
            
            credit_returns_unsettled = Decimal('0')
            
            for sr in all_returns.filter(payment_terms__iexact='credit'):
                sr_payments = CashPayment.objects.filter(
                    sales_return=sr
                ).aggregate(total=Sum('amount'))['total'] or Decimal('0')
                
                sr_payments += BankPayment.objects.filter(
                    sales_return=sr
                ).aggregate(total=Sum('amount'))['total'] or Decimal('0')
                
                if sr_payments >= sr.grand_total:
                    print(f"  SR {sr.return_no}: Fully paid ₹{sr_payments} → Won't reduce pending")
                else:
                    unsettled = sr.grand_total - sr_payments
                    credit_returns_unsettled += unsettled
            
            pending_amount = bill.grand_total - total_paid - credit_returns_unsettled

            if pending_amount > Decimal('0.005'):
                bills_data.append({
                    'id': bill.id,
                    'billNo': bill.bill_no,
                    'partyName__account_name': bill.customer.account_name,
                    'party_id': bill.customer.id,
                    'date': bill.date.strftime('%Y-%m-%d'),
                    'grand_total': float(bill.grand_total),
                    'paid_amount': float(total_paid),
                    'returned_amount': float(total_all_returned),
                    'pending_amount': float(pending_amount),
                })
 
        return Response({'type': 'sales', 'bills': bills_data})


class ReceiveSalesCreditBillBankAPIView(APIView):
    """Receive payment for a sales credit bill via bank receipt (creates SBR)"""
    
    # ✅ KEEP: IsAuthenticated (helper API, no page_key needed)
    permission_classes = [IsAuthenticated]
    
    @transaction.atomic
    def post(self, request):
        # ✅ CHANGE: request.user.branch → get_effective_branch()
        branch = request.user.get_effective_branch()
        if not branch:
            return Response({
                "success": False,
                "error": "No branch linked to this user"
            }, status=status.HTTP_400_BAD_REQUEST)
            
        data = request.data
        sales_bill_id = data.get('sales_bill_id')
        bank_account_id = data.get('bank_account')
        amount = Decimal(str(data.get('amount', 0)))
        mode = data.get('mode', 'UPI')
        
        try:
            sales_bill = SalesMaster.objects.get(
                id=sales_bill_id,
                branch=branch,
                payment_terms__iexact='credit'
            )
            
            sbr_voucher = self.generate_bank_receipt_voucher(branch)
            
            bank_receipt = BankReceipt.objects.create(
                date=data['date'],
                voucher_no=sbr_voucher,
                bank_account_id=bank_account_id,
                op_account_id=sales_bill.customer.id,
                branch=branch,
                amount=amount,
                mode=mode,
                cheque_no=data.get('cheque_no'),
                cheque_date=data.get('cheque_date'),
                cheque_clear_date=data.get('cheque_clear_date'),
                narration=f"Payment received against sales credit bill {sales_bill.bill_no}",
                type="SBR",
                sales_entry=sales_bill,
                created_by=request.user,
            )
            
            from django.db.models import Sum as DjangoSum
            from pos.models.cashreceipt import CashReceipt as CR
            from pos.models.bankreceipt import BankReceipt as BR

            total_received = CR.objects.filter(
                sales_entry=sales_bill
            ).aggregate(total=DjangoSum('amount'))['total'] or Decimal('0')

            total_received += BR.objects.filter(
                sales_entry=sales_bill
            ).aggregate(total=DjangoSum('amount'))['total'] or Decimal('0')

            pending = sales_bill.grand_total - total_received

            if pending <= Decimal('0.005') and not sales_bill.mlm_commission_processed:
                try:
                    from utils.pos_profit_engine import distribute_pos_profit
                    from pos.models.pos_profit_settings import POSProfitSettings

                    walk_in_toggle = POSProfitSettings.get_toggle()
                    distribute_pos_profit(
                        pos_sale=sales_bill,
                        branch_user=sales_bill.branch.user,
                        purchaser_user=sales_bill.referral_agent,
                        walk_in_toggle=walk_in_toggle,
                        referral_code_given=bool(sales_bill.referral_code),
                    )
                    sales_bill.mlm_commission_processed = True
                    sales_bill.save(update_fields=["mlm_commission_processed"])
                except Exception as mlm_err:
                    pass

            return Response({
                'success': True,
                'message': 'Sales credit bill payment received successfully',
                'receipt': {
                    'id': bank_receipt.id,
                    'voucher_no': bank_receipt.voucher_no,
                    'amount': float(bank_receipt.amount),
                    'type': bank_receipt.type
                }
            }, status=status.HTTP_201_CREATED)
            
        except SalesMaster.DoesNotExist:
            return Response({'error': 'Sales bill not found'}, status=404)
    
    def generate_bank_receipt_voucher(self, branch):
        from datetime import datetime
        from pos.models.settings import setting

        settings_obj = setting.objects.filter(branch=branch).first()
        prefix = getattr(settings_obj, "BR", "BR") if settings_obj else "BR"

        now = datetime.now()
        year = now.year
        if now.month >= 4:
            fy_start = year
            fy_end = year + 1
        else:
            fy_start = year - 1
            fy_end = year

        fy = f"{str(fy_start)[2:]}-{str(fy_end)[2:]}"
        pattern = f"{prefix}/{fy}/"

        last_voucher = BankReceipt.objects.filter(
            branch=branch,
            voucher_no__startswith=pattern
        ).order_by("-id").first()

        last_no = 0
        if last_voucher and last_voucher.voucher_no:
            try:
                last_no = int(last_voucher.voucher_no.split("/")[-1])
            except (ValueError, IndexError):
                last_no = 0

        next_no = str(last_no + 1).zfill(4)
        voucher_no = f"{pattern}{next_no}"

        return voucher_no


class SalesPosConfigAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        branch = request.user.get_effective_branch()
        if not branch:
            return Response({"success": False, "error": "No branch linked to this user"}, status=400)
        s = setting.objects.filter(branch=branch).first()
        return Response({
            "sales_gst_toggle": getattr(s, "sales_gst_toggle", True),
            "branch_state": branch.state or "",
        })    