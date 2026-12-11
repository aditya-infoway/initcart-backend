import traceback
from decimal import Decimal

ZERO = Decimal("0")
TWO = Decimal("0.01")


def _sale_total_profit(sale):
    total = ZERO
    for si in sale.items.all():
        qty = Decimal(str(si.qty or 0))
        cost = Decimal(str(si.effective_purchase_price or 0))
        total += Decimal(str(si.basic_amount or 0)) - cost * qty
    return total


def _returned_profit(sale, sales_return):
    total = ZERO
    for ri in sales_return.items.select_related("sales_item"):
        si = ri.sales_item or sale.items.filter(
            item_name_id=ri.item_id, variant_id=ri.variant_id
        ).first()
        if si is None:
            continue
        qty = Decimal(str(si.qty or 0))
        if qty <= 0:
            continue
        unit_profit = (
            Decimal(str(si.basic_amount or 0)) / qty
            - Decimal(str(si.effective_purchase_price or 0))
        )
        total += unit_profit * Decimal(str(ri.return_quantity or 0))
    return total


def reverse_pos_commission_for_return(sales_return):
    """
    Return hui qty ke profit ke hisab se, original POS sale ki saari
    commission entries (branch / upline / society) ka utna hissa reverse.
    Agent ki eligibility sales bhi return amount se kam.
    """
    from pos.models.salesentry import SalesMaster
    from mlm.models.mlm_transaction import MLMTransaction

    sale = SalesMaster.objects.filter(
        branch=sales_return.branch, bill_no=sales_return.original_bill_no
    ).first()
    if not sale or not sale.mlm_commission_processed:
        return   # commission bana hi nahi to reverse kuch nahi

    # ── 1) Commission reversal (profit fraction) ───────────────────────
    total_profit = _sale_total_profit(sale)
    if total_profit > 0:
        fraction = _returned_profit(sale, sales_return) / total_profit
        fraction = max(ZERO, min(fraction, Decimal("1")))

        if fraction > 0:
            rows = {}
            for tx in MLMTransaction.objects.filter(pos_sale=sale):
                key = (tx.user_id, tx.level, tx.transaction_type)
                d = rows.setdefault(key, {"pos": ZERO, "net": ZERO, "pct": tx.percentage})
                if tx.amount > 0:
                    d["pos"] += tx.amount
                d["net"] += tx.amount

            for (uid, level, ttype), d in rows.items():
                if d["pos"] <= 0:
                    continue
                amt = (d["pos"] * fraction).quantize(TWO)
                amt = min(amt, d["net"])          # pehle ke reversals se zyada na ho
                if amt <= 0:
                    continue
                MLMTransaction.objects.create(
                    user_id=uid, pos_sale=sale, sales_return=sales_return,
                    level=level, percentage=d["pct"],
                    amount=-amt, transaction_type=ttype,
                )
                print(f"   ↩️ POS return reversal | user {uid} | L{level} | {ttype} | -₹{amt}")

    # ── 2) Agent eligibility sales kam karo ────────────────────────────
    if sale.referral_agent_id:
        from mlm.models.agent import Agent
        from mlm.models.mlm_settings import MLMSettings

        agent = Agent.objects.filter(user_id=sale.referral_agent_id, status="approved").first()
        if agent:
            reduce_by = Decimal(str(sales_return.grand_total or 0))
            if reduce_by <= 0:   # frontend ne grand_total nahi bheja to items se
                reduce_by = sum(
                    (Decimal(str(i.net_amount or 0)) for i in sales_return.items.all()), ZERO
                )
            agent.total_sales = max(ZERO, agent.total_sales - reduce_by)
            fields = ["total_sales"]

            settings_obj = MLMSettings.objects.first()
            is_pos_branch = agent.agent_type == "pos" and agent.is_pos_branch_agent
            if settings_obj and not is_pos_branch and agent.total_sales < settings_obj.minimum_sale_amount:
                if agent.is_active_agent:
                    agent.is_active_agent = False
                    fields.append("is_active_agent")
                if (agent.minimum_achieved_at is not None
                        or agent.minimum_achieved_item_id is not None
                        or agent.minimum_achieved_pos_sale_id is not None):
                    agent.minimum_achieved_at = None
                    agent.minimum_achieved_item = None
                    agent.minimum_achieved_pos_sale = None
                    fields += ["minimum_achieved_at", "minimum_achieved_item", "minimum_achieved_pos_sale"]
            agent.save(update_fields=fields)


def restore_agent_sales_on_return_delete(sales_return):
    """Return delete hone par agent ki sales wapas (reversal rows CASCADE se hat jaati hain)."""
    from pos.models.salesentry import SalesMaster
    sale = SalesMaster.objects.filter(
        branch=sales_return.branch, bill_no=sales_return.original_bill_no
    ).select_related("referral_agent").first()
    if sale and sale.mlm_commission_processed and sale.referral_agent_id:
        from utils.agent_status import add_pos_sales_to_agent
        add_pos_sales_to_agent(sale.referral_agent, sales_return.grand_total, sale)