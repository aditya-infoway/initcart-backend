# pos/utils/invoice_payload.py
# Stock Transfer / B2B Sale ka A4 invoice data (frontend seedha print kar sake)

from decimal import Decimal, InvalidOperation

from pos.models.settings import setting


def _d(v):
    try:
        if v is None or v == "":
            return Decimal("0")
        return Decimal(str(v).replace("%", "").replace(",", "").strip() or "0")
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _f(v):
    return round(float(_d(v)), 2)


def _s(v):
    return str(v).strip() if v else ""


def _fmt_date(v):
    try:
        return v.strftime("%d-%m-%Y")
    except Exception:
        return _s(v)


def _user_name(user):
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


def _branch_party(branch, request=None, with_logo=False):
    if not branch:
        return {}
    data = {
        "name": _s(getattr(branch, "branch_name", "")),
        "address": _s(getattr(branch, "address", "")),
        "city": _s(getattr(branch, "city", "")),
        "state": _s(getattr(branch, "state", "")),
        "pincode": _s(getattr(branch, "pincode", "")),
        "phone": _s(getattr(branch, "phone", "")),
        "email": _s(getattr(branch, "email", "")),
        "gstin": _s(getattr(branch, "gst_number", "")),
        "pan": _s(getattr(branch, "pan_number", "")),
    }
    if with_logo:
        logo_url = ""
        try:
            logo = getattr(branch, "branch_logo", None)
            if logo and request is not None:
                logo_url = request.build_absolute_uri(logo.url)
        except Exception:
            logo_url = ""
        data["logo_url"] = logo_url
    return data


def _settings_block(setting_row, prefix):
    """Settings row se bank details + terms (prefix: 'stock_transfer' / 'b2b')."""
    def g(name):
        return _s(getattr(setting_row, f"{prefix}_{name}", "")) if setting_row else ""

    return {
        "bank_account_holder": g("bank_account_holder"),
        "bank_name": g("bank_name"),
        "bank_account_number": g("bank_account_number"),
        "bank_ifsc": g("bank_ifsc"),
        "bank_branch": g("bank_branch"),
        "bank_upi_id": g("bank_upi_id"),
        "terms_conditions": (getattr(setting_row, f"{prefix}_terms_conditions", "") or "") if setting_row else "",
    }


def _item_row(it):
    """Ek transfer/sale item -> invoice row + Decimal values (totals ke liye)."""
    variant = getattr(it, "from_variant", None) or getattr(it, "variant", None)
    item = getattr(variant, "item", None) if variant else None

    qty = _d(getattr(it, "quantity", None))
    rate = _d(getattr(it, "rate", None))
    disc_pct = _d(getattr(it, "discount_percent", None))
    gross = qty * rate

    disc_amt = _d(getattr(it, "discount_amount", None))
    if disc_amt <= 0 and disc_pct > 0:
        disc_amt = gross * disc_pct / 100

    cgst = _d(getattr(it, "cgst", None))
    sgst = _d(getattr(it, "sgst", None))
    igst = _d(getattr(it, "igst", None))

    tax = _d(getattr(it, "tax_amount", None))
    if tax <= 0:
        tax = cgst + sgst + igst

    net = _d(getattr(it, "net_amount", None))
    basic = _d(getattr(it, "basic_amount", None))
    if net <= 0:
        # purana record (GST save hone se pehle ka): discount ke baad ki amount
        net = gross - disc_amt
        tax = Decimal("0")
    taxable = basic if basic > 0 else (net - tax)

    tax_percent = _d(getattr(it, "tax_percent", None))
    if tax_percent <= 0 and item is not None:
        tax_percent = _d(getattr(item, "taxSlab", None))

    hsn = _s(getattr(it, "hsn_code", "")) or (_s(getattr(item, "hsnCode", "")) if item is not None else "")

    unit = ""
    if item is not None and getattr(item, "unit", None):
        unit = _s(getattr(item.unit, "symbol", "")) or _s(getattr(item.unit, "name", ""))

    size = _s(getattr(variant, "size", "")) if variant else ""
    color = _s(getattr(variant, "color", "")) if variant else ""
    variant_label = " / ".join(x for x in (size, color) if x and x != "-")

    row = {
        "name": _s(getattr(item, "itemName", "")) if item is not None else "",
        "variant": variant_label,
        "hsn": hsn,
        "qty": float(qty),
        "unit": unit,
        "rate": float(rate),
        "discount_percent": float(disc_pct),
        "taxable": float(round(taxable, 2)),
        "tax_percent": float(tax_percent),
        "cgst": float(cgst),
        "sgst": float(sgst),
        "igst": float(igst),
        "amount": float(round(net, 2)),
    }
    return row, {
        "qty": qty, "taxable": taxable, "tax": tax, "net": net, "disc": disc_amt,
        "cgst": cgst, "sgst": sgst, "igst": igst,
    }


def build_invoice_payload(obj, request, kind):
    """
    obj  : StockTransfer ya B2BSale instance
    kind : "stock_transfer" | "b2b_sale"
    """
    is_transfer = kind == "stock_transfer"
    prefix = "stock_transfer" if is_transfer else "b2b"

    from_branch = getattr(obj, "from_branch", None)
    to_branch = getattr(obj, "to_branch", None)

    doc_no = getattr(obj, "transfer_no" if is_transfer else "sale_no", "") or ""
    doc_date = getattr(obj, "transfer_date" if is_transfer else "sale_date", None)

    # Bank/terms: from branch (superadmin) ki settings se; na mile to current user ki branch se
    setting_row = setting.objects.filter(branch=from_branch).first() if from_branch else None
    if setting_row is None and request is not None:
        try:
            eff = request.user.get_effective_branch()
            setting_row = setting.objects.filter(branch=eff).first() if eff else None
        except Exception:
            setting_row = None

    rel = getattr(obj, "items", None)
    raw_items = list(rel.all().order_by("id")) if rel is not None and hasattr(rel, "all") else []

    rows = []
    tot = {k: Decimal("0") for k in ("qty", "taxable", "tax", "net", "disc", "cgst", "sgst", "igst")}
    for it in raw_items:
        row, vals = _item_row(it)
        rows.append(row)
        for k in tot:
            tot[k] += vals[k]

    gst_inclusive = None
    if is_transfer and setting_row is not None:
        flag = getattr(setting_row, "stock_transfer_gst_toggle", None)
        if flag is not None:
            gst_inclusive = (flag is False)

    return {
        "kind": kind,
        "doc_no": _s(doc_no),
        "doc_date": _fmt_date(doc_date),
        "status": _s(getattr(obj, "status", "")),
        "note": _s(getattr(obj, "note", "")),
        "created_by_name": _user_name(getattr(obj, "created_by", None)),
        "seller": _branch_party(from_branch, request, with_logo=True),
        "buyer": _branch_party(to_branch),
        "items": rows,
        "totals": {
            "qty": float(tot["qty"]),
            "taxable": _f(tot["taxable"]),
            "discount": _f(tot["disc"]),
            "tax": _f(tot["tax"]),
            "cgst": _f(tot["cgst"]),
            "sgst": _f(tot["sgst"]),
            "igst": _f(tot["igst"]),
            "net": _f(tot["net"]),
        },
        "is_igst": tot["igst"] > 0,
        "gst_inclusive": gst_inclusive,
        "invoice_settings": _settings_block(setting_row, prefix),
    }


def build_invoice_payload_safe(obj, request, kind):
    """Error aaye to None — taaki detail API kabhi na tute."""
    try:
        return build_invoice_payload(obj, request, kind)
    except Exception as e:
        print(f"⚠ invoice payload failed ({kind}): {e}")
        return None