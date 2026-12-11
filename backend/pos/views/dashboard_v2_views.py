# pos/views/dashboard_v2_views.py  (NEW) - role wise dashboard, read only
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Sum, Count
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from ecommerce.models.order import OrderItem
from ecommerce.models.return_request import ReturnRequest
from ecommerce.models.refund import OrderRefund
from pos.models.branch import Branch
from pos.models.account import Account
from pos.models.items import items, itemvariants, VariantPurchasePriceHistory
from pos.models.salesentry import SalesMaster, SalesItem
from pos.models.salesreturn import SalesReturnMaster, SalesReturnItem
from pos.models.purchaseentry import PurchaseMaster, PurchaseItem
from pos.models.purchasereturn import PurchaseReturnMaster, PurchaseReturnItem
from pos.models.cashreceipt import CashReceipt
from pos.models.bankreceipt import BankReceipt
from pos.models.cashpayment import CashPayment
from pos.models.bankpayment import BankPayment
from pos.models.branch_order import BranchOrder
from pos.models.stock_transfer import StockTransfer, StockTransferItem
from pos.models.stock_return import StockReturn, StockReturnItem
from pos.models.b2b_sales import B2BSale, B2BSaleItem
from pos.models.b2b_transfer import B2BOrder, B2BStockTransfer, B2BStockTransferItem
from pos.models.b2b_stock_return import B2BStockReturn, B2BStockReturnItem

PERMS = {
    "sales": ["/Addsalesitem", "/salesentry2", "/salesEntryRegister"],
    "sales_return": ["/salesReturnList", "/salesReturnRegister"],
    "purchase": ["/Addpurchaseitem", "/purchaseRegister"],
    "purchase_return": ["/purchaseReturnList", "/purchaseReturnRegister"],
    "receipt": ["/Cash-receipt", "/Bank-receipt", "/dayBook"],
    "payment": ["/Cash-Payment", "/Bank-payment", "/dayBook"],
    "profit": ["/salesProfitReport"],
    "outstanding": ["/outStandingReport", "/duePaymentReport"],
    "stock": ["/stock-report"],
}


def total(qs, field="grand_total"):
    return float(qs.aggregate(t=Sum(field))["t"] or 0)


def grouped(qs, key, field):
    return {r[key]: r["t"] or 0 for r in qs.order_by().values(key).annotate(t=Sum(field))}


def gross_profit(lines):
    """Same formula as Sales Profit Report (GST minus avg purchase price)."""
    rows = list(lines.order_by().values("item_name_id", "variant_id").annotate(q=Sum("qty"), net=Sum("basic_amount")))
    first = {}
    missing = [r["item_name_id"] for r in rows if not r["variant_id"]]
    for vid, iid in itemvariants.objects.filter(item_id__in=missing).order_by("-id").values_list("id", "item_id"):
        first[iid] = vid
    ids = [r["variant_id"] or first.get(r["item_name_id"]) for r in rows]
    variants = itemvariants.objects.select_related("item").in_bulk([i for i in ids if i])
    history = defaultdict(list)
    for h in VariantPurchasePriceHistory.objects.filter(variant_id__in=variants).order_by("changed_at", "id"):
        history[h.variant_id].append(h)
    result = Decimal("0")
    for r, vid in zip(rows, ids):
        cost, v = Decimal("0"), variants.get(vid)
        if v:
            h = history[vid]
            prices = [h[0].old_price] if h else []
            prices = [Decimal(str(p)) for p in prices + [x.new_price for x in h] if p and p > 0]
            current = Decimal(str(v.purchasePrice or 0))
            if current > 0 and (not prices or prices[-1] != current):
                prices.append(current)
            try:
                tax = Decimal(str(v.item.taxSlab or 0).replace("%", "").strip() or 0)
            except Exception:
                tax = Decimal("0")
            if prices:
                cost = (sum(prices) / len(prices) * (1 - tax / 100)).quantize(Decimal("0.01"))
        result += (r["net"] or 0) - cost * (r["q"] or 0)
    return float(result)


def pending_amount(bills, number_field, receipts, link, returns):
    paid = defaultdict(Decimal)
    for model in receipts:
        qs = model.objects.filter(**{f"{link}__in": bills})
        for k, v in grouped(qs, f"{link}_id", "amount").items():
            paid[k] += v
    returned = {(r["branch_id"], r["original_bill_no"]): r["t"] for r in
                returns.order_by().values("branch_id", "original_bill_no").annotate(t=Sum("grand_total"))}
    result = Decimal("0")
    for pk, branch_id, number, amount in bills.values_list("id", "branch_id", number_field, "grand_total"):
        due = amount - paid[pk] - (returned.get((branch_id, number)) or 0)
        if due > Decimal("0.005"):
            result += due
    return float(result)


def stock_summary(branches, ho_id):
    """Live stock with the same formula as Stock Report (current_stock can be stale)."""
    stock = {}
    info = {}
    qs = itemvariants.objects.filter(item__branch__in=branches)
    for v in qs.values("id", "opStock", "purchasePrice", "item__branch_id", "item__itemName", "color", "size"):
        stock[v["id"]] = Decimal(v["opStock"] or 0)
        info[v["id"]] = v

    def apply(model, key, sign, field="quantity", only_ho=None, **filters):
        scoped = model.objects.filter(**{f"{key}__item__branch__in": branches}, **filters)
        for vid, qty in grouped(scoped, f"{key}_id", field).items():
            if vid in stock and (only_ho is None or (info[vid]["item__branch_id"] == ho_id) == only_ho):
                stock[vid] += sign * Decimal(str(qty))

    apply(PurchaseItem, "variant", 1)
    apply(PurchaseReturnItem, "variant", -1, "return_quantity")
    apply(SalesItem, "variant", -1, "qty")
    apply(SalesReturnItem, "variant", 1, "return_quantity")
    apply(StockTransferItem, "to_variant", 1, is_stock_updated=True)
    apply(StockTransferItem, "from_variant", -1, only_ho=True, is_stock_updated=True)
    apply(StockReturnItem, "branch_variant", -1, only_ho=False, is_packaging_ready=True)
    apply(StockReturnItem, "company_variant", 1, only_ho=True, is_returned_to_company=True)
    apply(B2BStockTransferItem, "to_variant", 1, is_received=True)
    apply(B2BStockTransferItem, "from_variant", -1, is_packaged=True)
    apply(B2BStockReturnItem, "branch_variant", -1, only_ho=False, is_packaging_ready=True)
    apply(B2BStockReturnItem, "company_variant", 1, only_ho=True, is_returned_to_company=True)
    for vid, qty in grouped(B2BSaleItem.objects.filter(from_variant__item__branch_id=ho_id)
                            .exclude(sale__status="cancelled", is_stock_updated=False),
                            "from_variant_id", "quantity").items():
        if vid in stock:
            stock[vid] -= Decimal(str(qty))
    # website delivered qty (Stock Report jaisa hi mapping)
    for vid, qty in grouped(OrderItem.objects.filter(item_status="delivered", product_stock_id__in=list(stock)),
                            "product_stock_id", "quantity").items():
        stock[vid] -= Decimal(str(qty))

    stock = {k: max(v, Decimal("0")) for k, v in stock.items()}
    low = sorted((k for k, v in stock.items() if v <= 5), key=lambda k: stock[k])
    return {
        "value": round(sum(float(q) * float(info[k]["purchasePrice"] or 0) for k, q in stock.items()), 2),
        "out": sum(1 for q in stock.values() if q == 0),
        "low": sum(1 for q in stock.values() if 0 < q <= 5),
        "list": [{"name": " ".join(filter(None, [info[k]["item__itemName"], info[k]["color"], info[k]["size"]])),
                  "qty": float(stock[k])} for k in low[:8]],
    }


class DashboardV2View(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        own = user.get_effective_branch()
        if not own:
            return Response({"success": False, "error": "No branch linked to this user"}, status=400)

        allowed = None  # None = full access
        if user.role == "employee":
            profile = getattr(user, "employee_profile", None)
            allowed = set(profile.permissions.filter(can_view=True).values_list("page_key", flat=True)) if profile else set()

        def can(section):
            return allowed is None or bool(allowed.intersection(PERMS.get(section, [section])))

        # ---------- scope: kaun kya dekh sakta hai ----------
        own_is_ho = bool(own.user and own.user.role == "superadmin")
        if own_is_ho:
            visible = Branch.objects.all()
        elif own.ownership_type == "franchise" and can("/myBranches"):
            visible = Branch.objects.filter(id=own.id) | Branch.objects.filter(parent_franchise=own)
        else:
            visible = Branch.objects.filter(id=own.id)
        options = list(visible.order_by("branch_name"))
        by_id = {str(b.id): b for b in options}
        chosen = request.query_params.get("branch_id") or ("all" if len(options) > 1 else str(own.id))
        if chosen != "all" and chosen not in by_id:
            return Response({"success": False, "error": "Branch access denied"}, status=403)
        scope = options if chosen == "all" else [by_id[chosen]]
        multi = len(scope) > 1
        focus = own if chosen == "all" else by_id[chosen]

        # ---------- period ----------
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        period = request.query_params.get("period", "month")
        fy = today.replace(year=today.year - (today.month < 4), month=4, day=1)
        start = {"day": today, "week": today - timedelta(days=6), "year": fy}.get(period, today.replace(day=1))
        dated = {"date__range": (start, today), "branch__in": scope}

        sales = SalesMaster.objects.filter(is_cancelled=False, **dated)
        purchases = PurchaseMaster.objects.filter(**dated)
        if multi:  # internal B2B purchase ko consolidated me count nahi karna
            purchases = purchases.filter(b2b_sale__isnull=True)
        s_returns = SalesReturnMaster.objects.filter(**dated)
        p_returns = PurchaseReturnMaster.objects.filter(**dated)

        cards = []

        def card(section, label, value, money=True, to=None):
            if can(section):
                cards.append({"label": label, "value": value(), "money": money, "to": to})

        card("sales", "Sales", lambda: total(sales), to="/salesEntryRegister")
        card("sales", "Bills", sales.count, money=False)
        card("sales", "GST on Sales", lambda: total(sales, "total_tax"))
        card("profit", "Gross Profit", lambda: gross_profit(SalesItem.objects.filter(sales__in=sales)), to="/salesProfitReport")
        card("purchase", "Purchase", lambda: total(purchases), to="/purchaseRegister")
        card("sales_return", "Sales Return", lambda: total(s_returns), to="/salesReturnRegister")
        card("purchase_return", "Purchase Return", lambda: total(p_returns), to="/purchaseReturnRegister")
        card("receipt", "Receipts", lambda: total(CashReceipt.objects.filter(**dated), "amount") + total(BankReceipt.objects.filter(**dated), "amount"), to="/dayBook")
        card("payment", "Payments", lambda: total(CashPayment.objects.filter(**dated), "amount") + total(BankPayment.objects.filter(**dated), "amount"), to="/dayBook")
        card("outstanding", "Receivable (abhi)", lambda: pending_amount(
            SalesMaster.objects.filter(branch__in=scope, is_cancelled=False), "bill_no", [CashReceipt, BankReceipt],
            "sales_entry", SalesReturnMaster.objects.filter(branch__in=scope)), to="/outStandingReport")
        card("outstanding", "Payable (abhi)", lambda: pending_amount(
            PurchaseMaster.objects.filter(branch__in=scope), "billNo", [CashPayment, BankPayment],
            "purchase", PurchaseReturnMaster.objects.filter(branch__in=scope)), to="/outStandingReport")
        card("/AddItems", "Total Items", items.objects.filter(branch__in=scope).count, money=False, to="/AddItems")
        card("/addAccounts", "Customers", Account.objects.filter(branch__in=scope, group__startswith="Customer").count, money=False, to="/addAccounts")

        # ---------- pending kaam ----------
        actions = []
        linkable = focus.id == own.id

        def action(key, label, qs):
            if can(key):
                n = qs() if callable(qs) else qs.order_by().distinct().count()
                if n:
                    actions.append({"label": label, "count": n, "to": key if linkable else None})

        mine = OrderItem.objects.filter(vendor__user_id=focus.user_id) if focus.user_id else OrderItem.objects.none()
        action("/Orders", "Naye website orders", mine.filter(item_status="pending").values("order_id"))
        if focus.user_id:
            action("/returns", "Website return requests", ReturnRequest.objects.filter(vendor__user_id=focus.user_id, status="requested"))
            action("/refunds", "Pending refunds", OrderRefund.objects.filter(order_item__vendor__user_id=focus.user_id, status="pending"))
        open_returns = ["pending", "packaging_ready", "approved"]
        if focus.user and focus.user.role == "superadmin":
            action("/stockTransfer", "Branch orders pending", BranchOrder.objects.filter(status="pending"))
            action("/stockReturnverification", "Stock returns verify karne hain", StockReturn.objects.filter(to_branch=focus, status__in=open_returns))
            action("/b2bstockReturnverification", "B2B stock returns", B2BStockReturn.objects.filter(to_branch=focus, status__in=open_returns))
        else:
            action("/stock-verification", "Stock verify karna hai", StockTransfer.objects.filter(to_branch=focus, status__in=["pending", "completed"], items__is_stock_updated=False))
            action("/order-items", "Aapke orders pending", BranchOrder.objects.filter(branch=focus, status="pending"))
            action("/stockReturn", "Stock returns in process", StockReturn.objects.filter(branch=focus, status__in=open_returns))
            action("/b2bpurchaseverify", "B2B purchase verify", B2BSale.objects.filter(to_branch=focus, status="pending"))
            if focus.ownership_type != "franchise":
                action("/B2BStockTransfer", "Dusri branch ke orders aaye", B2BOrder.objects.filter(source_branch=focus, status="pending"))
                action("/B2BOrderRequest", "B2B transfer confirm/receive", B2BStockTransfer.objects.filter(to_branch=focus, status__in=["pending", "packaging_ready", "partially_received"]))

        # ---------- trend, top items, activity, branches ----------
        trend = []
        if can("sales"):
            daily = grouped(sales.order_by(), "date", "grand_total")
            buckets = defaultdict(float)
            day = start
            while day <= today:
                buckets[day.strftime("%b %y" if period == "year" else "%d %b")] += float(daily.get(day, 0))
                day += timedelta(days=1)
            trend = [{"label": k, "sales": v} for k, v in buckets.items()]

        top = []
        if can("sales"):
            top = [{"name": r["item_name__itemName"], "qty": float(r["q"] or 0), "amount": float(r["a"] or 0)}
                   for r in SalesItem.objects.filter(sales__in=sales).values("item_name__itemName")
                   .annotate(q=Sum("qty"), a=Sum("net_amount")).order_by("-a")[:7]]

        activity = []

        def feed(section, kind, model, ref, party, amount):
            if can(section):
                for o in model.objects.filter(branch__in=scope).select_related("branch").order_by("-created_at")[:12]:
                    p = getattr(o, party, None) if party else None
                    activity.append({"type": kind, "ref": str(getattr(o, ref)), "party": getattr(p, "account_name", "") or "",
                                     "amount": float(getattr(o, amount)) if amount else None,
                                     "branch": o.branch.branch_name, "at": o.created_at})

        feed("sales", "Sale", SalesMaster, "bill_no", "customer", "grand_total")
        feed("purchase", "Purchase", PurchaseMaster, "billNo", "partyName", "grand_total")
        feed("sales_return", "Sales Return", SalesReturnMaster, "return_no", "customer", "grand_total")
        feed("purchase_return", "Purchase Return", PurchaseReturnMaster, "return_no", "party", "grand_total")
        feed("receipt", "Cash Receipt", CashReceipt, "voucher_no", "op_account", "amount")
        feed("receipt", "Bank Receipt", BankReceipt, "voucher_no", "op_account", "amount")
        feed("payment", "Cash Payment", CashPayment, "voucher_no", "op_account", "amount")
        feed("payment", "Bank Payment", BankPayment, "voucher_no", "op_account", "amount")
        feed("/AddItems", "New Item", items, "itemName", None, None)
        feed("/addAccounts", "New Account", Account, "account_name", None, None)
        activity.sort(key=lambda a: a["at"], reverse=True)

        web = []
        if can("/Orders"):
            vendors = [b.user_id for b in scope if b.user_id]
            web = [{"order": r["order__order_number"], "name": r["order__billing_name"], "status": r["order__order_status"],
                    "amount": float(r["a"] or 0)} for r in OrderItem.objects.filter(vendor__user_id__in=vendors)
                   .values("order__order_number", "order__billing_name", "order__order_status", "order__created_at")
                   .annotate(a=Sum("total_price")).order_by("-order__created_at")[:7]]

        branches = []
        if multi and can("sales"):
            amounts = grouped(sales.order_by(), "branch_id", "grand_total")
            counts = {r["branch_id"]: r["n"] for r in sales.order_by().values("branch_id").annotate(n=Count("id"))}
            for b in scope:
                kind = "Head Office" if b.user and b.user.role == "superadmin" else (
                    "Franchise Branch" if b.parent_franchise_id else b.get_ownership_type_display())
                branches.append({"id": b.id, "name": b.branch_name, "type": kind,
                                 "sales": float(amounts.get(b.id, 0)), "bills": counts.get(b.id, 0)})
            branches.sort(key=lambda x: x["sales"], reverse=True)

        return Response({
            "success": True,
            "title": "All Branches" if multi else focus.branch_name,
            "selected": chosen,
            "options": [{"id": b.id, "name": b.branch_name} for b in options] if len(options) > 1 else [],
            "cards": cards, "actions": actions, "trend": trend, "top": top,
            "activity": activity[:12], "web": web, "branches": branches,
            "stock": stock_summary(scope, own.id if own_is_ho else getattr(Branch.get_superadmin_branch(), "id", None)) if can("stock") else None,
        })
