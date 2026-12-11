# mlm/views/agent_sales_views.py
from decimal import Decimal
from datetime import datetime
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.db.models import Sum, Q

from mlm.models.agent import Agent
from mlm.models.mlm_settings import MLMSettings
from ecommerce.models.order import OrderItem
from pos.models.salesentry import SalesMaster
from pos.models.salesreturn import SalesReturnMaster
from pos.models.branch import Branch


def get_pos_payment_status(sale):
    from pos.utils.pos_commission import is_pos_sale_fully_paid
    if (sale.payment_terms or "").lower() in ["cash", "bank", "split"]:
        return "paid"
    return "paid" if is_pos_sale_fully_paid(sale) else "credit"


class AgentSalesAPIView(APIView):
    """
    Sales PER-ITEM (website) aur PER-BILL (POS) dikhti hain.
    total_sales = agent.total_sales (DB) — wahi jo commission eligibility decide karta hai.
    POS sales returns bhi ab yahan minus hote hain (partial + full).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            agent = Agent.objects.get(user=request.user)
        except Agent.DoesNotExist:
            return Response({"error": "You are not an agent"}, status=400)

        settings = MLMSettings.objects.first()
        min_required = float(settings.minimum_sale_amount) if settings else 0
        threshold_decimal = Decimal(str(min_required))

        # ── WEBSITE ORDER ITEMS (per-item) ──────────────────────────────
        item_qs = (
            OrderItem.objects
            .filter(Q(order__referral_agent=agent) | Q(order__customer=request.user))
            .select_related('order', 'product')
            .distinct()
            .order_by('-order__created_at')
        )

        merged_rows = []
        for item in item_qs:
            order = item.order
            is_refunded = item.item_status == 'refunded'
            product_name = getattr(item, 'product_name', None) or (
                item.product.name if item.product_id else "Item"
            )
            gross = Decimal(str(item.total_price))
            net = Decimal(str(item.net_amount))
            returned = max(Decimal("0"), gross - net)
            merged_rows.append({
                "order_number": order.order_number,
                "item_id": item.id,
                "row_key": f"{order.order_number}#item{item.id}",
                "product_name": product_name,
                "customer": order.customer.email if order.customer else "Unknown",
                "amount": float(gross if is_refunded else net),
                "net_amount": float(net),
                "original_amount": float(gross),
                "returned_amount": float(returned),
                "status": item.item_status,
                "payment_status": order.payment_status,
                "date": order.created_at.isoformat(),
                "source": "website",
                "type": "website_order",
                "is_referral": order.referral_agent_id == agent.id,
                "is_own": order.customer_id == request.user.id,
                "commission_processed": item.mlm_commission_processed,
                "order_id": order.id,
                "is_refunded": is_refunded,
            })

        # ── POS SALES ────────────────────────────────────────────────────
        branches = Branch.objects.filter(user=request.user)
        branch_ids = branches.values_list('id', flat=True)

        pos_sales = list(
            SalesMaster.objects
            .filter(Q(referral_agent=request.user) | Q(branch__in=branch_ids))
            .select_related("customer")
            .prefetch_related("items__item_name")
            .distinct()
            .order_by("-date", "-created_at")
        )

        # in bills par hue sales returns (ek hi query)
        returned_map = {}
        if pos_sales:
            for r in (
                SalesReturnMaster.objects
                .filter(
                    original_bill_no__in=[s.bill_no for s in pos_sales],
                    branch_id__in={s.branch_id for s in pos_sales},
                )
                .values("branch_id", "original_bill_no")
                .annotate(t=Sum("grand_total"))
                .order_by()
            ):
                returned_map[(r["branch_id"], r["original_bill_no"])] = Decimal(str(r["t"] or 0))

        for sale in pos_sales:
            is_referral = sale.referral_agent_id == request.user.id if sale.referral_agent_id else False
            customer_name = sale.customer.account_name if sale.customer else "Walk-in"
            gross = Decimal(str(sale.items.aggregate(total=Sum('net_amount'))['total'] or sale.grand_total))
            is_cancelled = bool(sale.is_cancelled)

            returned = min(returned_map.get((sale.branch_id, sale.bill_no), Decimal("0")), gross)
            if is_cancelled:
                returned = gross
            net = max(Decimal("0"), gross - returned)
            is_fully_returned = is_cancelled or net <= 0

            names = [i.item_name.itemName for i in sale.items.all() if i.item_name_id]
            pos_product_name = ", ".join(names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else "")

            if is_cancelled:
                pos_status = "cancelled"
            elif is_fully_returned:
                pos_status = "returned"
            else:
                pos_status = "delivered"

            merged_rows.append({
                "order_number": sale.bill_no,
                "item_id": None,
                "row_key": sale.bill_no,
                "product_name": pos_product_name or None,
                "customer": customer_name,
                "amount": float(gross if is_fully_returned else net),
                "net_amount": float(net),
                "original_amount": float(gross),
                "returned_amount": float(returned),
                "status": pos_status,
                "payment_status": get_pos_payment_status(sale),
                "date": sale.created_at.isoformat(),
                "source": "pos",
                "type": "pos_sale",
                "is_referral": is_referral,
                "is_own": False,
                "commission_processed": sale.mlm_commission_processed,
                "order_id": sale.id,
                "is_refunded": is_fully_returned,
            })

        merged_rows.sort(key=lambda x: x["date"], reverse=True)

        def counts_toward_sales(row):
            """Refunded/returned nahi aur (POS ho to) fully paid."""
            if row["is_refunded"]:
                return False
            if row["source"] == "pos" and row["payment_status"] != "paid":
                return False
            return True

        # ── Cross-check running total (net amounts) ───────────────────────
        all_rows_asc = sorted(merged_rows, key=lambda x: x["date"])
        running_total = Decimal("0")
        crossed_row_key = None
        threshold_crossed = False

        for row in all_rows_asc:
            if not counts_toward_sales(row):
                continue
            running_total += Decimal(str(row["net_amount"]))
            if not threshold_crossed and running_total >= threshold_decimal:
                crossed_row_key = row["row_key"]
                threshold_crossed = True

        total_rows = len(merged_rows)
        delivered_sales = sum(
            r["net_amount"] for r in merged_rows
            if counts_toward_sales(r) and r["status"].lower() in
            ["delivered", "confirmed", "completed", "paid"]
        )
        refunded_total = sum(r["returned_amount"] for r in merged_rows)

        data = []
        for row in merged_rows:
            if row["is_refunded"]:
                commission_eligible = False
                reason = "refunded"
            elif row["source"] == "pos" and row["payment_status"] != "paid":
                commission_eligible = False
                reason = "payment_pending"
            elif crossed_row_key is None:
                commission_eligible = False
                reason = "minimum_not_reached"
            elif row["row_key"] == crossed_row_key:
                commission_eligible = False
                reason = "threshold_crossing_order"
            elif agent.minimum_achieved_at:
                try:
                    row_date = datetime.fromisoformat(row["date"])
                    if row_date > agent.minimum_achieved_at:
                        commission_eligible = True
                        reason = "eligible"
                    else:
                        commission_eligible = False
                        reason = "placed_before_activation"
                except Exception:
                    commission_eligible = False
                    reason = "date_error"
            else:
                commission_eligible = False
                reason = "not_active"

            data.append({
                "order_number": row["order_number"],
                "product_name": row["product_name"],
                "customer": row["customer"],
                "amount": row["amount"],
                "original_amount": row["original_amount"],
                "returned_amount": row["returned_amount"],
                "is_partial_return": row["returned_amount"] > 0 and not row["is_refunded"],
                "status": row["status"],
                "payment_status": row["payment_status"],
                "date": row["date"],
                "source": row["source"],
                "type": row["type"],
                "is_referral": row["is_referral"],
                "is_own": row["is_own"],
                "is_refunded": row["is_refunded"],
                "commission_eligible": commission_eligible,
                "commission_reason": reason,
                "commission_processed": row["commission_processed"],
            })

        return Response({
            "agent": agent.full_name,
            "is_active": agent.is_active_agent,
            "total_sales": float(agent.total_sales),
            "computed_running_total": float(running_total),
            "delivered_sales": float(delivered_sales),
            "refunded_total": float(refunded_total),
            "total_orders": total_rows,
            "minimum_required": min_required,
            "remaining_for_activation": max(0, min_required - float(agent.total_sales)),
            "minimum_achieved_at": agent.minimum_achieved_at.isoformat() if agent.minimum_achieved_at else None,
            "orders": data,
        })