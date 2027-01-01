from ._shared import *
from ._shared import _split_sales_cash_bank

from .auth_views import AuthAnonThrottle

class DriverViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Drivers scoped to the logged-in user's company.
    Excludes internal Godown dummy staff records by default.
    """
    serializer_class = DriverSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        ensure_sales_columns()
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        qs = Driver.objects.filter(CompanyId=company_id).order_by('-DriverId')
        if self.request.query_params.get('include_godowns') != 'true':
            _, godown_driver_ids, _, _ = get_godown_internal_ids(company_id)
            qs = qs.exclude(DriverId__in=godown_driver_ids).exclude(DriverName__icontains='Godown')
        return qs

    def perform_create(self, serializer):
        serializer.save(CompanyId=self.request.user.CompanyId)

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except Exception:
            return Response(
                {"detail": "Cannot delete this driver because it is linked to routes, allocations, or user accounts."},
                status=status.HTTP_400_BAD_REQUEST
            )


class VehicleViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Vehicles scoped to the logged-in user's company.
    Excludes internal Godown depot / storage records by default.
    """
    serializer_class = VehicleSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        ensure_sales_columns()
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        qs = Vehicle.objects.filter(CompanyId=company_id).order_by('-VehicleId')
        if self.request.query_params.get('include_godowns') != 'true':
            _, _, godown_vehicle_ids, _ = get_godown_internal_ids(company_id)
            qs = qs.exclude(VehicleId__in=godown_vehicle_ids).exclude(VehicleNumber__icontains='Godown').exclude(VehicleName__icontains='Godown')
        return qs

    def perform_create(self, serializer):
        serializer.save(CompanyId=self.request.user.CompanyId)

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except Exception:
            return Response(
                {"detail": "Cannot delete this vehicle because it is assigned to active allocations."},
                status=status.HTTP_400_BAD_REQUEST
            )


class RouteViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Routes scoped to the logged-in user's company.
    Excludes internal Godown routes by default.
    """
    serializer_class = RouteSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_permissions(self):
        if getattr(self, 'action', None) in ['trip_sheet_pdf', 'live_details']:
            return [AllowAny()]
        return super().get_permissions()

    def get_queryset(self):
        u = getattr(self.request, 'user', None)
        company_id = getattr(u, 'CompanyId', 1) if u and getattr(u, 'is_authenticated', False) else 1
        if not company_id:
            company_id = 1
        qs = Route.objects.filter(CompanyId=company_id).order_by('-RouteId')
        if self.request.query_params.get('include_godowns') != 'true':
            _, _, _, godown_route_ids = get_godown_internal_ids(company_id)
            qs = qs.exclude(RouteId__in=godown_route_ids).exclude(RouteName__icontains='Godown')
        return qs

    def perform_create(self, serializer):
        serializer.save(CompanyId=self.request.user.CompanyId)

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except Exception:
            return Response(
                {"detail": "Cannot delete this route because it is assigned to active allocations."},
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['get'], url_path='van-management')
    def van_management(self, request):
        """
        Returns a live summary of all routes with their associated van, driver, stock,
        deliveries, and collection data — derived directly from Sales, SalesLine,
        DeliveryNote, and StockMovement records. No dependency on deleted EndRoute tables.
        """
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        today = date.today()

        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''

        routes_qs = (
            Route.objects
            .filter(CompanyId=company_id, IsActive=True)
            .exclude(RouteName__icontains='godown')
            .exclude(RouteId=1)
            .order_by('RouteName')
        )

        result = []
        total_route_count = routes_qs.count()

        for route in routes_qs:
            # Find the most recent active allocation for this route
            alloc = (
                RouteVehicleDriver.objects
                .filter(CompanyId=company_id, Route=route, IsActive=True)
                .select_related('Vehicle', 'Driver')
                .order_by('-RouteVehicleDriverId')
                .first()
            )

            vehicle_number = alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else None
            driver_name = alloc.Driver.DriverName if alloc and alloc.Driver else None
            allocation_id = alloc.RouteVehicleDriverId if alloc else None

            # Check for the latest delivery note for this allocation (scoped to godown if depot manager)
            latest_dn = None
            if allocation_id:
                dn_filter = Q(
                    CompanyId=company_id,
                    RouteVehicleDriver_id=allocation_id,
                    Status__in=['LOADED', 'PENDING_APPROVAL', 'RECEIPT_PENDING']
                )
                if user_godown_id and user_role not in ('Administrator',):
                    dn_filter &= Q(GodownId=user_godown_id)

                latest_dn = DeliveryNote.objects.filter(dn_filter).exclude(
                    Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
                ).order_by('-DeliveryNoteId').first()

            if not latest_dn:
                # No active loaded delivery note. Shift is settled or vehicle is idle.
                # Reset all operational counters to zero until a new delivery note is allocated!
                result.append({
                    'route_id': route.RouteId,
                    'route_name': route.RouteName,
                    'allocation_id': allocation_id,
                    'vehicle_number': vehicle_number or 'Not Assigned',
                    'driver_name': driver_name or 'Not Assigned',
                    'vehicle': {
                        'vehicle_number': vehicle_number or 'Not Assigned',
                    },
                    'driver': {
                        'name': driver_name or 'Not Assigned',
                    },
                    'status': 'idle',
                    'stock': {
                        'filled_quantity': 0.0,
                        'empty_quantity': 0.0,
                        'delivered_quantity': 0.0,
                        'return_quantity': 0.0,
                    },
                    'collection': {
                        'total_collection': 0.0,
                        'cash_collection': 0.0,
                        'bank_collection': 0.0,
                    },
                    'expense': {
                        'total_expense': 0.0,
                        'cash_expense': 0.0,
                        'bank_expense': 0.0,
                        'net_collection': 0.0,
                    },
                    'sales_count': 0,
                    'is_live': False,
                    'as_of': today.isoformat(),
                })
                continue

            # --- ACTIVE LOADED SHIFT ---
            # Find next delivery note for this route to strictly bound this shift's time window
            next_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=allocation_id,
                DeliveryNoteId__gt=latest_dn.DeliveryNoteId
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).order_by('DeliveryNoteId').first()

            # Stock from van_stock logic (use StockMovement for the current active DN)
            filled_qty = 0.0
            empty_qty = 0.0

            first_dn_sm = StockMovement.objects.filter(
                RouteVehicleDriverId=allocation_id,
                ReferenceId=latest_dn.DeliveryNoteId,
                TransactionType='DELIVERY_NOTE'
            ).order_by('StockMovementId').first()

            base_movs = StockMovement.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriverId=allocation_id
            )
            if first_dn_sm:
                base_movs = base_movs.filter(StockMovementId__gte=first_dn_sm.StockMovementId)
            if next_dn:
                next_dn_sm = StockMovement.objects.filter(
                    RouteVehicleDriverId=allocation_id,
                    ReferenceId=next_dn.DeliveryNoteId,
                    TransactionType='DELIVERY_NOTE'
                ).order_by('StockMovementId').first()
                if next_dn_sm:
                    base_movs = base_movs.filter(StockMovementId__lt=next_dn_sm.StockMovementId)

            dn_in = base_movs.filter(TransactionType='DELIVERY_NOTE').aggregate(s=Sum('InQty'))['s'] or Decimal('0')
            if dn_in == 0 and latest_dn:
                dn_in = DeliveryNoteLine.objects.filter(DeliveryNote=latest_dn).aggregate(s=Sum('Quantity'))['s'] or Decimal('0')

            # Sales data strictly for THIS active delivery note shift (starts from zero upon allocation)
            shift_sales_qs = Sales.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=allocation_id,
                CreatedAt__gte=latest_dn.CreatedAt
            ).exclude(Status='CANCELLED')
            if next_dn and next_dn.CreatedAt:
                shift_sales_qs = shift_sales_qs.filter(CreatedAt__lt=next_dn.CreatedAt)

            sale_out = base_movs.filter(TransactionType='VAN_SALE').aggregate(s=Sum('OutQty'))['s'] or Decimal('0')
            if sale_out == 0 and latest_dn:
                sale_out = SalesLine.objects.filter(Sales__in=shift_sales_qs).aggregate(s=Sum('Quantity'))['s'] or Decimal('0')

            unload_full = base_movs.filter(TransactionType='VAN_UNLOAD_FULL').aggregate(s=Sum('OutQty'))['s'] or Decimal('0')
            filled_qty = float(max(Decimal('0'), dn_in - sale_out - unload_full))

            empty_in = base_movs.filter(TransactionType='VAN_EMPTY_RETURN').aggregate(s=Sum('InQty'))['s'] or Decimal('0')
            if empty_in == 0 and latest_dn:
                empty_in = SalesLine.objects.filter(Sales__in=shift_sales_qs).aggregate(s=Sum('EmptyQuantity'))['s'] or Decimal('0')
            empty_out = base_movs.filter(TransactionType='VAN_UNLOAD_EMPTY').aggregate(s=Sum('OutQty'))['s'] or Decimal('0')
            empty_qty = float(max(Decimal('0'), empty_in - empty_out))

            delivered_qty = float(
                shift_sales_qs.aggregate(s=Sum('TotalDeliveredQty'))['s'] or sale_out
            )
            return_qty = float(
                shift_sales_qs.aggregate(s=Sum('TotalEmptyQty'))['s'] or empty_in
            )

            cash_collection = float(
                shift_sales_qs.filter(PaymentMethod__iexact='Cash')
                .aggregate(s=Sum('PaidAmount'))['s'] or 0
            )
            bank_collection = float(
                shift_sales_qs.filter(
                    Q(PaymentMethod__icontains='Bank')
                    | Q(PaymentMethod__icontains='UPI')
                    | Q(PaymentMethod__icontains='Online')
                    | Q(PaymentMethod__icontains='Card')
                    | Q(PaymentMethod__icontains='Digital')
                    | Q(PaymentMethod__icontains='Cheque')
                )
                .aggregate(s=Sum('PaidAmount'))['s'] or 0
            )

            for ss in shift_sales_qs.filter(PaymentMethod__iexact='SPLIT'):
                c_m = re.search(r'Cash:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', ss.Notes or '', re.IGNORECASE)
                u_m = re.search(r'(?:UPI|Bank|Online):\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', ss.Notes or '', re.IGNORECASE)
                c_val = float(c_m.group(1).replace(',', '')) if c_m else 0.0
                u_val = float(u_m.group(1).replace(',', '')) if u_m else 0.0
                paid = float(ss.PaidAmount if ss.PaidAmount is not None else ss.GrandTotal or 0)
                if c_val <= 0 and u_val <= 0:
                    c_val = paid
                elif c_val > 0 and u_val <= 0 and paid > c_val:
                    u_val = paid - c_val
                elif u_val > 0 and c_val <= 0 and paid > u_val:
                    c_val = paid - u_val
                cash_collection += c_val
                bank_collection += u_val

            total_collection = cash_collection + bank_collection

            # Standalone customer payment receipts collected by driver during this shift
            sale_refs = set(shift_sales_qs.values_list('SalesNo', flat=True)) | set(shift_sales_qs.values_list('InvoiceNo', flat=True))
            sale_pmt_ids = set(BillwiseAllocation.objects.filter(BillReference__in=sale_refs).values_list('PaymentLine__Payment_id', flat=True))

            rec_narr_q = Q(Narration__icontains=f'[RVD:{allocation_id}]')
            if route.RouteName:
                rec_narr_q |= Q(Narration__icontains=route.RouteName)
            if driver_name:
                rec_narr_q |= Q(Narration__icontains=driver_name)
            if vehicle_number and vehicle_number != 'Not Assigned':
                rec_narr_q |= Q(Narration__icontains=str(vehicle_number).strip())

            shift_receipt_qs = Payment.objects.filter(
                Q(DeliveryNoteId=latest_dn.DeliveryNoteId) |
                (rec_narr_q & Q(CreatedAt__gte=latest_dn.CreatedAt))
            ).exclude(
                (Q(PaymentId__in=sale_pmt_ids) & ~Q(Narration__startswith='Van Collection Receipt')) |
                Q(Narration__startswith='Sales Receipt for ') |
                Q(Status='CANCELLED') |
                Q(PartyLedger__LedgerName__icontains='travel') |
                Q(PartyLedger_id=31) |
                Q(PartyLedger__LedgerName__icontains='trip') |
                Q(PartyLedger__LedgerName__icontains='fuel')
            ).prefetch_related('lines')

            if next_dn and next_dn.CreatedAt:
                shift_receipt_qs = shift_receipt_qs.filter(CreatedAt__lt=next_dn.CreatedAt)

            rec_cash_total = 0.0
            rec_bank_total = 0.0
            for rec in shift_receipt_qs:
                lines = list(rec.lines.all())
                r_c = 0.0
                r_b = 0.0
                if lines:
                    for pl in lines:
                        pl_mode = (pl.PaymentMode or 'Cash').upper()
                        if any(b in pl_mode for b in ['BANK', 'UPI', 'ONLINE', 'CHEQUE', 'CARD']):
                            r_b += float(pl.Amount or 0)
                        else:
                            r_c += float(pl.Amount or 0)
                else:
                    r_c += float(rec.Amount or 0)
                rec_cash_total += r_c
                rec_bank_total += r_b

            cash_collection += rec_cash_total
            bank_collection += rec_bank_total
            total_collection += (rec_cash_total + rec_bank_total)

            # Expenses strictly for THIS active delivery note shift
            shift_exp_qs = RouteExpense.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=allocation_id,
                CreatedAt__gte=latest_dn.CreatedAt
            )
            if next_dn and next_dn.CreatedAt:
                shift_exp_qs = shift_exp_qs.filter(CreatedAt__lt=next_dn.CreatedAt)

            total_exp = float(shift_exp_qs.aggregate(s=Sum('Amount'))['s'] or 0)
            cash_exp = float(shift_exp_qs.filter(PaymentMode='Cash').aggregate(s=Sum('Amount'))['s'] or 0)
            bank_exp = float(shift_exp_qs.filter(PaymentMode__in=['Bank', 'UPI', 'Online']).aggregate(s=Sum('Amount'))['s'] or 0)

            # Direct Payment entries under Travelling Expense for this active shift
            linked_pmt_ids = set(shift_exp_qs.exclude(Payment__isnull=True).values_list('Payment_id', flat=True))
            travel_pmts = Payment.objects.filter(
                Q(PartyLedger__LedgerName__icontains='travel')
                | Q(PartyLedger_id=31)
                | Q(PartyLedger__LedgerName__icontains='trip')
                | Q(PartyLedger__LedgerName__icontains='fuel'),
                CreatedAt__gte=latest_dn.CreatedAt
            ).exclude(PaymentId__in=linked_pmt_ids)
            if next_dn and next_dn.CreatedAt:
                travel_pmts = travel_pmts.filter(CreatedAt__lt=next_dn.CreatedAt)

            active_alloc_route_ids = set(
                RouteVehicleDriver.objects.filter(CompanyId=company_id, IsActive=True)
                .values_list('Route_id', flat=True)
            )

            for p in travel_pmts.prefetch_related('lines'):
                narr = (p.Narration or '').lower()
                other_route = any(
                    r.RouteId != route.RouteId and r.RouteName.lower() in narr
                    for r in routes_qs
                )
                if other_route:
                    continue

                matched = (
                    route.RouteName.lower() in narr
                    or (vehicle_number and vehicle_number != 'Not Assigned' and vehicle_number.lower() in narr)
                    or (driver_name and driver_name != 'Not Assigned' and driver_name.lower() in narr)
                    or (len(active_alloc_route_ids) <= 1 and route.RouteId in active_alloc_route_ids)
                )

                if matched:
                    p_amt = float(p.Amount or 0)
                    total_exp += p_amt
                    first_line = p.lines.first()
                    p_mode = first_line.PaymentMode if first_line else 'Cash'
                    if p_mode.lower() == 'cash':
                        cash_exp += p_amt
                    else:
                        bank_exp += p_amt

            route_status = 'live' if latest_dn.Status == 'LOADED' else ('pending_approval' if latest_dn.Status == 'PENDING_APPROVAL' else 'idle')

            result.append({
                'route_id': route.RouteId,
                'route_name': route.RouteName,
                'allocation_id': allocation_id,
                'vehicle_number': vehicle_number or 'Not Assigned',
                'driver_name': driver_name or 'Not Assigned',
                'vehicle': {
                    'vehicle_number': vehicle_number or 'Not Assigned',
                },
                'driver': {
                    'name': driver_name or 'Not Assigned',
                },
                'status': route_status,
                'stock': {
                    'filled_quantity': filled_qty,
                    'empty_quantity': empty_qty,
                    'delivered_quantity': delivered_qty,
                    'return_quantity': return_qty,
                },
                'collection': {
                    'total_collection': total_collection,
                    'cash_collection': cash_collection,
                    'bank_collection': bank_collection,
                },
                'expense': {
                    'total_expense': total_exp,
                    'cash_expense': cash_exp,
                    'bank_expense': bank_exp,
                    'net_collection': total_collection - total_exp,
                },
            })

        return Response({
            'total_route_count': total_route_count,
            'routes': result,
            'as_of': today.isoformat(),
        })

    @action(detail=True, methods=['get'], url_path='live-details', permission_classes=[AllowAny])
    def live_details(self, request, pk=None, delivery_note_id=None):
        """
        Returns live route-wise operational details for a specific route:
        vehicle, driver, stock (filled/empty/delivered/returned), and collection breakdown.
        """
        u = getattr(request, 'user', None)
        company_id = getattr(u, 'CompanyId', 1) if u and getattr(u, 'is_authenticated', False) else 1
        if not company_id:
            company_id = 1
        today = date.today()

        route = None
        if pk:
            route = Route.objects.filter(CompanyId=company_id, RouteId=pk).first()
            if not route:
                route = Route.objects.filter(RouteId=pk).first()
        if not route:
            try:
                route = self.get_object()
            except Exception:
                pass
        if not route:
            return Response({'detail': 'Route not found.'}, status=status.HTTP_404_NOT_FOUND)

        alloc = (
            RouteVehicleDriver.objects
            .filter(CompanyId=company_id, Route=route, IsActive=True)
            .select_related('Vehicle', 'Driver')
            .order_by('-RouteVehicleDriverId')
            .first()
        )

        if alloc:
            vehicle_number = alloc.Vehicle.VehicleNumber if alloc.Vehicle else None
            driver_name = alloc.Driver.DriverName if alloc.Driver else None
            allocation_id = alloc.RouteVehicleDriverId
        else:
            vehicle_number = None
            driver_name = None
            allocation_id = None

        # Check for Delivery Note for this shift
        dn_param = delivery_note_id or request.query_params.get('delivery_note_id') or request.query_params.get('dn_id')
        if not dn_param and hasattr(request, 'GET'):
            dn_param = request.GET.get('delivery_note_id') or request.GET.get('dn_id')
        if not dn_param and hasattr(request, '_request') and hasattr(request._request, 'GET'):
            dn_param = request._request.GET.get('delivery_note_id') or request._request.GET.get('dn_id')

        latest_dn = None
        if dn_param:
            latest_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                DeliveryNoteId=dn_param
            ).first()
            if not latest_dn:
                latest_dn = DeliveryNote.objects.filter(DeliveryNoteId=dn_param).first()
        elif allocation_id:
            latest_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=allocation_id,
                Status__in=['LOADED', 'PENDING_APPROVAL', 'RECEIPT_PENDING']
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).order_by('-DeliveryNoteId').first()

        if latest_dn and latest_dn.RouteVehicleDriver:
            alloc = latest_dn.RouteVehicleDriver
            allocation_id = alloc.RouteVehicleDriverId
            if alloc.Vehicle:
                vehicle_number = alloc.Vehicle.VehicleNumber
            if alloc.Driver:
                driver_name = alloc.Driver.DriverName

        if not latest_dn:
            # Shift is ended, approved, or not loaded yet.
            # Reset all operational counters and lists to 0 until a new delivery note is allocated!
            return Response({
                'route_id': route.RouteId,
                'route_name': route.RouteName,
                'allocation_id': allocation_id,
                'vehicle': {
                    'vehicle_number': vehicle_number or 'Not Assigned',
                },
                'driver': {
                    'name': driver_name or 'Not Assigned',
                },
                'status': 'idle',
                'stock': {
                    'allocated_quantity': 0.0,
                    'filled_quantity': 0.0,
                    'empty_quantity': 0.0,
                    'delivered_quantity': 0.0,
                    'return_quantity': 0.0,
                    'allocated_cylinders': 0.0,
                    'delivered_cylinders': 0.0,
                    'balance_van_stock': 0.0,
                    'empty_cylinders': 0.0,
                    'other_products': 0.0,
                },
                'products': [],
                'collection': {
                    'total_collection': 0.0,
                    'cash_collection': 0.0,
                    'bank_collection': 0.0,
                },
                'expense': {
                    'total_expense': 0.0,
                    'cash_expense': 0.0,
                    'bank_expense': 0.0,
                    'net_collection': 0.0,
                    'net_cash': 0.0,
                    'net_bank': 0.0,
                    'recent_expenses': [],
                },
                'sales_count': 0,
                'recent_sales': [],
                'as_of': today.isoformat(),
            })

        # --- ACTIVE LOADED SHIFT ---
        # Find next delivery note for this route to strictly bound this shift's time window
        next_dn = DeliveryNote.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=allocation_id,
            DeliveryNoteId__gt=latest_dn.DeliveryNoteId
        ).order_by('DeliveryNoteId').first()

        # Sales data strictly for THIS delivery note shift (matching EndRouteDriverViewSet.list scoping)
        shift_sales_qs = Sales.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=allocation_id,
        ).exclude(Status='CANCELLED').exclude(
            Q(InvoiceNo__startswith='INVM-') | Q(InvoiceNo__startswith='INVT-') | Q(InvoiceNo__startswith='INV-OFF-')
        )
        if latest_dn.CreatedAt:
            shift_sales_qs = shift_sales_qs.filter(
                Q(RouteTripId=latest_dn.DeliveryNoteId) |
                (Q(RouteTripId__isnull=True) & Q(CreatedAt__gte=latest_dn.CreatedAt))
            )
        else:
            shift_sales_qs = shift_sales_qs.filter(
                Q(RouteTripId=latest_dn.DeliveryNoteId) | Q(RouteTripId__isnull=True)
            )
        if next_dn and next_dn.CreatedAt:
            shift_sales_qs = shift_sales_qs.filter(
                Q(RouteTripId=latest_dn.DeliveryNoteId) |
                (Q(RouteTripId__isnull=True) & Q(CreatedAt__lt=next_dn.CreatedAt))
            )

        # Stock calculations from StockMovement starting from this Delivery Note
        first_dn_sm = StockMovement.objects.filter(
            RouteVehicleDriverId=allocation_id,
            ReferenceId=latest_dn.DeliveryNoteId,
            TransactionType='DELIVERY_NOTE'
        ).order_by('StockMovementId').first()

        base_movs = StockMovement.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriverId=allocation_id
        )
        if first_dn_sm:
            base_movs = base_movs.filter(StockMovementId__gte=first_dn_sm.StockMovementId)
        else:
            # Do NOT leak historical StockMovements from previous Delivery Notes when this DN has no SM row
            base_movs = base_movs.filter(ReferenceId=latest_dn.DeliveryNoteId)
        if next_dn:
            next_dn_sm = StockMovement.objects.filter(
                RouteVehicleDriverId=allocation_id,
                ReferenceId=next_dn.DeliveryNoteId,
                TransactionType='DELIVERY_NOTE'
            ).order_by('StockMovementId').first()
            if next_dn_sm:
                base_movs = base_movs.filter(StockMovementId__lt=next_dn_sm.StockMovementId)

        # Recover shift sales if strict RouteTripId/prefix filter returned empty even though
        # VAN_SALE / VAN_EMPTY_RETURN movements exist inside this Delivery Note's window.
        if not shift_sales_qs.exists():
            mov_tx_nos = {
                t for t in base_movs.filter(
                    TransactionType__in=['VAN_SALE', 'VAN_EMPTY_RETURN']
                ).values_list('TransactionNo', flat=True)
                if t
            }
            if mov_tx_nos:
                shift_sales_qs = Sales.objects.filter(
                    CompanyId=company_id
                ).filter(
                    Q(SalesNo__in=mov_tx_nos) | Q(InvoiceNo__in=mov_tx_nos)
                ).exclude(Status='CANCELLED')

        dn_in = base_movs.filter(TransactionType='DELIVERY_NOTE').aggregate(s=Sum('InQty'))['s'] or Decimal('0')
        if dn_in == 0 and latest_dn:
            dn_in = DeliveryNoteLine.objects.filter(DeliveryNote=latest_dn).aggregate(s=Sum('Quantity'))['s'] or Decimal('0')

        sale_out = base_movs.filter(TransactionType='VAN_SALE').aggregate(s=Sum('OutQty'))['s'] or Decimal('0')
        if sale_out == 0 and latest_dn:
            sale_out = SalesLine.objects.filter(Sales__in=shift_sales_qs).aggregate(s=Sum('Quantity'))['s'] or Decimal('0')

        filled_qty = float(max(Decimal('0'), dn_in - sale_out))
        allocated_qty = float(dn_in)

        empty_in = base_movs.filter(TransactionType='VAN_EMPTY_RETURN').aggregate(s=Sum('InQty'))['s'] or Decimal('0')
        if empty_in == 0 and latest_dn:
            empty_in = SalesLine.objects.filter(Sales__in=shift_sales_qs).aggregate(s=Sum('EmptyQuantity'))['s'] or Decimal('0')
        empty_qty = float(empty_in)

        delivered_qty = float(shift_sales_qs.aggregate(s=Sum('TotalDeliveredQty'))['s'] or 0)
        return_qty = float(shift_sales_qs.aggregate(s=Sum('TotalEmptyQty'))['s'] or 0)
        total_sales_count = shift_sales_qs.count()

        cash_collection, bank_collection = _split_sales_cash_bank(shift_sales_qs)

        total_collection = cash_collection + bank_collection

        # Standalone customer payment receipts collected by driver during this shift
        sale_refs = set(shift_sales_qs.values_list('SalesNo', flat=True)) | set(shift_sales_qs.values_list('InvoiceNo', flat=True))
        sale_pmt_ids = set(BillwiseAllocation.objects.filter(BillReference__in=sale_refs).values_list('PaymentLine__Payment_id', flat=True))

        rec_narr_q = Q(Narration__icontains=f'[RVD:{allocation_id}]')
        if route.RouteName:
            rec_narr_q |= Q(Narration__icontains=route.RouteName)
        if driver_name:
            rec_narr_q |= Q(Narration__icontains=driver_name)
        if vehicle_number and vehicle_number != 'Not Assigned':
            rec_narr_q |= Q(Narration__icontains=str(vehicle_number).strip())

        shift_receipt_qs = Payment.objects.filter(
            Q(DeliveryNoteId=latest_dn.DeliveryNoteId) |
            (rec_narr_q & Q(CreatedAt__gte=latest_dn.CreatedAt))
        ).exclude(
            (Q(PaymentId__in=sale_pmt_ids) & ~Q(Narration__startswith='Van Collection Receipt')) |
            Q(Narration__startswith='Sales Receipt for ') |
            Q(Status='CANCELLED') |
            Q(PartyLedger__LedgerName__icontains='travel') |
            Q(PartyLedger_id=31) |
            Q(PartyLedger__LedgerName__icontains='trip') |
            Q(PartyLedger__LedgerName__icontains='fuel')
        ).prefetch_related('lines', 'PartyLedger')

        if next_dn and next_dn.CreatedAt:
            shift_receipt_qs = shift_receipt_qs.filter(CreatedAt__lt=next_dn.CreatedAt)

        rec_cash_total = 0.0
        rec_bank_total = 0.0
        for rec in shift_receipt_qs:
            lines = list(rec.lines.all())
            r_c = 0.0
            r_b = 0.0
            if lines:
                for pl in lines:
                    pl_mode = (pl.PaymentMode or 'Cash').upper()
                    if any(b in pl_mode for b in ['BANK', 'UPI', 'ONLINE', 'CHEQUE', 'CARD']):
                        r_b += float(pl.Amount or 0)
                    else:
                        r_c += float(pl.Amount or 0)
            else:
                r_c += float(rec.Amount or 0)
            rec_cash_total += r_c
            rec_bank_total += r_b

        cash_collection += rec_cash_total
        bank_collection += rec_bank_total
        total_collection += (rec_cash_total + rec_bank_total)
        total_sales_count += shift_receipt_qs.count()

        # Expenses strictly for THIS active delivery note shift
        shift_exp_qs = RouteExpense.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=allocation_id,
            CreatedAt__gte=latest_dn.CreatedAt
        )
        if next_dn and next_dn.CreatedAt:
            shift_exp_qs = shift_exp_qs.filter(CreatedAt__lt=next_dn.CreatedAt)

        total_expense = float(shift_exp_qs.aggregate(s=Sum('Amount'))['s'] or 0)
        cash_expense = float(shift_exp_qs.filter(PaymentMode='Cash').aggregate(s=Sum('Amount'))['s'] or 0)
        bank_expense = float(shift_exp_qs.filter(PaymentMode__in=['Bank', 'UPI', 'Online']).aggregate(s=Sum('Amount'))['s'] or 0)

        recent_expenses = []
        for exp in shift_exp_qs.order_by('-CreatedAt', '-ExpenseId')[:30]:
            recent_expenses.append({
                'expense_id': exp.ExpenseId,
                'category': exp.Category,
                'amount': float(exp.Amount or 0),
                'payment_mode': exp.PaymentMode or 'Cash',
                'notes': exp.Notes or '',
                'time': exp.CreatedAt.strftime('%I:%M %p') if exp.CreatedAt else '',
                'created_at': exp.CreatedAt.isoformat() if exp.CreatedAt else '',
            })

        # Also check for direct Payment entries under Travelling Expense for this active shift
        linked_pmt_ids = set(shift_exp_qs.exclude(Payment__isnull=True).values_list('Payment_id', flat=True))
        travel_pmts = Payment.objects.filter(
            Q(PartyLedger__LedgerName__icontains='travel')
            | Q(PartyLedger_id=31)
            | Q(PartyLedger__LedgerName__icontains='trip')
            | Q(PartyLedger__LedgerName__icontains='fuel'),
            CreatedAt__gte=latest_dn.CreatedAt
        ).exclude(PaymentId__in=linked_pmt_ids)
        if next_dn and next_dn.CreatedAt:
            travel_pmts = travel_pmts.filter(CreatedAt__lt=next_dn.CreatedAt)

        all_routes = list(Route.objects.filter(CompanyId=company_id, IsActive=True))
        active_alloc_route_ids = set(
            RouteVehicleDriver.objects.filter(CompanyId=company_id, IsActive=True)
            .values_list('Route_id', flat=True)
        )

        for p in travel_pmts.prefetch_related('lines').order_by('-PaymentId'):
            narr = (p.Narration or '').lower()
            other_route = any(
                r.RouteId != route.RouteId and r.RouteName.lower() in narr
                for r in all_routes
            )
            if other_route:
                continue

            matched = (
                route.RouteName.lower() in narr
                or (vehicle_number and vehicle_number != 'Not Assigned' and vehicle_number.lower() in narr)
                or (driver_name and driver_name != 'Not Assigned' and driver_name.lower() in narr)
                or (len(active_alloc_route_ids) <= 1 and route.RouteId in active_alloc_route_ids)
            )

            if matched:
                p_amt = float(p.Amount or 0)
                total_expense += p_amt
                first_line = p.lines.first()
                p_mode = first_line.PaymentMode if first_line else 'Cash'
                if p_mode.lower() == 'cash':
                    cash_expense += p_amt
                else:
                    bank_expense += p_amt
                recent_expenses.append({
                    'expense_id': f"PMT-{p.PaymentId}",
                    'category': p.PartyLedger.LedgerName if p.PartyLedger else 'Travelling Expense',
                    'amount': p_amt,
                    'payment_mode': p_mode,
                    'notes': p.Narration or f"Payment #{p.PaymentId}",
                    'time': p.CreatedAt.strftime('%I:%M %p') if p.CreatedAt else '',
                    'created_at': p.CreatedAt.isoformat() if p.CreatedAt else '',
                })

        net_collection = total_collection - total_expense
        net_cash = cash_collection - cash_expense
        net_bank = bank_collection - bank_expense

        # Recent live sales feed (all deliveries on this active shift)
        recent_sales = []
        for s in shift_sales_qs.select_related('CustomerLedger').prefetch_related('lines__Product', 'edit_history').order_by('-SalesId')[:100]:
            line_items = []
            for ln in s.lines.all():
                line_items.append({
                    'product_name': ln.ProductName or (ln.Product.ProductName if ln.Product else ''),
                    'quantity': float(ln.Quantity or 0),
                    'empty_quantity': float(ln.EmptyQuantity or 0),
                    'rate': float(ln.SalesPrice or 0),
                    'total': float(ln.Total or 0),
                })
            history_list = []
            clean_histories = sanitize_sale_edit_history(s.edit_history.all().order_by('EditId'), s.GrandTotal)
            for h in clean_histories:
                history_list.append({
                    'edit_id': h.EditId,
                    'EditId': h.EditId,
                    'edited_by': h.EditedBy,
                    'EditedBy': h.EditedBy,
                    'edited_at': h.EditedAt.isoformat() if h.EditedAt else '',
                    'EditedAt': h.EditedAt.isoformat() if h.EditedAt else '',
                    'old_grand_total': float(h.OldGrandTotal or 0),
                    'OldGrandTotal': float(h.OldGrandTotal or 0),
                    'new_grand_total': float(h.NewGrandTotal or 0),
                    'NewGrandTotal': float(h.NewGrandTotal or 0),
                    'old_payment_method': h.OldPaymentMethod or '',
                    'OldPaymentMethod': h.OldPaymentMethod or '',
                    'new_payment_method': h.NewPaymentMethod or '',
                    'NewPaymentMethod': h.NewPaymentMethod or '',
                    'notes': h.Notes or '',
                    'Notes': h.Notes or '',
                })
            bill_no = s.InvoiceNo or s.SalesNo or f"#{s.SalesId}"
            cust_name = s.CustomerLedger.LedgerName if s.CustomerLedger else 'Walk-in Customer'
            time_str = s.CreatedAt.strftime('%I:%M %p') if s.CreatedAt else ''
            is_credit_sale = (s.PaymentMethod or '').strip().upper() == 'CREDIT'
            paid_amt_val = 0.0 if is_credit_sale else float(s.PaidAmount if s.PaidAmount is not None else 0)
            recent_sales.append({
                'sales_id': s.SalesId,
                'sale_id': s.SalesId,
                'sales_no': s.SalesNo or bill_no,
                'invoice_no': s.InvoiceNo or bill_no,
                'bill_number': bill_no,
                'customer': cust_name,
                'customer_name': cust_name,
                'payment_method': s.PaymentMethod or 'Cash',
                'payment_mode': s.PaymentMethod or 'Cash',
                'grand_total': float(s.GrandTotal or 0),
                'paid_amount': paid_amt_val,
                'amount': paid_amt_val,
                'delivered_qty': float(s.TotalDeliveredQty or 0),
                'empty_qty': float(s.TotalEmptyQty or 0),
                'empty_returned': float(s.TotalEmptyQty or 0),
                'time': time_str,
                'created_at': s.CreatedAt.isoformat() if s.CreatedAt else '',
                'status': s.Status,
                'is_approved': s.IsApproved,
                'is_edited': bool(s.IsEdited or len(history_list) > 0),
                'IsEdited': bool(s.IsEdited or len(history_list) > 0),
                'edited_by': s.EditedBy,
                'edited_at': s.EditedAt.isoformat() if s.EditedAt else '',
                'edit_reason': s.EditReason,
                'lines': line_items,
                'edit_history': history_list,
            })

        for rec in shift_receipt_qs:
            lines = list(rec.lines.all())
            r_c = sum(float(pl.Amount or 0) for pl in lines if 'CASH' in (pl.PaymentMode or '').upper())
            r_b = sum(float(pl.Amount or 0) for pl in lines if any(x in (pl.PaymentMode or '').upper() for x in ['BANK', 'UPI', 'ONLINE', 'CHEQUE', 'CARD']))
            if r_c > 0 and r_b > 0:
                p_mode = 'Split'
            elif r_b > 0:
                p_mode = 'UPI'
            else:
                p_mode = 'Cash'

            ref_no = rec.ReferenceNumber or rec.PaymentNo or f"TREC-{rec.PaymentId}"
            cust_name = rec.PartyLedger.LedgerName if rec.PartyLedger else 'Walk-in Customer'
            time_str = rec.CreatedAt.strftime('%I:%M %p') if rec.CreatedAt else ''

            recent_sales.append({
                'sales_id': rec.PaymentId,
                'sale_id': rec.PaymentId,
                'sales_no': ref_no,
                'invoice_no': ref_no,
                'bill_number': ref_no,
                'customer': cust_name,
                'customer_name': cust_name,
                'payment_method': p_mode,
                'payment_mode': p_mode,
                'grand_total': float(rec.Amount or 0),
                'paid_amount': float(rec.Amount or 0),
                'amount': float(rec.Amount or 0),
                'delivered_qty': 0,
                'empty_qty': 0,
                'empty_returned': 0,
                'time': time_str,
                'created_at': rec.CreatedAt.isoformat() if rec.CreatedAt else '',
                'status': rec.Status or 'APPROVED',
                'is_approved': rec.Status == 'APPROVED',
                'is_edited': False,
                'IsEdited': False,
                'is_receipt': True,
                'lines': [],
                'edit_history': [],
            })

        recent_sales.sort(key=lambda x: x.get('created_at') or '', reverse=True)
        recent_sales = recent_sales[:100]

        # Product breakdown for this shift
        product_breakdown = []
        alloc_cyls = Decimal('0.00')
        deliv_cyls = Decimal('0.00')
        bal_cyls = Decimal('0.00')
        empty_cyls = Decimal('0.00')
        other_products_bal = Decimal('0.00')

        p_ids = set(base_movs.values_list('Product_id', flat=True))
        dn_p_ids = set(DeliveryNoteLine.objects.filter(DeliveryNote=latest_dn).values_list('Product_id', flat=True))
        sale_p_ids = set(SalesLine.objects.filter(Sales__in=shift_sales_qs).values_list('Product_id', flat=True))
        all_shift_p_ids = [pid for pid in p_ids.union(dn_p_ids).union(sale_p_ids) if pid is not None]

        is_settled_dn = (latest_dn.Status or '').upper() in ('COMPLETED', 'SETTLED')

        products_qs = Product.objects.filter(ProductId__in=all_shift_p_ids).exclude(
            Q(Category__CategoryName__iexact='SERVICES') |
            Q(Category__CategoryName__iexact='SERVICE') |
            Q(ProductCode__istartswith='SRV-') |
            Q(ProductName__icontains='Fitting') |
            Q(ProductName__icontains='Installation')
        ).select_related('Category', 'Unit')
        for prod in products_qs:
            is_cyl = getattr(prod, 'IsCylinder', True)
            if is_cyl is None:
                is_cyl = True

            p_dn_in = DeliveryNoteLine.objects.filter(DeliveryNote=latest_dn, Product=prod).aggregate(s=Sum('Quantity'))['s'] or Decimal('0')
            if p_dn_in == 0:
                p_dn_in = base_movs.filter(Product=prod, TransactionType='DELIVERY_NOTE').aggregate(s=Sum('InQty'))['s'] or Decimal('0')

            p_sale_out = SalesLine.objects.filter(Sales__in=shift_sales_qs, Product=prod).aggregate(s=Sum('Quantity'))['s'] or Decimal('0')
            if p_sale_out == 0:
                p_sale_out = base_movs.filter(Product=prod, TransactionType='VAN_SALE').aggregate(s=Sum('OutQty'))['s'] or Decimal('0')

            p_empty_in = SalesLine.objects.filter(Sales__in=shift_sales_qs, Product=prod).aggregate(s=Sum('EmptyQuantity'))['s'] or Decimal('0')
            if p_empty_in == 0:
                p_empty_in = base_movs.filter(Product=prod, TransactionType='VAN_EMPTY_RETURN').aggregate(s=Sum('InQty'))['s'] or Decimal('0')

            if is_settled_dn:
                unload_full = StockMovement.objects.filter(
                    CompanyId=company_id,
                    ReferenceId=latest_dn.DeliveryNoteId,
                    Product=prod,
                    TransactionType='VAN_UNLOAD_FULL'
                ).aggregate(s=Sum('OutQty'))['s']
                unload_empty = StockMovement.objects.filter(
                    CompanyId=company_id,
                    ReferenceId=latest_dn.DeliveryNoteId,
                    Product=prod,
                    TransactionType='VAN_UNLOAD_EMPTY'
                ).aggregate(s=Sum('OutQty'))['s']
                p_bal = unload_full if unload_full is not None else max(Decimal('0'), p_dn_in - p_sale_out)
                if unload_empty is not None:
                    p_empty_in = unload_empty
            else:
                p_bal = max(Decimal('0'), p_dn_in - p_sale_out)

            if is_cyl:
                alloc_cyls += p_dn_in
                deliv_cyls += p_sale_out
                bal_cyls += p_bal
                empty_cyls += p_empty_in
            else:
                other_products_bal += p_bal

            product_breakdown.append({
                'ProductId': prod.ProductId,
                'ProductName': prod.ProductName,
                'ProductCode': prod.ProductCode or '—',
                'CategoryName': prod.Category.CategoryName if prod.Category else 'General',
                'IsCylinder': is_cyl,
                'AllocatedQty': float(p_dn_in),
                'DeliveredQty': float(p_sale_out),
                'BalanceQty': float(p_bal),
                'EmptyQty': float(p_empty_in),
                'Qty': float(p_bal) + float(p_empty_in),
            })

        product_breakdown.sort(key=lambda x: (not x['IsCylinder'], x['ProductName']))

        is_active = (latest_dn.Status == 'LOADED')
        is_pending = (latest_dn.Status == 'PENDING_APPROVAL')
        route_status = 'live' if is_active else ('pending_approval' if is_pending else ('settled' if latest_dn.Status in ['COMPLETED', 'SETTLED'] else 'idle'))

        return Response({
            'route_id': route.RouteId,
            'route_name': route.RouteName,
            'allocation_id': allocation_id,
            'vehicle': {
                'vehicle_number': vehicle_number or 'Not Assigned',
            },
            'driver': {
                'name': driver_name or 'Not Assigned',
            },
            'status': route_status,
            'stock': {
                'allocated_quantity': allocated_qty,
                'filled_quantity': filled_qty,
                'empty_quantity': empty_qty,
                'delivered_quantity': delivered_qty,
                'return_quantity': return_qty,
                'allocated_cylinders': float(alloc_cyls),
                'delivered_cylinders': float(deliv_cyls),
                'balance_van_stock': float(bal_cyls),
                'empty_cylinders': float(empty_cyls),
                'other_products': float(other_products_bal),
            },
            'products': product_breakdown,
            'collection': {
                'total_collection': total_collection,
                'cash_collection': cash_collection,
                'bank_collection': bank_collection,
            },
            'expense': {
                'total_expense': total_expense,
                'cash_expense': cash_expense,
                'bank_expense': bank_expense,
                'net_collection': net_collection,
                'net_cash': net_cash,
                'net_bank': net_bank,
                'recent_expenses': recent_expenses,
            },
            'sales_count': total_sales_count,
            'recent_sales': recent_sales,
            'as_of': today.isoformat(),
        })

    @action(detail=True, methods=['get', 'post'], url_path='trip-sheet-pdf', permission_classes=[AllowAny])
    def trip_sheet_pdf(self, request, pk=None):
        """
        Generates and downloads the official Daily Route Trip Sheet PDF for this route.
        Uses live details and route operational summary.
        """
        u = getattr(request, 'user', None)
        company_id = getattr(u, 'CompanyId', 1) if u and getattr(u, 'is_authenticated', False) else 1
        if not company_id:
            company_id = 1

        route = None
        if pk:
            route = Route.objects.filter(CompanyId=company_id, RouteId=pk).first()
            if not route:
                route = Route.objects.filter(RouteId=pk).first()
        if not route:
            route = self.get_object()

        dn_param = request.query_params.get('delivery_note_id') or request.query_params.get('dn_id')
        if not dn_param and hasattr(request, 'GET'):
            dn_param = request.GET.get('delivery_note_id') or request.GET.get('dn_id')

        live_resp = self.live_details(request, pk=pk, delivery_note_id=dn_param)
        details_data = live_resp.data

        from core.invoice_generator import generate_route_trip_sheet_pdf
        pdf_bytes = generate_route_trip_sheet_pdf(route, details_data, company_id=company_id)

        route_slug = "".join(c for c in (route.RouteName or f"route_{pk}") if c.isalnum() or c in (' ', '_', '-')).strip().replace(' ', '_')
        today_str = date.today().strftime('%d_%m_%Y')
        filename = f"Trip_Sheet_{route_slug}_{today_str}.pdf"

        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response

    @action(detail=True, methods=['post'], url_path='add-expense')
    def add_expense(self, request, pk=None):
        """
        Record a trip expense (e.g. Fuel, Toll, Food, Maintenance) for the route / van.
        Automatically records a double-entry Payment and Voucher debiting the Travelling Expense
        ledger (LedgerId=31) and crediting Cash/Bank accounts.
        """
        route = self.get_object()
        company_id = getattr(request.user, 'CompanyId', 1) or 1

        alloc = (
            RouteVehicleDriver.objects
            .filter(CompanyId=company_id, Route=route, IsActive=True)
            .select_related('Vehicle', 'Driver')
            .order_by('-RouteVehicleDriverId')
            .first()
        )

        if alloc:
            latest_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver=alloc
            ).order_by('-DeliveryNoteId').first()
            if latest_dn and latest_dn.Status in ['COMPLETED', 'PENDING_APPROVAL']:
                return Response({
                    'detail': 'Cannot record expense: Shift has ended and is awaiting approval or settled. Please wait for a new load allocation.'
                }, status=status.HTTP_400_BAD_REQUEST)

        category = request.data.get('category', '').strip() or 'Other'
        try:
            amount = Decimal(str(request.data.get('amount', 0)))
        except Exception:
            return Response({'detail': 'Invalid expense amount.'}, status=status.HTTP_400_BAD_REQUEST)

        if amount <= 0:
            return Response({'detail': 'Amount must be greater than zero.'}, status=status.HTTP_400_BAD_REQUEST)

        payment_mode = request.data.get('payment_mode', 'Cash').strip() or 'Cash'
        notes = request.data.get('notes', '').strip()

        with transaction.atomic():
            # DO NOT post Payment or Voucher here! Only create RouteExpense.
            # Financial accounting vouchers are posted only upon End-Shift settlement approval.
            expense = RouteExpense.objects.create(
                CompanyId=company_id,
                Route=route,
                RouteVehicleDriver=alloc,
                Driver=alloc.Driver if alloc else None,
                Vehicle=alloc.Vehicle if alloc else None,
                Payment=None,
                ExpenseDate=date.today(),
                Category=category,
                Amount=amount,
                PaymentMode=payment_mode,
                Notes=notes,
            )

        return Response({
            'status': 'success',
            'expense_id': expense.ExpenseId,
            'category': expense.Category,
            'amount': float(expense.Amount),
            'payment_mode': expense.PaymentMode,
            'notes': expense.Notes,
            'time': expense.CreatedAt.strftime('%I:%M %p') if expense.CreatedAt else '',
            'ledger': 'Travelling Expense',
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['delete'], url_path='delete-expense/(?P<expense_id>[^/.]+)')
    def delete_expense(self, request, pk=None, expense_id=None):
        """
        Delete a trip expense and reverse its double-entry ledger voucher.
        """
        route = self.get_object()
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        with transaction.atomic():
            if str(expense_id).startswith('PMT-'):
                pmt_id = str(expense_id).replace('PMT-', '')
                try:
                    pmt = Payment.objects.get(PaymentId=pmt_id)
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
                    return Response({'status': 'deleted'})
                except Payment.DoesNotExist:
                    return Response({'detail': 'Payment not found.'}, status=status.HTTP_404_NOT_FOUND)

            try:
                exp = RouteExpense.objects.get(ExpenseId=expense_id, CompanyId=company_id, Route=route)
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
                return Response({'status': 'deleted'})
            except RouteExpense.DoesNotExist:
                return Response({'detail': 'Expense not found.'}, status=status.HTTP_404_NOT_FOUND)


class RouteVehicleDriverViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Route-Vehicle-Driver Allocations scoped to the logged-in user's company.
    """
    serializer_class = RouteVehicleDriverSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        ensure_sales_columns()
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        qs = (
            RouteVehicleDriver.objects
            .filter(CompanyId=company_id)
            .select_related('Route', 'Vehicle', 'Driver', 'PaymentGroup')
            .order_by('-RouteVehicleDriverId')
        )
        if self.request.query_params.get('include_godowns') != 'true':
            godown_rvd_ids, _, _, _ = get_godown_internal_ids(company_id)
            qs = qs.exclude(RouteVehicleDriverId__in=godown_rvd_ids).exclude(
                Q(Route__RouteName__icontains='Godown') |
                Q(Vehicle__VehicleNumber__icontains='Godown') |
                Q(Driver__DriverName__icontains='Godown')
            )

        driver_id = self.request.query_params.get('DriverId') or self.request.query_params.get('driver_id')
        if driver_id == 'me':
            driver_id = getattr(self.request.user, 'DriverId', None)
        if driver_id:
            qs = qs.filter(Driver_id=driver_id)
        is_active = self.request.query_params.get('IsActive') or self.request.query_params.get('is_active')
        if is_active is not None:
            qs = qs.filter(IsActive=(is_active.lower() == 'true'))
        return qs


    @action(detail=False, methods=['get'])
    def current(self, request):
        """
        Returns the active route-vehicle allocation for the requesting driver/user.
        """
        driver_id = request.query_params.get('DriverId') or request.query_params.get('driver_id')
        if not driver_id or driver_id == 'me':
            driver_id = getattr(request.user, 'DriverId', None)
            if not driver_id:
                matched = Driver.objects.filter(CompanyId=request.user.CompanyId, DriverName__iexact=request.user.Username).first()
                if matched:
                    driver_id = matched.DriverId

        qs = (
            RouteVehicleDriver.objects
            .filter(CompanyId=request.user.CompanyId)
            .select_related('Route', 'Vehicle', 'Driver', 'PaymentGroup')
            .order_by('-RouteVehicleDriverId')
        )
        if driver_id:
            qs = qs.filter(Driver_id=driver_id)

        alloc = qs.filter(IsActive=True).first() or qs.first()
        if alloc:
            return Response(self.get_serializer(alloc).data)
        return Response(None, status=status.HTTP_200_OK)

    def perform_create(self, serializer):
        serializer.save(CompanyId=self.request.user.CompanyId)

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except Exception:
            return Response(
                {"detail": "Cannot delete this allocation record."},
                status=status.HTTP_400_BAD_REQUEST
            )




class CategoryViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Categories scoped to the logged-in user's company.
    """
    serializer_class = CategorySerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        return (
            Category.objects
            .filter(CompanyId=self.request.user.CompanyId)
            .select_related('ParentCategory')
            .order_by('CategoryName')
        )

    def perform_create(self, serializer):
        serializer.save(CompanyId=self.request.user.CompanyId)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        block_reason = serializer.get_delete_block_reason(instance)
        if block_reason:
            return Response({"detail": block_reason}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return super().destroy(request, *args, **kwargs)
        except Exception:
            return Response(
                {"detail": "Cannot delete this category because it is referenced by other records."},
                status=status.HTTP_400_BAD_REQUEST
            )


class UnitViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Measurement Units scoped to company or system.
    """
    serializer_class = UnitSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        return (
            Unit.objects
            .filter(CompanyId__in=[0, self.request.user.CompanyId])
            .order_by('UnitName')
        )

    def perform_create(self, serializer):
        serializer.save(CompanyId=self.request.user.CompanyId)


class ProductViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Products scoped to the logged-in user's company.
    """
    serializer_class = ProductSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        return (
            Product.objects
            .filter(CompanyId=self.request.user.CompanyId)
            .select_related('Category', 'Unit', 'AltUnit')
            .order_by('ProductName')
        )

    def perform_create(self, serializer):
        product = serializer.save(CompanyId=self.request.user.CompanyId)
        self._sync_opening_stock(product, serializer.validated_data)

    def perform_update(self, serializer):
        instance = serializer.instance
        old_sales_price = instance.SalesPrice
        updated_instance = serializer.save()
        new_sales_price = updated_instance.SalesPrice

        if old_sales_price != new_sales_price:
            user = self.request.user if (self.request.user and self.request.user.is_authenticated) else None
            role_id = getattr(user, 'UserRole_id', None) if user else None
            company_id = getattr(user, 'CompanyId', 0) if user else 0

            ProductPriceAudit.objects.create(
                Product=updated_instance,
                ProductName=updated_instance.ProductName,
                OldSalesPrice=old_sales_price,
                NewSalesPrice=new_sales_price,
                User=user,
                Role_id=role_id,
                CompanyId=company_id
            )
        self._sync_opening_stock(updated_instance, serializer.validated_data)

    def _sync_opening_stock(self, product, validated_data):
        from core.models import StockMovement
        from datetime import date
        from decimal import Decimal

        if 'opening_filled_qty' not in validated_data and 'opening_empty_qty' not in validated_data:
            return

        filled_qty = Decimal(str(validated_data.get('opening_filled_qty') or 0))
        empty_qty = Decimal(str(validated_data.get('opening_empty_qty') or 0))
        rate = Decimal(str(validated_data.get('opening_cost_rate') or product.PurchasePrice or 0))
        company_id = product.CompanyId or 1

        # Central Godown is RouteVehicleDriverId=1
        sm_filled = StockMovement.objects.filter(
            Product=product,
            TransactionType='OPENING_STOCK'
        ).first()

        if filled_qty > 0:
            amount = filled_qty * rate
            if sm_filled:
                sm_filled.InQty = filled_qty
                sm_filled.InCostRate = rate
                sm_filled.InCostAmount = amount
                sm_filled.save(update_fields=['InQty', 'InCostRate', 'InCostAmount'])
            else:
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product=product,
                    Unit=product.Unit,
                    ReferenceId=product.ProductId,
                    TransactionType='OPENING_STOCK',
                    TransactionNo=f"OP-STK-{product.ProductId}",
                    TransactionDate=product.CreatedAt.date() if product.CreatedAt else date.today(),
                    InQty=filled_qty,
                    InCostRate=rate,
                    InCostAmount=amount,
                    RouteVehicleDriverId=1,
                    Narration=f"Initial Opening Stock: {product.ProductName}"
                )
        elif sm_filled:
            sm_filled.delete()

        sm_empty = StockMovement.objects.filter(
            Product=product,
            TransactionType='OPENING_EMPTY'
        ).first()

        if empty_qty > 0:
            if sm_empty:
                sm_empty.InQty = empty_qty
                sm_empty.save(update_fields=['InQty'])
            else:
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product=product,
                    Unit=product.Unit,
                    ReferenceId=product.ProductId,
                    TransactionType='OPENING_EMPTY',
                    TransactionNo=f"OP-EMP-{product.ProductId}",
                    TransactionDate=product.CreatedAt.date() if product.CreatedAt else date.today(),
                    InQty=empty_qty,
                    InCostRate=Decimal('0.00'),
                    InCostAmount=Decimal('0.00'),
                    RouteVehicleDriverId=1,
                    Narration=f"Initial Empty Cylinders Opening: {product.ProductName}"
                )
        elif sm_empty:
            sm_empty.delete()

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        block_reason = serializer.get_delete_block_reason(instance)
        if block_reason:
            return Response({"detail": block_reason}, status=status.HTTP_400_BAD_REQUEST)
        try:
            from core.models import StockMovement
            StockMovement.objects.filter(Product=instance, TransactionType__in=['OPENING_STOCK', 'OPENING_EMPTY']).delete()
            return super().destroy(request, *args, **kwargs)
        except Exception:
            return Response(
                {"detail": "Cannot delete this product because it is referenced by other transactions."},
                status=status.HTTP_400_BAD_REQUEST
            )


class ProductPriceAuditViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Audit log endpoint to view product price change history.
    """
    serializer_class = ProductPriceAuditSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = (
            ProductPriceAudit.objects
            .filter(CompanyId=self.request.user.CompanyId)
            .select_related('Product', 'User', 'Role')
            .order_by('-CreatedTimestamp')
        )
        product_id = self.request.query_params.get('product_id')
        if product_id:
            qs = qs.filter(Product_id=product_id)
        return qs


class CustomerProductPriceViewSet(viewsets.ModelViewSet):
    """
    CRUD endpoint for customer-specific special product prices.
    Allows bulk saving prices for a specific customer or querying prices for a customer.
    """
    serializer_class = CustomerProductPriceSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        qs = CustomerProductPrice.objects.select_related('CustomerLedger', 'Product').order_by('Product__ProductName')
        customer_id = self.request.query_params.get('customer') or self.request.query_params.get('customer_id')
        if customer_id:
            qs = qs.filter(CustomerLedger_id=customer_id)
        return qs

    @action(detail=False, methods=['post'], url_path='bulk_update')
    def bulk_update(self, request):
        customer_id = request.data.get('customer_id')
        if not customer_id:
            return Response({'error': 'customer_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        prices = request.data.get('prices', [])
        saved = []
        for item in prices:
            prod_id = item.get('product_id')
            special_price = item.get('special_price')
            if not prod_id:
                continue

            if special_price is None or str(special_price).strip() == '' or float(special_price) <= 0:
                CustomerProductPrice.objects.filter(CustomerLedger_id=customer_id, Product_id=prod_id).delete()
            else:
                obj, _ = CustomerProductPrice.objects.update_or_create(
                    CustomerLedger_id=customer_id,
                    Product_id=prod_id,
                    defaults={'SpecialPrice': Decimal(str(special_price))}
                )
                saved.append(obj.CustomerPriceId)

        return Response({
            'success': True,
            'saved_count': len(saved),
            'message': 'Customer special prices updated successfully'
        })

    @action(detail=False, methods=['get'], url_path='history')
    def history(self, request):
        """
        Returns history log of cylinder / product price updates and hikes.
        """
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        records = PriceUpdateHistory.objects.filter(Q(CompanyId=company_id) | Q(CompanyId=0)).order_by('-CreatedTimestamp')[:100]
        serializer = PriceUpdateHistorySerializer(records, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'], url_path='bulk_hike')
    def bulk_hike(self, request):
        """
        Applies price hike / increment across all customers for selected products.
        e.g. Month-start cylinder price increment (e.g. +₹40).
        - Increases existing CustomerProductPrice records for each customer by hike_amount.
        - Increases base Product.SalesPrice by hike_amount.
        - Records history in PriceUpdateHistory and ProductPriceAudit.
        """
        data = request.data
        hikes = data.get('hikes', [])
        if not hikes and data.get('product_id'):
            hikes = [{'product_id': data.get('product_id'), 'hike_amount': data.get('hike_amount')}]

        if not hikes:
            return Response({'error': 'No product hike data provided'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        user_name = getattr(request.user, 'Username', None) or getattr(request.user, 'username', 'Admin')

        results = []
        with transaction.atomic():
            for item in hikes:
                prod_id = item.get('product_id')
                hike_amt = Decimal(str(item.get('hike_amount') or 0))
                if not prod_id or hike_amt == Decimal('0.00'):
                    continue

                prod = Product.objects.filter(ProductId=prod_id).first()
                if not prod:
                    continue

                old_base = prod.SalesPrice or Decimal('0.00')
                new_base = max(Decimal('0.00'), old_base + hike_amt)
                prod.SalesPrice = new_base
                prod.save(update_fields=['SalesPrice'])

                # Log in ProductPriceAudit
                ProductPriceAudit.objects.create(
                    Product=prod,
                    ProductName=prod.ProductName,
                    OldSalesPrice=old_base,
                    NewSalesPrice=new_base,
                    User=request.user if request.user.is_authenticated else None,
                    Role_id=getattr(request.user, 'UserRoleId', None),
                    CompanyId=company_id
                )

                # Update all existing customer-specific prices for this product by +hike_amt
                cust_prices = CustomerProductPrice.objects.filter(Product=prod)
                affected_count = 0
                for cp in cust_prices:
                    cp.SpecialPrice = max(Decimal('0.00'), (cp.SpecialPrice or Decimal('0.00')) + hike_amt)
                    cp.save(update_fields=['SpecialPrice', 'UpdatedTimestamp'])
                    affected_count += 1

                # Log in PriceUpdateHistory
                PriceUpdateHistory.objects.create(
                    Product=prod,
                    ProductName=prod.ProductName,
                    HikeAmount=hike_amt,
                    OldBasePrice=old_base,
                    NewBasePrice=new_base,
                    AffectedCustomersCount=affected_count,
                    UpdatedBy=user_name,
                    CompanyId=company_id
                )
                results.append({
                    'product_id': prod.ProductId,
                    'product_name': prod.ProductName,
                    'hike_amount': float(hike_amt),
                    'old_base_price': float(old_base),
                    'new_base_price': float(new_base),
                    'affected_customers_count': affected_count
                })

        return Response({
            'success': True,
            'results': results,
            'message': f'Price hike successfully applied to {len(results)} product(s).'
        })

    @action(detail=False, methods=['post'], url_path='import_bulk')
    def import_bulk(self, request):
        """
        Bulk import customer prices from CSV/Excel data.
        Payload: {"rows": [{"customer_id": 1, "product_id": 4, "price": 2450.0}, ...]}
        """
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        rows = request.data.get('rows', [])
        if not rows or not isinstance(rows, list):
            return Response({'error': 'A list of rows is required'}, status=status.HTTP_400_BAD_REQUEST)

        # Pre-cache customers and products for O(1) matching
        debtor_ledgers = {l.LedgerId: l for l in Ledger.objects.filter(CompanyId=company_id)}
        debtors_by_name = {l.LedgerName.strip().lower(): l for l in debtor_ledgers.values()}
        debtors_by_phone = {str(l.MobileNumber or l.PhoneNumber or '').strip(): l for l in debtor_ledgers.values() if l.MobileNumber or l.PhoneNumber}

        all_prods = {p.ProductId: p for p in Product.objects.all()}
        prods_by_name = {p.ProductName.strip().lower(): p for p in all_prods.values()}
        prods_by_code = {str(p.ProductCode or '').strip().lower(): p for p in all_prods.values() if p.ProductCode}

        saved_count = 0
        errors = []

        with transaction.atomic():
            for idx, r in enumerate(rows, 1):
                # 1. Resolve Customer
                cust = None
                c_id = r.get('customer_id') or r.get('CustomerLedgerId') or r.get('CustomerLedger')
                try:
                    if c_id and int(c_id) in debtor_ledgers:
                        cust = debtor_ledgers[int(c_id)]
                except Exception:
                    pass
                if not cust and r.get('customer_phone'):
                    phone_clean = str(r.get('customer_phone')).strip()
                    cust = debtors_by_phone.get(phone_clean)
                if not cust and r.get('customer_name'):
                    name_clean = str(r.get('customer_name')).strip().lower()
                    cust = debtors_by_name.get(name_clean)

                if not cust:
                    errors.append(f"Row {idx}: Customer not found ({r.get('customer_name') or r.get('customer_id') or 'Unknown'})")
                    continue

                # 2. Resolve Product
                prod = None
                p_id = r.get('product_id') or r.get('ProductId')
                try:
                    if p_id and int(p_id) in all_prods:
                        prod = all_prods[int(p_id)]
                except Exception:
                    pass
                if not prod and r.get('product_code'):
                    code_clean = str(r.get('product_code')).strip().lower()
                    prod = prods_by_code.get(code_clean)
                if not prod and r.get('product_name'):
                    pname_clean = str(r.get('product_name')).strip().lower()
                    prod = prods_by_name.get(pname_clean)

                if not prod:
                    errors.append(f"Row {idx}: Product not found ({r.get('product_name') or r.get('product_id') or 'Unknown'})")
                    continue

                # 3. Resolve Price
                raw_price = r.get('price') or r.get('special_price') or r.get('SpecialPrice')
                if raw_price is None or str(raw_price).strip() == '':
                    continue

                try:
                    price_val = Decimal(str(raw_price))
                    if price_val <= Decimal('0.00'):
                        CustomerProductPrice.objects.filter(CustomerLedger=cust, Product=prod).delete()
                    else:
                        CustomerProductPrice.objects.update_or_create(
                            CustomerLedger=cust,
                            Product=prod,
                            defaults={'SpecialPrice': price_val, 'CompanyId': company_id}
                        )
                        saved_count += 1
                except Exception:
                    errors.append(f"Row {idx}: Invalid price value '{raw_price}'")

        return Response({
            'success': True,
            'saved_count': saved_count,
            'error_count': len(errors),
            'errors': errors[:20],
            'message': f'Successfully imported {saved_count} customer price record(s).'
        })




class ConnectionPackageViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Connection Packages and Line Items.
    """
    serializer_class = ConnectionPackageSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        ensure_sales_columns()
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        qs = ConnectionPackage.objects.filter(CompanyId=company_id).select_related(
            'CylinderProduct'
        ).prefetch_related('items__Product').order_by('-PackageId')

        is_act = self.request.query_params.get('is_active')
        if is_act is not None:
            qs = qs.filter(IsActive=is_act.lower() in ['true', '1'])

        q = self.request.query_params.get('search')
        if q:
            qs = qs.filter(
                Q(PackageName__icontains=q) |
                Q(Description__icontains=q) |
                Q(CylinderProduct__ProductName__icontains=q)
            )
        return qs

    def perform_create(self, serializer):
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        serializer.save(CompanyId=company_id)


from core.models import Godown
from core.serializers import GodownSerializer

class GodownViewSet(viewsets.ModelViewSet):
    serializer_class = GodownSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        ensure_sales_columns()
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        return Godown.objects.filter(CompanyId=company_id, IsActive=True).select_related('RouteVehicleDriver')

    def perform_create(self, serializer):
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        serializer.save(CompanyId=company_id)


from core.models import FinancialYear
from core.serializers import FinancialYearSerializer
from rest_framework.decorators import action

class FinancialYearViewSet(viewsets.ModelViewSet):
    serializer_class = FinancialYearSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        return FinancialYear.objects.all().order_by('-StartDate')

    @action(detail=True, methods=['post'], url_path='set-active')
    def set_active(self, request, pk=None):
        target = self.get_object()
        FinancialYear.objects.filter(IsActive=True).update(IsActive=False)
        target.IsActive = True
        target.save(update_fields=['IsActive', 'UpdatedAt'])
        return Response({'message': f'Financial year {target.YearName} is now active.', 'active_year': FinancialYearSerializer(target).data})


import os
import time
import base64
from django.conf import settings
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from core.models import PaymentGroup
from core.serializers import PaymentGroupSerializer

def _save_qr_image(data_or_file, group_id):
    qr_dir = os.path.join(settings.MEDIA_ROOT, 'payment_groups')
    os.makedirs(qr_dir, exist_ok=True)
    ts = int(time.time())
    
    if hasattr(data_or_file, 'read'):
        raw_name = getattr(data_or_file, 'name', '') or 'qr.png'
        ext = os.path.splitext(raw_name)[1].lower()
        if ext not in ['.png', '.jpg', '.jpeg', '.webp']:
            ext = '.png'
        filename = f"qr_{group_id}_{ts}{ext}"
        filepath = os.path.join(qr_dir, filename)
        with open(filepath, 'wb') as f:
            for chunk in data_or_file.chunks():
                f.write(chunk)
        return f"payment_groups/{filename}"
    elif isinstance(data_or_file, str) and data_or_file.startswith('data:image/'):
        header, encoded = data_or_file.split(';base64,', 1)
        ext = '.png'
        if 'jpeg' in header or 'jpg' in header:
            ext = '.jpg'
        elif 'webp' in header:
            ext = '.webp'
        filename = f"qr_{group_id}_{ts}{ext}"
        filepath = os.path.join(qr_dir, filename)
        with open(filepath, 'wb') as f:
            f.write(base64.b64decode(encoded))
        return f"payment_groups/{filename}"
    return None

class PaymentGroupViewSet(viewsets.ModelViewSet):
    serializer_class = PaymentGroupSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    pagination_class = None

    def get_queryset(self):
        ensure_sales_columns()
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        qs = (
            PaymentGroup.objects
            .filter(CompanyId=company_id)
            .select_related('BankLedger')
            .prefetch_related('routevehicledriver_set__Route')
            .order_by('PaymentGroupId')
        )
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            qs = qs.filter(IsActive=(is_active.lower() == 'true'))
        return qs

    def create(self, request, *args, **kwargs):
        try:
            company_id = getattr(request.user, 'CompanyId', 1) or 1
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            instance = serializer.save(CompanyId=company_id)

            qr_file = request.FILES.get('qr_code') or request.FILES.get('QRCode') or request.FILES.get('file')
            qr_b64 = request.data.get('qr_code_base64') or (request.data.get('QRCodeLocation') if isinstance(request.data.get('QRCodeLocation'), str) and request.data.get('QRCodeLocation').startswith('data:image/') else None)
            qr_source = qr_file or qr_b64
            if qr_source:
                rel_path = _save_qr_image(qr_source, instance.PaymentGroupId)
                if rel_path:
                    instance.QRCodeLocation = rel_path
                    instance.save(update_fields=['QRCodeLocation'])

            return Response(self.get_serializer(instance).data, status=status.HTTP_201_CREATED)
        except IntegrityError as e:
            return Response({"detail": f"Database integrity error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    def update(self, request, *args, **kwargs):
        try:
            partial = kwargs.pop('partial', False)
            instance = self.get_object()
            serializer = self.get_serializer(instance, data=request.data, partial=partial)
            serializer.is_valid(raise_exception=True)
            instance = serializer.save()

            if request.data.get('remove_qr') in [True, 'true', '1']:
                instance.QRCodeLocation = None
                instance.save(update_fields=['QRCodeLocation'])
            else:
                qr_file = request.FILES.get('qr_code') or request.FILES.get('QRCode') or request.FILES.get('file')
                qr_b64 = request.data.get('qr_code_base64') or (request.data.get('QRCodeLocation') if isinstance(request.data.get('QRCodeLocation'), str) and request.data.get('QRCodeLocation').startswith('data:image/') else None)
                qr_source = qr_file or qr_b64
                if qr_source:
                    rel_path = _save_qr_image(qr_source, instance.PaymentGroupId)
                    if rel_path:
                        instance.QRCodeLocation = rel_path
                        instance.save(update_fields=['QRCodeLocation'])

            return Response(self.get_serializer(instance).data)
        except IntegrityError as e:
            return Response({"detail": f"Database integrity error: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get'], permission_classes=[AllowAny], url_path='qr-code')
    def qr_code(self, request, pk=None):
        instance = self.get_object()
        if not instance.QRCodeLocation:
            return HttpResponse("No QR code found", status=404, content_type="text/plain")
        
        loc = str(instance.QRCodeLocation).replace('\\', '/').lstrip('/')
        media_root_real = os.path.realpath(settings.MEDIA_ROOT)
        candidates = [
            os.path.join(media_root_real, loc),
        ]

        found_path = None
        for cand in candidates:
            real_cand = os.path.realpath(cand)
            if (
                real_cand.startswith(media_root_real + os.sep)
                and os.path.exists(real_cand)
                and os.path.isfile(real_cand)
            ):
                found_path = real_cand
                break

        if not found_path:
            return HttpResponse("QR code file not found on server", status=404, content_type="text/plain")

        import mimetypes
        content_type, _ = mimetypes.guess_type(found_path)
        if not content_type or not content_type.startswith('image/'):
            return HttpResponse("Invalid QR code file type", status=400, content_type="text/plain")

        with open(found_path, 'rb') as f:
            resp = HttpResponse(f.read(), content_type=content_type)
            resp['Cache-Control'] = 'public, max-age=86400'
            return resp

    @action(detail=True, methods=['post'], url_path='upload-qr', parser_classes=[MultiPartParser, FormParser, JSONParser])
    def upload_qr(self, request, pk=None):
        instance = self.get_object()
        qr_file = request.FILES.get('qr_code') or request.FILES.get('QRCode') or request.FILES.get('file')
        qr_b64 = request.data.get('qr_code_base64') or (request.data.get('QRCodeLocation') if isinstance(request.data.get('QRCodeLocation'), str) and request.data.get('QRCodeLocation').startswith('data:image/') else None)
        qr_source = qr_file or qr_b64
        if not qr_source:
            return Response({"detail": "No QR code image provided."}, status=status.HTTP_400_BAD_REQUEST)
        rel_path = _save_qr_image(qr_source, instance.PaymentGroupId)
        if rel_path:
            instance.QRCodeLocation = rel_path
            instance.save(update_fields=['QRCodeLocation'])
            return Response(self.get_serializer(instance).data)
        return Response({"detail": "Failed to process QR image."}, status=status.HTTP_400_BAD_REQUEST)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        active_allocs = instance.routevehicledriver_set.filter(IsActive=True)
        if active_allocs.exists():
            route_names = ", ".join(active_allocs.values_list('Route__RouteName', flat=True).distinct())
            return Response(
                {"detail": f"Cannot delete payment group because it is assigned to active routes: {route_names}."},
                status=status.HTTP_400_BAD_REQUEST
            )
        try:
            return super().destroy(request, *args, **kwargs)
        except IntegrityError as e:
            return Response({"detail": f"Cannot delete payment group: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)


class NotificationAlertsView(APIView):
    """
    Lightweight server-side query returning active Delivery Frequency, Credit Days,
    and Vehicle Expiry (RC / Insurance / Fitness / Pollution) alerts for the bell icon.
    Zero DB migration — client keeps Mark-as-read state in localStorage.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from datetime import date as _date, timedelta as _timedelta
        from django.db.models import Max

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        today = _date.today()
        today_iso = today.isoformat()

        def _fmt(d):
            return d.strftime('%d/%m/%Y') if d else ''

        customer_alerts = []
        vehicle_alerts = []

        # 1. Aggregate approved/completed sales per customer in SQL
        sales_qs = Sales.objects.filter(CompanyId=company_id).exclude(Status='CANCELLED').filter(
            Q(IsApproved=True) | Q(Status='COMPLETED')
        )
        sales_agg = {}
        for row in sales_qs.values('CustomerLedger_id').annotate(
            total_billed=Sum('GrandTotal'),
            total_paid=Sum('PaidAmount'),
            last_sale_date=Max('SalesDate'),
        ):
            cid = row['CustomerLedger_id']
            if cid:
                sales_agg[cid] = row

        # Advance adjustments per customer
        adv_adj_by_cust = {}
        for row in AdvanceAdjustment.objects.filter(
            Sales__CompanyId=company_id,
            Sales__CustomerLedger_id__isnull=False,
        ).exclude(Sales__Status='CANCELLED').values('Sales__CustomerLedger_id').annotate(tot=Sum('AdjustmentAmount')):
            adv_adj_by_cust[row['Sales__CustomerLedger_id']] = float(row['tot'] or 0)

        # Approved receipts per customer
        receipts_by_cust = {}
        for row in Payment.objects.filter(
            PartyLedger__CompanyId=company_id,
            Status='APPROVED',
            PaymentNo__startswith='REC-',
        ).values('PartyLedger_id').annotate(tot=Sum('Amount')):
            if row['PartyLedger_id']:
                receipts_by_cust[row['PartyLedger_id']] = float(row['tot'] or 0)

        # Receipt allocations per customer (to avoid double counting with Sales.PaidAmount)
        alloc_by_cust = {}
        for row in BillwiseAllocation.objects.filter(
            PaymentLine__Payment__PartyLedger__CompanyId=company_id,
            PaymentLine__Payment__Status='APPROVED',
            BillReference__isnull=False,
        ).exclude(BillReference='').values('PaymentLine__Payment__PartyLedger_id').annotate(tot=Sum('AllocatedAmount')):
            pid = row['PaymentLine__Payment__PartyLedger_id']
            if pid:
                alloc_by_cust[pid] = float(row['tot'] or 0)

        ledgers = Ledger.objects.filter(CompanyId=company_id, IsActive=True).select_related('Group')
        for l in ledgers:
            g_name = (l.Group.GroupName or '').lower() if l.Group else ''
            gid = l.Group_id or 0
            l_name = (l.LedgerName or '').strip().lower()
            if (
                gid in (16, 17, 22)
                or 'duties' in g_name
                or 'tax' in g_name
                or re.match(r'^(cgst|sgst|igst|gst|tax|round off)', l_name)
            ):
                continue
            cid = l.LedgerId
            is_debtor = gid == 21 or 'debtor' in g_name or 'customer' in g_name
            sa = sales_agg.get(cid)
            if not is_debtor and not sa:
                continue
            if not sa or not sa.get('last_sale_date'):
                continue

            last_sale_date = sa['last_sale_date']
            last_sale_str = last_sale_date.isoformat()
            cust_name = l.LedgerName or 'Customer'
            phone = l.PhoneNumber or l.MobileNumber or ''

            # Compute customer receivable once so both Refill/Defaulter and Credit alerts carry pending ₹ balance
            op_bal = float(l.OpeningBalance or 0)
            op_type = (l.OpeningBalanceType or 'DR').upper()
            op_debit = op_bal if op_type == 'DR' else -op_bal
            total_billed = float(sa['total_billed'] or 0)
            raw_sales_paid = max(0.0, float(sa['total_paid'] or 0) - adv_adj_by_cust.get(cid, 0.0))
            direct_receipts = receipts_by_cust.get(cid, 0.0)
            net_counter_paid = max(0.0, raw_sales_paid - alloc_by_cust.get(cid, 0.0))
            total_received = max(direct_receipts + net_counter_paid, float(l.CreditBalance or 0))
            receivable = op_debit + total_billed - total_received
            pending_amt = round(receivable, 2) if receivable > 0.01 else 0.0

            # Delivery Frequency alert
            freq_days = int(l.DeliveryFrequencyDays or 15)
            if freq_days > 0:
                next_due = last_sale_date + _timedelta(days=freq_days)
                days_until = (next_due - today).days
                next_due_iso = next_due.isoformat()
                if days_until == 1:
                    customer_alerts.append({
                        'id': f'delivery_tomorrow:{cid}:{today_iso}',
                        'customerId': cid,
                        'customerName': cust_name,
                        'phone': phone,
                        'type': 'delivery_tomorrow',
                        'category': 'delivery',
                        'title': 'Delivery Due Tomorrow',
                        'message': f'{cust_name} refill cycle ({freq_days}d) is due tomorrow ({_fmt(next_due)}).',
                        'dueDate': next_due_iso,
                        'daysOffset': 1,
                        'amount': pending_amt,
                    })
                elif days_until == 0:
                    customer_alerts.append({
                        'id': f'delivery_today:{cid}:{today_iso}',
                        'customerId': cid,
                        'customerName': cust_name,
                        'phone': phone,
                        'type': 'delivery_today',
                        'category': 'delivery',
                        'title': 'Delivery Due Today',
                        'message': f'{cust_name} refill is due today ({_fmt(next_due)}). Last delivery: {_fmt(last_sale_date)}.',
                        'dueDate': next_due_iso,
                        'daysOffset': 0,
                        'amount': pending_amt,
                    })
                elif days_until < 0:
                    od = abs(days_until)
                    customer_alerts.append({
                        'id': f'delivery_overdue:{cid}:{today_iso}',
                        'customerId': cid,
                        'customerName': cust_name,
                        'phone': phone,
                        'type': 'delivery_overdue',
                        'category': 'delivery',
                        'title': f'Defaulter — {od}d Overdue',
                        'message': f'{cust_name} missed refill date ({_fmt(next_due)}) by {od} day(s).',
                        'dueDate': next_due_iso,
                        'daysOffset': days_until,
                        'amount': pending_amt,
                    })

            # Credit / Bill Overdue alert (matches ReceivablesReportPage: includes CreditPeriodDays == 0 with receivable > 0.01)
            credit_days = int(l.CreditPeriodDays or 0)
            if receivable > 0.01:
                due_date = last_sale_date + _timedelta(days=credit_days)
                days_until = (due_date - today).days
                due_iso = due_date.isoformat()
                amt_txt = f"₹{receivable:,.2f}"
                if credit_days > 0 and days_until == 1:
                    customer_alerts.append({
                        'id': f'credit_tomorrow:{cid}:{today_iso}',
                        'customerId': cid,
                        'customerName': cust_name,
                        'phone': phone,
                        'type': 'credit_tomorrow',
                        'category': 'credit',
                        'title': 'Credit Days Ending Tomorrow',
                        'message': f"{cust_name}'s {credit_days}-day credit ends tomorrow ({_fmt(due_date)}). Pending: {amt_txt}.",
                        'dueDate': due_iso,
                        'daysOffset': 1,
                        'amount': round(receivable, 2),
                    })
                elif credit_days > 0 and days_until == 0:
                    customer_alerts.append({
                        'id': f'credit_today:{cid}:{today_iso}',
                        'customerId': cid,
                        'customerName': cust_name,
                        'phone': phone,
                        'type': 'credit_today',
                        'category': 'credit',
                        'title': 'Credit Days Ending Today',
                        'message': f"{cust_name}'s {credit_days}-day credit ends today ({_fmt(due_date)}). Pending: {amt_txt}.",
                        'dueDate': due_iso,
                        'daysOffset': 0,
                        'amount': round(receivable, 2),
                    })
                elif (credit_days > 0 and days_until < 0) or credit_days == 0:
                    od = max(1, abs(days_until))
                    customer_alerts.append({
                        'id': f'credit_overdue:{cid}:{today_iso}',
                        'customerId': cid,
                        'customerName': cust_name,
                        'phone': phone,
                        'type': 'credit_overdue',
                        'category': 'credit',
                        'title': f'Bill Overdue — {od}d' if credit_days == 0 else f'Credit Overdue — {od}d',
                        'message': f'{cust_name} payment ({amt_txt}) is overdue by {od} day(s) since {_fmt(due_date)}.',
                        'dueDate': due_iso,
                        'daysOffset': -od,
                        'amount': round(receivable, 2),
                    })

        # 2. Vehicle compliance expiry alerts (RC / Insurance / Fitness / Pollution)
        compliance_fields = [
            ('RcExpiryDate', 'RC'),
            ('InsuranceExpiryDate', 'Insurance'),
            ('FitnessExpiryDate', 'Fitness'),
            ('PollutionExpiryDate', 'Pollution (PUC)'),
        ]
        vehicles = Vehicle.objects.filter(CompanyId=company_id, IsActive=True)
        for v in vehicles:
            v_num = (v.VehicleNumber or '').strip()
            v_name = (v.VehicleName or '').strip()
            if 'godown' in v_num.lower() or 'godown' in v_name.lower():
                continue
            disp = v_num or v_name or f'Vehicle #{v.VehicleId}'
            for field, label in compliance_fields:
                exp_date = getattr(v, field, None)
                if not exp_date:
                    continue
                days_until = (exp_date - today).days
                exp_iso = exp_date.isoformat()
                if days_until == 2:
                    vehicle_alerts.append({
                        'id': f'vehicle_due_2d:{v.VehicleId}:{field}:{today_iso}',
                        'customerId': v.VehicleId,
                        'customerName': disp,
                        'phone': '',
                        'type': 'vehicle_due_2d',
                        'category': 'vehicle',
                        'title': f'{label} Expiring in 2 Days',
                        'message': f'{disp} — {label} expires on {_fmt(exp_date)}. Please renew soon.',
                        'dueDate': exp_iso,
                        'daysOffset': 2,
                    })
                elif days_until == 1:
                    vehicle_alerts.append({
                        'id': f'vehicle_due_1d:{v.VehicleId}:{field}:{today_iso}',
                        'customerId': v.VehicleId,
                        'customerName': disp,
                        'phone': '',
                        'type': 'vehicle_due_1d',
                        'category': 'vehicle',
                        'title': f'{label} Expiring Tomorrow',
                        'message': f'{disp} — {label} expires tomorrow ({_fmt(exp_date)}).',
                        'dueDate': exp_iso,
                        'daysOffset': 1,
                    })
                elif days_until == 0:
                    vehicle_alerts.append({
                        'id': f'vehicle_due_today:{v.VehicleId}:{field}:{today_iso}',
                        'customerId': v.VehicleId,
                        'customerName': disp,
                        'phone': '',
                        'type': 'vehicle_due_today',
                        'category': 'vehicle',
                        'title': f'{label} Expires Today',
                        'message': f'{disp} — {label} expires today ({_fmt(exp_date)}). Renew immediately.',
                        'dueDate': exp_iso,
                        'daysOffset': 0,
                    })
                elif days_until < 0:
                    ex_days = abs(days_until)
                    vehicle_alerts.append({
                        'id': f'vehicle_expired:{v.VehicleId}:{field}:{today_iso}',
                        'customerId': v.VehicleId,
                        'customerName': disp,
                        'phone': '',
                        'type': 'vehicle_expired',
                        'category': 'vehicle',
                        'title': f'{label} Expired ({ex_days}d ago)',
                        'message': f'{disp} — {label} expired on {_fmt(exp_date)} ({ex_days} day(s) ago).',
                        'dueDate': exp_iso,
                        'daysOffset': days_until,
                    })

        customer_alerts.sort(key=lambda a: (a.get('dueDate') or '', a.get('customerName') or ''), reverse=True)
        vehicle_alerts.sort(key=lambda a: (a.get('dueDate') or '', a.get('customerName') or ''), reverse=True)

        return Response({
            'customer_alerts': customer_alerts,
            'vehicle_alerts': vehicle_alerts,
        })




