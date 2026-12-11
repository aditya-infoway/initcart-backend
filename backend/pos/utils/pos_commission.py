import traceback
from decimal import Decimal
from django.db import transaction
from django.db.models import Sum

PAID_TOLERANCE = Decimal("0.01")


def pos_sale_received_total(sale):
    from pos.models.cashreceipt import CashReceipt
    from pos.models.bankreceipt import BankReceipt
    cash = CashReceipt.objects.filter(sales_entry=sale).aggregate(t=Sum("amount"))["t"] or Decimal("0")
    bank = BankReceipt.objects.filter(sales_entry=sale).aggregate(t=Sum("amount"))["t"] or Decimal("0")
    return cash + bank


def is_pos_sale_fully_paid(sale):
    grand = Decimal(str(sale.grand_total or 0))
    if grand <= 0:
        return False
    return pos_sale_received_total(sale) >= grand - PAID_TOLERANCE


def maybe_distribute_pos_commission(sale_id):
    """Bill fully paid ho to ek hi baar commission distribute karo (idempotent)."""
    from pos.models.salesentry import SalesMaster
    try:
        sale = SalesMaster.objects.select_related("branch__user", "referral_agent").get(pk=sale_id)
        if sale.mlm_commission_processed or sale.is_cancelled:
            return False
        if not is_pos_sale_fully_paid(sale):
            return False

        # claim: sirf ek caller aage badhega
        claimed = SalesMaster.objects.filter(
            pk=sale.pk, mlm_commission_processed=False
        ).update(mlm_commission_processed=True)
        if not claimed:
            return False

        try:
            with transaction.atomic():
                from utils.pos_profit_engine import distribute_pos_profit
                from pos.models.pos_profit_settings import POSProfitSettings
                distribute_pos_profit(
                    pos_sale=sale,
                    branch_user=sale.branch.user,
                    purchaser_user=sale.referral_agent,
                    walk_in_toggle=POSProfitSettings.get_toggle(),
                    referral_code_given=bool(sale.referral_code),
                )
            return True
        except Exception:
            SalesMaster.objects.filter(pk=sale.pk).update(mlm_commission_processed=False)
            traceback.print_exc()
            return False
    except Exception:
        traceback.print_exc()
        return False

def pos_sale_returned_total(sale):
    from pos.models.salesreturn import SalesReturnMaster
    return (
        SalesReturnMaster.objects
        .filter(branch=sale.branch, original_bill_no=sale.bill_no)
        .aggregate(t=Sum("grand_total"))["t"] or Decimal("0")
    )


def pos_sale_net_amount(sale):
    """Bill ka amount minus uspar hue sales returns (eligibility sales ke liye)."""
    return max(Decimal("0"), Decimal(str(sale.grand_total or 0)) - pos_sale_returned_total(sale))    