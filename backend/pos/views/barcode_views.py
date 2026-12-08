from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework.authentication import SessionAuthentication
from rest_framework import status
from django.db.models import Q
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger

from pos.models.items import items, itemvariants
from pos.utils.barcode_generator import generate_unique_barcode

from ecommerce.permissions import (
    IsSuperAdminOrBranchOrPagePermittedEmployee,
    IsSuperAdminOrBranchOrBarcodeCapableEmployee,
)


# ─────────────────────────────────────────────────────────────────
# RULES (single source of truth)
# ─────────────────────────────────────────────────────────────────
#  1. PENDING se barcode ASSIGN (auto-generate / manual add):
#       - company / b2b / franchise-stock item (entry_type != 'manual')
#                       -> SIRF superadmin + employee. Branch/franchise user NAHI.
#       - manual item   -> superadmin + employee / branch user
#       - (item hamesha usi branch ka hona chahiye - queryset me filter hai)
#  2. Jis variant ka barcode pehle se hai, usko generate API se
#     dobara generate / overwrite NAHI kiya ja sakta.
#  3. EXISTING barcode ko CHANGE karna (generated tab, edit):
#       - superadmin           -> kuch bhi (company + manual)
#       - baaki sab (employee/branch) -> sirf 'manual' item jo
#         superadmin ne create nahi kiya ho.
#       - company item -> sirf superadmin.
# ─────────────────────────────────────────────────────────────────

def _is_superadmin(user):
    return getattr(user, "role", None) == "superadmin"


def _can_overwrite_existing_barcode(user, item):
    """
    Returns (allowed: bool, message: str)
    Sirf tab call karo jab variant par pehle se barcode ho aur
    naya barcode alag value ka ho (genuine overwrite).
    """
    if _is_superadmin(user):
        return True, ""

    entry_type = getattr(item, "entry_type", None) or "manual"

    if entry_type != "manual":
        return False, (
            f"Permission denied: '{entry_type}' type item ka barcode sirf "
            "superadmin change kar sakta hai."
        )

    if getattr(item, "created_by_superadmin", False):
        return False, "Permission denied: This is a superadmin-created item."

    return True, ""


COMPANY_ASSIGN_DENIED_MSG = (
    "Permission denied: company item par barcode sirf superadmin ya "
    "employee add/generate kar sakta hai."
)


def _can_assign_barcode(user, item):
    """
    Khali barcode wale variant par barcode ASSIGN (auto ya manual).
    - superadmin               -> hamesha
    - manual item              -> haan (permission class pehle hi check kar chuki)
    - company / non-manual     -> sirf role == 'employee'
    Returns (allowed: bool, message: str)
    """
    if _is_superadmin(user):
        return True, ""

    entry_type = getattr(item, "entry_type", None) or "manual"
    if entry_type == "manual":
        return True, ""

    if getattr(user, "role", None) == "employee":
        return True, ""

    return False, COMPANY_ASSIGN_DENIED_MSG


# ─────────────────────────────────────────────────────────────────
# 1. LIST – variants without a barcode (pending list)
# ─────────────────────────────────────────────────────────────────
class PendingBarcodesListView(APIView):
    """
    GET /api/pos/barcodes/pending/
    Query params: page, page_size (max 100), search
    """

    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/PendingBarcodes"
    authentication_classes = [JWTAuthentication, SessionAuthentication]

    def get(self, request):
        branch = request.user.get_effective_branch()
        if not branch:
            return Response(
                {"success": False, "message": "No branch linked to this user"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        variants = (
            itemvariants.objects.filter(item__branch=branch)
            .filter(Q(barcode__isnull=True) | Q(barcode=""))
            .select_related("item", "item__unit")
            .order_by("item__itemName", "id")
        )

        search = request.GET.get("search", "").strip()
        if search:
            variants = variants.filter(
                Q(item__itemName__icontains=search) |
                Q(size__icontains=search) |
                Q(color__icontains=search)
            )

        try:
            page_size = max(1, min(int(request.GET.get("page_size", 15)), 100))
        except (ValueError, TypeError):
            page_size = 15
        page_number = request.GET.get("page", 1)

        paginator = Paginator(variants, page_size)

        try:
            page_obj = paginator.page(page_number)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)

        data = [
            {
                "variant_id":      v.id,
                "item_id":         v.item.id,
                "item_name":       v.item.itemName,
                "entry_type":      v.item.entry_type or "manual",
                "hsn_code":        v.item.hsnCode or "",
                "size":            v.size or "",
                "color":           v.color or "",
                "mrp":             float(v.mrp or 0),
                "sales_price":     float(v.salesPrice or 0),
                "purchase_price":  float(v.purchasePrice or 0),
                "current_stock":   v.current_stock or v.opStock or 0,
                "op_stock":        v.opStock or 0,
                "barcode":         v.barcode or "",
                "unit":            v.item.unit.name if v.item.unit else "",
            }
            for v in page_obj
        ]

        return Response(
            {
                "success": True,
                "pending_variants": data,
                "count": paginator.count,
                "total_pages": paginator.num_pages,
                "current_page": page_obj.number,
                "page_size": page_size,
                "has_next": page_obj.has_next(),
                "has_previous": page_obj.has_previous(),
            },
            status=status.HTTP_200_OK,
        )


# ─────────────────────────────────────────────────────────────────
# 2. GENERATE – single variant (pending -> assign barcode)
# ─────────────────────────────────────────────────────────────────
class GenerateSingleBarcodeView(APIView):
    """
    POST /api/pos/barcodes/generate/<variant_id>/
    Body (optional): { "barcode": "MANUAL123" }

    Sirf un variants ke liye jinke paas abhi barcode NAHI hai.
    Company + manual dono item types ke liye allowed (superadmin /
    permitted employee), kyunki permission class yahi check karti hai.
    """

    permission_classes = [IsSuperAdminOrBranchOrBarcodeCapableEmployee]
    page_key = "/PendingBarcodes"
    authentication_classes = [JWTAuthentication, SessionAuthentication]

    def post(self, request, variant_id):
        branch = request.user.get_effective_branch()
        if not branch:
            return Response(
                {"success": False, "message": "No branch linked to this user"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            variant = itemvariants.objects.select_related("item").get(
                id=variant_id, item__branch=branch
            )
        except itemvariants.DoesNotExist:
            return Response(
                {"success": False, "message": "Variant not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # ✅ NEW: already barcode wale variant ko overwrite hone se roko
        if variant.barcode:
            return Response(
                {
                    "success": False,
                    "message": (
                        "This variant already has a barcode. "
                        "Use the Generated tab to edit it."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ✅ NEW: company item par branch/franchise user barcode assign nahi kar sakta
        allowed, msg = _can_assign_barcode(request.user, variant.item)
        if not allowed:
            return Response(
                {"success": False, "message": msg},
                status=status.HTTP_403_FORBIDDEN,
            )

        manual_barcode = (request.data.get("barcode") or "").strip()

        if manual_barcode:
            if not manual_barcode.isalnum():
                return Response(
                    {"success": False, "message": "Barcode must be alphanumeric only"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if (
                itemvariants.objects.filter(barcode=manual_barcode)
                .exclude(id=variant_id)
                .exists()
            ):
                return Response(
                    {"success": False, "message": "This barcode is already in use"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            barcode = manual_barcode
        else:
            try:
                barcode = generate_unique_barcode()
            except RuntimeError as e:
                return Response(
                    {"success": False, "message": str(e)},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        variant.barcode = barcode
        variant.save(update_fields=["barcode"])

        return Response(
            {
                "success":    True,
                "variant_id": variant.id,
                "item_name":  variant.item.itemName,
                "barcode":    barcode,
                "message":    "Barcode generated successfully",
            },
            status=status.HTTP_200_OK,
        )


# ─────────────────────────────────────────────────────────────────
# 3. BULK GENERATE
# ─────────────────────────────────────────────────────────────────
class BulkGenerateBarcodeView(APIView):
    """
    POST /api/pos/barcodes/bulk-generate/
    Body: { "variant_ids": [1, 2, 3] }
    Jinke paas barcode pehle se hai unhe skip karta hai (no overwrite).
    """

    # ✅ CHANGED: single-generate jaisi hi permission (barcode capable)
    permission_classes = [IsSuperAdminOrBranchOrBarcodeCapableEmployee]
    page_key = "/PendingBarcodes"
    authentication_classes = [JWTAuthentication, SessionAuthentication]

    def post(self, request):
        branch = request.user.get_effective_branch()
        if not branch:
            return Response(
                {"success": False, "message": "No branch linked to this user"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        variant_ids = request.data.get("variant_ids", [])
        if not variant_ids:
            return Response(
                {"success": False, "message": "variant_ids list is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        results = []
        errors = []

        for vid in variant_ids:
            try:
                variant = itemvariants.objects.select_related("item").get(
                    id=vid, item__branch=branch
                )
            except itemvariants.DoesNotExist:
                errors.append({"variant_id": vid, "message": "Not found"})
                continue

            if variant.barcode:
                results.append({
                    "variant_id":          variant.id,
                    "item_name":           variant.item.itemName,
                    "barcode":             variant.barcode,
                    "size":                variant.size or "",
                    "color":               variant.color or "",
                    "mrp":                 float(variant.mrp or 0),
                    "sales_price":         float(variant.salesPrice or 0),
                    "current_stock":       variant.current_stock or 0,
                    "success":             True,
                    "already_had_barcode": True,
                })
                continue

            # ✅ NEW: company item par branch/franchise user barcode generate nahi kar sakta
            allowed, msg = _can_assign_barcode(request.user, variant.item)
            if not allowed:
                errors.append({"variant_id": vid, "message": msg})
                continue

            try:
                barcode = generate_unique_barcode()
            except RuntimeError as e:
                errors.append({"variant_id": vid, "message": str(e)})
                continue

            variant.barcode = barcode
            variant.save(update_fields=["barcode"])

            results.append({
                "variant_id":    variant.id,
                "item_name":     variant.item.itemName,
                "barcode":       barcode,
                "size":          variant.size or "",
                "color":         variant.color or "",
                "mrp":           float(variant.mrp or 0),
                "sales_price":   float(variant.salesPrice or 0),
                "current_stock": variant.current_stock or 0,
                "success":       True,
            })

        return Response(
            {
                "success":         True,
                "results":         results,
                "errors":          errors,
                "generated_count": len([r for r in results if not r.get("already_had_barcode")]),
                "total_processed": len(results) + len(errors),
            },
            status=status.HTTP_200_OK,
        )


# ─────────────────────────────────────────────────────────────────
# 4. UPDATE STOCK
# ─────────────────────────────────────────────────────────────────
class UpdateVariantStockView(APIView):
    """
    PUT /api/pos/barcodes/update-stock/<variant_id>/
    Body: { "stock": 10 }
    """

    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/PendingBarcodes"
    authentication_classes = [JWTAuthentication, SessionAuthentication]

    def put(self, request, variant_id):
        branch = request.user.get_effective_branch()
        if not branch:
            return Response(
                {"success": False, "message": "No branch linked to this user"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            variant = itemvariants.objects.get(id=variant_id, item__branch=branch)
        except itemvariants.DoesNotExist:
            return Response(
                {"success": False, "message": "Variant not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        stock_raw = request.data.get("stock")
        if stock_raw is None:
            return Response(
                {"success": False, "message": "stock field is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            stock_val = int(stock_raw)
            if stock_val < 0:
                raise ValueError
        except (ValueError, TypeError):
            return Response(
                {"success": False, "message": "stock must be a non-negative integer"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        fields_to_update = ["current_stock"]
        variant.current_stock = stock_val

        if not variant.opStock:
            variant.opStock = stock_val
            fields_to_update.append("opStock")

        variant.save(update_fields=fields_to_update)

        return Response(
            {
                "success":       True,
                "variant_id":    variant.id,
                "current_stock": variant.current_stock,
                "op_stock":      variant.opStock,
                "message":       "Stock updated successfully",
            },
            status=status.HTTP_200_OK,
        )


# ─────────────────────────────────────────────────────────────────
# 5. CHECK AVAILABILITY
# ─────────────────────────────────────────────────────────────────
class CheckBarcodeAvailabilityView(APIView):
    """
    GET /api/pos/barcodes/check/?barcode=XXXX&exclude_variant=<id>
    """

    permission_classes = [IsAuthenticated]
    authentication_classes = [JWTAuthentication, SessionAuthentication]

    def get(self, request):
        barcode = request.GET.get("barcode", "").strip()
        exclude_variant = request.GET.get("exclude_variant", None)

        if not barcode:
            return Response({"exists": False, "message": "No barcode provided"})

        qs = itemvariants.objects.filter(barcode=barcode)
        if exclude_variant:
            try:
                qs = qs.exclude(id=int(exclude_variant))
            except (ValueError, TypeError):
                pass

        exists = qs.exists()
        return Response({
            "exists":  exists,
            "barcode": barcode,
            "message": "Barcode already in use" if exists else "Barcode is available",
        })


# ─────────────────────────────────────────────────────────────────
# 6. LIST – variants with barcode (generated list)
# ─────────────────────────────────────────────────────────────────
class GeneratedBarcodesListView(APIView):
    """
    GET /api/pos/barcodes/generated/
    """

    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/PendingBarcodes"
    authentication_classes = [JWTAuthentication, SessionAuthentication]

    def get(self, request):
        branch = request.user.get_effective_branch()
        if not branch:
            return Response(
                {"success": False, "message": "No branch linked to this user"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        variants = (
            itemvariants.objects.filter(item__branch=branch)
            .exclude(barcode__isnull=True)
            .exclude(barcode="")
            .select_related("item", "item__unit")
            .order_by("item__itemName", "id")
        )

        search = request.GET.get("search", "").strip()
        if search:
            variants = variants.filter(
                Q(item__itemName__icontains=search) |
                Q(barcode__icontains=search) |
                Q(size__icontains=search) |
                Q(color__icontains=search)
            )

        try:
            page_size = max(1, min(int(request.GET.get("page_size", 15)), 100))
        except (ValueError, TypeError):
            page_size = 15
        page_number = request.GET.get("page", 1)

        paginator = Paginator(variants, page_size)

        try:
            page_obj = paginator.page(page_number)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)

        data = [
            {
                "variant_id":    v.id,
                "item_id":       v.item.id,
                "item_name":     v.item.itemName,
                "entry_type":    v.item.entry_type or "manual",
                # ✅ NEW: frontend ko edit-button decide karne ke liye
                "created_by_superadmin": bool(getattr(v.item, "created_by_superadmin", False)),
                "hsn_code":      v.item.hsnCode or "",
                "size":          v.size or "",
                "color":         v.color or "",
                "mrp":           float(v.mrp or 0),
                "sales_price":   float(v.salesPrice or 0),
                "purchase_price": float(v.purchasePrice or 0),
                "current_stock": v.current_stock or v.opStock or 0,
                "op_stock":      v.opStock or 0,
                "barcode":       v.barcode,
                "unit":          v.item.unit.name if v.item.unit else "",
            }
            for v in page_obj
        ]

        return Response(
            {
                "success": True,
                "generated_variants": data,
                "count": paginator.count,
                "total_pages": paginator.num_pages,
                "current_page": page_obj.number,
                "page_size": page_size,
                "has_next": page_obj.has_next(),
                "has_previous": page_obj.has_previous(),
            },
            status=status.HTTP_200_OK,
        )


# ─────────────────────────────────────────────────────────────────
# 7. UPDATE EXISTING BARCODE (single)
# ─────────────────────────────────────────────────────────────────
class UpdateExistingBarcodeView(APIView):
    """
    PUT /api/pos/barcodes/update/<variant_id>/
    Body: { "barcode": "NEW_BARCODE" }

    Rules:
    - Barcode khali hai  -> permitted user assign kar sakta hai (company + manual).
    - Same value         -> no-op.
    - Existing barcode ko DIFFERENT value se overwrite:
        * superadmin            -> allowed (company + manual)
        * baaki sab             -> sirf 'manual' item, jo superadmin-created na ho.
        * company item          -> sirf superadmin.
    """

    permission_classes = [IsSuperAdminOrBranchOrBarcodeCapableEmployee]
    page_key = "/PendingBarcodes"
    authentication_classes = [JWTAuthentication, SessionAuthentication]

    def put(self, request, variant_id):
        user = request.user

        branch = user.get_effective_branch()
        if not branch:
            return Response(
                {"success": False, "message": "No branch linked to this user"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            variant = itemvariants.objects.select_related("item").get(
                id=variant_id, item__branch=branch
            )
        except itemvariants.DoesNotExist:
            return Response(
                {"success": False, "message": "Variant not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        new_barcode = (request.data.get("barcode") or "").strip()

        if not new_barcode:
            return Response(
                {"success": False, "message": "barcode field is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not new_barcode.isalnum():
            return Response(
                {"success": False, "message": "Barcode must be alphanumeric only"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_barcode = variant.barcode
        item = variant.item

        # Same value -> no-op
        if old_barcode == new_barcode:
            return Response(
                {
                    "success": True,
                    "variant_id": variant.id,
                    "barcode": new_barcode,
                    "new_barcode": new_barcode,
                    "message": "Barcode unchanged (same value)",
                    "updated": False,
                },
                status=status.HTTP_200_OK,
            )

        # Overwrite  -> _can_overwrite_existing_barcode
        # Khali par assign -> _can_assign_barcode (company item = superadmin/employee)
        if old_barcode:
            allowed, msg = _can_overwrite_existing_barcode(user, item)
        else:
            allowed, msg = _can_assign_barcode(user, item)
        if not allowed:
            return Response(
                {"success": False, "message": msg},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Uniqueness (branch-wise)
        if itemvariants.objects.filter(
            barcode=new_barcode,
            item__branch=branch,
        ).exclude(id=variant_id).exists():
            return Response(
                {
                    "success": False,
                    "message": f"Barcode '{new_barcode}' already in use in this branch",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        variant.barcode = new_barcode
        variant.save(update_fields=["barcode"])

        return Response(
            {
                "success": True,
                "variant_id": variant.id,
                "item_name": item.itemName,
                "entry_type": item.entry_type,
                "old_barcode": old_barcode or None,
                "new_barcode": new_barcode,
                "updated": True,
                "message": "Barcode updated successfully",
            },
            status=status.HTTP_200_OK,
        )


# ─────────────────────────────────────────────────────────────────
# 8. BULK UPDATE BARCODES
# ─────────────────────────────────────────────────────────────────
class BulkUpdateBarcodesView(APIView):
    """
    POST /api/pos/barcodes/bulk-update/
    Body: { "updates": [ {"variant_id": 1, "barcode": "NEW001"}, ... ] }
    Rules single update jaise hi hain.
    """

    permission_classes = [IsSuperAdminOrBranchOrBarcodeCapableEmployee]
    page_key = "/PendingBarcodes"
    authentication_classes = [JWTAuthentication, SessionAuthentication]

    def post(self, request):
        user = request.user

        branch = user.get_effective_branch()
        if not branch:
            return Response(
                {"success": False, "message": "No branch linked to this user"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        updates = request.data.get("updates", [])
        if not updates:
            return Response(
                {"success": False, "message": "updates list is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        results = []
        errors = []

        for update in updates:
            variant_id = update.get("variant_id")
            new_barcode = (update.get("barcode") or "").strip()

            if not variant_id:
                errors.append({"variant_id": None, "message": "variant_id missing"})
                continue

            if not new_barcode:
                errors.append({"variant_id": variant_id, "message": "barcode missing"})
                continue

            if not new_barcode.isalnum():
                errors.append({
                    "variant_id": variant_id,
                    "message": "Barcode must be alphanumeric",
                })
                continue

            try:
                variant = itemvariants.objects.select_related("item").get(
                    id=variant_id, item__branch=branch
                )
            except itemvariants.DoesNotExist:
                errors.append({"variant_id": variant_id, "message": "Variant not found"})
                continue

            item = variant.item
            old_barcode = variant.barcode

            # Same value -> no-op
            if old_barcode == new_barcode:
                results.append({
                    "variant_id": variant_id,
                    "item_name": item.itemName,
                    "old_barcode": old_barcode or None,
                    "new_barcode": new_barcode,
                    "updated": False,
                    "success": True,
                })
                continue

            if old_barcode:
                allowed, msg = _can_overwrite_existing_barcode(user, item)
            else:
                allowed, msg = _can_assign_barcode(user, item)
            if not allowed:
                errors.append({"variant_id": variant_id, "message": msg})
                continue

            # Uniqueness
            if itemvariants.objects.filter(
                barcode=new_barcode,
                item__branch=branch,
            ).exclude(id=variant_id).exists():
                errors.append({
                    "variant_id": variant_id,
                    "message": f"Barcode '{new_barcode}' already in use",
                })
                continue

            variant.barcode = new_barcode
            variant.save(update_fields=["barcode"])

            results.append({
                "variant_id": variant_id,
                "item_name": item.itemName,
                "old_barcode": old_barcode or None,
                "new_barcode": new_barcode,
                "updated": True,
                "success": True,
            })

        return Response(
            {
                "success": True,
                "results": results,
                "errors": errors,
                "total_processed": len(results) + len(errors),
                "updated_count": len([r for r in results if r.get("updated")]),
            },
            status=status.HTTP_200_OK,
        )