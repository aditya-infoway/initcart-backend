# utils/agent_status.py
from mlm.models.mlm_settings import MLMSettings
from mlm.models.agent import Agent
from decimal import Decimal
from django.db.models import F, Sum
from django.utils import timezone


def is_agent_active(user, current_item=None, current_pos_sale=None):
    """
    Agent active hai ya nahi — commission ke liye.

    1. POS Branch Agent (is_pos_branch_agent=True) → hamesha active
    2. Baaki → minimum sale check
    3. Jis EXACT item (website) ya EXACT POS sale se minimum complete hua,
       sirf USI pe seller ko commission nahi milega.
    """
    try:
        agent = Agent.objects.get(user=user, status="approved")

        if agent.agent_type == "pos" and agent.is_pos_branch_agent:
            return True

        settings = MLMSettings.objects.first()
        if not settings:
            return False

        if agent.total_sales >= settings.minimum_sale_amount:
            if not agent.is_active_agent or not agent.minimum_achieved_at:
                agent.is_active_agent = True
                changed = ['is_active_agent']
                if not agent.minimum_achieved_at:
                    agent.minimum_achieved_at = timezone.now()
                    changed.append('minimum_achieved_at')
                    if current_item is not None and not agent.minimum_achieved_item_id:
                        agent.minimum_achieved_item = current_item
                        changed.append('minimum_achieved_item')
                    if current_pos_sale is not None and not agent.minimum_achieved_pos_sale_id:
                        agent.minimum_achieved_pos_sale = current_pos_sale
                        changed.append('minimum_achieved_pos_sale')
                agent.save(update_fields=changed)
                print(f"  ✅ AUTO-ACTIVATED: {agent.full_name}")

        if not agent.is_active_agent or not agent.minimum_achieved_at:
            return False

        # website: exact achieving item skip
        if current_item is not None and agent.minimum_achieved_item_id == current_item.id:
            return False

        # POS: exact achieving sale skip
        if current_pos_sale is not None and agent.minimum_achieved_pos_sale_id == current_pos_sale.id:
            return False

        return True

    except Agent.DoesNotExist:
        return False


def get_agent_pos_sales_total(user):
    """Referral POS sales (paid + processed, cancel nahi) minus un par hue sales returns."""
    from django.db.models import Exists, OuterRef
    from pos.models.salesentry import SalesMaster
    from pos.models.salesreturn import SalesReturnMaster

    sales = SalesMaster.objects.filter(
        referral_agent=user, mlm_commission_processed=True, is_cancelled=False,
    )
    total = sales.aggregate(t=Sum("grand_total"))["t"] or Decimal("0.00")

    sale_match = sales.filter(
        bill_no=OuterRef("original_bill_no"), branch=OuterRef("branch"),
    )
    returned = (
        SalesReturnMaster.objects.filter(Exists(sale_match))
        .aggregate(t=Sum("grand_total"))["t"] or Decimal("0.00")
    )
    return max(Decimal("0.00"), total - returned)


def add_pos_sales_to_agent(user, amount, pos_sale):
    """
    POS sale (agent ke referral number se) ka amount agent ki eligibility
    sales mein add karo, aur threshold cross hone par activate karo
    (same as website update_agent_sales).
    """
    try:
        agent = Agent.objects.get(user=user, status="approved")
    except Agent.DoesNotExist:
        return False

    amount = Decimal(str(amount))
    if amount <= 0:
        return False

    Agent.objects.filter(pk=agent.pk).update(total_sales=F("total_sales") + amount)
    agent.refresh_from_db()
    print(f"  Sales | {agent.full_name} | +₹{amount} (POS) | Total: ₹{agent.total_sales}")

    if agent.agent_type == "pos" and agent.is_pos_branch_agent:
        return True

    settings = MLMSettings.objects.first()
    if not settings:
        return False

    if agent.total_sales >= settings.minimum_sale_amount:
        changed = []
        if not agent.is_active_agent:
            agent.is_active_agent = True
            changed.append("is_active_agent")
        if not agent.minimum_achieved_at:
            agent.minimum_achieved_at = timezone.now()
            changed.append("minimum_achieved_at")
            agent.minimum_achieved_pos_sale = pos_sale
            changed.append("minimum_achieved_pos_sale")
            print(f"minimum_achieved_pos_sale set: {agent.full_name} → sale {pos_sale.id}")
        if changed:
            agent.save(update_fields=changed)
    return True


def get_active_agents_in_chain(users_list):
    active_agents = []
    for user in users_list:
        if is_agent_active(user):
            active_agents.append(user)
    return active_agents