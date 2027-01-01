from ._shared import *

from .payments import (
    allocate_receipt_to_pending_bills_or_advance, cleanup_payment_records,
    find_and_remove_payments_for_sale, sync_sales_billwise_allocation,
    get_next_receipt_number, get_next_temp_receipt_number,
    get_route_invoice_prefix, generate_next_sequential_invoice_no,
)
from .sales import (
    rollback_sale_advance_adjustments, get_or_create_walkin_customer_ledger,
    get_or_create_connection_charge_product, get_or_create_connection_charge_ledger,
    post_sale_voucher,
)

class DeliveryNoteViewSet(viewsets.ModelViewSet):
    """
    Handles Morning Van Stock Allocations (Loading Notes).
    Transfers stock from Godown Stock (RouteVehicleDriverId=1) to the Van Allocation.
    """
    serializer_class = DeliveryNoteSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_permissions(self):
        if getattr(self, 'action', None) in ['delivery_note_pdf', 'pdf']:
            return [AllowAny()]
        return super().get_permissions()

    def get_queryset(self):
        user = self.request.user
        company_id = getattr(user, 'CompanyId', 1) or 1
        qs = DeliveryNote.objects.filter(CompanyId=company_id)
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        if user_godown_id and user_role not in ('Administrator', 'Manager'):
            qs = qs.filter(Q(GodownId=user_godown_id) | Q(CreatedById=getattr(user, 'UserId', None)))
        return qs.prefetch_related(
            'lines__Product', 'lines__Unit', 'RouteVehicleDriver__Route',
            'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver'
        )

    @action(detail=False, methods=['get'], url_path='godown-stock')
    def godown_stock(self, request):
        """Returns live stock available in a Godown separating filled and empty stock. Supports ?godown_id=X or ?rvd_id=X."""
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        qp = getattr(request, 'query_params', getattr(request, 'GET', {}))
        godown_id = qp.get('godown_id') or qp.get('GodownId')
        rvd_id = qp.get('rvd_id') or qp.get('RouteVehicleDriverId')

        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        if not godown_id and not rvd_id and user_godown_id and user_role not in ('Administrator', 'Manager'):
            godown_id = user_godown_id

        target_rvd = 1
        if rvd_id:
            try:
                target_rvd = int(rvd_id)
            except (ValueError, TypeError):
                target_rvd = 1
        elif godown_id:
            from core.models import Godown
            g = Godown.objects.filter(GodownId=godown_id, CompanyId=company_id).first()
            if g and g.RouteVehicleDriver_id:
                target_rvd = g.RouteVehicleDriver_id

        products = Product.objects.filter(CompanyId=company_id, IsActive=True).exclude(
            Q(Category__CategoryName__iexact='SERVICES') |
            Q(Category__CategoryName__iexact='SERVICE') |
            Q(ProductCode__istartswith='SRV-') |
            Q(ProductName__icontains='Fitting') |
            Q(ProductName__icontains='Installation')
        )
        stock_list = []
        for p in products:
            g_movs = StockMovement.objects.filter(
                CompanyId=company_id,
                Product=p,
                RouteVehicleDriverId=target_rvd
            )
            # 1. Filled Cylinders / Stock in Godown
            f_in = g_movs.filter(
                Q(TransactionType__in=['PURCHASE', 'GODOWN_RETURN_FULL', 'RECEIPT_NOTE_RETURN', 'OPENING_STOCK', 'ADJUSTMENT_IN', 'GODOWN_TRANSFER_IN', 'VAN_UNLOAD_FULL']) |
                Q(TransactionType='DELIVERY_NOTE', InQty__gt=0)
            ).aggregate(tot_in=Sum('InQty'))['tot_in'] or Decimal('0.00')
            f_out = g_movs.filter(
                Q(TransactionType__in=['PURCHASE_RETURN', 'ADJUSTMENT_OUT', 'DIRECT_SALE', 'VAN_SALE', 'SALE', 'GODOWN_TRANSFER_OUT']) |
                Q(TransactionType='DELIVERY_NOTE', OutQty__gt=0)
            ).aggregate(tot_out=Sum('OutQty'))['tot_out'] or Decimal('0.00')
            filled_available = max(Decimal('0.00'), f_in - f_out)

            # 2. Empty Cylinders in Godown (Returned from vans / shifts)
            e_in = g_movs.filter(
                Q(TransactionType__in=['GODOWN_RETURN_EMPTY', 'VAN_UNLOAD_EMPTY', 'RECEIPT_NOTE_EMPTY_RETURN', 'VAN_EMPTY_RETURN', 'OPENING_EMPTY', 'ADJUSTMENT_EMPTY_IN', 'GODOWN_TRANSFER_EMPTY_IN']) |
                Q(TransactionType='DELIVERY_NOTE_EMPTY', InQty__gt=0)
            ).aggregate(tot_in=Sum('InQty'))['tot_in'] or Decimal('0.00')
            e_out = g_movs.filter(
                Q(TransactionType__in=['PURCHASE_EMPTY_RETURN', 'FACTORY_EMPTY_RETURN', 'ADJUSTMENT_EMPTY_OUT', 'GODOWN_TRANSFER_EMPTY_OUT', 'SUPPLIER_EMPTY_DISPATCH']) |
                Q(TransactionType='DELIVERY_NOTE_EMPTY', OutQty__gt=0)
            ).aggregate(tot_out=Sum('OutQty'))['tot_out'] or Decimal('0.00')
            empty_available = max(Decimal('0.00'), e_in - e_out)

            stock_list.append({
                'ProductId': p.ProductId,
                'ProductName': p.ProductName,
                'AppProductName': p.AppProductName or p.ProductName,
                'ProductCode': p.ProductCode,
                'UnitId': p.Unit_id,
                'UnitName': 'Cyls',
                'PurchasePrice': p.PurchasePrice,
                'AvailableGodownQty': float(filled_available),
                'EmptyGodownQty': float(empty_available),
                'TotalGodownQty': float(filled_available + empty_available),
            })
        return Response(stock_list)

    @action(detail=True, methods=['get'], url_path='pdf', permission_classes=[AllowAny], authentication_classes=[])
    def delivery_note_pdf(self, request, pk=None):
        u = getattr(request, 'user', None)
        company_id = getattr(u, 'CompanyId', 1) if u and getattr(u, 'is_authenticated', False) else 1
        dn = DeliveryNote.objects.filter(DeliveryNoteId=pk).select_related(
            'RouteVehicleDriver__Route', 'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver'
        ).prefetch_related('lines__Product', 'lines__Unit').first()

        if not dn:
            return Response({'detail': f'Delivery note #{pk} not found.'}, status=status.HTTP_404_NOT_FOUND)

        from core.invoice_generator import generate_delivery_note_pdf
        pdf_bytes = generate_delivery_note_pdf(dn, company_id=company_id)
        filename = f"Delivery_Note_{dn.DeliveryNoteNo}.pdf"
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
        return response

    @action(detail=False, methods=['post'], url_path='add-godown-stock')
    def add_godown_stock(self, request):
        """
        Allows adding initial opening stock or stock adjustment directly to Central Godown (RouteVehicleDriverId=1).
        Accepts:
        - product_id (int)
        - filled_quantity (int/float)
        - empty_quantity (int/float, for cylinders)
        - date (optional YYYY-MM-DD, defaults to today)
        - remarks (optional string, defaults to 'Initial Godown Opening Stock')
        """
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        data = request.data
        product_id = data.get('product_id') or data.get('ProductId')
        filled_qty = Decimal(str(data.get('filled_quantity') or data.get('FilledQuantity') or 0))
        empty_qty = Decimal(str(data.get('empty_quantity') or data.get('EmptyQuantity') or 0))
        stock_date = data.get('date') or date.today()
        remarks = data.get('remarks') or 'Initial Godown Opening Stock'
        godown_id = data.get('godown_id') or data.get('GodownId')
        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        if not godown_id and user_godown_id and user_role not in ('Administrator', 'Manager'):
            godown_id = user_godown_id

        target_rvd = 1
        if godown_id:
            from core.models import Godown
            g = Godown.objects.filter(GodownId=godown_id, CompanyId=company_id).first()
            if g and g.RouteVehicleDriver_id:
                target_rvd = g.RouteVehicleDriver_id

        if not product_id:
            return Response({'detail': 'Product is required.'}, status=status.HTTP_400_BAD_REQUEST)

        product = Product.objects.filter(ProductId=product_id, CompanyId=company_id).first()
        if not product:
            return Response({'detail': 'Product not found.'}, status=status.HTTP_404_NOT_FOUND)

        if filled_qty <= 0 and empty_qty <= 0:
            return Response({'detail': 'Please provide at least a filled or empty stock quantity greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            cost_rate = product.PurchasePrice or Decimal('0.00')
            unit_id = product.Unit_id or 1

            if filled_qty > 0:
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product=product,
                    Unit_id=unit_id,
                    RouteVehicleDriverId=target_rvd,
                    TransactionType='OPENING_STOCK',
                    ReferenceId=product.ProductId,
                    TransactionNo=f"OPN-{product.ProductId}",
                    TransactionDate=stock_date,
                    InQty=filled_qty,
                    OutQty=Decimal('0.00'),
                    InCostRate=cost_rate,
                    InCostAmount=filled_qty * cost_rate,
                    Narration=remarks
                )

            if empty_qty > 0:
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product=product,
                    Unit_id=unit_id,
                    RouteVehicleDriverId=target_rvd,
                    TransactionType='OPENING_EMPTY',
                    ReferenceId=product.ProductId,
                    TransactionNo=f"OPN-EMP-{product.ProductId}",
                    TransactionDate=stock_date,
                    InQty=empty_qty,
                    OutQty=Decimal('0.00'),
                    InCostRate=Decimal('0.00'),
                    InCostAmount=Decimal('0.00'),
                    Narration=f"{remarks} (Empty Cylinders)"
                )

        return Response({
            'success': True,
            'message': f'Successfully added godown inventory for {product.ProductName}: {filled_qty} filled, {empty_qty} empties.'
        })

    @action(detail=False, methods=['get'], url_path='van-stock')
    def van_stock(self, request):
        """Returns live stock available inside a specific van (RouteVehicleDriverId)"""
        qp = getattr(request, 'query_params', getattr(request, 'GET', {}))
        allocation_id = qp.get('allocation_id') or qp.get('rvd_id') or qp.get('RouteVehicleDriverId')
        if not allocation_id:
            return Response({'detail': 'allocation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        products = Product.objects.filter(CompanyId=company_id, IsActive=True).exclude(
            Q(Category__CategoryName__iexact='SERVICES') |
            Q(Category__CategoryName__iexact='SERVICE') |
            Q(ProductCode__istartswith='SRV-') |
            Q(ProductName__icontains='Fitting') |
            Q(ProductName__icontains='Installation')
        ).select_related('Category', 'Category__ParentCategory', 'Unit')

        # Check active Delivery Note: If none exists or status is COMPLETED / SETTLED, van is empty / awaiting next morning load
        latest_dn = DeliveryNote.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=allocation_id
        ).order_by('-DeliveryNoteId').first()

        is_awaiting_new_load = False
        if not latest_dn or latest_dn.Status in ['COMPLETED', 'SETTLED']:
            is_awaiting_new_load = True

        stock_list = []
        if is_awaiting_new_load:
            for p in products:
                cat_name = p.Category.CategoryName if p.Category else ''
                parent_cat = p.Category.ParentCategory.CategoryName if p.Category and p.Category.ParentCategory else ''
                is_cylinder = ('cylinder' in cat_name.lower()) or ('cylinder' in parent_cat.lower()) or ('gas cylinder' in p.ProductName.lower())
                is_other = not is_cylinder or ('other' in cat_name.lower()) or ('other' in parent_cat.lower())
                stock_list.append({
                    'ProductId': p.ProductId,
                    'ProductName': p.ProductName,
                    'AppProductName': p.AppProductName or p.ProductName,
                    'ProductCode': p.ProductCode,
                    'CategoryName': cat_name,
                    'ParentCategoryName': parent_cat,
                    'IsCylinder': is_cylinder,
                    'IsOther': is_other,
                    'AllocatedQty': 0.0,
                    'DeliveredQty': 0.0,
                    'BalanceQty': 0.0,
                    'EmptyQty': 0.0,
                    'OnboardQty': 0.0,
                    'UnitName': p.Unit.UnitName if p.Unit else '',
                    'SalesPrice': float(p.SalesPrice or 0),
                    'GSTPercentage': float(p.GSTPercentage or 0),
                    'HSNCode': p.HSNCode or '',
                })
            return Response(stock_list)

        # Base movements for this van allocation
        base_movs = StockMovement.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriverId=allocation_id
        )
        if latest_dn and latest_dn.Status in ['LOADED', 'PENDING_APPROVAL', 'RECEIPT_PENDING']:
            last_settled = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=allocation_id,
                Status__in=['COMPLETED', 'SETTLED']
            ).order_by('-DeliveryNoteId').first()

            loaded_notes_qs = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=allocation_id,
                Status__in=['LOADED', 'PENDING_APPROVAL', 'RECEIPT_PENDING']
            )
            if last_settled:
                loaded_notes_qs = loaded_notes_qs.filter(DeliveryNoteId__gt=last_settled.DeliveryNoteId)
            first_shift_dn = loaded_notes_qs.order_by('DeliveryNoteId').first()

            if first_shift_dn:
                first_dn_sm = StockMovement.objects.filter(
                    RouteVehicleDriverId=allocation_id,
                    ReferenceId=first_shift_dn.DeliveryNoteId,
                    TransactionType='DELIVERY_NOTE'
                ).order_by('StockMovementId').first()
                if first_dn_sm:
                    base_movs = base_movs.filter(StockMovementId__gte=first_dn_sm.StockMovementId)

        for p in products:
            v_movs = base_movs.filter(Product=p)
            dn_in = v_movs.filter(TransactionType='DELIVERY_NOTE').aggregate(s=Sum('InQty'))['s'] or Decimal('0.00')
            sale_out = v_movs.filter(TransactionType='VAN_SALE').aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')

            if latest_dn and latest_dn.Status == 'PENDING_APPROVAL':
                # Provisional end-shift unloads should not zero the van stock for mobile display while awaiting approval
                unload_full = Decimal('0.00')
                empty_out = Decimal('0.00')
            else:
                unload_full = v_movs.filter(TransactionType='VAN_UNLOAD_FULL').aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')
                empty_out = v_movs.filter(TransactionType='VAN_UNLOAD_EMPTY').aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')

            v_bal = max(Decimal('0.00'), dn_in - sale_out - unload_full)

            empty_in = v_movs.filter(TransactionType='VAN_EMPTY_RETURN').aggregate(s=Sum('InQty'))['s'] or Decimal('0.00')
            empty_bal = max(Decimal('0.00'), empty_in - empty_out)

            cat_name = p.Category.CategoryName if p.Category else ''
            parent_cat = p.Category.ParentCategory.CategoryName if p.Category and p.Category.ParentCategory else ''

            is_cylinder = ('cylinder' in cat_name.lower()) or ('cylinder' in parent_cat.lower()) or ('gas cylinder' in p.ProductName.lower())
            is_other = not is_cylinder or ('other' in cat_name.lower()) or ('other' in parent_cat.lower())

            stock_list.append({
                'ProductId': p.ProductId,
                'ProductName': p.ProductName,
                'AppProductName': p.AppProductName or p.ProductName,
                'ProductCode': p.ProductCode,
                'CategoryName': cat_name,
                'ParentCategoryName': parent_cat,
                'IsCylinder': is_cylinder,
                'IsOther': is_other,
                'AllocatedQty': float(dn_in),
                'DeliveredQty': float(sale_out),
                'BalanceQty': float(v_bal),
                'EmptyQty': float(empty_bal),
                'OnboardQty': float(v_bal),
                'UnitName': p.Unit.UnitName if p.Unit else '',
                'SalesPrice': float(p.SalesPrice or 0),
                'GSTPercentage': float(p.GSTPercentage or 0),
                'HSNCode': p.HSNCode or '',
            })
        return Response(stock_list)

    @action(detail=False, methods=['get'], url_path='stock-analysis')
    def stock_analysis(self, request):
        """
        Comprehensive stock analysis endpoint:
        Provides system-wide stock overview, Godown vs Allocated Breakdown,
        product-level distribution, and vehicle/van onboard inventory.
        """
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        products = Product.objects.filter(CompanyId=company_id, IsActive=True).exclude(
            Q(Category__CategoryName__iexact='SERVICES') |
            Q(Category__CategoryName__iexact='SERVICE') |
            Q(ProductCode__istartswith='SRV-') |
            Q(ProductName__icontains='Fitting') |
            Q(ProductName__icontains='Installation')
        ).select_related('Unit')

        from core.models import Godown
        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        user_godown = Godown.objects.filter(CompanyId=company_id, GodownId=user_godown_id).first() if user_godown_id else None
        is_central_godown = user_godown.IsCentral if user_godown else False
        is_scoped_godown = bool(user_godown_id and not is_central_godown and user_role not in ('Administrator',))

        if is_scoped_godown:
            godowns_list_qs = list(Godown.objects.filter(CompanyId=company_id, GodownId=user_godown_id, IsActive=True).select_related('RouteVehicleDriver'))
            godown_rvd_ids = {g.RouteVehicleDriver_id for g in godowns_list_qs if g.RouteVehicleDriver_id}
            godown_vehicle_ids = {g.RouteVehicleDriver.Vehicle_id for g in godowns_list_qs if g.RouteVehicleDriver and g.RouteVehicleDriver.Vehicle_id}

            # Van allocations holding active dispatches from this godown or incoming shift receipts
            scoped_alloc_ids = set(
                DeliveryNote.objects.filter(
                    CompanyId=company_id,
                    GodownId=user_godown_id,
                    Status__in=['LOADED', 'PENDING_APPROVAL', 'RECEIPT_PENDING']
                ).values_list('RouteVehicleDriver_id', flat=True)
            )
            scoped_alloc_ids |= set(
                ReceiptNote.objects.filter(
                    CompanyId=company_id,
                    GodownId=user_godown_id,
                    Status='RECEIPT_PENDING'
                ).values_list('RouteVehicleDriver_id', flat=True)
            )

            allocations_qs = RouteVehicleDriver.objects.filter(
                CompanyId=company_id, IsActive=True, RouteVehicleDriverId__in=scoped_alloc_ids
            ).exclude(RouteVehicleDriverId__in=godown_rvd_ids).select_related('Route', 'Vehicle', 'Driver')

            allocated_vehicle_ids = set(allocations_qs.values_list('Vehicle_id', flat=True))
            all_active_vehicles = Vehicle.objects.none()
        else:
            godowns_list_qs = list(Godown.objects.filter(CompanyId=company_id, IsActive=True).select_related('RouteVehicleDriver'))
            godown_rvd_ids = {g.RouteVehicleDriver_id for g in godowns_list_qs if g.RouteVehicleDriver_id}
            godown_rvd_ids.add(1)
            godown_vehicle_ids = {g.RouteVehicleDriver.Vehicle_id for g in godowns_list_qs if g.RouteVehicleDriver and g.RouteVehicleDriver.Vehicle_id}
            godown_vehicle_ids.add(1)

            allocations_qs = RouteVehicleDriver.objects.filter(
                CompanyId=company_id, IsActive=True
            ).exclude(RouteVehicleDriverId__in=godown_rvd_ids).select_related('Route', 'Vehicle', 'Driver')

            allocated_vehicle_ids = set(allocations_qs.values_list('Vehicle_id', flat=True))
            all_active_vehicles = Vehicle.objects.filter(
                CompanyId=company_id, IsActive=True
            ).exclude(VehicleId__in=godown_vehicle_ids).exclude(VehicleNumber__in=['Godown Stock', 'OFFICE'])

        # Date filtering support for stock movements & analysis
        qp = getattr(request, 'query_params', getattr(request, 'GET', {}))
        from_date_str = qp.get('from_date') or qp.get('startDate')
        to_date_str = qp.get('to_date') or qp.get('endDate')

        all_movements = StockMovement.objects.filter(CompanyId=company_id)
        period_movements = all_movements

        if from_date_str:
            try:
                f_d = datetime.strptime(from_date_str.strip(), '%Y-%m-%d').date()
                period_movements = period_movements.filter(TransactionDate__gte=f_d)
            except Exception:
                pass
        if to_date_str:
            try:
                t_d = datetime.strptime(to_date_str.strip(), '%Y-%m-%d').date()
                period_movements = period_movements.filter(TransactionDate__lte=t_d)
                all_movements = all_movements.filter(TransactionDate__lte=t_d)
            except Exception:
                pass

        alloc_van_map = {}
        alloc_active_sm_id = {}
        alloc_active_dn_map = {}
        for a in allocations_qs:
            alloc_van_map[a.RouteVehicleDriverId] = {
                'RouteVehicleDriverId': a.RouteVehicleDriverId,
                'VehicleNumber': a.Vehicle.VehicleNumber if a.Vehicle else '',
                'RouteName': a.Route.RouteName if a.Route else '',
                'DriverName': a.Driver.DriverName if a.Driver else '',
                'TotalCylinders': 0.0,
                'AllocatedCylinders': 0.0,
                'DeliveredCylinders': 0.0,
                'BalanceCylinders': 0.0,
                'EmptyCylinders': 0.0,
                'OtherProductsAllocated': 0.0,
                'OtherProductsDelivered': 0.0,
                'OtherProductsBalance': 0.0,
                'EstimatedValue': 0.0,
                'Products': []
            }

            # Scope each van's onboard stock to its current active shift (LOADED, PENDING_APPROVAL, or RECEIPT_PENDING)
            active_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=a.RouteVehicleDriverId,
                Status__in=['LOADED', 'PENDING_APPROVAL', 'RECEIPT_PENDING']
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).order_by('-DeliveryNoteId').first()

            if active_dn:
                alloc_active_dn_map[a.RouteVehicleDriverId] = active_dn
                first_sm = StockMovement.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriverId=a.RouteVehicleDriverId,
                    ReferenceId=active_dn.DeliveryNoteId,
                    TransactionType='DELIVERY_NOTE'
                ).order_by('StockMovementId').first()
                if first_sm:
                    alloc_active_sm_id[a.RouteVehicleDriverId] = first_sm.StockMovementId
                else:
                    first_any_sm = StockMovement.objects.filter(
                        CompanyId=company_id,
                        RouteVehicleDriverId=a.RouteVehicleDriverId,
                        TransactionDate__gte=active_dn.DeliveryDate
                    ).order_by('StockMovementId').first()
                    if first_any_sm:
                        alloc_active_sm_id[a.RouteVehicleDriverId] = first_any_sm.StockMovementId

        # Add any unallocated registered vehicles so they appear as locations even with 0 stock
        for uv in all_active_vehicles.exclude(VehicleId__in=allocated_vehicle_ids):
            alloc_van_map[f"veh-{uv.VehicleId}"] = {
                'RouteVehicleDriverId': None,
                'VehicleId': uv.VehicleId,
                'VehicleNumber': uv.VehicleNumber,
                'RouteName': 'Unassigned Route',
                'DriverName': 'Unassigned',
                'TotalCylinders': 0.0,
                'AllocatedCylinders': 0.0,
                'DeliveredCylinders': 0.0,
                'BalanceCylinders': 0.0,
                'EmptyCylinders': 0.0,
                'OtherProductsAllocated': 0.0,
                'OtherProductsDelivered': 0.0,
                'OtherProductsBalance': 0.0,
                'EstimatedValue': 0.0,
                'Products': []
            }

        product_analysis = []
        total_godown_filled = Decimal('0.00')
        total_godown_empty = Decimal('0.00')
        total_allocated_filled = Decimal('0.00')
        total_allocated_empty = Decimal('0.00')
        total_system_value = Decimal('0.00')

        for p in products:
            cat_n = p.Category.CategoryName.lower() if p.Category else ''
            p_n = p.ProductName.lower()
            is_cylinder = ('cylinder' in cat_n) or ('cylinder' in p_n) or ('kg' in p_n) or ('lpg' in p_n)

            # Multi-Godown Stock Computation
            prod_godowns = []
            p_godown_filled = Decimal('0.00')
            p_godown_empty = Decimal('0.00')

            for g in godowns_list_qs:
                g_rvd = g.RouteVehicleDriver_id
                
                # Returns of unsold full cylinders from van shifts back into godown
                g_return_full = period_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['GODOWN_RETURN_FULL', 'VAN_UNLOAD_FULL'])
                ).aggregate(tot=Sum('InQty'))['tot'] or Decimal('0.00')

                g_cum_return_full = all_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['GODOWN_RETURN_FULL', 'VAN_UNLOAD_FULL'])
                ).aggregate(tot=Sum('InQty'))['tot'] or Decimal('0.00')

                # Inward (Full) for selected period - genuine external receipts (excluding returned unsold van stock)
                g_in_full = period_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['PURCHASE', 'RECEIPT_NOTE_RETURN', 'OPENING_STOCK', 'ADJUSTMENT_IN', 'GODOWN_TRANSFER_IN']) |
                    Q(TransactionType='DELIVERY_NOTE', InQty__gt=0)
                ).aggregate(tot=Sum('InQty'))['tot'] or Decimal('0.00')

                # Outward (Full) for selected period - net outward (sales + dispatches minus unsold returns)
                g_gross_out = period_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['PURCHASE_RETURN', 'ADJUSTMENT_OUT', 'DIRECT_SALE', 'VAN_SALE', 'SALE', 'GODOWN_TRANSFER_OUT']) |
                    Q(TransactionType='DELIVERY_NOTE', OutQty__gt=0)
                ).aggregate(tot=Sum('OutQty'))['tot'] or Decimal('0.00')
                g_out_full = max(Decimal('0.00'), g_gross_out - g_return_full)

                # Specifically Dispatched to Vans / Routes (Delivery Notes Out) for selected period minus unsold returns
                g_dispatched_gross = period_movements.filter(
                    Product=p,
                    RouteVehicleDriverId=g_rvd,
                    TransactionType='DELIVERY_NOTE',
                    OutQty__gt=0
                ).aggregate(tot=Sum('OutQty'))['tot'] or Decimal('0.00')
                g_dispatched_full = max(Decimal('0.00'), g_dispatched_gross - g_return_full)

                # Cumulative closing floor stock (all movements up to to_date)
                g_cum_in = all_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['PURCHASE', 'RECEIPT_NOTE_RETURN', 'OPENING_STOCK', 'ADJUSTMENT_IN', 'GODOWN_TRANSFER_IN']) |
                    Q(TransactionType='DELIVERY_NOTE', InQty__gt=0)
                ).aggregate(tot=Sum('InQty'))['tot'] or Decimal('0.00')
                g_cum_gross_out = all_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['PURCHASE_RETURN', 'ADJUSTMENT_OUT', 'DIRECT_SALE', 'VAN_SALE', 'SALE', 'GODOWN_TRANSFER_OUT']) |
                    Q(TransactionType='DELIVERY_NOTE', OutQty__gt=0)
                ).aggregate(tot=Sum('OutQty'))['tot'] or Decimal('0.00')
                g_cum_out = max(Decimal('0.00'), g_cum_gross_out - g_cum_return_full)
                # Closing stock MUST include returned/transferred full cylinders even when gross_out < return_full (e.g. cross-depot receipt into Thalassery)
                g_qty_val = max(Decimal('0.00'), g_cum_in + g_cum_return_full - g_cum_gross_out)
                p_godown_filled += g_qty_val

                # Empty Inward for selected period
                g_emp_in = period_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['GODOWN_RETURN_EMPTY', 'VAN_UNLOAD_EMPTY', 'RECEIPT_NOTE_EMPTY_RETURN', 'VAN_EMPTY_RETURN', 'OPENING_EMPTY', 'ADJUSTMENT_EMPTY_IN', 'GODOWN_TRANSFER_EMPTY_IN']) |
                    Q(TransactionType='DELIVERY_NOTE_EMPTY', InQty__gt=0)
                ).aggregate(s=Sum('InQty'))['s'] or Decimal('0.00')

                # Empty Outward for selected period
                g_emp_out = period_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['PURCHASE_EMPTY_RETURN', 'FACTORY_EMPTY_RETURN', 'ADJUSTMENT_EMPTY_OUT', 'GODOWN_TRANSFER_EMPTY_OUT', 'SUPPLIER_EMPTY_DISPATCH']) |
                    Q(TransactionType='DELIVERY_NOTE_EMPTY', OutQty__gt=0)
                ).aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')

                # Empty Dispatched for selected period
                g_dispatched_emp = period_movements.filter(
                    Product=p,
                    RouteVehicleDriverId=g_rvd,
                    TransactionType='DELIVERY_NOTE_EMPTY',
                    OutQty__gt=0
                ).aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')

                # Cumulative closing empty stock (all movements up to to_date)
                g_cum_emp_in = all_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['GODOWN_RETURN_EMPTY', 'VAN_UNLOAD_EMPTY', 'RECEIPT_NOTE_EMPTY_RETURN', 'VAN_EMPTY_RETURN', 'OPENING_EMPTY', 'ADJUSTMENT_EMPTY_IN', 'GODOWN_TRANSFER_EMPTY_IN']) |
                    Q(TransactionType='DELIVERY_NOTE_EMPTY', InQty__gt=0)
                ).aggregate(s=Sum('InQty'))['s'] or Decimal('0.00')
                g_cum_emp_out = all_movements.filter(
                    Q(Product=p, RouteVehicleDriverId=g_rvd),
                    Q(TransactionType__in=['PURCHASE_EMPTY_RETURN', 'FACTORY_EMPTY_RETURN', 'ADJUSTMENT_EMPTY_OUT', 'GODOWN_TRANSFER_EMPTY_OUT', 'SUPPLIER_EMPTY_DISPATCH']) |
                    Q(TransactionType='DELIVERY_NOTE_EMPTY', OutQty__gt=0)
                ).aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')
                g_empty_bal_val = max(Decimal('0.00'), g_cum_emp_in - g_cum_emp_out) if is_cylinder else Decimal('0.00')
                p_godown_empty += g_empty_bal_val

                # Sold during selected period
                g_sold_full = period_movements.filter(
                    Product=p,
                    RouteVehicleDriverId=g_rvd,
                    TransactionType__in=['DIRECT_SALE', 'SALE']
                ).aggregate(tot=Sum('OutQty'))['tot'] or Decimal('0.00')

                prod_godowns.append({
                    'GodownId': g.GodownId,
                    'GodownName': g.GodownName,
                    'GodownCode': g.GodownCode,
                    'Location': g.Location or '',
                    'IsCentral': g.IsCentral,
                    'InwardFilledQty': float(g_in_full),
                    'InwardEmptyQty': 0.0,
                    'OutwardFilledQty': float(g_gross_out),
                    'OutwardEmptyQty': float(g_emp_out if is_cylinder else Decimal('0.00')),
                    'ReturnFilledQty': float(g_return_full),
                    'ReturnEmptyQty': float(g_emp_in if is_cylinder else Decimal('0.00')),
                    'DispatchedFilledQty': float(g_dispatched_gross),
                    'DispatchedEmptyQty': float(g_dispatched_emp if is_cylinder else Decimal('0.00')),
                    'SoldFilledQty': float(g_sold_full),
                    'SoldEmptyQty': 0.0,
                    'FilledQty': float(g_qty_val),
                    'EmptyQty': float(g_empty_bal_val),
                    'TotalQty': float(g_qty_val + g_empty_bal_val),
                })

            g_qty = p_godown_filled
            total_godown_filled += p_godown_filled

            p_allocated = Decimal('0.00')
            p_vans = []

            # Latest price from StockMovement table (InCostRate / OutCostRate)
            latest_mov = all_movements.filter(
                Product=p
            ).filter(
                Q(InCostRate__gt=0) | Q(OutCostRate__gt=0)
            ).order_by('-TransactionDate', '-StockMovementId').first()

            if latest_mov:
                purch_rate = latest_mov.InCostRate or latest_mov.OutCostRate
            else:
                purch_rate = p.PurchasePrice or Decimal('0.00')

            unit_conv = Decimal(str(p.UnitConversion or 1))

            for a_id, van_obj in alloc_van_map.items():
                start_sm_id = alloc_active_sm_id.get(a_id)
                active_dn = alloc_active_dn_map.get(a_id)
                if start_sm_id or active_dn:
                    v_movs = all_movements.filter(Product=p, RouteVehicleDriverId=a_id, StockMovementId__gte=start_sm_id) if start_sm_id else all_movements.filter(Product=p, RouteVehicleDriverId=a_id)
                    dn_in = v_movs.filter(TransactionType='DELIVERY_NOTE').aggregate(s=Sum('InQty'))['s'] or Decimal('0.00')
                    if dn_in == Decimal('0.00') and active_dn:
                        dn_in = DeliveryNoteLine.objects.filter(DeliveryNote=active_dn, Product=p).aggregate(s=Sum('Quantity'))['s'] or Decimal('0.00')

                    sale_out = v_movs.filter(TransactionType='VAN_SALE').aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')
                    if sale_out == Decimal('0.00') and active_dn:
                        sale_out = SalesLine.objects.filter(
                            Sales__CompanyId=company_id,
                            Sales__RouteVehicleDriver_id=a_id,
                            Sales__CreatedAt__gte=active_dn.CreatedAt,
                            Product=p
                        ).exclude(Sales__Status='CANCELLED').aggregate(s=Sum('Quantity'))['s'] or Decimal('0.00')

                    unload_full = v_movs.filter(TransactionType='VAN_UNLOAD_FULL').aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')
                    v_bal = max(Decimal('0.00'), dn_in - sale_out - unload_full)

                    empty_in = v_movs.filter(TransactionType='VAN_EMPTY_RETURN').aggregate(s=Sum('InQty'))['s'] or Decimal('0.00')
                    empty_out = v_movs.filter(TransactionType='VAN_UNLOAD_EMPTY').aggregate(s=Sum('OutQty'))['s'] or Decimal('0.00')
                    van_empty_bal = max(Decimal('0.00'), empty_in - empty_out)
                else:
                    dn_in = Decimal('0.00')
                    sale_out = Decimal('0.00')
                    unload_full = Decimal('0.00')
                    v_bal = Decimal('0.00')
                    empty_in = Decimal('0.00')
                    empty_out = Decimal('0.00')
                    van_empty_bal = Decimal('0.00')

                if dn_in > 0 or sale_out > 0 or v_bal > 0 or van_empty_bal > 0:
                    val = float(v_bal * unit_conv * purch_rate)
                    van_obj['EstimatedValue'] += val

                    p_allocated += v_bal
                    if is_cylinder:
                        van_obj['AllocatedCylinders'] += float(dn_in)
                        van_obj['DeliveredCylinders'] += float(sale_out)
                        van_obj['BalanceCylinders'] += float(v_bal)
                        van_obj['EmptyCylinders'] += float(van_empty_bal)
                        van_obj['TotalCylinders'] += float(v_bal)
                    else:
                        van_obj['OtherProductsAllocated'] += float(dn_in)
                        van_obj['OtherProductsDelivered'] += float(sale_out)
                        van_obj['OtherProductsBalance'] += float(v_bal)

                    p_vans.append({
                        'RouteVehicleDriverId': a_id,
                        'VehicleNumber': van_obj['VehicleNumber'],
                        'RouteName': van_obj['RouteName'],
                        'DriverName': van_obj['DriverName'],
                        'AllocatedQty': float(dn_in),
                        'DeliveredQty': float(sale_out),
                        'BalanceQty': float(v_bal),
                        'EmptyQty': float(van_empty_bal),
                        'Qty': float(v_bal),
                        'IsCylinder': is_cylinder,
                    })

                    van_obj['Products'].append({
                        'ProductId': p.ProductId,
                        'ProductName': p.ProductName,
                        'AppProductName': p.AppProductName or p.ProductName,
                        'ProductCode': p.ProductCode or '—',
                        'CategoryName': p.Category.CategoryName if p.Category else 'General',
                        'IsCylinder': is_cylinder,
                        'AllocatedQty': float(dn_in),
                        'DeliveredQty': float(sale_out),
                        'BalanceQty': float(v_bal),
                        'EmptyQty': float(van_empty_bal),
                        'Qty': float(v_bal),
                        'SalesPrice': float(p.SalesPrice or 0),
                        'EstimatedValue': val,
                    })

            total_p_qty = g_qty + p_allocated
            alt_qty = total_p_qty * unit_conv
            p_val = alt_qty * purch_rate
            total_system_value += p_val

            # Total Empty Cylinders in System: Van empties + Godown empties
            p_empty = sum(v['EmptyQty'] for v in p_vans)
            total_empty = float(p_empty) + float(p_godown_empty) if is_cylinder else 0.0

            if is_cylinder:
                total_godown_empty += p_godown_empty
                total_allocated_filled += p_allocated
                total_allocated_empty += Decimal(str(p_empty))
            else:
                total_allocated_filled += p_allocated

            # Total sold in this period (VAN_SALE + DIRECT_SALE + SALE)
            prod_sold_full = period_movements.filter(
                Product=p,
                TransactionType__in=['VAN_SALE', 'DIRECT_SALE', 'SALE']
            ).aggregate(tot=Sum('OutQty'))['tot'] or Decimal('0.00')

            product_analysis.append({
                'ProductId': p.ProductId,
                'ProductName': p.ProductName,
                'AppProductName': p.AppProductName or p.ProductName,
                'ProductCode': p.ProductCode,
                'UnitName': 'Cyls' if is_cylinder else (p.Unit.UnitName if p.Unit else 'Nos'),
                'AltUnitName': p.Unit.UnitName if p.Unit else 'KG',
                'UnitConversion': float(unit_conv),
                'AltQty': float(alt_qty),
                'SalesPrice': float(p.SalesPrice or 0),
                'PurchasePrice': float(purch_rate),
                'Rate': float(purch_rate),
                'GodownQty': float(g_qty),
                'GodownFilledQty': float(g_qty),
                'GodownEmptyQty': float(p_godown_empty),
                'Godowns': prod_godowns,
                'AllocatedQty': float(p_allocated),
                'SoldFilledQty': float(prod_sold_full),
                'SoldEmptyQty': 0.0,
                'FilledQty': float(total_p_qty),
                'EmptyQty': total_empty,
                'TotalQty': float(total_p_qty) + total_empty,
                'TotalStockQty': float(total_p_qty) + total_empty,
                'TotalValue': float(p_val),
                'AllocationRate': round(float((p_allocated / total_p_qty) * 100), 1) if total_p_qty > 0 else 0.0,
                'IsCylinder': is_cylinder,
                'Vans': p_vans
            })

        # Sort product_analysis: Cylinders first, then other products
        product_analysis.sort(key=lambda p: (not p.get('IsCylinder', False), p.get('ProductName', '')))

        for van_obj in alloc_van_map.values():
            van_obj['Products'].sort(key=lambda p: (not p.get('IsCylinder', False), p.get('ProductName', '')))

        active_vans = [v for v in alloc_van_map.values() if (v['TotalCylinders'] > 0 or v['AllocatedCylinders'] > 0 or v['OtherProductsAllocated'] > 0 or v.get('EmptyCylinders', 0) > 0)]
        empty_vans = [v for v in alloc_van_map.values() if v not in active_vans]

        total_godown = total_godown_filled + total_godown_empty
        total_allocated = total_allocated_filled + total_allocated_empty
        total_system = total_godown + total_allocated
        godown_pct = round(float((total_godown / total_system) * 100), 1) if total_system > 0 else 0.0
        allocated_pct = round(float((total_allocated / total_system) * 100), 1) if total_system > 0 else 0.0

        recent_notes_qs = DeliveryNote.objects.filter(CompanyId=company_id).select_related(
            'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Route', 'RouteVehicleDriver__Driver'
        ).order_by('-DeliveryDate', '-DeliveryNoteId')[:10]

        recent_notes = []
        for n in recent_notes_qs:
            total_cyls = sum(line.Quantity for line in n.lines.all())
            recent_notes.append({
                'DeliveryNoteId': n.DeliveryNoteId,
                'DeliveryNoteNo': n.DeliveryNoteNo,
                'DeliveryDate': str(n.DeliveryDate),
                'VehicleNumber': n.RouteVehicleDriver.Vehicle.VehicleNumber if n.RouteVehicleDriver and n.RouteVehicleDriver.Vehicle else '',
                'RouteName': n.RouteVehicleDriver.Route.RouteName if n.RouteVehicleDriver and n.RouteVehicleDriver.Route else '',
                'DriverName': n.RouteVehicleDriver.Driver.DriverName if n.RouteVehicleDriver and n.RouteVehicleDriver.Driver else '',
                'TotalCylinders': float(total_cyls),
                'Status': n.Status
            })

        # Pending Shift Return Receipt Notes from Mobile Drivers
        pending_rn_qs = ReceiptNote.objects.filter(
            CompanyId=company_id, Status='RECEIPT_PENDING'
        ).select_related(
            'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Route', 'RouteVehicleDriver__Driver'
        ).order_by('-ReceiptDate', '-ReceiptNoteId')

        pending_receipt_notes = []
        for prn in pending_rn_qs:
            lines = []
            for ln in prn.lines.select_related('Product').all():
                lines.append({
                    'LineId': ln.ReceiptNoteLineId,
                    'ProductId': ln.Product.ProductId if ln.Product else None,
                    'ProductName': ln.Product.ProductName if ln.Product else '',
                    'Quantity': float(ln.Quantity or 0),
                    'EmptyReturnedQty': 0,
                })
            pending_receipt_notes.append({
                'DeliveryNoteId': prn.ReceiptNoteId,
                'ReceiptNoteId': prn.ReceiptNoteId,
                'DeliveryNoteNo': prn.ReceiptNoteNo,
                'DeliveryDate': str(prn.ReceiptDate),
                'AllocationId': prn.RouteVehicleDriver_id,
                'VehicleNumber': prn.RouteVehicleDriver.Vehicle.VehicleNumber if prn.RouteVehicleDriver and prn.RouteVehicleDriver.Vehicle else 'Delivery Van',
                'DriverName': prn.RouteVehicleDriver.Driver.DriverName if prn.RouteVehicleDriver and prn.RouteVehicleDriver.Driver else 'Driver',
                'RouteName': prn.RouteVehicleDriver.Route.RouteName if prn.RouteVehicleDriver and prn.RouteVehicleDriver.Route else '',
                'TotalFull': sum(l['Quantity'] for l in lines),
                'TotalEmpties': 0,
                'Remarks': prn.Remarks or '',
                'Lines': lines,
                'CreatedTime': prn.CreatedAt.strftime('%I:%M %p') if (hasattr(prn, 'CreatedAt') and prn.CreatedAt) else '',
            })

        # Today\'s live driver delivery sales
        today = date.today()
        today_sales_movs = StockMovement.objects.filter(
            CompanyId=company_id,
            TransactionDate=today,
            TransactionType='VAN_SALE'
        ).select_related('Product').order_by('-StockMovementId')

        sales_by_ticket = {}
        for sm in today_sales_movs:
            ticket = sm.TransactionNo or f'TKT-{sm.StockMovementId}'
            if ticket not in sales_by_ticket:
                narr = sm.Narration or ''
                cust_name = 'Counter Customer'
                p_method = 'Cash'
                typed_amt = 0.0
                if 'Sold to ' in narr:
                    sep = ' | ' if ' | ' in narr else ' • '
                    parts = narr.replace('Sold to ', '').split(sep)
                    cust_name = parts[0].strip()
                    if len(parts) > 1:
                        p_method = parts[1].strip()
                    if len(parts) > 2 and 'Amount: ' in parts[2]:
                        try:
                            typed_amt = float(parts[2].replace('Amount: ', '').strip())
                        except:
                            typed_amt = 0.0

                alloc_info = alloc_van_map.get(sm.RouteVehicleDriverId, {})
                sales_by_ticket[ticket] = {
                    'TicketNumber': ticket,
                    'AllocationId': sm.RouteVehicleDriverId,
                    'VehicleNumber': alloc_info.get('VehicleNumber') or 'Van',
                    'DriverName': alloc_info.get('DriverName') or 'Driver',
                    'CustomerName': cust_name,
                    'PaymentMethod': p_method,
                    'DeliveredCylinders': 0,
                    'EmptyReturns': 0,
                    'TotalAmount': typed_amt,
                    'Time': sm.CreatedAt.strftime('%I:%M %p') if (hasattr(sm, 'CreatedAt') and sm.CreatedAt) else '',
                    'Items': []
                }

            qty = float(sm.OutQty or 0)
            rate = float(sm.OutCostRate or 0)
            cat_n = sm.Product.Category.CategoryName.lower() if (sm.Product and sm.Product.Category) else ''
            p_n = sm.Product.ProductName.lower() if sm.Product else ''
            is_cyl = ('cylinder' in cat_n) or ('cylinder' in p_n) or ('kg' in p_n) or ('lpg' in p_n)

            if is_cyl:
                sales_by_ticket[ticket]['DeliveredCylinders'] += int(qty)
            if sales_by_ticket[ticket]['TotalAmount'] == 0.0:
                sales_by_ticket[ticket]['TotalAmount'] += float(sm.OutCostAmount or (Decimal(str(qty)) * Decimal(str(rate))))
            sales_by_ticket[ticket]['Items'].append({
                'ProductName': sm.Product.ProductName if sm.Product else 'Gas Cylinder',
                'Qty': qty,
                'Rate': rate,
            })

        # Empty returns today
        today_empties = StockMovement.objects.filter(
            CompanyId=company_id,
            TransactionDate=today,
            TransactionType='VAN_EMPTY_RETURN'
        )
        for em in today_empties:
            ticket = em.TransactionNo
            if ticket and ticket in sales_by_ticket:
                sales_by_ticket[ticket]['EmptyReturns'] += int(em.InQty or 0)

        today_deliveries = list(sales_by_ticket.values())

        # Attach live sales & collections to each van from Sales model (using actual PaidAmount)
        today_sales_all = Sales.objects.filter(
            CompanyId=company_id,
            SalesDate=today
        ).exclude(Status='CANCELLED')

        sales_map_by_alloc = {}
        for s in today_sales_all:
            al_id = s.RouteVehicleDriver_id
            if al_id:
                if al_id not in sales_map_by_alloc:
                    sales_map_by_alloc[al_id] = []
                sales_map_by_alloc[al_id].append(s)

        for a_id, van_obj in alloc_van_map.items():
            van_sales = [d for d in today_deliveries if d.get('AllocationId') == a_id]
            van_obj['LiveSales'] = van_sales

            alloc_sales = sales_map_by_alloc.get(a_id, [])
            c_coll = 0.0
            b_coll = 0.0
            if alloc_sales:
                for s in alloc_sales:
                    pm = (s.PaymentMethod or '').upper()
                    paid = float(s.PaidAmount if s.PaidAmount is not None else s.GrandTotal or 0)
                    if pm == 'CASH':
                        c_coll += paid
                    elif pm in ['UPI', 'BANK', 'ONLINE']:
                        b_coll += paid
                    elif pm == 'SPLIT':
                        c_m = re.search(r'Cash:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '')
                        u_m = re.search(r'UPI:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '')
                        c_val = float(c_m.group(1).replace(',', '')) if c_m else 0.0
                        u_val = float(u_m.group(1).replace(',', '')) if u_m else 0.0
                        if c_val <= 0 and u_val <= 0:
                            c_val = paid / 2.0
                            u_val = paid - c_val
                        c_coll += c_val
                        b_coll += u_val
            else:
                for s in van_sales:
                    pm = (s.get('PaymentMethod') or '').upper()
                    paid = float(s.get('TotalAmount', 0))
                    if pm == 'CASH':
                        c_coll += paid
                    elif pm in ['UPI', 'BANK', 'ONLINE']:
                        b_coll += paid
                    elif pm == 'SPLIT':
                        notes = s.get('Notes', '')
                        c_m = re.search(r'Cash:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', notes)
                        u_m = re.search(r'UPI:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', notes)
                        c_val = float(c_m.group(1).replace(',', '')) if c_m else 0.0
                        u_val = float(u_m.group(1).replace(',', '')) if u_m else 0.0
                        if c_val <= 0 and u_val <= 0:
                            c_val = paid / 2.0
                            u_val = paid - c_val
                        c_coll += c_val
                        b_coll += u_val
            van_obj['CashCollection'] = c_coll
            van_obj['BankCollection'] = b_coll
            van_obj['TotalCollection'] = c_coll + b_coll

        # Construct comprehensive routes overview for Dashboard
        routes_overview = []
        all_routes = Route.objects.filter(CompanyId=company_id, IsActive=True)
        for r in all_routes:
            matched_van = next((v for v in alloc_van_map.values() if v.get('RouteName') == r.RouteName), None)
            if matched_van:
                routes_overview.append({
                    'RouteId': r.RouteId,
                    'RouteName': r.RouteName,
                    'AllocationId': matched_van['RouteVehicleDriverId'],
                    'VehicleNumber': matched_van['VehicleNumber'],
                    'DriverName': matched_van['DriverName'],
                    'FilledStock': matched_van.get('BalanceCylinders', 0.0),
                    'EmptyStock': matched_van.get('EmptyCylinders', 0.0),
                    'DeliveredStock': matched_van.get('DeliveredCylinders', 0.0),
                    'TotalStock': matched_van.get('BalanceCylinders', 0.0) + matched_van.get('EmptyCylinders', 0.0),
                    'CashCollection': matched_van.get('CashCollection', 0.0),
                    'BankCollection': matched_van.get('BankCollection', 0.0),
                    'TotalCollection': matched_van.get('TotalCollection', 0.0),
                    'LiveSales': matched_van.get('LiveSales', []),
                    'IsActive': True,
                })
            else:
                routes_overview.append({
                    'RouteId': r.RouteId,
                    'RouteName': r.RouteName,
                    'AllocationId': None,
                    'VehicleNumber': '—',
                    'DriverName': 'Unassigned',
                    'FilledStock': 0.0,
                    'EmptyStock': 0.0,
                    'DeliveredStock': 0.0,
                    'TotalStock': 0.0,
                    'CashCollection': 0.0,
                    'BankCollection': 0.0,
                    'TotalCollection': 0.0,
                    'LiveSales': [],
                    'IsActive': False,
                })

        # Last sync time (time this live stock snapshot was fetched)
        last_sync_str = datetime.now().strftime('%I:%M %p')

        godowns_summary = []
        for g in godowns_list_qs:
            g_f = sum(
                next((pg['FilledQty'] for pg in p.get('Godowns', []) if pg.get('GodownId') == g.GodownId), 0.0)
                for p in product_analysis
            )
            g_e = sum(
                next((pg['EmptyQty'] for pg in p.get('Godowns', []) if pg.get('GodownId') == g.GodownId), 0.0)
                for p in product_analysis
            )
            godowns_summary.append({
                'GodownId': g.GodownId,
                'GodownName': g.GodownName,
                'GodownCode': g.GodownCode,
                'Location': g.Location or '',
                'IsCentral': g.IsCentral,
                'RouteVehicleDriverId': g.RouteVehicleDriver_id,
                'FilledQty': float(g_f),
                'EmptyQty': float(g_e),
                'TotalQty': float(g_f + g_e),
            })

        return Response({
            'summary': {
                'total_system_cylinders': float(total_system),
                'total_godown_cylinders': float(total_godown),
                'total_godown_filled': float(total_godown_filled),
                'total_godown_empty': float(total_godown_empty),
                'total_allocated_cylinders': float(total_allocated),
                'total_allocated_filled': float(total_allocated_filled),
                'total_allocated_empty': float(total_allocated_empty),
                'total_system_value': float(total_system_value),
                'active_vans_count': len(active_vans),
                'total_registered_vans': len(alloc_van_map),
                'godown_percentage': godown_pct,
                'allocated_percentage': allocated_pct,
                'today_deliveries_count': len(today_deliveries),
                'pending_receipts_count': len(pending_receipt_notes),
                'last_sync_time': last_sync_str,
            },
            'products': product_analysis,
            'godowns': godowns_summary,
            'all_vans': list(alloc_van_map.values()),
            'active_vans': active_vans,
            'idle_vans': empty_vans,
            'routes_overview': routes_overview,
            'recent_notes': recent_notes,
            'pending_receipt_notes': pending_receipt_notes,
            'today_deliveries': today_deliveries,
            'last_sync_time': last_sync_str,
        })

    def create(self, request, *args, **kwargs):
        data = request.data
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        allocation_id = data.get('RouteVehicleDriver')
        delivery_date = data.get('DeliveryDate') or date.today()
        remarks = data.get('Remarks', '')
        lines_data = data.get('lines', [])
        source_godown_id = data.get('godown_id') or data.get('GodownId')
        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        if not source_godown_id and user_godown_id and user_role not in ('Administrator', 'Manager'):
            source_godown_id = user_godown_id

        source_rvd = 1
        source_godown_name = 'Main Godown'
        if source_godown_id:
            from core.models import Godown
            sg = Godown.objects.filter(GodownId=source_godown_id, CompanyId=company_id).first()
            if sg and sg.RouteVehicleDriver_id:
                source_rvd = sg.RouteVehicleDriver_id
                source_godown_name = sg.GodownName

        if not allocation_id:
            return Response({'detail': 'Please select a Route / Vehicle / Driver allocation.'}, status=status.HTTP_400_BAD_REQUEST)
        if not lines_data:
            return Response({'detail': 'Please add at least one cylinder or item to load.'}, status=status.HTTP_400_BAD_REQUEST)

        # Check if destination is another Godown (Godown-to-Godown transfer)
        from core.models import Godown
        target_godown = Godown.objects.filter(
            Q(RouteVehicleDriver_id=allocation_id) | Q(GodownId=allocation_id),
            CompanyId=company_id
        ).first()
        if target_godown and target_godown.RouteVehicleDriver_id:
            allocation_id = target_godown.RouteVehicleDriver_id
        is_godown_transfer = target_godown is not None
        dn_status = 'COMPLETED' if is_godown_transfer else 'LOADED'

        if not is_godown_transfer:
            existing_active_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=allocation_id,
                Status__in=['LOADED', 'PENDING_APPROVAL']
            ).order_by('-DeliveryNoteId').first()
            if existing_active_dn:
                if existing_active_dn.Status == 'PENDING_APPROVAL':
                    return Response({
                        'detail': f'Cannot load van: {existing_active_dn.DeliveryNoteNo} has a pending End Allocation awaiting approval. Please approve or revert it first.'
                    }, status=status.HTTP_400_BAD_REQUEST)
                return Response({
                    'detail': f'Cannot load van: {existing_active_dn.DeliveryNoteNo} is already active (LOADED) on this van/route. Please settle or cancel it first.'
                }, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            safe_sync_sequence('DeliveryNote', 'DeliveryNoteId')
            safe_sync_sequence('DeliveryNoteLine', 'DeliveryNoteLineId')
            safe_sync_sequence('StockMovement', 'StockMovementId')
            # 1. Generate DeliveryNoteNo
            last_dn = DeliveryNote.objects.order_by('-DeliveryNoteId').first()
            next_num = (last_dn.DeliveryNoteId + 1) if last_dn else 1
            dn_no = data.get('DeliveryNoteNo') or f"DN-{next_num:04d}"
            while DeliveryNote.objects.filter(DeliveryNoteNo=dn_no).exists():
                next_num += 1
                dn_no = f"DN-{next_num:04d}"

            # 2. Create Delivery Note Header
            delivery_note = DeliveryNote.objects.create(
                DeliveryNoteNo=dn_no,
                DeliveryDate=delivery_date,
                RouteVehicleDriver_id=allocation_id,
                CompanyId=company_id,
                GodownId=source_godown_id or 1,
                CreatedById=getattr(request.user, 'UserId', None),
                Remarks=remarks,
                Status=dn_status
            )

            # 3. Create Lines & Balanced Stock Movements
            out_narration = f"Godown Transfer to {target_godown.GodownName} from {source_godown_name}: {delivery_note.DeliveryNoteNo}" if is_godown_transfer else f"Loaded to Van from {source_godown_name}: {delivery_note.DeliveryNoteNo}"
            in_narration = f"Godown Transfer Received from {source_godown_name} into {target_godown.GodownName}: {delivery_note.DeliveryNoteNo}" if is_godown_transfer else f"Van Load: {delivery_note.DeliveryNoteNo}"

            for item in lines_data:
                product_id = item.get('ProductId') or item.get('Product') or item.get('product_id')
                unit_id = item.get('UnitId')
                if not unit_id and product_id:
                    prod_obj = Product.objects.filter(ProductId=product_id).first()
                    unit_id = prod_obj.Unit_id if prod_obj else 1
                if not unit_id:
                    unit_id = 1
                qty = Decimal(str(item.get('Quantity') or 0))
                rate = Decimal(str(item.get('Rate') or 0))
                amt = qty * rate

                if qty <= 0:
                    continue

                line = DeliveryNoteLine.objects.create(
                    DeliveryNote=delivery_note,
                    Product_id=product_id,
                    Unit_id=unit_id,
                    Quantity=qty,
                    Rate=rate,
                    Amount=amt
                )

                # Deduct from Source Godown Stock
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product_id=product_id,
                    Unit_id=unit_id,
                    RouteVehicleDriverId=source_rvd,
                    TransactionType='DELIVERY_NOTE',
                    ReferenceId=delivery_note.DeliveryNoteId,
                    ReferenceLineId=line.DeliveryNoteLineId,
                    TransactionNo=delivery_note.DeliveryNoteNo,
                    TransactionDate=delivery_note.DeliveryDate,
                    InQty=Decimal('0.00'),
                    OutQty=qty,
                    OutCostRate=rate,
                    OutCostAmount=amt,
                    Narration=out_narration
                )

                # Add into Van Allocation Stock or Target Godown Stock
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product_id=product_id,
                    Unit_id=unit_id,
                    RouteVehicleDriverId=allocation_id,
                    TransactionType='DELIVERY_NOTE',
                    ReferenceId=delivery_note.DeliveryNoteId,
                    ReferenceLineId=line.DeliveryNoteLineId,
                    TransactionNo=delivery_note.DeliveryNoteNo,
                    TransactionDate=delivery_note.DeliveryDate,
                    InQty=qty,
                    InCostRate=rate,
                    InCostAmount=amt,
                    OutQty=Decimal('0.00'),
                    Narration=in_narration
                )

        serializer = self.get_serializer(delivery_note)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        data = request.data
        company_id = instance.CompanyId or getattr(request.user, 'CompanyId', 1) or 1
        allocation_id = data.get('RouteVehicleDriver') or instance.RouteVehicleDriver_id
        delivery_date = data.get('DeliveryDate') or instance.DeliveryDate
        remarks = data.get('Remarks', instance.Remarks)
        lines_data = data.get('lines', [])
        source_godown_id = data.get('godown_id') or data.get('GodownId')

        source_rvd = 1
        source_godown_name = 'Main Godown'
        if source_godown_id:
            from core.models import Godown
            sg = Godown.objects.filter(GodownId=source_godown_id, CompanyId=company_id).first()
            if sg and sg.RouteVehicleDriver_id:
                source_rvd = sg.RouteVehicleDriver_id
                source_godown_name = sg.GodownName

        if not allocation_id:
            return Response({'detail': 'Please select a Route / Vehicle / Driver allocation.'}, status=status.HTTP_400_BAD_REQUEST)
        if not lines_data:
            return Response({'detail': 'Please add at least one cylinder or item to load.'}, status=status.HTTP_400_BAD_REQUEST)

        # Check if destination is another Godown (Godown-to-Godown transfer)
        from core.models import Godown
        target_godown = Godown.objects.filter(
            Q(RouteVehicleDriver_id=allocation_id) | Q(GodownId=allocation_id),
            CompanyId=company_id
        ).first()
        if target_godown and target_godown.RouteVehicleDriver_id:
            allocation_id = target_godown.RouteVehicleDriver_id
        is_godown_transfer = target_godown is not None
        dn_status = 'COMPLETED' if is_godown_transfer else 'LOADED'

        # If changing allocation to another vehicle/van, ensure the target does not have an active LOADED note (unless it is a godown)
        if allocation_id != instance.RouteVehicleDriver_id and not is_godown_transfer:
            target_already_active = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=allocation_id,
                Status='LOADED'
            ).exclude(DeliveryNoteId=instance.DeliveryNoteId).exists()
            if target_already_active:
                return Response(
                    {'detail': 'The target vehicle/van already has an active loaded shift. End or settle that shift first.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

        with transaction.atomic():
            # 1. Delete old stock movements and lines
            StockMovement.objects.filter(
                TransactionType='DELIVERY_NOTE',
                ReferenceId=instance.DeliveryNoteId
            ).delete()
            instance.lines.all().delete()

            # 2. Update Delivery Note Header
            instance.RouteVehicleDriver_id = allocation_id
            instance.DeliveryDate = delivery_date
            instance.Remarks = remarks
            instance.Status = dn_status
            instance.save()

            # 3. Create fresh Lines & Balanced Stock Movements
            out_narration = f"Godown Transfer to {target_godown.GodownName} from {source_godown_name}: {instance.DeliveryNoteNo}" if is_godown_transfer else f"Loaded to Van from {source_godown_name}: {instance.DeliveryNoteNo}"
            in_narration = f"Godown Transfer Received from {source_godown_name} into {target_godown.GodownName}: {instance.DeliveryNoteNo}" if is_godown_transfer else f"Van Load: {instance.DeliveryNoteNo}"

            for item in lines_data:
                product_id = item.get('ProductId') or item.get('Product') or item.get('product_id')
                unit_id = item.get('UnitId')
                if not unit_id and product_id:
                    prod_obj = Product.objects.filter(ProductId=product_id).first()
                    unit_id = prod_obj.Unit_id if prod_obj else 1
                if not unit_id:
                    unit_id = 1
                qty = Decimal(str(item.get('Quantity') or 0))
                rate = Decimal(str(item.get('Rate') or 0))
                amt = qty * rate

                if qty <= 0:
                    continue

                line = DeliveryNoteLine.objects.create(
                    DeliveryNote=instance,
                    Product_id=product_id,
                    Unit_id=unit_id,
                    Quantity=qty,
                    Rate=rate,
                    Amount=amt
                )

                # Deduct from Source Godown Stock
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product_id=product_id,
                    Unit_id=unit_id,
                    RouteVehicleDriverId=source_rvd,
                    TransactionType='DELIVERY_NOTE',
                    ReferenceId=instance.DeliveryNoteId,
                    ReferenceLineId=line.DeliveryNoteLineId,
                    TransactionNo=instance.DeliveryNoteNo,
                    TransactionDate=instance.DeliveryDate,
                    InQty=Decimal('0.00'),
                    OutQty=qty,
                    OutCostRate=rate,
                    OutCostAmount=amt,
                    Narration=out_narration
                )

                # Add into Van Allocation Stock or Target Godown Stock
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product_id=product_id,
                    Unit_id=unit_id,
                    RouteVehicleDriverId=allocation_id,
                    TransactionType='DELIVERY_NOTE',
                    ReferenceId=instance.DeliveryNoteId,
                    ReferenceLineId=line.DeliveryNoteLineId,
                    TransactionNo=instance.DeliveryNoteNo,
                    TransactionDate=instance.DeliveryDate,
                    InQty=qty,
                    InCostRate=rate,
                    InCostAmount=amt,
                    OutQty=Decimal('0.00'),
                    Narration=in_narration
                )

        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        active_sales_qs = Sales.objects.filter(
            CompanyId=instance.CompanyId or 1,
            RouteTripId=instance.DeliveryNoteId,
        ).exclude(Status='CANCELLED')
        active_sales_count = active_sales_qs.count()
        if active_sales_count > 0:
            return Response(
                {
                    'error': (
                        f"Cannot delete Delivery Note #{instance.DeliveryNoteNo} because it has "
                        f"{active_sales_count} active sale(s). Please delete or cancel those sales first."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            # Delete all associated stock movements strictly for this specific Delivery Note
            StockMovement.objects.filter(
                CompanyId=instance.CompanyId or 1,
                TransactionType__in=['DELIVERY_NOTE', 'DELIVERY_NOTE_OUT', 'DELIVERY_NOTE_IN'],
                ReferenceId=instance.DeliveryNoteId
            ).delete()
            StockMovement.objects.filter(
                CompanyId=instance.CompanyId or 1,
                TransactionType__in=['VAN_UNLOAD_FULL', 'GODOWN_RETURN_FULL', 'VAN_UNLOAD_EMPTY', 'GODOWN_RETURN_EMPTY'],
                TransactionNo=f"ERD-{instance.DeliveryNoteId}"
            ).delete()
            instance.lines.all().delete()
            instance.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    # =========================================================================
    # MOBILE DRIVER APP & LIVE DELIVERY SYNCHRONIZATION ENDPOINTS
    # =========================================================================

    @action(detail=False, methods=['post'], url_path='create_sale')
    def create_sale(self, request):
        """
        Record driver delivery sale from mobile app.
        1. Creates Sales and SalesLine records in database.
        2. Deducts delivered full cylinders from van stock (VAN_SALE).
        3. Records returned empty cylinders (VAN_EMPTY_RETURN).
        4. Creates double-entry financial Voucher (Debit Cash/SBI/Customer, Credit Sales Account).
        """
        data = request.data
        allocation_id = data.get('allocation_id')
        customer_ledger_id = data.get('customer_ledger_id')
        raw_items = data.get('items')
        if raw_items is None:
            items = []
        elif not isinstance(raw_items, list):
            return Response({'success': False, 'message': 'items must be a list.'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            items = raw_items
        if allocation_id is not None and str(allocation_id).strip() != '':
            try:
                allocation_id = int(allocation_id)
            except (ValueError, TypeError):
                return Response({'success': False, 'message': 'Invalid allocation_id.'}, status=status.HTTP_400_BAD_REQUEST)
        if customer_ledger_id is not None and str(customer_ledger_id).strip() != '':
            try:
                customer_ledger_id = int(customer_ledger_id)
            except (ValueError, TypeError):
                return Response({'success': False, 'message': 'Invalid customer_ledger_id.'}, status=status.HTTP_400_BAD_REQUEST)
        payment_method = data.get('payment_method', 'Cash')
        try:
            raw_amount_collected = data.get('amount_collected')
            if raw_amount_collected is None:
                raw_amount_collected = data.get('collected_amount')
            amount_collected = Decimal(str(raw_amount_collected or 0))
            cash_amount = Decimal(str(data.get('cash_amount') or 0))
            upi_amount = Decimal(str(data.get('upi_amount') or 0))
        except Exception:
            return Response(
                {'success': False, 'message': 'Invalid numeric payment amount.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if amount_collected < Decimal('0.00') or cash_amount < Decimal('0.00') or upi_amount < Decimal('0.00'):
            return Response(
                {'success': False, 'message': 'Payment amounts cannot be negative.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        total_collected = (cash_amount + upi_amount) if (cash_amount + upi_amount) > Decimal('0.00') else amount_collected

        # Strict item-level validation (reject malformed/negative qty/empty/rate and nonexistent products)
        for item in items:
            try:
                i_qty = Decimal(str(item.get('qty') or item.get('quantity') or item.get('deliveryQty') or 0))
                i_emp = Decimal(str(item.get('empty_qty') or item.get('emptyReturnQty') or item.get('empty_quantity') or 0))
                raw_rate = item.get('rate')
                if raw_rate is None:
                    raw_rate = item.get('unit_price')
                if raw_rate is None:
                    raw_rate = item.get('price')
                i_rate = Decimal(str(raw_rate or 0))
            except Exception:
                return Response(
                    {'success': False, 'message': 'Invalid numeric item quantity, empty quantity, or rate.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if i_qty < Decimal('0.00') or i_emp < Decimal('0.00') or i_rate < Decimal('0.00'):
                return Response(
                    {'success': False, 'message': 'Item quantity, empty quantity, and rate cannot be negative.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            pid = item.get('product_id') or item.get('ProductId')
            if pid and not Product.objects.filter(ProductId=pid).exists():
                return Response(
                    {'success': False, 'message': f'Product ID {pid} not found.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        total_deliv_check = sum(Decimal(str(item.get('qty') or item.get('quantity') or item.get('deliveryQty') or 0)) for item in items)
        total_empty_check = sum(Decimal(str(item.get('empty_qty') or item.get('emptyReturnQty') or item.get('empty_quantity') or 0)) for item in items)
        is_empties_only = (total_deliv_check == 0 and total_empty_check > 0)
        is_money_only = (not items or (total_deliv_check == 0 and total_empty_check == 0)) and total_collected > Decimal('0.00')

        if not allocation_id:
            return Response({'success': False, 'message': 'allocation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if not items and not is_money_only:
            return Response({'success': False, 'message': 'At least one item or payment collection amount required.'}, status=status.HTTP_400_BAD_REQUEST)
        if items and total_deliv_check == 0 and total_empty_check == 0 and not is_money_only:
            return Response({'success': False, 'message': 'At least one item must have quantity or empty quantity greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=allocation_id).select_related('Route', 'Vehicle', 'Driver').first()
        if not alloc:
            return Response({'success': False, 'message': 'Allocation not found.'}, status=status.HTTP_404_NOT_FOUND)

        # Shift locked verification: Once shift ends and is submitted, driver cannot record new deliveries
        latest_dn = DeliveryNote.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=allocation_id
        ).exclude(
            Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
        ).order_by('-DeliveryNoteId').first()

        if latest_dn and latest_dn.Status in ['COMPLETED', 'PENDING_APPROVAL']:
            return Response({
                'success': False,
                'message': 'Cannot record delivery: Shift has ended and is awaiting approval or settled. Please wait for a new load allocation.'
            }, status=status.HTTP_400_BAD_REQUEST)

        customer = Ledger.objects.filter(LedgerId=customer_ledger_id).first() if customer_ledger_id else None
        if not customer:
            return Response({
                'success': False,
                'message': 'Please select a registered customer from the list.'
            }, status=status.HTTP_400_BAD_REQUEST)
        customer_name = customer.LedgerName

        # Duplicate / slow-network retry protection (idempotency by client_request_id or 30s identical match)
        if not is_money_only:
            from django.utils import timezone as dj_timezone
            client_req_id = str(data.get('client_request_id') or '').strip()
            dup_sale = None
            if client_req_id:
                dup_sale = Sales.objects.filter(
                    CompanyId=company_id,
                    Notes__contains=f"[REQ:{client_req_id}]"
                ).exclude(Status='CANCELLED').order_by('-SalesId').first()
            if not dup_sale:
                cutoff = dj_timezone.now() - timedelta(seconds=30)
                dup_sale = Sales.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver=alloc,
                    CustomerLedger=customer,
                    PaymentMethod__iexact=(payment_method or 'Cash'),
                    TotalDeliveredQty=total_deliv_check,
                    TotalEmptyQty=total_empty_check,
                    PaidAmount=total_collected,
                    CreatedAt__gte=cutoff,
                ).exclude(Status='CANCELLED').order_by('-SalesId').first()
            if dup_sale:
                return Response({
                    'success': True,
                    'duplicate': True,
                    'message': 'Duplicate submission ignored; returning existing sale.',
                    'ticket_id': dup_sale.InvoiceNo or dup_sale.SalesNo,
                    'sales_id': dup_sale.SalesId,
                    'sales_no': dup_sale.SalesNo,
                    'grand_total': float(dup_sale.GrandTotal or 0),
                    'paid_amount': float(dup_sale.PaidAmount or 0),
                }, status=status.HTTP_200_OK)

        # If transaction is purely a money collection on route (no cylinder delivery and no empty return):
        # Record purely as a Temporary Route Receipt (Payment), not a Sales invoice!
        if is_money_only:
            with transaction.atomic():
                safe_sync_sequence('Payment', 'PaymentId')
                safe_sync_sequence('PaymentLine', 'PaymentLineId')
                trec_no = get_next_temp_receipt_number()
                driver_n = alloc.Driver.DriverName if (alloc and alloc.Driver) else ''
                route_n = alloc.Route.RouteName if (alloc and alloc.Route) else ''
                pay_narr = f"Van Collection Receipt | Driver: {driver_n} | Route: {route_n} [RVD:{allocation_id}]"

                cash_led = (
                    Ledger.objects.filter(LedgerId=24).first() or
                    Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first() or
                    Ledger.objects.filter(Group__GroupName__icontains='Cash').first()
                )
                bank_led = (
                    Ledger.objects.filter(LedgerId=56).first() or
                    Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Bank').first() or
                    Ledger.objects.filter(Group__GroupName__icontains='Bank').first() or
                    cash_led
                )

                temp_pmt = Payment.objects.create(
                    PartyLedger=customer,
                    Amount=total_collected,
                    Narration=pay_narr,
                    PaymentNo=None,
                    ReferenceNumber=trec_no,
                    Status='PENDING',
                    DeliveryNoteId=latest_dn.DeliveryNoteId if latest_dn else None,
                    GodownId=latest_dn.GodownId if latest_dn else None,
                )

                pm_upper = (payment_method or 'CASH').upper()
                if pm_upper == 'SPLIT' and (cash_amount > 0 or upi_amount > 0):
                    c_amt = cash_amount if cash_amount > 0 else (total_collected - upi_amount)
                    u_amt = upi_amount if upi_amount > 0 else (total_collected - cash_amount)
                    if (c_amt + u_amt) != total_collected:
                        c_amt = min(total_collected, c_amt)
                        u_amt = max(Decimal('0.00'), total_collected - c_amt)
                    if c_amt > 0 and cash_led:
                        PaymentLine.objects.create(Payment=temp_pmt, LineNo=1, PaymentMode='Cash', Ledger=cash_led, Amount=c_amt, Narration=pay_narr)
                    if u_amt > 0 and bank_led:
                        PaymentLine.objects.create(Payment=temp_pmt, LineNo=2, PaymentMode='Bank', Ledger=bank_led, Amount=u_amt, Narration=pay_narr)
                else:
                    p_mode = 'Bank' if ('UPI' in pm_upper or 'BANK' in pm_upper or 'ONLINE' in pm_upper) else 'Cash'
                    target_led = bank_led if p_mode == 'Bank' else cash_led
                    PaymentLine.objects.create(Payment=temp_pmt, LineNo=1, PaymentMode=p_mode, Ledger=target_led or customer, Amount=total_collected, Narration=pay_narr)

                allocate_receipt_to_pending_bills_or_advance(temp_pmt, company_id)

            now_time = datetime.now().strftime("%I:%M %p")
            return Response({
                'success': True,
                'ticket_id': trec_no,
                'sales_id': None,
                'time': now_time,
                'amount': float(total_collected),
                'customer_name': customer_name,
            })

        # Generate sequential per-route invoice/voucher number atomically
        doc_type = 'EMTRTN' if is_empties_only else 'INV'
        route_obj = alloc.Route if alloc else None
        inv_prefix = get_route_invoice_prefix(route_obj, doc_type=doc_type)

        with transaction.atomic():
            ticket_id = generate_next_sequential_invoice_no(
                company_id,
                inv_prefix,
                lock_route=route_obj,
            )
            # 1. Parse and compute tax-inclusive GST breakdown per line
            # Gross Selling Price = Taxable Value + GST (e.g. 700 with 5% GST -> Taxable 666.67, CGST 16.67, SGST 16.66)
            total_deliv = Decimal('0.00')
            total_empty = Decimal('0.00')
            total_taxable_subtotal = Decimal('0.00')
            total_cgst_amount = Decimal('0.00')
            total_sgst_amount = Decimal('0.00')
            total_igst_amount = Decimal('0.00')
            total_gross_amount = Decimal('0.00')

            is_package_sale = (
                str(data.get('ticket_id') or '').upper().startswith('PK-')
                or any(
                    any(k in str(it.get('product_name') or it.get('weight') or it.get('name') or it.get('description') or '').lower()
                        for k in ('fitting', 'installation', 'labor', 'labour', 'connection charge', 'connection fee'))
                    for it in items
                )
            )
            processed_items = []

            for idx, item in enumerate(items, 1):
                p_id = item.get('product_id') or item.get('productId') or item.get('ProductId')
                qty = Decimal(str(item.get('qty') or item.get('quantity') or item.get('deliveryQty') or 0))
                empty_qty = Decimal(str(item.get('empty_qty') or item.get('emptyReturnQty') or item.get('empty_quantity') or 0))
                rate = Decimal(str(item.get('rate') or item.get('price') or 0))

                prod = Product.objects.filter(ProductId=p_id).first() if p_id else None
                if not prod:
                    item_desc = str(item.get('product_name') or item.get('weight') or item.get('name') or item.get('description') or '').lower()
                    if 'fitting' in item_desc or 'installation' in item_desc or 'labor' in item_desc or 'labour' in item_desc or 'connection charge' in item_desc or 'connection fee' in item_desc:
                        prod = get_or_create_connection_charge_product(company_id)
                if not prod:
                    continue

                cat_n = prod.Category.CategoryName.lower() if prod.Category else ''
                p_n = prod.ProductName.lower()
                is_cylinder = ('cylinder' in cat_n) or ('cylinder' in p_n) or ('kg' in p_n) or ('lpg' in p_n)
                is_service = ('service' in cat_n) or ('fitting' in p_n) or ('installation' in p_n) or ('labor' in p_n) or ('labour' in p_n) or ('connection charge' in p_n) or ('connection fee' in p_n)

                cust_special_rate = None
                if customer and not is_package_sale:
                    cpp = CustomerProductPrice.objects.filter(CustomerLedger=customer, Product=prod).first()
                    if cpp and cpp.SpecialPrice and cpp.SpecialPrice > Decimal('0.00'):
                        cust_special_rate = Decimal(str(cpp.SpecialPrice))

                default_prod_rate = Decimal(str(prod.SalesPrice or '0.00'))
                if cust_special_rate is not None and (rate <= Decimal('0.00') or rate == default_prod_rate):
                    gross_unit_rate = cust_special_rate
                else:
                    gross_unit_rate = rate if rate > Decimal('0.00') else default_prod_rate
                line_gross_total = qty * gross_unit_rate

                raw_item_gst = item.get('tax_percent') or item.get('TaxPercent') or item.get('gst_pct') or item.get('gstPercentage')
                if is_service:
                    gst_pct = Decimal('0.00')
                elif raw_item_gst is not None and str(raw_item_gst).strip() != '':
                    gst_pct = Decimal(str(raw_item_gst))
                else:
                    gst_pct = Decimal(str(prod.GSTPercentage or '0.00'))
                is_intra = (not customer or not customer.StateId or customer.StateId in [12, 32])
                if gst_pct > 0 and line_gross_total > 0:
                    tax_factor = Decimal('1.00') + (gst_pct / Decimal('100.00'))
                    line_taxable = (line_gross_total / tax_factor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    unit_taxable = (gross_unit_rate / tax_factor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    line_tax = line_gross_total - line_taxable
                    if is_intra:
                        line_cgst = (line_tax / Decimal('2.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        line_sgst = line_tax - line_cgst
                        line_igst = Decimal('0.00')
                    else:
                        line_cgst = Decimal('0.00')
                        line_sgst = Decimal('0.00')
                        line_igst = line_tax
                else:
                    line_taxable = line_gross_total
                    unit_taxable = gross_unit_rate
                    line_tax = Decimal('0.00')
                    line_cgst = Decimal('0.00')
                    line_sgst = Decimal('0.00')
                    line_igst = Decimal('0.00')

                if is_cylinder:
                    total_deliv += qty
                    total_empty += empty_qty
                total_taxable_subtotal += line_taxable
                total_cgst_amount += line_cgst
                total_sgst_amount += line_sgst
                total_igst_amount += line_igst
                total_gross_amount += line_gross_total

                processed_items.append({
                    'idx': idx,
                    'prod': prod,
                    'qty': qty,
                    'empty_qty': empty_qty,
                    'unit_taxable': unit_taxable,
                    'line_taxable': line_taxable,
                    'gst_pct': gst_pct,
                    'line_tax': line_tax,
                    'line_gross_total': line_gross_total,
                    'gross_unit_rate': gross_unit_rate,
                    'is_service': is_service,
                })

            total_tax_amount = total_cgst_amount + total_sgst_amount + total_igst_amount
            is_credit = (payment_method or '').strip().upper() == 'CREDIT' or (
                'amount_collected' in data and Decimal(str(data.get('amount_collected') or 0)) == Decimal('0.00') and (payment_method or '').strip().upper() != 'SPLIT' and not is_empties_only
            )
            is_split = (payment_method or '').strip().upper() == 'SPLIT'

            orig_payment_method = payment_method
            if is_empties_only:
                paid_amount = Decimal('0.00')
                payment_method = 'N/A'
                sale_notes = f"Empty Return Voucher | Customer: {customer_name}"
            elif is_credit:
                paid_amount = Decimal('0.00')
                payment_method = 'Credit'
                sale_notes = f"Payment: CREDIT | Customer: {customer_name}"
            elif is_split:
                paid_amount = (cash_amount + upi_amount) if (cash_amount + upi_amount) > Decimal('0.00') else (amount_collected or total_gross_amount)
                sale_notes = f"Payment: SPLIT (Cash: ₹{cash_amount:,.2f}, UPI: ₹{upi_amount:,.2f}) | Customer: {customer_name}"
            elif amount_collected > 0:
                paid_amount = amount_collected
                sale_notes = f"Payment: {payment_method} | Customer: {customer_name}"
            elif 'amount_collected' in data and amount_collected == Decimal('0.00'):
                paid_amount = Decimal('0.00')
                payment_method = 'Credit'
                sale_notes = f"Payment: CREDIT | Customer: {customer_name}"
            else:
                paid_amount = total_gross_amount
                sale_notes = f"Payment: {payment_method} | Customer: {customer_name}"

            # Persist optional client_request_id for idempotent retry matching
            _creq = str(data.get('client_request_id') or '').strip()
            if _creq:
                sale_notes = f"{sale_notes} [REQ:{_creq}]"

            # 2. Create Sales record with complete GST & Gross calculations
            sale = Sales.objects.create(
                SalesNo=ticket_id,
                SalesDate=date.today(),
                InvoiceNo=ticket_id,
                RouteVehicleDriver=alloc,
                RouteTripId=latest_dn.DeliveryNoteId if latest_dn else None,
                RouteName=alloc.Route.RouteName if (alloc and alloc.Route) else '',
                DriverName=alloc.Driver.DriverName if (alloc and alloc.Driver) else '',
                VehicleName=alloc.Vehicle.VehicleNumber if (alloc and alloc.Vehicle) else '',
                CustomerLedger=customer,
                PaymentMethod=payment_method,
                Notes=sale_notes,
                SubTotal=total_taxable_subtotal,
                TaxAmount=total_tax_amount,
                GrandTotal=total_gross_amount,
                PaidAmount=paid_amount,
                RoundOff=Decimal('0.00'),
                TotalDeliveredQty=total_deliv,
                TotalEmptyQty=total_empty,
                Status='PENDING',
                CompanyId=company_id,
                GodownId=latest_dn.GodownId if latest_dn else None
            )

            # 3. Create SalesLine records and StockMovements
            for p_item in processed_items:
                SalesLine.objects.create(
                    Sales=sale,
                    LineNo=p_item['idx'],
                    Product=p_item['prod'],
                    ProductName=p_item['prod'].ProductName,
                    Unit=p_item['prod'].Unit,
                    SalesPrice=p_item['unit_taxable'],
                    TaxPercent=p_item['gst_pct'],
                    TaxAmount=p_item['line_tax'],
                    Quantity=p_item['qty'],
                    EmptyQuantity=p_item['empty_qty'],
                    Total=p_item['line_gross_total'],
                    DiscPercent=Decimal('0.00'),
                    DiscAmount=Decimal('0.00'),
                    CompanyId=company_id
                )

                # Van Delivered Stock OUT (only for physical products, NOT services)
                if p_item['qty'] > 0 and not p_item.get('is_service', False):
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=p_item['prod'],
                        Unit_id=p_item['prod'].Unit_id or 1,
                        RouteVehicleDriverId=allocation_id,
                        TransactionType='VAN_SALE',
                        ReferenceId=int(customer_ledger_id or 0),
                        TransactionNo=ticket_id,
                        TransactionDate=date.today(),
                        InQty=Decimal('0.00'),
                        OutQty=p_item['qty'],
                        OutCostRate=p_item['unit_taxable'],
                        OutCostAmount=p_item['line_taxable'],
                        Narration=f"Sold to {customer_name} | {payment_method} | Amount: {sale.GrandTotal}"
                    )

                # Empty Cylinders Return IN to Van (cylinders only — never accessories)
                _p_cat_n = (p_item['prod'].Category.CategoryName.lower() if (p_item['prod'] and p_item['prod'].Category and p_item['prod'].Category.CategoryName) else '')
                _p_nm_n = (p_item['prod'].ProductName.lower() if (p_item['prod'] and p_item['prod'].ProductName) else '')
                _is_cyl_item = ('cylinder' in _p_cat_n) or ('cylinder' in _p_nm_n) or ('kg' in _p_nm_n) or ('lpg' in _p_nm_n)
                if p_item['empty_qty'] > 0 and _is_cyl_item:
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=p_item['prod'],
                        Unit_id=p_item['prod'].Unit_id or 1,
                        RouteVehicleDriverId=allocation_id,
                        TransactionType='VAN_EMPTY_RETURN',
                        ReferenceId=int(customer_ledger_id or 0),
                        TransactionNo=ticket_id,
                        TransactionDate=date.today(),
                        InQty=p_item['empty_qty'],
                        OutQty=Decimal('0.00'),
                        InCostRate=Decimal('0.00'),
                        InCostAmount=Decimal('0.00'),
                        Narration=f"Empty Return from {customer_name}"
                    )

            # 4. Mark sale as LIVE for real-time dashboard visibility
            # Accounting vouchers will be officially posted upon End-Shift settlement approval
            sale.Status = 'LIVE'
            sale.save(update_fields=['Status'])

            # If money was collected during empty return (customer paying old dues/receipt):
            if is_empties_only and total_collected > Decimal('0.00') and customer:
                try:
                    safe_sync_sequence('Payment', 'PaymentId')
                    safe_sync_sequence('PaymentLine', 'PaymentLineId')
                    trec_no = get_next_temp_receipt_number()
                    bill_ref = sale.InvoiceNo or sale.SalesNo
                    driver_n = alloc.Driver.DriverName if (alloc and alloc.Driver) else ''
                    route_n = alloc.Route.RouteName if (alloc and alloc.Route) else ''
                    pay_narr = f"Van Collection Receipt | Ref: {bill_ref} | Driver: {driver_n} | Route: {route_n} [RVD:{allocation_id}]"

                    cash_led = (
                        Ledger.objects.filter(LedgerId=24).first() or
                        Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first() or
                        Ledger.objects.filter(Group__GroupName__icontains='Cash').first()
                    )
                    bank_led = (
                        Ledger.objects.filter(LedgerId=56).first() or
                        Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Bank').first() or
                        Ledger.objects.filter(Group__GroupName__icontains='Bank').first() or
                        cash_led
                    )

                    temp_pmt = Payment.objects.create(
                        PartyLedger=customer,
                        Amount=total_collected,
                        Narration=pay_narr,
                        PaymentNo=None,
                        ReferenceNumber=trec_no,
                        Status='PENDING',
                        DeliveryNoteId=latest_dn.DeliveryNoteId if latest_dn else None,
                        GodownId=latest_dn.GodownId if latest_dn else None,
                    )

                    pm_upper = (orig_payment_method or 'CASH').upper()
                    if pm_upper == 'SPLIT' and (cash_amount > 0 or upi_amount > 0):
                        c_amt = cash_amount if cash_amount > 0 else (total_collected - upi_amount)
                        u_amt = upi_amount if upi_amount > 0 else (total_collected - cash_amount)
                        if (c_amt + u_amt) != total_collected:
                            c_amt = min(total_collected, c_amt)
                            u_amt = max(Decimal('0.00'), total_collected - c_amt)
                        if c_amt > 0 and cash_led:
                            PaymentLine.objects.create(Payment=temp_pmt, LineNo=1, PaymentMode='Cash', Ledger=cash_led, Amount=c_amt, Narration=pay_narr)
                        if u_amt > 0 and bank_led:
                            PaymentLine.objects.create(Payment=temp_pmt, LineNo=2, PaymentMode='Bank', Ledger=bank_led, Amount=u_amt, Narration=pay_narr)
                    else:
                        p_mode = 'Bank' if ('UPI' in pm_upper or 'BANK' in pm_upper or 'ONLINE' in pm_upper) else 'Cash'
                        target_led = bank_led if p_mode == 'Bank' else cash_led
                        PaymentLine.objects.create(Payment=temp_pmt, LineNo=1, PaymentMode=p_mode, Ledger=target_led or customer, Amount=total_collected, Narration=pay_narr)

                    allocate_receipt_to_pending_bills_or_advance(temp_pmt, company_id)
                except Exception:
                    pass
            # Regular sales payment against invoice:
            elif not is_empties_only and sale.PaidAmount and sale.PaidAmount > 0 and customer:
                sync_sales_billwise_allocation(sale, None)

                try:
                    safe_sync_sequence('Payment', 'PaymentId')
                    safe_sync_sequence('PaymentLine', 'PaymentLineId')
                    safe_sync_sequence('BillwiseAllocation', 'BillwiseAllocationId')

                    trec_no = get_next_temp_receipt_number()
                    bill_ref = sale.InvoiceNo or sale.SalesNo
                    is_rcpt_only = str(ticket_id).startswith('RCPT-')
                    receipt_title = "Van Collection Receipt" if is_rcpt_only else f"Sales Receipt for {bill_ref}"
                    driver_n = alloc.Driver.DriverName if (alloc and alloc.Driver) else ''
                    route_n = alloc.Route.RouteName if (alloc and alloc.Route) else ''
                    pay_narr = f"{receipt_title} | Ref: {bill_ref} | Driver: {driver_n} | Route: {route_n} [RVD:{allocation_id}]"

                    cash_led = (
                        Ledger.objects.filter(LedgerId=24).first() or
                        Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first() or
                        Ledger.objects.filter(Group__GroupName__icontains='Cash').first()
                    )
                    bank_led = (
                        Ledger.objects.filter(LedgerId=56).first() or
                        Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Bank').first() or
                        Ledger.objects.filter(Group__GroupName__icontains='Bank').first() or
                        cash_led
                    )

                    temp_pmt = Payment.objects.create(
                        PartyLedger=customer,
                        Amount=sale.PaidAmount,
                        Narration=pay_narr,
                        PaymentNo=None,
                        ReferenceNumber=trec_no,
                        Status='PENDING',
                        DeliveryNoteId=latest_dn.DeliveryNoteId if latest_dn else None,
                        GodownId=latest_dn.GodownId if latest_dn else None,
                    )

                    pm_upper = (orig_payment_method or 'CASH').upper()
                    if is_split and (cash_amount > 0 or upi_amount > 0):
                        c_amt = cash_amount if cash_amount > 0 else (sale.PaidAmount - upi_amount)
                        u_amt = upi_amount if upi_amount > 0 else (sale.PaidAmount - cash_amount)
                        if (c_amt + u_amt) != sale.PaidAmount:
                            c_amt = min(sale.PaidAmount, c_amt)
                            u_amt = max(Decimal('0.00'), sale.PaidAmount - c_amt)

                        if c_amt > 0 and cash_led:
                            pl1 = PaymentLine.objects.create(
                                Payment=temp_pmt, LineNo=1, PaymentMode='Cash',
                                Ledger=cash_led, Amount=c_amt, Narration=f"Cash Split for {bill_ref}"
                            )
                        if u_amt > 0 and bank_led:
                            pl2 = PaymentLine.objects.create(
                                Payment=temp_pmt, LineNo=2, PaymentMode='Bank',
                                Ledger=bank_led, Amount=u_amt, Narration=f"UPI Split for {bill_ref}"
                            )
                    else:
                        p_mode = 'Bank' if ('UPI' in pm_upper or 'BANK' in pm_upper or 'ONLINE' in pm_upper) else 'Cash'
                        target_led = bank_led if p_mode == 'Bank' else cash_led
                        pl = PaymentLine.objects.create(
                            Payment=temp_pmt, LineNo=1, PaymentMode=p_mode,
                            Ledger=target_led or customer, Amount=sale.PaidAmount, Narration=f"{p_mode} Receipt for {bill_ref}"
                        )

                    if is_rcpt_only:
                        allocate_receipt_to_pending_bills_or_advance(temp_pmt, company_id)
                    else:
                        if is_split and (cash_amount > 0 or upi_amount > 0):
                            if c_amt > 0 and cash_led and 'pl1' in locals():
                                BillwiseAllocation.objects.create(
                                    PaymentLine=pl1, ReferenceTable='Receipt', ReferenceId=temp_pmt.PaymentId,
                                    BillType='SALES', BillReference=bill_ref, BillDate=date.today(),
                                    AllocationType='Against Reference', AllocatedAmount=c_amt, CompanyId=company_id
                                )
                            if u_amt > 0 and bank_led and 'pl2' in locals():
                                BillwiseAllocation.objects.create(
                                    PaymentLine=pl2, ReferenceTable='Receipt', ReferenceId=temp_pmt.PaymentId,
                                    BillType='SALES', BillReference=bill_ref, BillDate=date.today(),
                                    AllocationType='Against Reference', AllocatedAmount=u_amt, CompanyId=company_id
                                )
                        else:
                            BillwiseAllocation.objects.create(
                                PaymentLine=pl, ReferenceTable='Receipt', ReferenceId=temp_pmt.PaymentId,
                                BillType='SALES', BillReference=bill_ref, BillDate=date.today(),
                                AllocationType='Against Reference', AllocatedAmount=sale.PaidAmount, CompanyId=company_id
                            )
                except Exception as pmt_err:
                    logger.exception(f"create_sale payment creation failed for sale {sale.SalesId}: {pmt_err}")

        now_time = datetime.now().strftime("%I:%M %p")
        return Response({
            'success': True,
            'ticket_id': ticket_id,
            'sales_id': sale.SalesId,
            'time': now_time,
            'amount': float(total_collected),
            'customer_name': customer_name,
            'message': 'Delivery successfully logged and synchronized'
        }, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'], url_path='driver_sales')
    def driver_sales(self, request):
        """
        Returns van deliveries made specifically during the active delivery note / shift.
        Prevents bleeding of past shift collections and deliveries into new shifts.
        """
        qp = getattr(request, 'query_params', getattr(request, 'GET', {}))
        allocation_id = qp.get('allocation_id') or qp.get('rvd_id') or qp.get('RouteVehicleDriverId')
        if not allocation_id:
            return Response({'detail': 'allocation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=allocation_id).select_related('Route', 'Vehicle', 'Driver').first()

        # Check active Delivery Note for this shift
        active_dn = DeliveryNote.objects.filter(
            RouteVehicleDriver_id=allocation_id
        ).exclude(
            Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
        ).order_by('-DeliveryNoteId').first()

        # If shift has been settled & approved, clear van sales data to zero awaiting next allocation
        if active_dn and active_dn.Status in ['COMPLETED', 'SETTLED']:
            return Response([])

        # Active or Pending Approval shift: Query first-class Sales records created strictly during this shift
        sales_qs = Sales.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=allocation_id
        ).exclude(Status__in=['CANCELLED', 'COMPLETED'])

        if active_dn:
            sales_qs = sales_qs.filter(
                Q(RouteTripId=active_dn.DeliveryNoteId) |
                (Q(RouteTripId__isnull=True) & (
                    Q(CreatedAt__gte=active_dn.CreatedAt) if active_dn.CreatedAt else Q(SalesDate=active_dn.DeliveryDate)
                ))
            )

        sales_qs = sales_qs.select_related('CustomerLedger').prefetch_related('lines__Product').order_by('-SalesId')

        results = []
        if sales_qs.exists():
            sale_cust_ids = {s.CustomerLedger_id for s in sales_qs if s.CustomerLedger_id}
            driver_cust_price_map = {}
            if sale_cust_ids:
                for cp in CustomerProductPrice.objects.filter(CustomerLedger_id__in=sale_cust_ids).values('CustomerLedger_id', 'Product_id', 'SpecialPrice'):
                    if cp['SpecialPrice'] and cp['SpecialPrice'] > Decimal('0.00'):
                        driver_cust_price_map[(cp['CustomerLedger_id'], cp['Product_id'])] = float(cp['SpecialPrice'])

            for sale in sales_qs:
                items_data = []
                for line in sale.lines.all():
                    p = None
                    try:
                        p = line.Product
                    except Exception:
                        p = None
                    p_name = line.ProductName or (p.ProductName if p else '')
                    p_weight = p.AppProductName if (p and p.AppProductName) else ''
                    if not p_weight and p_name:
                        m_weight = re.search(r'(\d+(?:\.\d+)?\s*KG)', p_name, re.IGNORECASE)
                        p_weight = m_weight.group(1).replace(' ', '').upper() if m_weight else p_name
                    elif not p_weight:
                        p_weight = p_name
                    qty_val = float(line.Quantity or 0)
                    tot_val = float(line.Total or 0)
                    cust_rate = driver_cust_price_map.get((sale.CustomerLedger_id, line.Product_id))
                    fallback_rate = cust_rate if cust_rate is not None else (float(p.SalesPrice or 0) if p else float(line.SalesPrice or 0))
                    gross_rate = round(tot_val / qty_val, 2) if (qty_val > 0 and tot_val > 0) else fallback_rate
                    items_data.append({
                        'productId': line.Product_id,
                        'productName': p_name,
                        'weight': p_weight,
                        'deliveryQty': int(line.Quantity or 0),
                        'emptyReturnQty': int(line.EmptyQuantity or 0),
                        'rate': gross_rate,
                        'amount': tot_val
                    })
                time_str = sale.CreatedAt.strftime("%I:%M %p") if sale.CreatedAt else datetime.now().strftime("%I:%M %p")
                cash_val = 0.0
                upi_val = 0.0
                if (sale.PaymentMethod or '').upper() == 'SPLIT' and sale.Notes:
                    c_m = re.search(r'Cash:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', sale.Notes)
                    u_m = re.search(r'UPI:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', sale.Notes)
                    if c_m:
                        cash_val = float(c_m.group(1).replace(',', ''))
                    if u_m:
                        upi_val = float(u_m.group(1).replace(',', ''))

                results.append({
                    'salesId': sale.SalesId,
                    'ticketId': sale.SalesNo,
                    'customer': {
                        'name': sale.CustomerLedger.LedgerName if sale.CustomerLedger else 'Direct Customer',
                        'ledgerId': sale.CustomerLedger_id,
                        'phone': (sale.CustomerLedger.MobileNumber or sale.CustomerLedger.PhoneNumber or '') if sale.CustomerLedger else '',
                    },
                    'items': items_data,
                    'totalCylinders': int(sale.TotalDeliveredQty or 0),
                    'totalEmpties': int(sale.TotalEmptyQty or 0),
                    'amount': float(sale.PaidAmount if sale.PaidAmount is not None else 0),
                    'paidAmount': float(sale.PaidAmount if sale.PaidAmount is not None else 0),
                    'grandTotal': float(sale.GrandTotal or 0),
                    'paymentMethod': sale.PaymentMethod or 'Cash',
                    'cashAmount': cash_val,
                    'upiAmount': upi_val,
                    'time': time_str,
                    'createdAt': sale.CreatedAt.isoformat() if sale.CreatedAt else None,
                    'status': sale.Status
                })

        # Collect identifiers of sales in this shift to exclude receipts already tied to these sales
        shift_sale_identifiers = set()
        for sale in sales_qs:
            if sale.SalesNo:
                shift_sale_identifiers.add(str(sale.SalesNo).strip().upper())
            if sale.InvoiceNo:
                shift_sale_identifiers.add(str(sale.InvoiceNo).strip().upper())

        linked_pmt_ids = set()
        if shift_sale_identifiers:
            linked_pmt_ids = set(
                BillwiseAllocation.objects.filter(
                    ReferenceTable__in=['Receipt', 'Payment'],
                    BillReference__in=shift_sale_identifiers
                ).values_list('ReferenceId', flat=True)
            )

        # Also include any standalone shift payments/receipts recorded for this delivery note or driver
        existing_tickets = {str(r.get('ticketId') or '').upper() for r in results}
        dn_id = active_dn.DeliveryNoteId if active_dn else None
        driver_name = alloc.Driver.DriverName if (alloc and alloc.Driver) else ''

        pmt_q = Q()
        if dn_id:
            pmt_q |= Q(DeliveryNoteId=dn_id)

        narr_q = Q(Narration__icontains=f'[RVD:{allocation_id}]')
        if driver_name:
            narr_q |= Q(Narration__icontains=driver_name)
        if alloc and alloc.Vehicle and alloc.Vehicle.VehicleNumber:
            narr_q |= Q(Narration__icontains=str(alloc.Vehicle.VehicleNumber).strip())

        if narr_q:
            if active_dn and active_dn.CreatedAt:
                pmt_q |= (narr_q & Q(CreatedAt__gte=active_dn.CreatedAt))
            else:
                pmt_q |= (narr_q & Q(CreatedAt__date=date.today()))

        if pmt_q:
            shift_payments = Payment.objects.filter(pmt_q).exclude(
                Q(Status='CANCELLED') |
                Q(Narration__startswith='Sales Receipt for ') |
                Q(PartyLedger__LedgerName__icontains='travel') |
                Q(PartyLedger_id=31) |
                Q(PartyLedger__LedgerName__icontains='trip') |
                Q(PartyLedger__LedgerName__icontains='fuel')
            ).select_related('PartyLedger').prefetch_related('lines').order_by('-PaymentId')

            for pmt in shift_payments:
                p_narr = (pmt.Narration or '').upper()
                is_standalone_van_receipt = p_narr.startswith('VAN COLLECTION RECEIPT')
                if not is_standalone_van_receipt and pmt.PaymentId in linked_pmt_ids:
                    continue
                if not is_standalone_van_receipt and any(sid in p_narr for sid in shift_sale_identifiers if sid):
                    continue
                t_id = pmt.ReferenceNumber or pmt.PaymentNo or f"TREC-{pmt.PaymentId}"
                if t_id.upper() in existing_tickets or (pmt.PaymentNo and pmt.PaymentNo.upper() in existing_tickets):
                    continue
                if t_id.upper() in shift_sale_identifiers or (pmt.PaymentNo and pmt.PaymentNo.upper() in shift_sale_identifiers):
                    continue
                c_amt = 0.0
                u_amt = 0.0
                for pl in pmt.lines.all():
                    pm_mode = (pl.PaymentMode or '').upper()
                    if 'UPI' in pm_mode or 'BANK' in pm_mode or 'ONLINE' in pm_mode:
                        u_amt += float(pl.Amount or 0)
                    else:
                        c_amt += float(pl.Amount or 0)
                tot_amt = float(pmt.Amount or (c_amt + u_amt))
                p_time_str = pmt.CreatedAt.strftime("%I:%M %p") if pmt.CreatedAt else ""
                results.append({
                    'salesId': None,
                    'ticketId': t_id,
                    'customer': {
                        'name': pmt.PartyLedger.LedgerName if pmt.PartyLedger else 'Direct Customer',
                        'ledgerId': pmt.PartyLedger_id,
                        'phone': (pmt.PartyLedger.MobileNumber or pmt.PartyLedger.PhoneNumber or '') if pmt.PartyLedger else '',
                    },
                    'items': [],
                    'totalCylinders': 0,
                    'totalEmpties': 0,
                    'amount': tot_amt,
                    'paidAmount': tot_amt,
                    'grandTotal': tot_amt,
                    'paymentMethod': 'Split' if (c_amt > 0 and u_amt > 0) else ('UPI' if u_amt > 0 else 'Cash'),
                    'cashAmount': c_amt,
                    'upiAmount': u_amt,
                    'time': p_time_str,
                    'status': pmt.Status
                })

        return Response(results)

        # Fallback to StockMovement for any historical entries
        movements = StockMovement.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriverId=allocation_id,
            TransactionType__in=['VAN_SALE', 'VAN_EMPTY_RETURN'],
            CreatedAt__gte=active_dn.CreatedAt
        ).select_related('Product').order_by('-StockMovementId')

        grouped = {}
        for m in movements:
            t_no = m.TransactionNo or f"TKT-{m.StockMovementId}"
            if t_no not in grouped:
                time_str = m.CreatedAt.strftime("%I:%M %p") if hasattr(m, 'CreatedAt') and m.CreatedAt else datetime.now().strftime("%I:%M %p")
                grouped[t_no] = {
                    'ticketId': t_no,
                    'customer': {'name': 'Customer', 'ledgerId': m.ReferenceId},
                    'items': [],
                    'totalCylinders': 0,
                    'totalEmpties': 0,
                    'amount': 0.0,
                    'paymentMethod': 'Cash',
                    'time': time_str,
                    'status': 'Delivered'
                }

            order = grouped[t_no]
            narr = m.Narration or ''
            amt_match = re.search(r'Amount:\s*([\d.]+)', narr)
            if amt_match:
                try:
                    order['amount'] = float(amt_match.group(1))
                except:
                    pass

            if 'Sold to ' in narr or 'Empty Return from ' in narr:
                raw_info = narr.replace('Sold to ', '').replace('Empty Return from ', '')
                if 'Amount:' in raw_info:
                    raw_info = raw_info.split('Amount:')[0]
                for sep in ['|', '•', '-', '/']:
                    if sep in raw_info:
                        parts = raw_info.split(sep)
                        order['customer']['name'] = parts[0].strip()
                        if len(parts) > 1 and parts[1].strip():
                            order['paymentMethod'] = parts[1].strip()
                        break
                else:
                    if raw_info.strip():
                        order['customer']['name'] = raw_info.strip()

            prod = None
            try:
                prod = m.Product
            except Exception:
                prod = None
            p_weight = (prod.AppProductName if prod and prod.AppProductName else '')
            if not p_weight:
                p_full = (prod.ProductName if prod else '')
                m_weight = re.search(r'(\d+(?:\.\d+)?\s*KG)', p_full, re.IGNORECASE)
                p_weight = m_weight.group(1).replace(' ', '').upper() if m_weight else p_full
            cat_n = prod.Category.CategoryName.lower() if (prod and prod.Category) else ''
            p_n = prod.ProductName.lower() if prod else ''
            is_cylinder = ('cylinder' in cat_n) or ('cylinder' in p_n) or ('kg' in p_n) or ('lpg' in p_n)

            if m.TransactionType == 'VAN_SALE':
                if is_cylinder:
                    order['totalCylinders'] += int(m.OutQty)
                if order['amount'] == 0.0 and (m.OutCostAmount or 0) > 0:
                    order['amount'] = float(m.OutCostAmount)

                found = False
                for it in order['items']:
                    if it['weight'] == p_weight:
                        it['deliveryQty'] += int(m.OutQty)
                        found = True
                        break
                if not found:
                    order['items'].append({
                        'productId': m.Product_id,
                        'weight': p_weight,
                        'deliveryQty': int(m.OutQty),
                        'emptyReturnQty': 0,
                        'rate': float(m.OutCostRate or 0)
                    })
            elif m.TransactionType == 'VAN_EMPTY_RETURN':
                if is_cylinder:
                    order['totalEmpties'] += int(m.InQty)
                found = False
                for it in order['items']:
                    if it['weight'] == p_weight:
                        it['emptyReturnQty'] += int(m.InQty)
                        found = True
                        break
                if not found:
                    order['items'].append({
                        'productId': m.Product_id,
                        'weight': p_weight,
                        'deliveryQty': 0,
                        'emptyReturnQty': int(m.InQty),
                        'rate': 0.0
                    })

        return Response(list(grouped.values()))

    @action(detail=False, methods=['get'], url_path='driver_expenses')
    def driver_expenses(self, request):
        """
        Returns all trip expenses logged during the active delivery note / shift.
        """
        allocation_id = request.query_params.get('allocation_id')
        if not allocation_id:
            return Response({'detail': 'allocation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or 1

        active_dn = DeliveryNote.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=allocation_id,
            Status__in=['LOADED', 'PENDING_APPROVAL', 'RECEIPT_PENDING']
        ).exclude(
            Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
        ).order_by('-DeliveryNoteId').first()

        if not active_dn:
            return Response([])

        expenses = RouteExpense.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=allocation_id,
            CreatedAt__gte=active_dn.CreatedAt
        ).order_by('-CreatedAt', '-ExpenseId')

        results = []
        for exp in expenses:
            results.append({
                'id': f"EXP-{exp.ExpenseId}",
                'expense_id': exp.ExpenseId,
                'category': exp.Category,
                'title': exp.Category,
                'amount': float(exp.Amount or 0),
                'payment_mode': exp.PaymentMode or 'Cash',
                'paymentMethod': exp.PaymentMode or 'Cash',
                'notes': exp.Notes or '',
                'time': exp.CreatedAt.strftime('%I:%M %p') if exp.CreatedAt else '',
            })
        return Response(results)

    @action(detail=False, methods=['post'], url_path='create_expense')
    def create_expense(self, request):
        """
        Logs a driver trip expense and writes a double-entry Voucher debiting Travelling Expense (Ledger 31).
        """
        allocation_id = request.data.get('allocation_id')
        if not allocation_id:
            return Response({'detail': 'allocation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=allocation_id).select_related('Route', 'Vehicle', 'Driver').first()
        if not alloc:
            return Response({'detail': 'Allocation not found.'}, status=status.HTTP_404_NOT_FOUND)

        # Shift locked verification: Once shift ends and is submitted, driver cannot record new expenses
        latest_dn = DeliveryNote.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=alloc.RouteVehicleDriverId
        ).order_by('-DeliveryNoteId').first()

        if latest_dn and latest_dn.Status in ['COMPLETED', 'PENDING_APPROVAL']:
            return Response({
                'detail': 'Cannot record expense: Shift has ended and is awaiting approval or settled. Please wait for a new load allocation.'
            }, status=status.HTTP_400_BAD_REQUEST)

        category = request.data.get('category') or request.data.get('title') or 'Other'
        try:
            amount = Decimal(str(request.data.get('amount', 0)))
        except Exception:
            return Response({'detail': 'Invalid amount.'}, status=status.HTTP_400_BAD_REQUEST)

        if amount <= 0:
            return Response({'detail': 'Amount must be greater than zero.'}, status=status.HTTP_400_BAD_REQUEST)

        payment_mode = request.data.get('payment_method') or request.data.get('payment_mode') or 'Cash'
        notes = request.data.get('notes') or ''

        with transaction.atomic():
            # DO NOT post Payment or Voucher here! Only create RouteExpense.
            # Financial accounting vouchers are posted only upon End-Shift settlement approval.
            exp = RouteExpense.objects.create(
                CompanyId=company_id,
                Route=alloc.Route,
                RouteVehicleDriver=alloc,
                Driver=alloc.Driver,
                Vehicle=alloc.Vehicle,
                Payment=None,
                ExpenseDate=date.today(),
                Category=category,
                Amount=amount,
                PaymentMode=payment_mode,
                Notes=notes,
            )

        return Response({
            'success': True,
            'id': f"EXP-{exp.ExpenseId}",
            'expense_id': exp.ExpenseId,
            'category': exp.Category,
            'title': exp.Category,
            'amount': float(exp.Amount),
            'payment_mode': exp.PaymentMode,
            'paymentMethod': exp.PaymentMode,
            'notes': exp.Notes,
            'time': exp.CreatedAt.strftime('%I:%M %p') if exp.CreatedAt else '',
        }, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='delete_expense')
    def delete_driver_expense(self, request):
        expense_id = request.data.get('expense_id') or request.data.get('id')
        if not expense_id:
            return Response({'detail': 'expense_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        clean_id = str(expense_id).replace('EXP-', '').replace('PMT-', '')
        try:
            exp = RouteExpense.objects.get(ExpenseId=clean_id)
            with transaction.atomic():
                if exp.Payment:
                    pmt = exp.Payment
                    affected_ledgers = set()
                    if pmt.PartyLedger:
                        affected_ledgers.add(pmt.PartyLedger.LedgerId)
                    for pl in pmt.lines.all():
                        if pl.Ledger:
                            affected_ledgers.add(pl.Ledger.LedgerId)
                    vouchers = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=pmt.PaymentId)
                    for v in vouchers:
                        v.lines.all().delete()
                    vouchers.delete()
                    pmt.lines.all().delete()
                    pmt.delete()
                    if affected_ledgers:
                        sync_ledger_balances(*affected_ledgers)
                exp.delete()
            return Response({'success': True})
        except RouteExpense.DoesNotExist:
            return Response({'detail': 'Expense not found.'}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=False, methods=['post', 'delete'], url_path='cancel_sale')
    def cancel_sale(self, request):
        """
        Cancels a sale:
        1. Restores van inventory by reversing StockMovements.
        2. Sets Sales status to CANCELLED.
        3. Cancels financial Voucher and recalibrates ledger balances.
        """
        ticket_id = request.data.get('ticket_id') or request.query_params.get('ticket_id')
        sales_id = request.data.get('sales_id')
        if not ticket_id and not sales_id:
            return Response({'success': False, 'message': 'ticket_id or sales_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        with transaction.atomic():
            sale = None
            is_trec_ticket = bool(ticket_id and str(ticket_id).strip().upper().startswith('TREC-'))
            if sales_id and not is_trec_ticket:
                sale = Sales.objects.filter(CompanyId=company_id, SalesId=sales_id).first()
            if not sale and ticket_id and not is_trec_ticket:
                clean_tid = str(ticket_id).strip()
                candidates = [clean_tid]
                if clean_tid.upper().startswith('INV-'):
                    candidates.extend([f"DT-{clean_tid[4:]}", f"BT-{clean_tid[4:]}"])
                elif clean_tid.upper().startswith('DT-'):
                    candidates.extend([f"INV-{clean_tid[3:]}", f"BT-{clean_tid[3:]}"])
                elif clean_tid.upper().startswith('BT-'):
                    candidates.extend([f"INV-{clean_tid[3:]}", f"DT-{clean_tid[3:]}"])

                sale = Sales.objects.filter(
                    Q(SalesNo__in=candidates) | Q(InvoiceNo__in=candidates) | Q(SalesNo__iexact=clean_tid) | Q(InvoiceNo__iexact=clean_tid),
                    CompanyId=company_id,
                    Status__in=['LIVE', 'PENDING', 'PENDING_APPROVAL']
                ).order_by('-SalesId').first()
                if not sale:
                    sale = Sales.objects.filter(
                        Q(SalesNo__in=candidates) | Q(InvoiceNo__in=candidates) | Q(SalesNo__iexact=clean_tid) | Q(InvoiceNo__iexact=clean_tid),
                        CompanyId=company_id
                    ).order_by('-SalesId').first()

            if sale and (sale.IsApproved or sale.Status in ['COMPLETED', 'SETTLED']):
                return Response({'success': False, 'message': 'Cannot cancel an already settled/approved sale.'}, status=status.HTTP_400_BAD_REQUEST)

            t_nos = []
            if sale:
                if sale.SalesNo:
                    t_nos.append(sale.SalesNo)
                if sale.InvoiceNo:
                    t_nos.append(sale.InvoiceNo)
            if ticket_id and ticket_id not in t_nos:
                t_nos.append(str(ticket_id).strip())

            # 1. Reverse StockMovement
            deleted_count, _ = StockMovement.objects.filter(
                CompanyId=company_id,
                TransactionNo__in=t_nos
            ).delete()

            # 2. Cancel Sale record (or remove standalone temporary Payment receipt)
            if sale:
                sale.Status = 'CANCELLED'
                sale.save(update_fields=['Status'])
                rollback_sale_advance_adjustments(sale)

                affected = {24, 56}
                if sale.CustomerLedger_id:
                    affected.add(sale.CustomerLedger_id)

                # 3. Clean up Vouchers for Sale
                vouchers = Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Sales', ReferenceId=sale.SalesId)
                for v in vouchers:
                    affected.update(v.lines.values_list('Ledger_id', flat=True))
                    v.lines.all().delete()
                vouchers.delete()

                # 4. Completely remove linked temporary Payments, Allocations & Vouchers so deleted sales never remain in Receipts/Collections
                affected.update(find_and_remove_payments_for_sale(sale, company_id=company_id, delete_record=True))
                BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=sale.SalesId).delete()
                sync_ledger_balances(*[lid for lid in affected if lid])
            elif ticket_id:
                clean_tid = str(ticket_id).strip()
                pmt = (
                    Payment.objects.filter(ReferenceNumber__iexact=clean_tid).first()
                    or Payment.objects.filter(PaymentNo__iexact=clean_tid).first()
                    or Payment.objects.filter(Narration__icontains=clean_tid).first()
                )
                if not pmt and clean_tid.upper().startswith('TREC-'):
                    try:
                        p_id = int(clean_tid.upper().replace('TREC-', ''))
                        pmt = Payment.objects.filter(PaymentId=p_id).first()
                    except Exception:
                        pass
                if pmt:
                    if str(pmt.Status).upper() in ['SETTLED', 'APPROVED']:
                        return Response({'success': False, 'message': 'Cannot cancel an already settled/approved receipt.'}, status=status.HTTP_400_BAD_REQUEST)
                    affected = cleanup_payment_records(pmt, company_id=company_id, delete_record=True)
                    affected.update({24, 56})
                    sync_ledger_balances(*[lid for lid in affected if lid])
                elif deleted_count == 0:
                    return Response(
                        {'success': False, 'message': f'Sale or receipt "{ticket_id}" not found on server.'},
                        status=status.HTTP_404_NOT_FOUND
                    )

        target_display = (sale.InvoiceNo or sale.SalesNo) if sale else ticket_id
        return Response({
            'success': True,
            'message': f'Sale {target_display} cancelled and stock successfully restored ({deleted_count} movements reversed).'
        })

    @action(detail=False, methods=['post', 'put', 'patch'], url_path='update_sale')
    def update_sale(self, request):
        """
        Allows driver or admin to correct a mistyped sale amount, payment method, or quantities.
        Synchronously updates Sales, SalesLine, StockMovement, and Voucher.
        """
        data = request.data
        ticket_id = data.get('ticket_id') or data.get('ticketId')
        sales_id = data.get('sales_id') or data.get('SalesId')
        raw_paid = data.get('amount_collected') if data.get('amount_collected') is not None else data.get('paid_amount')
        if raw_paid is None and data.get('amount') is not None:
            raw_paid = data.get('amount')
        try:
            collected_amount = Decimal(str(raw_paid or 0)) if raw_paid is not None else Decimal('0.00')
            new_payment_method = data.get('payment_method') or data.get('paymentMethod')
            cash_amount = Decimal(str(data.get('cash_amount') or 0))
            upi_amount = Decimal(str(data.get('upi_amount') or 0))
        except Exception:
            return Response(
                {'success': False, 'message': 'Invalid numeric payment amount.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if collected_amount < Decimal('0.00') or cash_amount < Decimal('0.00') or upi_amount < Decimal('0.00'):
            return Response(
                {'success': False, 'message': 'Payment amounts cannot be negative.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        raw_items = data.get('items')
        if raw_items is None:
            items = []
        elif not isinstance(raw_items, list):
            return Response({'success': False, 'message': 'items must be a list.'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            items = raw_items
        for item in items:
            if not isinstance(item, dict):
                return Response({'success': False, 'message': 'Each item must be an object.'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                i_qty = Decimal(str(item.get('qty') or item.get('quantity') or item.get('deliveryQty') or 0))
                i_emp = Decimal(str(item.get('empty_qty') or item.get('emptyReturnQty') or item.get('empty_quantity') or 0))
                raw_rate = item.get('rate')
                if raw_rate is None:
                    raw_rate = item.get('unit_price')
                if raw_rate is None:
                    raw_rate = item.get('price')
                i_rate = Decimal(str(raw_rate or 0))
            except Exception:
                return Response({'success': False, 'message': 'Invalid numeric item quantity, empty quantity, or rate.'}, status=status.HTTP_400_BAD_REQUEST)
            if i_qty < Decimal('0.00') or i_emp < Decimal('0.00') or i_rate < Decimal('0.00'):
                return Response({'success': False, 'message': 'Item quantity, empty quantity, and rate cannot be negative.'}, status=status.HTTP_400_BAD_REQUEST)
        company_id = getattr(request.user, 'CompanyId', 1) or 1

        sale = None
        if sales_id:
            try:
                s_id_int = int(sales_id)
                sale = Sales.objects.filter(SalesId=s_id_int).first()
            except (ValueError, TypeError):
                pass

        if not sale and ticket_id:
            clean_ticket = str(ticket_id).strip()
            candidates = [clean_ticket]
            if clean_ticket.startswith('INV-'):
                candidates.extend([f"DT-{clean_ticket[4:]}", f"BT-{clean_ticket[4:]}"])
            elif clean_ticket.startswith('DT-'):
                candidates.extend([f"INV-{clean_ticket[3:]}", f"BT-{clean_ticket[3:]}"])
            elif clean_ticket.startswith('BT-'):
                candidates.extend([f"INV-{clean_ticket[3:]}", f"DT-{clean_ticket[3:]}"])

            sale = (
                Sales.objects.filter(CompanyId=company_id, SalesNo__in=candidates).first()
                or Sales.objects.filter(SalesNo__in=candidates).first()
                or Sales.objects.filter(InvoiceNo__in=candidates).first()
            )

        # Check if the record is a standalone Payment receipt (e.g. TREC-xxx or RCPT-xxx)
        pmt = None
        if not sale and ticket_id:
            clean_ticket = str(ticket_id).strip()
            pmt = (
                Payment.objects.filter(ReferenceNumber=clean_ticket).first()
                or Payment.objects.filter(PaymentNo=clean_ticket).first()
            )
            if not pmt and clean_ticket.startswith('TREC-'):
                try:
                    p_id = int(clean_ticket.replace('TREC-', ''))
                    pmt = Payment.objects.filter(PaymentId=p_id).first()
                except Exception:
                    pass
            if not pmt and clean_ticket.startswith('RCPT-'):
                pmt = Payment.objects.filter(Narration__icontains=clean_ticket).first()

        if not sale and not pmt:
            return Response({'success': False, 'message': 'Sale or Receipt record not found.'}, status=status.HTTP_404_NOT_FOUND)

        cash_led = (
            Ledger.objects.filter(LedgerId=24).first() or
            Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first() or
            Ledger.objects.filter(Group__GroupName__icontains='Cash').first()
        )
        bank_led = (
            Ledger.objects.filter(LedgerId=56).first() or
            Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Bank').first() or
            Ledger.objects.filter(Group__GroupName__icontains='Bank').first() or
            cash_led
        )

        # Handle updating standalone Payment receipt directly
        if pmt and not sale:
            if str(pmt.Status).upper() in ['SETTLED', 'APPROVED']:
                return Response({'success': False, 'message': 'Cannot edit an already settled/approved receipt.'}, status=status.HTTP_400_BAD_REQUEST)
            with transaction.atomic():
                pm_upper = (new_payment_method or 'CASH').upper()
                is_split = pm_upper == 'SPLIT'
                if is_split and (cash_amount > 0 or upi_amount > 0):
                    pmt.Amount = cash_amount + upi_amount
                else:
                    pmt.Amount = collected_amount

                pmt.lines.all().delete()
                safe_sync_sequence('PaymentLine', 'PaymentLineId')
                if is_split and (cash_amount > 0 or upi_amount > 0):
                    c_amt = cash_amount if cash_amount > 0 else (pmt.Amount - upi_amount)
                    u_amt = upi_amount if upi_amount > 0 else (pmt.Amount - cash_amount)
                    if c_amt > 0 and cash_led:
                        PaymentLine.objects.create(Payment=pmt, LineNo=1, PaymentMode='Cash', Ledger=cash_led, Amount=c_amt, Narration=pmt.Narration)
                    if u_amt > 0 and bank_led:
                        PaymentLine.objects.create(Payment=pmt, LineNo=2, PaymentMode='Bank', Ledger=bank_led, Amount=u_amt, Narration=pmt.Narration)
                else:
                    p_mode = 'Bank' if ('UPI' in pm_upper or 'BANK' in pm_upper or 'ONLINE' in pm_upper) else 'Cash'
                    target_led = bank_led if p_mode == 'Bank' else cash_led
                    PaymentLine.objects.create(Payment=pmt, LineNo=1, PaymentMode=p_mode, Ledger=target_led or pmt.PartyLedger, Amount=pmt.Amount, Narration=pmt.Narration)

                pmt.save()
                allocate_receipt_to_pending_bills_or_advance(pmt, company_id)

                existing_vch = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=pmt.PaymentId).first()
                if existing_vch:
                    existing_vch.lines.all().delete()
                    for idx, pline in enumerate(pmt.lines.all(), 1):
                        VoucherLine.objects.create(
                            Voucher=existing_vch, LineNo=idx, Ledger_id=pline.Ledger_id,
                            DebitAmount=pline.Amount, CreditAmount=Decimal('0.00'), Narration=f"{pline.PaymentMode} Receipt"
                        )
                    if pmt.PartyLedger:
                        VoucherLine.objects.create(
                            Voucher=existing_vch, LineNo=pmt.lines.count() + 1,
                            Ledger=pmt.PartyLedger, DebitAmount=Decimal('0.00'),
                            CreditAmount=pmt.Amount, Narration="Collection receipt"
                        )

                affected_ledgers = {24, 56}
                if pmt.PartyLedger_id:
                    affected_ledgers.add(pmt.PartyLedger_id)
                sync_ledger_balances(*affected_ledgers)

            return Response({
                'success': True,
                'message': f'Receipt {ticket_id} successfully updated.',
                'data': {
                    'salesId': None,
                    'ticketId': ticket_id,
                    'amount': float(pmt.Amount),
                    'grandTotal': float(pmt.Amount),
                    'paidAmount': float(pmt.Amount),
                    'paymentMethod': new_payment_method or 'Cash',
                    'totalCylinders': 0,
                    'totalEmpties': 0,
                }
            })

        if sale.IsApproved or str(sale.Status or '').upper() in ['SETTLED', 'APPROVED', 'COMPLETED']:
            return Response({'success': False, 'message': 'Cannot edit an already settled/approved sale.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            old_amount = sale.GrandTotal
            old_paid = sale.PaidAmount or Decimal('0.00')
            old_pm = sale.PaymentMethod

            # Determine who edited
            editor_name = 'Admin'
            if request.user and request.user.is_authenticated:
                editor_name = getattr(request.user, 'Username', None) or getattr(request.user, 'username', None) or 'User'
                if hasattr(request.user, 'DriverId') and request.user.DriverId:
                    drv = Driver.objects.filter(DriverId=request.user.DriverId).first()
                    if drv:
                        editor_name = f"{drv.DriverName} (Driver)"
            elif sale.DriverName:
                editor_name = f"{sale.DriverName} (Driver)"

            if new_payment_method:
                sale.PaymentMethod = new_payment_method

            cust_label = sale.CustomerLedger.LedgerName if sale.CustomerLedger else (sale.CustomerName or 'Direct Customer')
            is_split = (new_payment_method or sale.PaymentMethod or '').strip().upper() == 'SPLIT'
            is_credit = (new_payment_method or sale.PaymentMethod or '').strip().upper() == 'CREDIT'

            # 1. Update lines if items are provided (to establish real bill gross total)
            tot_deliv = Decimal('0')
            tot_empty = Decimal('0')
            tot_taxable = Decimal('0')
            tot_cgst = Decimal('0')
            tot_sgst = Decimal('0')
            tot_gross = Decimal('0')

            if items:
                sale.lines.all().delete()
                for idx, item in enumerate(items, 1):
                    p_id = item.get('product_id') or item.get('productId') or item.get('ProductId')
                    qty = Decimal(str(item.get('qty') or item.get('quantity') or item.get('deliveryQty') or 0))
                    empty_qty = Decimal(str(item.get('empty_qty') or item.get('emptyReturnQty') or item.get('empty_quantity') or 0))
                    rate = Decimal(str(item.get('rate') or item.get('price') or 0))
                    prod = Product.objects.filter(ProductId=p_id).first() if p_id else None
                    if not prod:
                        continue
                    _cat_n = prod.Category.CategoryName.lower() if (prod.Category and prod.Category.CategoryName) else ''
                    _p_n = (prod.ProductName or '').lower()
                    _is_cyl = ('cylinder' in _cat_n) or ('cylinder' in _p_n) or ('kg' in _p_n) or ('lpg' in _p_n)
                    if _is_cyl:
                        tot_deliv += qty
                        tot_empty += empty_qty

                    cust = sale.CustomerLedger
                    cust_special_rate = None
                    if cust:
                        cpp = CustomerProductPrice.objects.filter(CustomerLedger=cust, Product=prod).first()
                        if cpp and cpp.SpecialPrice and cpp.SpecialPrice > Decimal('0.00'):
                            cust_special_rate = Decimal(str(cpp.SpecialPrice))
                    default_prod_rate = Decimal(str(prod.SalesPrice or '0.00'))
                    if cust_special_rate is not None and (rate <= Decimal('0.00') or rate == default_prod_rate):
                        gross_unit = cust_special_rate
                    else:
                        gross_unit = rate if rate > Decimal('0.00') else default_prod_rate
                    line_gross = qty * gross_unit
                    raw_item_gst = item.get('tax_percent') or item.get('TaxPercent') or item.get('gst_pct') or item.get('gstPercentage')
                    _pn_l = (prod.ProductName or '').lower()
                    _cn_l = prod.Category.CategoryName.lower() if (prod.Category and prod.Category.CategoryName) else ''
                    _is_srv_line = any(k in _pn_l for k in ('connection charge', 'connection fee', 'fitting', 'installation', 'labor', 'labour')) or ('service' in _cn_l)
                    if _is_srv_line:
                        gst_p = Decimal('0.00')
                    elif raw_item_gst is not None and str(raw_item_gst).strip() != '':
                        gst_p = Decimal(str(raw_item_gst))
                    else:
                        gst_p = Decimal(str(prod.GSTPercentage or '0.00'))

                    is_intra = (not cust or not cust.StateId or cust.StateId in [12, 32])
                    if gst_p > 0 and line_gross > 0:
                        tfactor = Decimal('1.00') + (gst_p / Decimal('100.00'))
                        line_taxable = (line_gross / tfactor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        unit_taxable = (gross_unit / tfactor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        line_tax = line_gross - line_taxable
                        if is_intra:
                            line_cgst = (line_tax / Decimal('2.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                            line_sgst = line_tax - line_cgst
                        else:
                            line_cgst = Decimal('0.00')
                            line_sgst = Decimal('0.00')
                    else:
                        line_taxable = line_gross
                        unit_taxable = gross_unit
                        line_tax = Decimal('0.00')
                        line_cgst = Decimal('0.00')
                        line_sgst = Decimal('0.00')

                    tot_taxable += line_taxable
                    tot_cgst += line_cgst
                    tot_sgst += line_sgst
                    tot_gross += line_gross

                    SalesLine.objects.create(
                        Sales=sale,
                        LineNo=idx,
                        Product=prod,
                        ProductName=prod.ProductName,
                        Unit=prod.Unit,
                        SalesPrice=unit_taxable,
                        TaxPercent=gst_p,
                        TaxAmount=line_tax,
                        Quantity=qty,
                        EmptyQuantity=empty_qty,
                        Total=line_gross,
                        CompanyId=company_id
                    )

                sale.TotalDeliveredQty = tot_deliv
                sale.TotalEmptyQty = tot_empty
                sale.SubTotal = tot_taxable
                sale.TaxAmount = tot_cgst + tot_sgst
                if tot_gross > 0:
                    sale.GrandTotal = tot_gross
            else:
                # Recalculate bill total from existing product lines to ensure real goods amount is never lost
                existing_lines = list(sale.lines.all())
                if existing_lines:
                    tot_gross = sum(Decimal(str(l.Total or 0)) for l in existing_lines)
                    tot_taxable = sum(Decimal(str(l.SalesPrice or 0)) * Decimal(str(l.Quantity or 0)) for l in existing_lines)
                    tot_tax = sum(Decimal(str(l.TaxAmount or 0)) for l in existing_lines)
                    if tot_gross > Decimal('0.00'):
                        sale.GrandTotal = tot_gross
                        sale.SubTotal = tot_taxable if tot_taxable > Decimal('0.00') else (tot_gross - tot_tax)
                        sale.TaxAmount = tot_tax

            # Re-sync StockMovement for this ticket (both when items are updated and when recalculating)
            tx_nos = [t for t in [sale.SalesNo, sale.InvoiceNo] if t]
            if tx_nos:
                StockMovement.objects.filter(CompanyId=company_id, TransactionNo__in=tx_nos).delete()
            customer_name = sale.CustomerLedger.LedgerName if sale.CustomerLedger else 'Customer'
            for line in sale.lines.all():
                _lp = line.Product
                _lcat = (_lp.Category.CategoryName.lower() if (_lp and _lp.Category and _lp.Category.CategoryName) else '')
                _lnm = (_lp.ProductName.lower() if (_lp and _lp.ProductName) else (line.ProductName or '').lower())
                _l_is_service = ('service' in _lcat) or ('fitting' in _lnm) or ('installation' in _lnm) or ('labor' in _lnm) or ('labour' in _lnm) or ('connection charge' in _lnm) or ('connection fee' in _lnm)
                _l_is_cyl = ('cylinder' in _lcat) or ('cylinder' in _lnm) or ('kg' in _lnm) or ('lpg' in _lnm)
                if line.Quantity > 0 and not _l_is_service:
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=line.Product,
                        Unit=line.Unit or line.Product.Unit,
                        RouteVehicleDriverId=sale.RouteVehicleDriver_id,
                        TransactionType='VAN_SALE',
                        ReferenceId=int(sale.CustomerLedger_id or 0),
                        TransactionNo=sale.SalesNo,
                        TransactionDate=sale.SalesDate,
                        InQty=Decimal('0.00'),
                        OutQty=line.Quantity,
                        OutCostRate=line.SalesPrice,
                        OutCostAmount=line.Total,
                        Narration=f"Sold to {customer_name} | {sale.PaymentMethod} | Amount: {sale.GrandTotal}"
                    )
                if line.EmptyQuantity > 0 and _l_is_cyl:
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=line.Product,
                        Unit=line.Unit or line.Product.Unit,
                        RouteVehicleDriverId=sale.RouteVehicleDriver_id,
                        TransactionType='VAN_EMPTY_RETURN',
                        ReferenceId=int(sale.CustomerLedger_id or 0),
                        TransactionNo=sale.SalesNo,
                        TransactionDate=sale.SalesDate,
                        InQty=line.EmptyQuantity,
                        OutQty=Decimal('0.00'),
                        InCostRate=Decimal('0.00'),
                        InCostAmount=Decimal('0.00'),
                        Narration=f"Empty Return from {customer_name}"
                    )

            # 2. Correctly set PaidAmount without overwriting GrandTotal
            is_empty_return = (
                (new_payment_method or '').strip().lower() == 'empty return'
                or str(sale.SalesNo or '').upper().startswith('EMTRTN')
                or str(sale.InvoiceNo or '').upper().startswith('EMTRTN')
                or (
                    Decimal(str(sale.GrandTotal or 0)) == Decimal('0.00')
                    and Decimal(str(sale.TotalDeliveredQty or 0)) == Decimal('0.00')
                    and Decimal(str(sale.TotalEmptyQty or 0)) > Decimal('0.00')
                )
            )
            if is_empty_return:
                sale.PaidAmount = Decimal('0.00')
                sale.PaymentMethod = 'Empty Return'
                sale.Notes = f"Empty Return | Customer: {cust_label}"
                split_breakdown = ""
            elif is_credit:
                sale.PaidAmount = Decimal('0.00')
                sale.PaymentMethod = 'Credit'
                sale.Notes = f"Payment: CREDIT | Customer: {cust_label}"
                split_breakdown = ""
            elif collected_amount == Decimal('0.00') and not is_split:
                return Response(
                    {'success': False, 'message': f"Collected amount must be greater than 0 for {new_payment_method or 'Cash/UPI'}. Select Credit for unpaid sales."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            elif is_split:
                split_sum = cash_amount + upi_amount
                effective_split = split_sum if split_sum > Decimal('0.00') else collected_amount
                if cash_amount == Decimal('0.00') and upi_amount == Decimal('0.00') and effective_split > Decimal('0.00'):
                    cash_amount = (effective_split / Decimal('2.00')).quantize(Decimal('0.01'))
                    upi_amount = effective_split - cash_amount
                sale.PaidAmount = effective_split
                sale.PaymentMethod = 'Split'
                sale.Notes = f"Payment: SPLIT (Cash: ₹{cash_amount:,.2f}, UPI: ₹{upi_amount:,.2f}) | Customer: {cust_label}"
                split_breakdown = f" (Cash: ₹{cash_amount:,.2f}, Bank: ₹{upi_amount:,.2f})"
            else:
                sale.PaidAmount = collected_amount
                sale.PaymentMethod = new_payment_method or sale.PaymentMethod or 'Cash'
                sale.Notes = f"Payment: {sale.PaymentMethod} | Customer: {cust_label}"
                split_breakdown = ""

            sale.IsEdited = True
            sale.EditedBy = editor_name
            sale.EditedAt = timezone.now()
            default_reason = f"Amount modified: Paid ₹{sale.PaidAmount}{split_breakdown} (was ₹{old_paid}), Bill Total ₹{sale.GrandTotal}"
            sale.EditReason = data.get('reason') or data.get('edit_reason') or default_reason
            sale.save()

            SaleEditHistory.objects.create(
                Sales=sale,
                EditedBy=editor_name,
                EditedAt=timezone.now(),
                OldGrandTotal=old_amount,
                NewGrandTotal=sale.GrandTotal,
                OldPaymentMethod=old_pm,
                NewPaymentMethod=sale.PaymentMethod,
                Notes=sale.EditReason,
                CompanyId=company_id
            )

            # 3. Synchronize Payment records, Billwise Allocations & Vouchers
            linked_pmt = Payment.objects.filter(
                Q(Narration__icontains=sale.SalesNo) | (Q(Narration__icontains=sale.InvoiceNo) if sale.InvoiceNo else Q())
            ).first()

            if not linked_pmt:
                bill_refs = [sale.SalesNo]
                if sale.InvoiceNo:
                    bill_refs.append(sale.InvoiceNo)
                bwa = BillwiseAllocation.objects.filter(
                    ReferenceTable__in=['Receipt', 'Payment'],
                    BillReference__in=bill_refs
                ).first()
                if bwa and bwa.ReferenceId:
                    linked_pmt = Payment.objects.filter(PaymentId=bwa.ReferenceId).first()

            if sale.PaidAmount and sale.PaidAmount > Decimal('0.00'):
                safe_sync_sequence('Payment', 'PaymentId')
                safe_sync_sequence('PaymentLine', 'PaymentLineId')
                safe_sync_sequence('BillwiseAllocation', 'BillwiseAllocationId')
                bill_ref = sale.InvoiceNo or sale.SalesNo
                driver_n = sale.DriverName or ''
                route_n = sale.RouteName or ''
                pay_narr = f"Sales Receipt for {bill_ref} | Driver: {driver_n} | Route: {route_n}"

                if not linked_pmt:
                    trec_no = get_next_temp_receipt_number()
                    linked_pmt = Payment.objects.create(
                        PartyLedger=sale.CustomerLedger,
                        Amount=sale.PaidAmount,
                        Narration=pay_narr,
                        PaymentNo=None,
                        ReferenceNumber=trec_no,
                        Status='PENDING',
                        DeliveryNoteId=sale.RouteTripId,
                        GodownId=sale.GodownId,
                    )
                else:
                    linked_pmt.Amount = sale.PaidAmount
                    linked_pmt.Narration = pay_narr
                    linked_pmt.PartyLedger = sale.CustomerLedger
                    if sale.RouteTripId and not linked_pmt.DeliveryNoteId:
                        linked_pmt.DeliveryNoteId = sale.RouteTripId

                linked_pmt.lines.all().delete()
                pm_upper = (new_payment_method or sale.PaymentMethod or 'CASH').upper()
                if is_split and (cash_amount > 0 or upi_amount > 0):
                    c_amt = cash_amount if cash_amount > 0 else (sale.PaidAmount - upi_amount)
                    u_amt = upi_amount if upi_amount > 0 else (sale.PaidAmount - cash_amount)
                    if (c_amt + u_amt) != sale.PaidAmount:
                        c_amt = min(sale.PaidAmount, c_amt)
                        u_amt = max(Decimal('0.00'), sale.PaidAmount - c_amt)
                    if c_amt > 0 and cash_led:
                        PaymentLine.objects.create(Payment=linked_pmt, LineNo=1, PaymentMode='Cash', Ledger=cash_led, Amount=c_amt, Narration=linked_pmt.Narration)
                    if u_amt > 0 and bank_led:
                        PaymentLine.objects.create(Payment=linked_pmt, LineNo=2, PaymentMode='Bank', Ledger=bank_led, Amount=u_amt, Narration=linked_pmt.Narration)
                else:
                    p_mode = 'Bank' if ('UPI' in pm_upper or 'BANK' in pm_upper or 'ONLINE' in pm_upper) else 'Cash'
                    target_led = bank_led if p_mode == 'Bank' else cash_led
                    PaymentLine.objects.create(Payment=linked_pmt, LineNo=1, PaymentMode=p_mode, Ledger=target_led or sale.CustomerLedger, Amount=sale.PaidAmount, Narration=linked_pmt.Narration)
                linked_pmt.save()

                # Link ALL payment lines (Cash + Bank for Split) strictly to THIS sale (and ADVANCE for any overpayment)
                BillwiseAllocation.objects.filter(
                    ReferenceTable__in=['Receipt', 'Payment'],
                    ReferenceId=linked_pmt.PaymentId
                ).delete()
                gross_sale_total = Decimal(str(sale.GrandTotal or 0))
                remaining_sale_alloc = gross_sale_total if gross_sale_total > Decimal('0.00') else Decimal('0.00')
                for pline in linked_pmt.lines.all().order_by('LineNo', 'PaymentLineId'):
                    line_amt = Decimal(str(pline.Amount or 0))
                    if line_amt <= Decimal('0.00'):
                        continue
                    alloc_here = min(line_amt, remaining_sale_alloc)
                    excess_here = max(Decimal('0.00'), line_amt - alloc_here)
                    remaining_sale_alloc = max(Decimal('0.00'), remaining_sale_alloc - alloc_here)
                    if alloc_here > Decimal('0.00'):
                        BillwiseAllocation.objects.create(
                            PaymentLine=pline,
                            ReferenceTable='Receipt',
                            ReferenceId=linked_pmt.PaymentId,
                            BillType='SALES',
                            BillReference=bill_ref,
                            BillDate=sale.SalesDate,
                            AllocationType='Against Reference',
                            AllocatedAmount=alloc_here,
                            CompanyId=company_id
                        )
                    if excess_here > Decimal('0.00'):
                        BillwiseAllocation.objects.create(
                            PaymentLine=pline,
                            ReferenceTable='Receipt',
                            ReferenceId=linked_pmt.PaymentId,
                            BillType='ADVANCE',
                            BillReference='ADVANCE',
                            BillDate=sale.SalesDate,
                            AllocationType='Advance',
                            AllocatedAmount=excess_here,
                            CompanyId=company_id
                        )

                existing_vch = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=linked_pmt.PaymentId).first()
                if existing_vch:
                    existing_vch.lines.all().delete()
                    for idx, pline in enumerate(linked_pmt.lines.all(), 1):
                        VoucherLine.objects.create(
                            Voucher=existing_vch, LineNo=idx, Ledger_id=pline.Ledger_id,
                            DebitAmount=pline.Amount, CreditAmount=Decimal('0.00'), Narration=f"{pline.PaymentMode} Receipt for {bill_ref}"
                        )
                    if sale.CustomerLedger:
                        VoucherLine.objects.create(
                            Voucher=existing_vch, LineNo=linked_pmt.lines.count() + 1,
                            Ledger=sale.CustomerLedger, DebitAmount=Decimal('0.00'),
                            CreditAmount=sale.PaidAmount, Narration=f"Collection for {bill_ref}"
                        )

                if sale.CustomerLedger:
                    sync_sales_billwise_allocation(sale, None)
            else:
                # PaidAmount is 0 (Unpaid / Credit):
                # Clean up all linked Payments, Receipt lines, Vouchers, and BillwiseAllocations
                linked_pmts = Payment.objects.filter(
                    Q(Narration__icontains=sale.SalesNo) | (Q(Narration__icontains=sale.InvoiceNo) if sale.InvoiceNo else Q())
                )
                bill_refs = [sale.SalesNo]
                if sale.InvoiceNo:
                    bill_refs.append(sale.InvoiceNo)
                bwa_ids = list(BillwiseAllocation.objects.filter(
                    ReferenceTable__in=['Receipt', 'Payment'],
                    BillReference__in=bill_refs
                ).values_list('ReferenceId', flat=True))

                all_pmt_ids = set(linked_pmts.values_list('PaymentId', flat=True)).union(set(bwa_ids))
                if linked_pmt:
                    all_pmt_ids.add(linked_pmt.PaymentId)

                if all_pmt_ids:
                    BillwiseAllocation.objects.filter(ReferenceTable__in=['Receipt', 'Payment'], ReferenceId__in=all_pmt_ids).delete()
                    for pid in all_pmt_ids:
                        pmt = Payment.objects.filter(PaymentId=pid).first()
                        if pmt:
                            pmt.lines.all().delete()
                            vchs = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=pid)
                            for v in vchs:
                                v.lines.all().delete()
                            vchs.delete()
                            pmt.delete()

                BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=sale.SalesId).delete()

            if sale.IsApproved:
                post_sale_voucher(sale, company_id=company_id, sync_balances=False)

            # Synchronize customer and cash/bank ledger balances
            sync_ledger_balances(sale.CustomerLedger_id, 24, 56)

        return Response({
            'success': True,
            'message': f'Sale {sale.SalesNo} successfully updated.',
            'data': {
                'salesId': sale.SalesId,
                'ticketId': sale.SalesNo,
                'amount': float(sale.GrandTotal),
                'grandTotal': float(sale.GrandTotal),
                'paidAmount': float(sale.PaidAmount if sale.PaidAmount is not None else (sale.GrandTotal or 0)),
                'paymentMethod': sale.PaymentMethod,
                'totalCylinders': int(sale.TotalDeliveredQty or 0),
                'totalEmpties': int(sale.TotalEmptyQty or 0),
            }
        })

    @action(detail=False, methods=['post'], url_path='end_shift')
    def end_shift(self, request):
        """
        Driver ends daily shift:
        Submits physical counts of remaining full cylinders, returned empties, and collections.
        Creates EndRouteDriver header and product lines for Godown settlement.
        Shift returns belong strictly in End Allocation and do not pollute manual Receipt Notes.
        """
        data = request.data
        allocation_id = data.get('allocation_id')
        if not allocation_id:
            return Response({'success': False, 'message': 'allocation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=allocation_id).select_related('Route', 'Vehicle', 'Driver').first()
        if not alloc:
            return Response({'success': False, 'message': 'Allocation not found.'}, status=status.HTTP_404_NOT_FOUND)

        remaining_cylinders = data.get('remaining_cylinders', [])
        remaining_other = data.get('remaining_other', [])
        cash_balance = float(data.get('cash_balance') or data.get('cash_collected') or 0)
        bank_balance = float(data.get('bank_balance') or data.get('bank_collected') or 0)

        with transaction.atomic():
            cash_ledger = (
                Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first()
                or Ledger.objects.filter(LedgerId=24).first()
            )
            bank_ledger = (
                Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Bank').first()
                or Ledger.objects.filter(LedgerId=56).first()
            )

            # Mark active DeliveryNote for this driver allocation as PENDING_APPROVAL
            active_dn = DeliveryNote.objects.filter(
                RouteVehicleDriver=alloc,
                CompanyId=company_id,
                Status='LOADED'
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).order_by('-DeliveryNoteId').first()

            if not active_dn:
                active_dn = DeliveryNote.objects.filter(
                    RouteVehicleDriver=alloc,
                    CompanyId=company_id,
                    DeliveryDate=date.today(),
                    Status='PENDING_APPROVAL'
                ).exclude(
                    Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
                ).order_by('-DeliveryNoteId').first()

            if not active_dn:
                has_unsettled_sales = Sales.objects.filter(
                    RouteVehicleDriver=alloc,
                    CompanyId=company_id,
                    Status__in=['LIVE', 'PENDING'],
                ).exists()
                if not has_unsettled_sales:
                    return Response(
                        {
                            'success': False,
                            'error': 'No active loaded shift found to end.',
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                # NEVER pick up an already COMPLETED or SETTLED shift! Create a fresh delivery note.
                dn_no = f"DN-{date.today().strftime('%y%m%d')}-A{alloc.RouteVehicleDriverId}"
                active_dn = DeliveryNote.objects.create(
                    CompanyId=company_id,
                    DeliveryNoteNo=dn_no,
                    DeliveryDate=date.today(),
                    RouteVehicleDriver=alloc,
                    Status='PENDING_APPROVAL',
                    Remarks=f"Shift for {alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else 'Van'}"
                )
            else:
                active_dn.Status = 'PENDING_APPROVAL'
                active_dn.save(update_fields=['Status'])

            dn_id = active_dn.DeliveryNoteId

            # Mark this shift's pending sales as PENDING_APPROVAL
            Sales.objects.filter(
                RouteVehicleDriver=alloc,
                CompanyId=company_id,
                Status__in=['LIVE', 'PENDING']
            ).filter(
                Q(RouteTripId=active_dn.DeliveryNoteId) |
                (Q(RouteTripId__isnull=True) & (
                    Q(CreatedAt__gte=active_dn.CreatedAt) if active_dn.CreatedAt else Q(SalesDate=date.today())
                ))
            ).update(Status='PENDING_APPROVAL')

            # Note: Stock return movements (VAN_UNLOAD_FULL, GODOWN_RETURN_FULL, VAN_UNLOAD_EMPTY, GODOWN_RETURN_EMPTY)
            # are executed strictly upon Godown Admin approval in EndRouteDriverViewSet.settle(),
            # allowing the Admin to verify counts and choose the specific destination or split Godowns.

        return Response({
            'success': True,
            'settlement_id': dn_id,
            'status': 'PENDING',
            'message': 'Shift end request successfully submitted for Godown Admin approval.'
        })

    @action(detail=False, methods=['post'], url_path='process_receipt_note')
    def process_receipt_note(self, request):
        """
        Godown Admin accepts and saves the Receipt Note:
        Transfers remaining stock from Van -> Godown (RouteVehicleDriverId=1).
        """
        receipt_id = request.data.get('receipt_note_id') or request.data.get('delivery_note_id') or request.data.get('receipt_id')
        rn = ReceiptNote.objects.filter(ReceiptNoteId=receipt_id, Status='RECEIPT_PENDING').first()
        if rn:
            company_id = getattr(request.user, 'CompanyId', 1) or 1
            alloc_id = rn.RouteVehicleDriver_id

            target_godown_id = request.data.get('godown_id') or getattr(rn, 'GodownId', None) or getattr(request.user, 'GodownId', None) or 1
            from core.models import Godown
            target_g = Godown.objects.filter(GodownId=target_godown_id, CompanyId=company_id).first()
            target_rvd = (target_g.RouteVehicleDriver_id if target_g and target_g.RouteVehicleDriver_id else (target_g.GodownId if target_g else 1)) or 1
            target_g_name = target_g.GodownName if target_g else 'Godown'

            with transaction.atomic():
                for line in rn.lines.all():
                    qty = line.Quantity
                    if qty > 0:
                        # 1. Van Stock OUT
                        StockMovement.objects.create(
                            CompanyId=company_id,
                            Product=line.Product,
                            Unit=line.Unit,
                            RouteVehicleDriverId=alloc_id,
                            TransactionType='RECEIPT_NOTE_RETURN',
                            ReferenceId=rn.ReceiptNoteId,
                            ReferenceLineId=line.ReceiptNoteLineId,
                            TransactionNo=rn.ReceiptNoteNo,
                            TransactionDate=rn.ReceiptDate,
                            InQty=Decimal('0.00'),
                            OutQty=qty,
                            Narration=f"Shift Return to {target_g_name}: {rn.ReceiptNoteNo}"
                        )
                        # 2. Receiving Godown Stock IN
                        StockMovement.objects.create(
                            CompanyId=company_id,
                            Product=line.Product,
                            Unit=line.Unit,
                            RouteVehicleDriverId=target_rvd,
                            TransactionType='RECEIPT_NOTE_RETURN',
                            ReferenceId=rn.ReceiptNoteId,
                            ReferenceLineId=line.ReceiptNoteLineId,
                            TransactionNo=rn.ReceiptNoteNo,
                            TransactionDate=rn.ReceiptDate,
                            InQty=qty,
                            OutQty=Decimal('0.00'),
                            Narration=f"Shift Inward Stock Acceptance at {target_g_name} ({rn.ReceiptNoteNo})"
                        )

                rn.Status = 'SETTLED'
                rn.save(update_fields=['Status'])

                # Approve sales for this shift and post vouchers to accounts
                sales_to_approve = list(Sales.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver_id=alloc_id,
                    IsApproved=False
                ).exclude(Status='CANCELLED'))
                for s in sales_to_approve:
                    s.IsApproved = True
                    s.Status = 'COMPLETED'
                    s.ApprovedBy = request.user if request.user.is_authenticated else None
                    s.ApprovedAt = timezone.now()
                    s.save(update_fields=['IsApproved', 'Status', 'ApprovedBy', 'ApprovedAt'])
                    post_sale_voucher(s, company_id)

            return Response({
                'success': True,
                'message': f'Receipt Note {rn.ReceiptNoteNo} processed. Stock successfully transferred to Central Godown.'
            })

        # Fallback to DeliveryNote for legacy records
        rn_dn = DeliveryNote.objects.filter(DeliveryNoteId=receipt_id, Status='RECEIPT_PENDING').first()
        if not rn_dn:
            return Response({'success': False, 'message': 'Receipt Note not found or already processed.'}, status=status.HTTP_404_NOT_FOUND)

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        alloc_id = rn_dn.RouteVehicleDriver_id

        with transaction.atomic():
            for line in rn_dn.lines.all():
                qty = line.Quantity
                if qty > 0:
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=line.Product,
                        Unit=line.Unit,
                        RouteVehicleDriverId=alloc_id,
                        TransactionType='RECEIPT_NOTE_RETURN',
                        ReferenceId=rn_dn.DeliveryNoteId,
                        ReferenceLineId=line.DeliveryNoteLineId,
                        TransactionNo=rn_dn.DeliveryNoteNo,
                        TransactionDate=rn_dn.DeliveryDate,
                        InQty=Decimal('0.00'),
                        OutQty=qty,
                        Narration=f"Shift Return to Godown: {rn_dn.DeliveryNoteNo}"
                    )
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=line.Product,
                        Unit=line.Unit,
                        RouteVehicleDriverId=1,
                        TransactionType='RECEIPT_NOTE_RETURN',
                        ReferenceId=rn_dn.DeliveryNoteId,
                        ReferenceLineId=line.DeliveryNoteLineId,
                        TransactionNo=rn_dn.DeliveryNoteNo,
                        TransactionDate=rn_dn.DeliveryDate,
                        InQty=qty,
                        OutQty=Decimal('0.00'),
                        Narration=f"Shift Return from Van {rn_dn.RouteVehicleDriver.Vehicle.VehicleNumber if rn_dn.RouteVehicleDriver and rn_dn.RouteVehicleDriver.Vehicle else ''}"
                    )

            rn_dn.Status = 'SETTLED'
            rn_dn.save(update_fields=['Status'])

            # Approve sales for this shift and post vouchers to accounts
            sales_to_approve = list(Sales.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=alloc_id,
                IsApproved=False
            ).exclude(Status='CANCELLED'))
            for s in sales_to_approve:
                s.IsApproved = True
                s.Status = 'COMPLETED'
                s.ApprovedBy = request.user if request.user.is_authenticated else None
                s.ApprovedAt = timezone.now()
                s.save(update_fields=['IsApproved', 'Status', 'ApprovedBy', 'ApprovedAt'])
                post_sale_voucher(s, company_id)

        return Response({
            'success': True,
            'message': f'Receipt Note {rn_dn.DeliveryNoteNo} processed. Stock successfully transferred to Central Godown.'
        })

    @action(detail=False, methods=['get'], url_path='allocated-products')
    def allocated_products(self, request):
        """
        Fetch the list of cylinder products allocated to a specific van / route allocation.
        Returns product list only (product_id, product_name, unit_name) without counts.
        """
        allocation_id = getattr(request, 'query_params', getattr(request, 'GET', {})).get('allocation_id')
        if not allocation_id:
            return Response([])

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=allocation_id).first()
        if not alloc:
            return Response([])

        prod_ids = set()

        # 1. From recent DeliveryNotes for this allocation
        dn_lines = DeliveryNoteLine.objects.filter(
            DeliveryNote__CompanyId=company_id,
            DeliveryNote__RouteVehicleDriver=alloc
        ).values_list('Product_id', flat=True).distinct()
        prod_ids.update(dn_lines)

        # 2. From StockMovements on this van
        sm_prods = StockMovement.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriverId=alloc.RouteVehicleDriverId
        ).values_list('Product_id', flat=True).distinct()
        prod_ids.update(sm_prods)

        # 3. Fallback: all active cylinder/gas products in system if no prior movement
        if not prod_ids:
            cyl_prods = Product.objects.filter(
                CompanyId=company_id
            ).filter(
                Q(ProductName__icontains='cylinder') |
                Q(ProductName__icontains='kg') |
                Q(Category__CategoryName__icontains='cylinder')
            ).values_list('ProductId', flat=True)[:10]
            prod_ids.update(cyl_prods)

        products = Product.objects.filter(ProductId__in=prod_ids).select_related('Unit', 'Category').order_by('ProductName')
        results = []
        for p in products:
            cat_n = p.Category.CategoryName.lower() if p.Category else ''
            p_n = p.ProductName.lower()
            is_cyl = ('cylinder' in cat_n) or ('cylinder' in p_n) or ('kg' in p_n) or ('lpg' in p_n)
            results.append({
                'product_id': p.ProductId,
                'product_name': p.ProductName,
                'unit_id': p.Unit_id,
                'unit_name': p.Unit.UnitName if p.Unit else 'Unit',
                'is_cylinder': is_cyl,
            })
        return Response(results)




    @action(detail=False, methods=['get', 'post'], url_path='receipt-notes')
    def receipt_notes(self, request):
        """
        Inbound Van Route Receipt Notes (Delegates directly to ReceiptNoteViewSet).
        """
        from .receipt_notes import ReceiptNoteViewSet
        rn_view = ReceiptNoteViewSet()
        rn_view.request = request
        rn_view.format_kwarg = None
        if request.method == 'GET':
            return rn_view.list(request)
        elif request.method == 'POST':
            return rn_view.create(request)

    @action(detail=False, methods=['get'], url_path='last_sync')
    def last_sync(self, request):
        """
        Returns live sync timestamp and delivery count.
        """
        allocation_id = getattr(request, 'query_params', getattr(request, 'GET', {})).get('allocation_id')
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        qs = StockMovement.objects.filter(CompanyId=company_id)
        if allocation_id:
            qs = qs.filter(RouteVehicleDriverId=allocation_id)

        last_mov = qs.order_by('-StockMovementId').first()
        ts = last_mov.CreatedAt.isoformat() if last_mov and hasattr(last_mov, 'CreatedAt') and last_mov.CreatedAt else datetime.now().isoformat()

        del_count = StockMovement.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriverId=allocation_id,
            TransactionType='VAN_SALE',
            TransactionDate=date.today()
        ).values('TransactionNo').distinct().count() if allocation_id else 0

        return Response({
            'last_updated': ts,
            'last_sync_time': datetime.now().strftime("%I:%M %p"),
            'deliveries_count': del_count
        })


