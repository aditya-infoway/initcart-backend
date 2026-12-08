# pos/views/b2b_sales_views.py

from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework_simplejwt.authentication import JWTAuthentication
from django.db import transaction
from django.db.models import Sum, Q, Count
from rest_framework import status
from django.db.models import Exists, OuterRef, Prefetch
from pos.serializers.stock_transfer_serializers import variant_info_str

from pos.models.account import Account
from pos.models.b2b_sales import B2BSale, B2BSaleItem
from pos.models.branch import Branch
from pos.models.items import items as Items, itemvariants as ItemVariants
from pos.serializers.b2b_sales_serializers import (
    B2BSaleCreateSerializer,    
    B2BSaleDetailSerializer,
    B2BSaleListSerializer,
)
from pos.utils.pagination import StandardResultsSetPagination
from pos.models.settings import setting as SettingModel
from pos.utils.gst_calc import calculate_gst_split
from pos.utils.variant_mapping import get_or_create_dest_variant

# ✅ ADD: Permission imports
from ecommerce.permissions import IsSuperAdminOrBranchOrPagePermittedEmployee, IsSuperAdminOrPagePermittedEmployee

from pos.utils.invoice_payload import build_invoice_payload_safe


# ─────────────────────────────────────────────────────────────────────────────
# PERMISSION CLASSES (removing custom, using standard ones)
# ─────────────────────────────────────────────────────────────────────────────

# ════════════════════════════════════════════════════════════
# B2B SALE VIEWSET (Superadmin side)
# ════════════════════════════════════════════════════════════
class B2BSaleViewSet(ModelViewSet):
    """
    Superadmin creates B2B Sale from their branch to franchise branch.
    Stock DEDUCTION happens at creation time (source branch).
    """
    authentication_classes = [JWTAuthentication]
    
    # ✅ CHANGE: IsSuperAdminRole → IsSuperAdminOrPagePermittedEmployee
    permission_classes = [IsSuperAdminOrPagePermittedEmployee]
    page_key = "/b2bsales"  # ✅ ADD: Frontend route
    http_method_names = ['get', 'post', 'patch', 'delete']

    def get_queryset(self):
        qs = B2BSale.objects.select_related('from_branch', 'to_branch', 'created_by')

        if self.action == 'list':
            # list me items ki sirf count chahiye, poore items nahi
            qs = qs.annotate(item_count=Count('items'))
        else:
            qs = qs.prefetch_related('items')

        p = self.request.query_params

        if to_branch := p.get('to_branch'):
            qs = qs.filter(to_branch_id=to_branch)
        if st := p.get('status'):
            qs = qs.filter(status=st)
        if search := p.get('search'):
            qs = qs.filter(
                Q(sale_no__icontains=search) |
                Q(from_branch__branch_name__icontains=search) |
                Q(to_branch__branch_name__icontains=search)
            )
        if start_date := p.get('start_date'):
            qs = qs.filter(sale_date__gte=start_date)
        if end_date := p.get('end_date'):
            qs = qs.filter(sale_date__lte=end_date)

        return qs.order_by('-created_at', '-id')

    def get_serializer_class(self):
        if self.action == 'create':
            return B2BSaleCreateSerializer
        if self.action == 'list':
            return B2BSaleListSerializer
        return B2BSaleDetailSerializer

    def create(self, request, *args, **kwargs):
        serializer = B2BSaleCreateSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            sale = serializer.save()
            detail = B2BSaleDetailSerializer(sale)
            return Response({
                'success': True,
                'message': f'B2B Sale {sale.sale_no} created. Stock deducted from your branch.',
                'data': detail.data
            }, status=201)
        return Response({'success': False, 'errors': serializer.errors}, status=400)

    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(qs, request)
        if page is not None:
            serialized = B2BSaleListSerializer(page, many=True).data
            response = paginator.get_paginated_response(serialized)
            response.data['success'] = True
            return response
        return Response({'success': True, 'data': B2BSaleListSerializer(qs, many=True).data, 'count': qs.count()})


    def retrieve(self, request, *args, **kwargs):
        sale = self.get_object()

        data = B2BSaleDetailSerializer(sale).data
        data = dict(data)

        data["invoice"] = build_invoice_payload_safe(
            sale, request, "b2b_sale"
        )

        return Response({
            'success': True,
            'data': data
        })


    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        sale = self.get_object()
        if sale.status == 'completed':
            return Response({'success': False, 'message': 'Cannot cancel a fully verified sale.'}, status=400)
        if sale.status == 'cancelled':
            return Response({'success': False, 'message': 'Already cancelled.'}, status=400)

        with transaction.atomic():
            for item in sale.items.filter(is_stock_updated=False):
                variant = item.from_variant
                variant.current_stock = (variant.current_stock or 0) + item.quantity
                variant.save(update_fields=['current_stock'])
            sale.status = 'cancelled'
            sale.save(update_fields=['status'])

        return Response({'success': True, 'message': 'B2B Sale cancelled. Unverified items ka stock revert ho gaya.'})


# ════════════════════════════════════════════════════════════
# FRANCHISE BRANCHES LIST (destination dropdown + details ke liye)
# ════════════════════════════════════════════════════════════
class FranchiseBranchListView(APIView):
    """
    Get all franchise branches for dropdown
    """
    authentication_classes = [JWTAuthentication]
    
    # ✅ CHANGE: IsSuperAdminRole → IsSuperAdminOrPagePermittedEmployee
    permission_classes = [IsSuperAdminOrPagePermittedEmployee]
    page_key = "/b2bsales"  # ✅ ADD: Frontend route

    def get(self, request):
        branches = Branch.objects.filter(
            ownership_type='franchise', status='active'
        ).order_by('branch_name')
        data = [{
            'id': b.id,
            'branch_name': b.branch_name,
            'city': b.city,
            'state': b.state,
            'phone': b.phone,
            'email': b.email,
            'address': b.address,
            'pincode': b.pincode,
            'owner_name': b.owner_name,
        } for b in branches]
        return Response({'success': True, 'data': data})


# ─────────────────────────────────────────────────────────────────────────────
# HELPER/Lookup APIS — No permission gate (only IsAuthenticated)
# ─────────────────────────────────────────────────────────────────────────────

class B2BSaleItemTaxAPIView(APIView):
    """
    GST preview for B2B sale item row
    """
    authentication_classes = [JWTAuthentication]
    
    # ✅ KEEP: IsAuthenticated (helper API, no page_key needed)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from_variant_id = request.data.get("from_variant_id")
        to_branch_id = request.data.get("to_branch_id")
        quantity = request.data.get("quantity", 1)

        if not from_variant_id or not to_branch_id:
            return Response({"error": "from_variant_id and to_branch_id are required"}, status=400)

        try:
            from_variant = ItemVariants.objects.select_related("item", "item__branch").get(id=from_variant_id)
        except ItemVariants.DoesNotExist:
            return Response({"error": "Variant not found"}, status=404)

        try:
            to_branch = Branch.objects.get(id=to_branch_id)
        except Branch.DoesNotExist:
            return Response({"error": "Destination branch not found"}, status=404)

        if to_branch.ownership_type != 'franchise':
            return Response({"error": "Selected branch is not a franchise branch"}, status=400)

        from_branch = from_variant.item.branch
        rate = from_variant.branchPrice or 0
        tax_percent = from_variant.item.taxSlab or "0"

        settings_obj = SettingModel.objects.filter(branch=from_branch).first()
        gst_toggle = getattr(settings_obj, "stock_transfer_gst_toggle", False)
        same_state = (from_branch.state or "") == (to_branch.state or "")

        result = calculate_gst_split(rate, quantity, tax_percent, gst_toggle, same_state)

        available_stock = from_variant.current_stock or 0
        if available_stock <= 0:
            available_stock = from_variant.opStock or 0

        return Response({
            "from_variant_id": from_variant.id,
            "item_name": from_variant.item.itemName,
            "rate": float(rate),
            "quantity": quantity,
            "tax_percent": float(str(tax_percent).replace("%", "") or 0),
            "gst_toggle": gst_toggle,
            "available_stock": available_stock,
            "basic_amount": float(result["basic_amount"]),
            "tax_amount": float(result["tax_amount"]),
            "cgst": float(result["cgst"]),
            "sgst": float(result["sgst"]),
            "igst": float(result["igst"]),
            "net_amount": float(result["net_amount"]),
        }, status=status.HTTP_200_OK)


# ─────────────────────────────────────────────────────────────────────────────
# FRANCHISE BRANCH VIEWS — Both Superadmin and Franchise Branch can access
# ─────────────────────────────────────────────────────────────────────────────

class IsFranchiseBranchRole(IsAuthenticated):
    """Sirf franchise-ownership wali branch (ya superadmin, admin-view ke liye) allow"""
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        user_role = request.user.role
        if user_role == 'superadmin':
            return True
        allowed_roles = ['branch', 'vendor', 'branch_both', 'branch_customer', 'branch_agent', 'branch_single']
        if not (user_role in allowed_roles or user_role.startswith('branch')):
            return False
        branch = Branch.objects.filter(user=request.user).first()
        return bool(branch and branch.ownership_type == 'franchise')


class PendingB2BSaleView(APIView):
    """
    Franchise branch ke liye pending B2B sales list
    """
    authentication_classes = [JWTAuthentication]
    
    # ✅ CHANGE: IsFranchiseBranchRole → IsSuperAdminOrBranchOrPagePermittedEmployee
    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/b2bsales"  # ✅ ADD: Frontend route

    def get(self, request):
        user = request.user
        
        # Superadmin can see all pending sales
        if user.role == 'superadmin':
            sales = B2BSale.objects.filter(
                status__in=['pending', 'completed'],
            ).distinct().prefetch_related('items')
        else:
            branch = user.get_effective_branch()
            if not branch:
                return Response({'success': False, 'message': 'No branch assigned.'}, status=400)
            
            # ✅ Check if franchise branch
            if branch.ownership_type != 'franchise':
                return Response({
                    'success': False,
                    'message': 'Only franchise branches can access this view.'
                }, status=400)
            
            sales = B2BSale.objects.filter(
                to_branch=branch,
                status__in=['pending', 'completed'],
            ).distinct().prefetch_related('items')

        data = []
        for s in sales:
            all_items = s.items.all()
            pending_count = all_items.filter(is_stock_updated=False).count()
            all_verified = pending_count == 0
            data.append({
                'id': s.id,
                'sale_no': s.sale_no,
                'from_branch_name': s.from_branch.branch_name,
                'to_branch_name': s.to_branch.branch_name,
                'sale_date': str(s.sale_date),
                'item_count': all_items.count(),
                'status': s.status,
                'verification_status': 'verified' if all_verified else 'pending',
                'pending_count': pending_count,
                'total_quantity': all_items.aggregate(total=Sum('quantity'))['total'] or 0,
            })

        paginator = StandardResultsSetPagination()
        paginated = paginator.paginate_queryset(data, request)
        return paginator.get_paginated_response({'success': True, 'data': paginated})


class B2BSaleItemDetailView(APIView):
    """
    Franchise branch verify page — sale item details
    """
    authentication_classes = [JWTAuthentication]
    
    # ✅ CHANGE: IsFranchiseBranchRole → IsSuperAdminOrBranchOrPagePermittedEmployee
    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/b2bsales"  # ✅ ADD: Frontend route

    def get(self, request, sale_id):
        user = request.user
        
        # Superadmin can view any sale
        if user.role == 'superadmin':
            try:
                sale = B2BSale.objects.get(id=sale_id)
            except B2BSale.DoesNotExist:
                return Response({'success': False, 'message': 'Sale not found'}, status=404)
        else:
            branch = user.get_effective_branch()
            if not branch:
                return Response({'success': False, 'message': 'No branch assigned.'}, status=400)
            
            if branch.ownership_type != 'franchise':
                return Response({
                    'success': False,
                    'message': 'Only franchise branches can access this view.'
                }, status=400)
            
            try:
                sale = B2BSale.objects.get(id=sale_id, to_branch=branch)
            except B2BSale.DoesNotExist:
                return Response({'success': False, 'message': 'Sale not found'}, status=404)

        data = []
        for item in sale.items.all():
            fv = item.from_variant
            data.append({
                'id': item.id,
                'from_item_name': item.from_item_name,
                'from_variant_info': item.from_variant_info or "",
                'from_barcode': fv.barcode if fv else item.from_barcode,
                'from_size': fv.size if fv else "",
                'from_color': fv.color if fv else "",
                'quantity': item.quantity,
                'rate': item.rate,
                'is_stock_updated': item.is_stock_updated,
                'status': 'Verified' if item.is_stock_updated else 'Pending',
                'hsnCode': getattr(item.from_item, 'hsnCode', "") if item.from_item else "",
                'taxSlab': item.tax_percent or "0",
                'purchase_price': float(fv.purchasePrice) if fv else 0,
                'branch_price': float(item.rate or 0),
                'sales_price': float(fv.salesPrice) if fv else 0,
                'mrp': float(fv.mrp) if fv else 0,
                'tax_percent': item.tax_percent or "0",
                'basic_amount': float(item.basic_amount or 0),
                'tax_amount': float(item.tax_amount or 0),
                'cgst': float(item.cgst or 0),
                'sgst': float(item.sgst or 0),
                'igst': float(item.igst or 0),
                'net_amount': float(item.net_amount or 0),
            })

        return Response({
            'success': True,
            'sale_no': sale.sale_no,
            'sale_date': sale.sale_date,
            'from_branch': {
                'name': sale.from_branch.branch_name,
                'phone': sale.from_branch.phone,
                'email': sale.from_branch.email,
                'address': sale.from_branch.address,
                'city': sale.from_branch.city,
                'state': sale.from_branch.state,
            },
            'to_branch': {
                'name': sale.to_branch.branch_name,
                'phone': sale.to_branch.phone,
                'email': sale.to_branch.email,
                'address': sale.to_branch.address,
            },
            'status': sale.status,
            'note': sale.note,
            'items': data,
        })


class VerifyB2BSaleItemView(APIView):
    """
    Verify single B2B sale item — ADD stock to destination branch
    """
    authentication_classes = [JWTAuthentication]
    
    # ✅ CHANGE: IsFranchiseBranchRole → IsSuperAdminOrBranchOrPagePermittedEmployee
    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/b2bsales"  # ✅ ADD: Frontend route

    def post(self, request, sale_id, item_id):
        user = request.user
        
        # Superadmin can verify any sale
        if user.role == 'superadmin':
            try:
                sale = B2BSale.objects.get(id=sale_id)
                branch = sale.to_branch
            except B2BSale.DoesNotExist:
                return Response({'success': False, 'message': 'Sale not found'}, status=404)
        else:
            branch = user.get_effective_branch()
            if not branch:
                return Response({'success': False, 'message': 'No branch assigned.'}, status=400)
            
            if branch.ownership_type != 'franchise':
                return Response({
                    'success': False,
                    'message': 'Only franchise branches can verify stock.'
                }, status=400)
            
            try:
                sale = B2BSale.objects.get(id=sale_id, to_branch=branch)
            except B2BSale.DoesNotExist:
                return Response({'success': False, 'message': 'Sale not found'}, status=404)

        if not Account.objects.filter(branch=branch, group='Sundry Creditor(Main)').exists():
            return Response({
                'success': False,
                'error_code': 'NO_SUNDRY_CREDITOR_ACCOUNT',
                'message': 'Please create a Sundry Creditor(Main) account before verifying stock.'
            }, status=400)

        if sale.status == 'cancelled':
            return Response({'success': False, 'message': 'Sale has been cancelled.'}, status=400)

        try:
            item = B2BSaleItem.objects.get(id=item_id, sale=sale)
        except B2BSaleItem.DoesNotExist:
            return Response({'success': False, 'message': 'Sale item not found'}, status=404)

        if item.is_stock_updated:
            return Response({'success': False, 'message': 'Stock already verified'}, status=400)

        website_display = request.data.get('website_display', False)
        with transaction.atomic():
            from_variant = item.from_variant

            # ✅ price_override=item.rate — destination purchase price ab is
            # B2B sale me ACTUALLY use hui price (Excel import ki custom
            # Franchise Price ho sakti hai) se set hoti hai, na ki
            # from_variant ka AAJ ka live branchPrice.
            dest_variant, _created = get_or_create_dest_variant(
                from_variant, branch, sync_fields=True, price_override=item.rate,
                source="B2B Sale", reference=sale.sale_no,
            )
            dest_item = dest_variant.item

            if website_display:
                Items.objects.filter(id=dest_item.id).update(website_display=True, website_status='pending')

            dest_variant.current_stock = (dest_variant.current_stock or 0) + item.quantity
            dest_variant.purchasePrice = item.rate
            dest_variant.save(update_fields=['current_stock', 'purchasePrice'])

            item.is_stock_updated = True
            item.website_display_on_verify = website_display
            item.to_variant = dest_variant
            item.save(update_fields=['is_stock_updated', 'website_display_on_verify', 'to_variant'])

            if not sale.items.filter(is_stock_updated=False).exists():
                sale.status = 'completed'
                sale.save(update_fields=['status'])

                from pos.utils.b2b_purchase_entry import create_purchase_entry_from_b2b_sale
                create_purchase_entry_from_b2b_sale(sale)
                
        return Response({
            'success': True,
            'message': f'Verified: {item.quantity} x {item.from_item_name}. Stock added to your branch.',
            'data': {'new_stock': dest_variant.current_stock, 'barcode': from_variant.barcode}
        })

    def _create_full_item(self, source_item, branch):
        dest_item = Items.objects.create(
            entry_type=source_item.entry_type,
            itemName=source_item.itemName,
            branch=branch,
            brand=source_item.brand,
            c_brand=source_item.c_brand,
            category=source_item.category,
            c_category=source_item.c_category,
            subCategory=source_item.subCategory,
            c_subCategory=source_item.c_subCategory,
            subSubCategory=source_item.subSubCategory,
            c_subSubCategory=source_item.c_subSubCategory,
            group=source_item.group,
            unit=source_item.unit,
            created_by_superadmin=True,
            hsnCode=source_item.hsnCode,
            taxSlab=source_item.taxSlab,
            website_display=False,
            website_status='pending',
            short_description=source_item.short_description,
            full_description=source_item.full_description,
            keywords=source_item.keywords,
            main_image=source_item.main_image,
            thumbnail_image=source_item.thumbnail_image,
            gallery=source_item.gallery,
            product_condition=source_item.product_condition,
            return_policy=source_item.return_policy,
            estimated_delivery_time=source_item.estimated_delivery_time,
            free_shipping=source_item.free_shipping,
            warranty_available=source_item.warranty_available,
            warranty_period=source_item.warranty_period,
            warranty_type=source_item.warranty_type,
            warranty_description=source_item.warranty_description,
            description_features=source_item.description_features,
            specifications=source_item.specifications,
        )
        for variant in source_item.variants.all():
            branch_price = variant.branchPrice or variant.salesPrice or 0
            ItemVariants.objects.create(
                item=dest_item,
                purchasePrice=branch_price,
                salesPrice=variant.salesPrice,
                mrp=variant.mrp,
                barcode=variant.barcode,
                opStock=0,
                current_stock=0,
                size=variant.size,
                color=variant.color,
                srno=variant.srno,
                warrantydate=variant.warrantydate,
                variant_image=variant.variant_image,
                branchPrice=branch_price,
            )
        return dest_item


class VerifyAllB2BSaleItemsView(APIView):
    """
    Verify all pending B2B sale items at once
    """
    authentication_classes = [JWTAuthentication]
    
    # ✅ CHANGE: IsFranchiseBranchRole → IsSuperAdminOrBranchOrPagePermittedEmployee
    permission_classes = [IsSuperAdminOrBranchOrPagePermittedEmployee]
    page_key = "/b2bsales"  # ✅ ADD: Frontend route

    def post(self, request, sale_id):
        user = request.user
        
        # Superadmin can verify any sale
        if user.role == 'superadmin':
            try:
                sale = B2BSale.objects.get(id=sale_id)
                branch = sale.to_branch
            except B2BSale.DoesNotExist:
                return Response({'success': False, 'message': 'Sale not found'}, status=404)
        else:
            branch = user.get_effective_branch()
            if not branch:
                return Response({'success': False, 'message': 'No branch assigned.'}, status=400)
            
            if branch.ownership_type != 'franchise':
                return Response({
                    'success': False,
                    'message': 'Only franchise branches can verify stock.'
                }, status=400)
            
            try:
                sale = B2BSale.objects.get(id=sale_id, to_branch=branch)
            except B2BSale.DoesNotExist:
                return Response({'success': False, 'message': 'Sale not found'}, status=404)

        if not Account.objects.filter(branch=branch, group='Sundry Creditor(Main)').exists():
            return Response({
                'success': False,
                'error_code': 'NO_SUNDRY_CREDITOR_ACCOUNT',
                'message': 'Please create a Sundry Creditor(Main) account before verifying stock.'
            }, status=400)

        if sale.status == 'cancelled':
            return Response({'success': False, 'message': 'Sale has been cancelled.'}, status=400)

        pending_items = sale.items.filter(is_stock_updated=False)
        if not pending_items.exists():
            return Response({'success': False, 'message': 'No pending items'}, status=400)

        website_display = request.data.get('website_display', False)
        verified_count = 0

        with transaction.atomic():
            for item in pending_items:
                from_variant = item.from_variant

                # ✅ Same fix as single-item verify — us B2BSaleItem ki
                # actual rate use karo, source ka live branchPrice nahi.
                dest_variant, _created = get_or_create_dest_variant(
                    from_variant, branch, sync_fields=True, price_override=item.rate,
                    source="B2B Sale", reference=sale.sale_no,
                )

                if website_display:
                    Items.objects.filter(id=dest_variant.item.id).update(
                        website_display=True, website_status='pending'
                    )

                dest_variant.current_stock = (dest_variant.current_stock or 0) + item.quantity
                dest_variant.purchasePrice = item.rate
                dest_variant.save(update_fields=['current_stock', 'purchasePrice'])

                item.is_stock_updated = True
                item.website_display_on_verify = website_display
                item.to_variant = dest_variant
                item.save(update_fields=['is_stock_updated', 'website_display_on_verify', 'to_variant'])
                verified_count += 1

            if not sale.items.filter(is_stock_updated=False).exists():
                sale.status = 'completed'
                sale.save(update_fields=['status'])

                from pos.utils.b2b_purchase_entry import create_purchase_entry_from_b2b_sale
                create_purchase_entry_from_b2b_sale(sale)

        return Response({'success': True, 'message': f'{verified_count} item(s) verified successfully.'})


# ════════════════════════════════════════════════════════════
# NEXT SALE NO PREVIEW (form open hote hi dikhane ke liye)
# ════════════════════════════════════════════════════════════
class B2BSaleNextNumberView(APIView):
    """
    Get next B2B sale number preview
    """
    authentication_classes = [JWTAuthentication]
    
    # ✅ CHANGE: IsSuperAdminRole → IsSuperAdminOrPagePermittedEmployee
    permission_classes = [IsSuperAdminOrPagePermittedEmployee]
    page_key = "/b2bsales"  # ✅ ADD: Frontend route

    def get(self, request):
        next_no = B2BSale.get_next_sale_no()
        return Response({'success': True, 'sale_no': next_no})

class B2BMyBranchItemsView(APIView):
    """
    Superadmin ke branch ke in-stock items, 50-50 ke batch me (keyset pagination).
    Params: query (search), barcode (exact), after_id (cursor), limit
    """
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsSuperAdminOrPagePermittedEmployee]
    page_key = "/b2bsales"

    DEFAULT_LIMIT = 50
    MAX_LIMIT = 50

    def get(self, request):
        branch = request.user.get_effective_branch()
        if not branch:
            return Response({'success': False, 'message': 'No branch assigned.'}, status=400)

        p = request.query_params
        try:
            limit = min(int(p.get('limit', self.DEFAULT_LIMIT)), self.MAX_LIMIT)
        except ValueError:
            limit = self.DEFAULT_LIMIT
        after_id = p.get('after_id')
        search = (p.get('query') or '').strip()
        barcode = (p.get('barcode') or '').strip()

        stock_q = Q(current_stock__gt=0) | Q(opStock__gt=0)

        qs = Items.objects.filter(branch=branch).select_related('unit').filter(
            Exists(ItemVariants.objects.filter(item=OuterRef('pk')).filter(stock_q))
        )

        if barcode:
            qs = qs.filter(Exists(
                ItemVariants.objects.filter(item=OuterRef('pk'), barcode__iexact=barcode)
            ))
        elif search:
            qs = qs.filter(
                Q(itemName__icontains=search) |
                Q(hsnCode__icontains=search) |
                Exists(ItemVariants.objects.filter(
                    item=OuterRef('pk'), barcode__icontains=search
                ))
            )

        if after_id and after_id.isdigit():
            qs = qs.filter(id__gt=int(after_id))

        qs = qs.order_by('id').prefetch_related(
            Prefetch(
                'variants',
                queryset=ItemVariants.objects.filter(stock_q).order_by('id'),
                to_attr='stock_variants',
            )
        )

        rows = list(qs[:limit + 1])          # 1 extra row = has_more check, COUNT query nahi
        has_more = len(rows) > limit
        rows = rows[:limit]

        data = []
        for it in rows:
            unit = getattr(it, 'unit', None)
            variants = []
            for v in it.stock_variants:
                stock = v.current_stock or 0
                if stock <= 0:
                    stock = v.opStock or 0
                variants.append({
                    'variant_id': v.id,
                    'display': variant_info_str(v),
                    'size': getattr(v, 'size', '') or '',
                    'color': getattr(v, 'color', '') or '',
                    'barcode': v.barcode or '',
                    'taxSlab': it.taxSlab or '0',
                    'current_stock': float(stock),
                    'branch_price': float(v.branchPrice or 0),
                })
            data.append({
                'item_id': it.id,
                'item_name': it.itemName,
                'hsnCode': it.hsnCode or '',
                'taxSlab': it.taxSlab or '0',
                'unit': (getattr(unit, 'symbol', None) or getattr(unit, 'name', None) or 'pc'),
                'unit_name': getattr(unit, 'name', '') or '',
                'variants': variants,
            })

        return Response({
            'success': True,
            'data': data,
            'has_more': has_more,
            'next_cursor': rows[-1].id if rows and has_more else None,
        })    