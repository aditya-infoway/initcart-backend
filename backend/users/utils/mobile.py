from django.db.models import Q
from users.models import User


def mobile_in_use(number, exclude_user_id=None):
    """True agar ye mobile kisi bhi role (user/agent/branch/vendor) ke paas already hai."""
    number = (number or "").strip()
    if not number:
        return False

    users = User.objects.filter(Q(phone=number) | Q(username=number))
    if exclude_user_id:
        users = users.exclude(id=exclude_user_id)
    if users.exists():
        return True

    from mlm.models.agent import Agent
    from pos.models.branch import Branch
    from ecommerce.models.vendor import Vendor

    for model, field in ((Agent, "contact_number"), (Branch, "phone"), (Vendor, "phone")):
        qs = model.objects.filter(**{field: number})
        if exclude_user_id:
            qs = qs.exclude(user_id=exclude_user_id)
        if qs.exists():
            return True
    return False