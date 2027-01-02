from ._shared import *
from ._shared import _split_sales_cash_bank

from .payments import (
    get_next_receipt_number, get_next_temp_receipt_number,
    sync_sales_billwise_allocation, cleanup_payment_records,
    allocate_receipt_to_pending_bills_or_advance,
    PaymentViewSet,
)
from .masters import RouteViewSet
from .sales import post_sale_voucher

class EndRouteDriverViewSet(viewsets.ModelViewSet):
    """
    Handles daily shift settlements dynamically powered by Sales, SalesLine, and DeliveryNotes.
    Decoupled from legacy EndRouteDriver tables for single-source-of-truth accuracy.
    """
    serializer_class = EndRouteDriverSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_permissions(self):
        if getattr(self, 'action', None) in ['trip_sheet_pdf']:
            return [AllowAny()]
        return super().get_permissions()

    def get_queryset(self):
        u = getattr(self.request, 'user', None)
        company_id = getattr(u, 'CompanyId', 1) if u and getattr(u, 'is_authenticated', False) else 1
        if not company_id:
            company_id = 1
        qs = DeliveryNote.objects.filter(
            CompanyId=company_id,
            Status__in=['PENDING_APPROVAL', 'COMPLETED', 'SETTLED', 'RECEIPT_PENDING']
        ).exclude(
            Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
        )
        user_godown_id = getattr(u, 'GodownId', None)
        user_role = getattr(u.UserRole, 'RoleName', '') if hasattr(u, 'UserRole') and u.UserRole else ''
        if user_godown_id and user_role not in ('Administrator', 'Manager'):
            qs = qs.filter(Q(GodownId=user_godown_id) | Q(CreatedById=getattr(u, 'UserId', None)))
        return qs.select_related(
            'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver', 'RouteVehicleDriver__Route'
        ).order_by('-DeliveryDate', '-DeliveryNoteId')

    def list(self, request, *args, **kwargs):
        """
        Dynamically returns driver shift records aggregated directly from DeliveryNotes and Sales.
        Only includes shifts where driver has submitted End Shift (PENDING_APPROVAL) or that are settled (COMPLETED).
        """
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        dn_id_filter = kwargs.get('dn_id')

        dn_qs = DeliveryNote.objects.filter(
            CompanyId=company_id,
            Status__in=['PENDING_APPROVAL', 'COMPLETED', 'SETTLED', 'RECEIPT_PENDING']
        ).exclude(
            Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
        )
        if dn_id_filter:
            dn_qs = dn_qs.filter(DeliveryNoteId=dn_id_filter)
        elif user_godown_id and user_role not in ('Administrator',):
            dn_qs = dn_qs.filter(Q(GodownId=user_godown_id) | Q(CreatedById=getattr(user, 'UserId', None)))
        dn_qs = dn_qs.select_related(
            'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver', 'RouteVehicleDriver__Route'
        ).prefetch_related('lines__Product', 'lines__Unit').order_by('-DeliveryDate', '-DeliveryNoteId')

        items = []
        for dn in dn_qs:
            alloc = dn.RouteVehicleDriver
            s_date = dn.DeliveryDate

            # Time-window scoping: scope strictly to this delivery note shift
            next_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=dn.RouteVehicleDriver_id,
                DeliveryNoteId__gt=dn.DeliveryNoteId
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).order_by('DeliveryNoteId').first()

            prev_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=dn.RouteVehicleDriver_id,
                DeliveryNoteId__lt=dn.DeliveryNoteId
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).order_by('-DeliveryNoteId').first()

            sales_qs = Sales.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=dn.RouteVehicleDriver_id
            ).exclude(Status='CANCELLED')

            if dn.DeliveryNoteId:
                sales_qs = sales_qs.filter(
                    Q(RouteTripId=dn.DeliveryNoteId) |
                    (Q(RouteTripId__isnull=True) & (
                        Q(CreatedAt__gte=dn.CreatedAt) if dn.CreatedAt else Q(SalesDate=dn.DeliveryDate)
                    ))
                )
            elif dn.CreatedAt:
                sales_qs = sales_qs.filter(CreatedAt__gte=dn.CreatedAt)
            else:
                sales_qs = sales_qs.filter(SalesDate=dn.DeliveryDate)

            if prev_dn and prev_dn.CreatedAt:
                sales_qs = sales_qs.filter(
                    Q(RouteTripId=dn.DeliveryNoteId) |
                    (Q(RouteTripId__isnull=True) & Q(CreatedAt__gt=prev_dn.CreatedAt))
                )

            if next_dn and next_dn.CreatedAt:
                sales_qs = sales_qs.filter(
                    Q(RouteTripId=dn.DeliveryNoteId) |
                    (Q(RouteTripId__isnull=True) & Q(CreatedAt__lt=next_dn.CreatedAt))
                )

            if dn.Status in ('COMPLETED', 'SETTLED', 'RECEIPT_PENDING'):
                sales_qs = sales_qs.filter(Status='COMPLETED')
            else:
                sales_qs = sales_qs.exclude(Status='COMPLETED')

            trip_expenses_qs = RouteExpense.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=dn.RouteVehicleDriver_id
            )
            if dn.CreatedAt:
                trip_expenses_qs = trip_expenses_qs.filter(CreatedAt__gte=dn.CreatedAt)
            else:
                trip_expenses_qs = trip_expenses_qs.filter(ExpenseDate=dn.DeliveryDate)
            if prev_dn and prev_dn.CreatedAt:
                trip_expenses_qs = trip_expenses_qs.filter(CreatedAt__gt=prev_dn.CreatedAt)
            if next_dn and next_dn.CreatedAt:
                trip_expenses_qs = trip_expenses_qs.filter(CreatedAt__lt=next_dn.CreatedAt)

            # Cash & Bank collections (strictly actual collected money, including split payments and custom bank/UPI group names)
            c_coll, b_coll = _split_sales_cash_bank(sales_qs)

            # Also include standalone route collection receipts for this shift
            # Deduplicate receipts tied directly to shift sales invoices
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

            all_shift_pmts = list(
                Payment.objects.filter(
                    DeliveryNoteId=dn.DeliveryNoteId
                ).exclude(Status='CANCELLED').select_related('PartyLedger').prefetch_related('lines').order_by('-PaymentId')
            )
            shift_standalone_pmts = []
            for sp in all_shift_pmts:
                if sp.PaymentId in linked_pmt_ids:
                    continue
                sp_narr = (sp.Narration or '').upper()
                if any(sid in sp_narr for sid in shift_sale_identifiers if sid):
                    continue
                sp_ref = (sp.ReferenceNumber or sp.PaymentNo or '').strip().upper()
                if sp_ref and sp_ref in shift_sale_identifiers:
                    continue
                shift_standalone_pmts.append(sp)

            for sp in shift_standalone_pmts:
                sp_c = 0.0
                sp_u = 0.0
                for spl in sp.lines.all():
                    sp_pm = (spl.PaymentMode or '').upper()
                    if 'UPI' in sp_pm or 'BANK' in sp_pm or 'ONLINE' in sp_pm:
                        sp_u += float(spl.Amount or 0)
                    else:
                        sp_c += float(spl.Amount or 0)
                c_coll += sp_c
                b_coll += sp_u

            cash_amt = c_coll
            bank_amt = b_coll
            gross_amt = float(sales_qs.aggregate(s=Sum('PaidAmount'))['s'] or 0) + sum(float(sp.Amount or 0) for sp in shift_standalone_pmts)

            # Driver trip expenses for this shift
            trip_expenses = float(trip_expenses_qs.aggregate(s=Sum('Amount'))['s'] or 0)
            cash_expenses = 0.0
            bank_expenses = 0.0
            for te in trip_expenses_qs:
                pm = (getattr(te, 'PaymentMode', 'Cash') or 'Cash').lower()
                amt = float(te.Amount or 0)
                if pm == 'cash':
                    cash_expenses += amt
                else:
                    bank_expenses += amt
            net_cash = cash_amt - cash_expenses
            net_bank = bank_amt - bank_expenses

            # Aggregated product lines combining DeliveryNote (Loaded) and SalesLine (Delivered)
            prod_map = {}

            # 1. First, populate from DeliveryNote lines (Morning Loaded stock)
            for dnl in dn.lines.all():
                p = dnl.Product
                p_id = dnl.Product_id
                if not p_id:
                    continue
                if p_id not in prod_map:
                    unit_name = 'Cyls'
                    try:
                        if dnl.Unit_id and dnl.Unit:
                            unit_name = dnl.Unit.UnitName
                    except Exception:
                        pass
                    if unit_name == 'Cyls' and p:
                        try:
                            if p.Unit_id and p.Unit:
                                unit_name = p.Unit.UnitName
                        except Exception:
                            pass

                    prod_map[p_id] = {
                        'EndRouteDriverLineId': dnl.DeliveryNoteLineId,
                        'Product': p_id,
                        'product_name': p.ProductName if p else 'Cylinder',
                        'Unit': dnl.Unit_id or (p.Unit_id if p else 1),
                        'unit_name': unit_name,
                        'LoadedQty': 0,
                        'DeliveredQty': 0,
                        'FilledQty': 0,
                        'EmptyQty': 0,
                        'Rate': float(dnl.Rate or (p.SalesPrice if p else 0) or 0),
                        'Amount': 0.0,
                    }
                prod_map[p_id]['LoadedQty'] += int(dnl.Quantity or 0)

            # 2. Next, accumulate Delivered full and Empty returned from Sales lines
            lines_qs = SalesLine.objects.filter(Sales__in=sales_qs).select_related('Product', 'Unit')
            for l in lines_qs:
                p = l.Product
                p_id = l.Product_id
                if not p_id:
                    continue
                if p_id not in prod_map:
                    unit_name = 'Cyls'
                    try:
                        if l.Unit_id and l.Unit:
                            unit_name = l.Unit.UnitName
                    except Exception:
                        pass
                    if unit_name == 'Cyls' and p:
                        try:
                            if p.Unit_id and p.Unit:
                                unit_name = p.Unit.UnitName
                        except Exception:
                            pass

                    prod_map[p_id] = {
                        'EndRouteDriverLineId': l.SalesLineId,
                        'Product': p_id,
                        'product_name': p.ProductName if p else (l.ProductName or 'Cylinder'),
                        'Unit': l.Unit_id or (p.Unit_id if p else 1),
                        'unit_name': unit_name,
                        'LoadedQty': 0,
                        'DeliveredQty': 0,
                        'FilledQty': 0,
                        'EmptyQty': 0,
                        'Rate': float(l.SalesPrice or (p.SalesPrice if p else 0) or 0),
                        'Amount': 0.0,
                    }
                prod_map[p_id]['DeliveredQty'] += int(l.Quantity or 0)
                prod_map[p_id]['EmptyQty'] += int(l.EmptyQuantity or 0)
                prod_map[p_id]['Amount'] += float(l.Total or 0)

            # 3. Calculate Unsold Full (FilledQty) = max(0, LoadedQty - DeliveredQty) or read from settled StockMovements
            settled_cross_rn_ids = list(
                ReceiptNote.objects.filter(
                    CompanyId=company_id,
                    Remarks__icontains=f"Shift DN ID: {dn.DeliveryNoteId}",
                    Status__in=['COMPLETED', 'SETTLED'],
                ).values_list('ReceiptNoteId', flat=True)
            )
            sm_ref_ids = [dn.DeliveryNoteId] + settled_cross_rn_ids
            for p_id, p_info in prod_map.items():
                if dn.Status in ('COMPLETED', 'SETTLED'):
                    sm_f = StockMovement.objects.filter(
                        CompanyId=company_id, ReferenceId__in=sm_ref_ids, Product_id=p_id, TransactionType='VAN_UNLOAD_FULL'
                    ).aggregate(s=Sum('OutQty'))['s']
                    sm_e = StockMovement.objects.filter(
                        CompanyId=company_id, ReferenceId__in=sm_ref_ids, Product_id=p_id, TransactionType='VAN_UNLOAD_EMPTY'
                    ).aggregate(s=Sum('OutQty'))['s']
                    p_info['FilledQty'] = int(sm_f) if sm_f is not None else max(0, p_info['LoadedQty'] - p_info['DeliveredQty'])
                    p_info['EmptyQty'] = int(sm_e) if sm_e is not None else p_info['EmptyQty']
                else:
                    p_info['FilledQty'] = max(0, p_info['LoadedQty'] - p_info['DeliveredQty'])

            total_loaded = sum(p['LoadedQty'] for p in prod_map.values())
            total_delivered = sum(p['DeliveredQty'] for p in prod_map.values())
            total_filled = sum(p['FilledQty'] for p in prod_map.values())
            total_empty = sum(p['EmptyQty'] for p in prod_map.values())

            if dn.Status == 'COMPLETED':
                status_str = 'SETTLED'
            elif dn.Status == 'RECEIPT_PENDING':
                status_str = 'AWAITING_RECEIPT'
            else:
                status_str = 'PENDING'
            net_balance = (cash_amt + bank_amt) - trip_expenses

            from core.models import Godown
            source_godown = None
            if dn.GodownId:
                source_godown = Godown.objects.filter(CompanyId=company_id, GodownId=dn.GodownId).first()
            if not source_godown:
                source_sm = StockMovement.objects.filter(
                    CompanyId=company_id,
                    ReferenceId=dn.DeliveryNoteId,
                    TransactionType='DELIVERY_NOTE',
                    OutQty__gt=0
                ).first()
                if source_sm and source_sm.RouteVehicleDriverId:
                    source_godown = Godown.objects.filter(CompanyId=company_id, RouteVehicleDriver_id=source_sm.RouteVehicleDriverId).first()

            created_by_username = None
            if dn.CreatedById:
                from django.contrib.auth import get_user_model
                User = get_user_model()
                cb_user = User.objects.filter(UserId=dn.CreatedById).first()
                if cb_user:
                    created_by_username = cb_user.Username
            if not source_godown:
                godowns = list(Godown.objects.filter(CompanyId=company_id, IsActive=True))
                source_godown = next((g for g in godowns if g.IsCentral), None) or (godowns[0] if godowns else None)

            sales_data = []
            for s in sales_qs.select_related('CustomerLedger').prefetch_related('edit_history', 'lines__Product'):
                clean_edits = sanitize_sale_edit_history(s.edit_history.all().order_by('EditId'), s.GrandTotal)
                edits = [{
                    'EditId': eh.EditId,
                    'EditedAt': eh.EditedAt.isoformat() if eh.EditedAt else None,
                    'EditedBy': eh.EditedBy,
                    'OldGrandTotal': float(eh.OldGrandTotal or 0),
                    'NewGrandTotal': float(eh.NewGrandTotal or 0),
                    'OldPaymentMethod': eh.OldPaymentMethod or 'Cash',
                    'NewPaymentMethod': eh.NewPaymentMethod or 'Cash',
                    'Notes': eh.Notes or '',
                } for eh in clean_edits]
                c_name = getattr(s, 'CustomerName', None) or (s.CustomerLedger.LedgerName if s.CustomerLedger else 'Customer')
                pmt = Payment.objects.filter(
                    Q(Narration__icontains=s.SalesNo) | (Q(Narration__icontains=s.InvoiceNo) if s.InvoiceNo else Q())
                ).first()
                if not pmt:
                    bill_refs = [x for x in (s.SalesNo, s.InvoiceNo) if x]
                    bwa = BillwiseAllocation.objects.filter(
                        BillReference__in=bill_refs,
                        PaymentLine__Payment__isnull=False,
                    ).select_related('PaymentLine__Payment').exclude(
                        PaymentLine__Payment__Status='CANCELLED'
                    ).order_by('-BillwiseAllocationId').first()
                    if bwa and bwa.PaymentLine and bwa.PaymentLine.Payment:
                        pmt = bwa.PaymentLine.Payment
                r_no = None
                r_status = None
                if pmt:
                    r_no = pmt.PaymentNo or pmt.ReferenceNumber or f"REC-{pmt.PaymentId:03d}"
                    r_status = pmt.Status or 'APPROVED'
                elif s.PaidAmount and s.PaidAmount > 0:
                    r_no = 'TREC (Pending)'
                    r_status = 'PENDING'

                sales_data.append({
                    'SalesId': s.SalesId,
                    'InvoiceNo': s.InvoiceNo,
                    'CustomerName': c_name,
                    'GrandTotal': float(s.GrandTotal or 0),
                    'PaidAmount': float(s.PaidAmount or 0),
                    'PaymentMethod': s.PaymentMethod or 'Cash',
                    'Notes': s.Notes or '',
                    'ReceiptNo': r_no,
                    'ReceiptStatus': r_status,
                    'IsEdited': bool(getattr(s, 'IsEdited', False) or len(edits) > 0),
                    'is_edited': bool(getattr(s, 'IsEdited', False) or len(edits) > 0),
                    'EditReason': s.EditReason or '',
                    'EditedBy': s.EditedBy or '',
                    'EditedAt': s.EditedAt.isoformat() if s.EditedAt else None,
                    'TotalDeliveredQty': float(s.TotalDeliveredQty or 0),
                    'TotalEmptyQty': float(s.TotalEmptyQty or 0),
                    'delivered_qty': float(s.TotalDeliveredQty or 0),
                    'empty_returned': float(s.TotalEmptyQty or 0),
                    'time': s.CreatedAt.strftime('%I:%M %p') if getattr(s, 'CreatedAt', None) else '',
                    'created_at': s.CreatedAt.isoformat() if getattr(s, 'CreatedAt', None) else '',
                    'lines': [
                        {
                            'product_name': ln.ProductName or (ln.Product.ProductName if ln.Product else ''),
                            'quantity': float(ln.Quantity or 0),
                            'empty_quantity': float(ln.EmptyQuantity or 0),
                        }
                        for ln in s.lines.all()
                    ],
                    'edit_history': edits,
                })

            adjustments_data = []
            for sp in shift_standalone_pmts:
                sp_ref = sp.ReferenceNumber or sp.PaymentNo or f"TREC-{sp.PaymentId}"
                sp_c = 0.0
                sp_u = 0.0
                for spl in sp.lines.all():
                    sp_pm = (spl.PaymentMode or '').upper()
                    if 'UPI' in sp_pm or 'BANK' in sp_pm or 'ONLINE' in sp_pm:
                        sp_u += float(spl.Amount or 0)
                    else:
                        sp_c += float(spl.Amount or 0)
                sp_total = float(sp.Amount or (sp_c + sp_u))
                c_name = sp.PartyLedger.LedgerName if sp.PartyLedger else 'Direct Customer'
                p_mode_label = 'Split' if (sp_c > 0 and sp_u > 0) else ('Bank / UPI' if sp_u > 0 else 'Cash')
                if '[SHIFT_ADJ]' in (sp.Narration or ''):
                    adjustments_data.append({
                        'PaymentId': sp.PaymentId,
                        'ReceiptNo': sp.PaymentNo or sp_ref,
                        'CustomerLedgerId': sp.PartyLedger_id,
                        'CustomerName': c_name,
                        'PaymentMethod': p_mode_label,
                        'CashAmount': sp_c,
                        'BankAmount': sp_u,
                        'Amount': sp_total,
                        'Notes': sp.Narration or '',
                        'Status': sp.Status or 'APPROVED',
                        'CreatedAt': sp.CreatedAt.isoformat() if sp.CreatedAt else None,
                    })
                    continue
                sales_data.append({
                    'SalesId': None,
                    'InvoiceNo': sp_ref,
                    'CustomerName': c_name,
                    'GrandTotal': sp_total,
                    'PaidAmount': sp_total,
                    'PaymentMethod': 'Split' if (sp_c > 0 and sp_u > 0) else ('UPI' if sp_u > 0 else 'Cash'),
                    'Notes': sp.Narration or 'Route Collection Receipt',
                    'ReceiptNo': sp_ref,
                    'ReceiptStatus': sp.Status or 'PENDING',
                    'IsEdited': False,
                    'is_edited': False,
                    'EditReason': '',
                    'EditedBy': '',
                    'EditedAt': None,
                    'TotalDeliveredQty': 0,
                    'TotalEmptyQty': 0,
                    'delivered_qty': 0,
                    'empty_returned': 0,
                    'edit_history': [],
                })

            settled_cross_rn = ReceiptNote.objects.filter(
                CompanyId=company_id,
                Remarks__icontains=f"Shift DN ID: {dn.DeliveryNoteId}",
                Status__in=['COMPLETED', 'SETTLED'],
            ).first()

            items.append({
                'EndRouteDriverId': dn.DeliveryNoteId,
                'settled_cross_receipt_note': settled_cross_rn.ReceiptNoteNo if settled_cross_rn else None,
                'ShiftDate': str(s_date),
                'RouteVehicleDriver': dn.RouteVehicleDriver_id,
                'route_id': alloc.Route_id if alloc else None,
                'driver_name': alloc.Driver.DriverName if alloc and alloc.Driver else 'Driver',
                'vehicle_number': alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else 'Van',
                'route_name': alloc.Route.RouteName if alloc and alloc.Route else 'Route',
                'source_godown_id': dn.GodownId or (source_godown.GodownId if source_godown else 1),
                'source_godown_name': source_godown.GodownName if source_godown else 'Main Godown',
                'GodownId': dn.GodownId or (source_godown.GodownId if source_godown else 1),
                'godown_name': source_godown.GodownName if source_godown else 'Main Godown',
                'CreatedById': dn.CreatedById,
                'created_by_name': created_by_username,
                'Ledger': 24,
                'ledger_name': 'Cash in Hand' if cash_amt >= bank_amt else 'Bank Accounts',
                'CompanyId': company_id,
                'Remarks': dn.Remarks or f"Shift: {alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else 'Van'}",
                'Status': status_str,
                'CreatedAt': dn.CreatedAt.isoformat() if (hasattr(dn, 'CreatedAt') and dn.CreatedAt) else str(s_date),
                'cash_amount': cash_amt,
                'bank_amount': bank_amt,
                'gross_amount': gross_amt,
                'trip_expenses': trip_expenses,
                'cash_expense': cash_expenses,
                'bank_expense': bank_expenses,
                'net_balance': net_balance,
                'net_cash': net_cash,
                'net_bank': net_bank,
                'total_loaded': total_loaded,
                'total_delivered': total_delivered,
                'total_filled': total_filled,
                'total_unsold': total_filled,
                'total_empty': total_empty,
                'lines': list(prod_map.values()),
                'sales': sales_data,
                'adjustments': adjustments_data,
            })

        return Response(items)

    @action(detail=True, methods=['post'], url_path='add-adjustment')
    def add_adjustment(self, request, pk=None):
        ensure_payment_columns()
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        dn = DeliveryNote.objects.filter(
            DeliveryNoteId=pk,
            CompanyId=company_id
        ).select_related('RouteVehicleDriver__PaymentGroup__BankLedger').first()
        if not dn:
            return Response({'detail': 'End allocation record not found.'}, status=status.HTTP_404_NOT_FOUND)

        data = request.data
        party_id = data.get('customer_id') or data.get('PartyLedgerId') or data.get('CustomerLedgerId')
        party = Ledger.objects.filter(LedgerId=party_id).select_related('Group').first() if party_id else None
        if not party:
            return Response({'detail': 'Please select a valid customer.'}, status=status.HTTP_400_BAD_REQUEST)

        pm_raw = str(data.get('payment_method') or data.get('PaymentMethod') or 'CASH').strip().upper()
        try:
            amount = Decimal(str(data.get('amount') or 0))
        except Exception:
            amount = Decimal('0.00')

        cash_amt = Decimal('0.00')
        bank_amt = Decimal('0.00')
        if pm_raw == 'SPLIT':
            try:
                cash_amt = Decimal(str(data.get('cash_amount') or 0))
                bank_amt = Decimal(str(data.get('bank_amount') or 0))
            except Exception:
                return Response({'detail': 'Invalid split cash/bank amounts.'}, status=status.HTTP_400_BAD_REQUEST)
            if cash_amt < 0 or bank_amt < 0 or (cash_amt + bank_amt) <= 0:
                return Response({'detail': 'Cash and Bank split amounts must be greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)
            if amount <= 0:
                amount = cash_amt + bank_amt
            elif (cash_amt + bank_amt) != amount:
                amount = cash_amt + bank_amt
        else:
            if amount <= 0:
                return Response({'detail': 'Amount must be greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)
            if 'BANK' in pm_raw or 'UPI' in pm_raw or 'ONLINE' in pm_raw:
                bank_amt = amount
            else:
                cash_amt = amount

        notes = str(data.get('notes') or data.get('Notes') or '').strip()
        narr = f"[SHIFT_ADJ] Shift Adjustment Receipt ({dn.DeliveryNoteNo} | RVD:{dn.RouteVehicleDriver_id})"
        if notes:
            narr = f"{narr} | {notes}"

        cash_led = (
            Ledger.objects.filter(LedgerId=24).first()
            or Ledger.objects.filter(CompanyId=company_id, Group_id=16).first()
            or Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first()
        )
        rvd_bank = (
            dn.RouteVehicleDriver.PaymentGroup.BankLedger
            if (dn.RouteVehicleDriver and dn.RouteVehicleDriver.PaymentGroup and dn.RouteVehicleDriver.PaymentGroup.BankLedger)
            else None
        )
        bank_led = (
            rvd_bank
            or Ledger.objects.filter(LedgerId=56).first()
            or Ledger.objects.filter(CompanyId=company_id, Group_id=17).first()
            or Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Bank').first()
            or cash_led
        )

        with transaction.atomic():
            safe_sync_sequence('Payment', 'PaymentId')
            safe_sync_sequence('PaymentLine', 'PaymentLineId')
            safe_sync_sequence('BillwiseAllocation', 'BillwiseAllocationId')

            rec_no = get_next_receipt_number()
            payment = Payment.objects.create(
                PartyLedger=party,
                Amount=amount,
                Narration=narr,
                PaymentNo=rec_no,
                ReferenceNumber=None,
                Status='APPROVED',
                DeliveryNoteId=dn.DeliveryNoteId,
                GodownId=dn.GodownId or 1,
            )

            created_lines = []
            line_no = 1
            if cash_amt > 0:
                created_lines.append(
                    PaymentLine.objects.create(
                        Payment=payment,
                        LineNo=line_no,
                        PaymentMode='Cash',
                        Ledger=cash_led or party,
                        Amount=cash_amt,
                        Narration=narr,
                    )
                )
                line_no += 1
            if bank_amt > 0:
                created_lines.append(
                    PaymentLine.objects.create(
                        Payment=payment,
                        LineNo=line_no,
                        PaymentMode='Bank',
                        Ledger=bank_led or party,
                        Amount=bank_amt,
                        Narration=narr,
                    )
                )

            allocate_receipt_to_pending_bills_or_advance(payment, company_id, update_sales_paid=False)
            alloc_instances = [
                (ba, ba.BillType, ba.BillReference, ba.AllocatedAmount)
                for ba in BillwiseAllocation.objects.filter(
                    ReferenceTable__in=['Receipt', 'Payment'],
                    ReferenceId=payment.PaymentId,
                )
            ]

            PaymentViewSet()._post_voucher_for_payment(
                payment=payment,
                party=party,
                amount=amount,
                created_lines=created_lines,
                alloc_instances=alloc_instances,
                company_id=company_id,
                custom_payment_date=date.today(),
                narration=narr,
                is_customer_receipt=True,
            )

        return Response({
            'PaymentId': payment.PaymentId,
            'ReceiptNo': payment.PaymentNo,
            'CustomerLedgerId': party.LedgerId,
            'CustomerName': party.LedgerName,
            'PaymentMethod': 'Split' if (cash_amt > 0 and bank_amt > 0) else ('Bank / UPI' if bank_amt > 0 else 'Cash'),
            'CashAmount': float(cash_amt),
            'BankAmount': float(bank_amt),
            'Amount': float(amount),
            'Notes': payment.Narration,
            'Status': payment.Status,
            'CreatedAt': payment.CreatedAt.isoformat() if payment.CreatedAt else None,
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['delete'], url_path='delete-adjustment')
    def delete_adjustment(self, request, pk=None):
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        payment_id = request.query_params.get('payment_id') or request.data.get('payment_id')
        if not payment_id:
            return Response({'detail': 'payment_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        pmt = Payment.objects.filter(
            PaymentId=payment_id,
            DeliveryNoteId=pk,
            Narration__icontains='[SHIFT_ADJ]'
        ).first()
        if not pmt:
            return Response({'detail': 'Adjustment receipt not found for this shift.'}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            party_id = pmt.PartyLedger_id
            payment_ledger_ids = list(pmt.lines.values_list('Ledger_id', flat=True))
            line_ids = list(pmt.lines.values_list('PaymentLineId', flat=True))

            advances = CustomerAdvance.objects.filter(Payment=pmt)
            for adv in advances:
                adv.adjustments.all().delete()
            advances.delete()

            vouchers = Voucher.objects.filter(
                Q(ReferenceTable__in=['Payment', 'Receipt'], ReferenceId=pmt.PaymentId) |
                Q(VoucherNo__in=[f"REC-VCH-{pmt.PaymentId}", f"PAY-VCH-{pmt.PaymentId}"])
            )
            for v in vouchers:
                v.lines.all().delete()
            vouchers.delete()

            BillwiseAllocation.objects.filter(
                Q(ReferenceTable__in=['Receipt', 'Payment'], ReferenceId=pmt.PaymentId) |
                Q(ReferenceTable='PaymentLine', ReferenceId__in=line_ids)
            ).delete()

            pmt.lines.all().delete()
            pmt.delete()

            sync_ledger_balances(party_id, *payment_ledger_ids)

        return Response({'deleted': True, 'payment_id': int(payment_id)}, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        pk = kwargs.get('pk')
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        dn = DeliveryNote.objects.filter(
            DeliveryNoteId=pk,
            CompanyId=company_id
        ).select_related('RouteVehicleDriver').first()
        if not dn:
            return Response({'detail': 'End allocation record not found.'}, status=status.HTTP_404_NOT_FOUND)

        is_approved_dn = (dn.Status or '').upper() in ('COMPLETED', 'SETTLED', 'RECEIPT_PENDING')
        permanent_delete = request.query_params.get('permanent') == 'true' or is_approved_dn

        # For unapproved/pending end allocations, revert back to the van ONLY if the van has no newer/active shift
        if not permanent_delete:
            rvd_id = dn.RouteVehicleDriver_id
            vehicle_id = dn.RouteVehicleDriver.Vehicle_id if dn.RouteVehicleDriver else None

            newer_dn_exists = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=rvd_id,
                DeliveryNoteId__gt=dn.DeliveryNoteId,
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).exists()

            other_loaded_qs = DeliveryNote.objects.filter(
                CompanyId=company_id,
                Status='LOADED',
            ).exclude(DeliveryNoteId=dn.DeliveryNoteId).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            )
            if vehicle_id:
                other_loaded_qs = other_loaded_qs.filter(
                    Q(RouteVehicleDriver_id=rvd_id) | Q(RouteVehicleDriver__Vehicle_id=vehicle_id)
                )
            else:
                other_loaded_qs = other_loaded_qs.filter(RouteVehicleDriver_id=rvd_id)

            if newer_dn_exists or other_loaded_qs.exists():
                return Response(
                    {'detail': 'Cannot revert to van — this van already has a new active allocation.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            with transaction.atomic():
                StockMovement.objects.filter(
                    CompanyId=company_id,
                    ReferenceId=dn.DeliveryNoteId,
                    TransactionType__in=['VAN_UNLOAD_FULL', 'GODOWN_RETURN_FULL', 'VAN_UNLOAD_EMPTY', 'GODOWN_RETURN_EMPTY']
                ).delete()
                StockMovement.objects.filter(
                    CompanyId=company_id,
                    TransactionNo=f"ERD-{dn.DeliveryNoteId}"
                ).delete()
                dn.Status = 'LOADED'
                dn.save(update_fields=['Status'])

            return Response(
                {'reverted_to': 'LOADED', 'message': 'Shift reverted back to van.'},
                status=status.HTTP_200_OK,
            )

        # For cross-depot shifts, require deleting the settled Receipt Note first so stock & status stay strictly in sync
        settled_cross_rn = ReceiptNote.objects.filter(
            CompanyId=company_id,
            Remarks__icontains=f"Shift DN ID: {dn.DeliveryNoteId}",
            Status__in=['COMPLETED', 'SETTLED'],
        ).first()
        if settled_cross_rn:
            return Response(
                {'detail': f'Please delete Receipt Note {settled_cross_rn.ReceiptNoteNo} first before reverting this end allocation.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Approved End Allocation: Revert settlement back to PENDING_APPROVAL (Pending Verification)
        # Reverses godown unload stock movements, accounting vouchers, and receipt approvals,
        # while keeping the Delivery Note, morning load, driver sales, receipts, and expenses intact.
        with transaction.atomic():
            self.revert_approved_shift_dn(dn, company_id)

        return Response(
            {
                'reverted_to': 'PENDING_APPROVAL',
                'message': 'Approved end allocation reverted back to Pending Verification.',
            },
            status=status.HTTP_200_OK,
        )

    @staticmethod
    def revert_approved_shift_dn(dn, company_id):
        dn_id = dn.DeliveryNoteId
        rvd_id = dn.RouteVehicleDriver_id
        dn_created_at = dn.CreatedAt
        dn_delivery_date = dn.DeliveryDate

        # 1. Remove only settlement unload/return stock movements & cross-depot transfers (keep morning DELIVERY_NOTE load)
        StockMovement.objects.filter(
            CompanyId=company_id,
            ReferenceId=dn_id,
            TransactionType__in=[
                'VAN_UNLOAD_FULL',
                'GODOWN_RETURN_FULL',
                'VAN_UNLOAD_EMPTY',
                'GODOWN_RETURN_EMPTY',
            ]
        ).delete()
        StockMovement.objects.filter(
            CompanyId=company_id,
            TransactionNo=f"ERD-{dn_id}"
        ).delete()

        cross_rns = list(ReceiptNote.objects.filter(
            CompanyId=company_id,
            Remarks__icontains=f"Shift DN ID: {dn_id}"
        ))
        cross_rn_nos = [crn.ReceiptNoteNo for crn in cross_rns if crn.ReceiptNoteNo]
        for crn in cross_rns:
            StockMovement.objects.filter(
                CompanyId=company_id,
                ReferenceId=crn.ReceiptNoteId,
                TransactionType__in=['RECEIPT_NOTE', 'RECEIPT_NOTE_RETURN', 'GODOWN_RETURN_FULL', 'GODOWN_RETURN_EMPTY', 'VAN_UNLOAD_FULL', 'VAN_UNLOAD_EMPTY', 'TRANSFER_IN']
            ).delete()
            crn.lines.all().delete()
            crn.delete()

        tdn_q = Q(Remarks__icontains=f"Shift DN ID: {dn_id}")
        for rno in cross_rn_nos:
            tdn_q |= Q(Remarks__icontains=f"Pending Receipt Note: {rno}")
        cross_tdns = DeliveryNote.objects.filter(
            CompanyId=company_id,
            DeliveryNoteNo__startswith='TDN-',
        ).filter(tdn_q)
        for ctdn in cross_tdns:
            StockMovement.objects.filter(
                CompanyId=company_id,
                ReferenceId=ctdn.DeliveryNoteId,
                TransactionType__in=['DELIVERY_NOTE', 'DELIVERY_NOTE_OUT', 'TRANSFER_OUT']
            ).delete()
            ctdn.lines.all().delete()
        cross_tdns.delete()

        # 2. Match all Sales belonging to this shift (matching settle() scoping, excluding Office/Godown sales)
        prev_dn = DeliveryNote.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=rvd_id,
            DeliveryNoteId__lt=dn_id
        ).exclude(
            Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
        ).order_by('-DeliveryNoteId').first()

        next_dn = DeliveryNote.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=rvd_id,
            DeliveryNoteId__gt=dn_id
        ).exclude(
            Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
        ).order_by('DeliveryNoteId').first()

        sales_qs = Sales.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=rvd_id,
        ).exclude(
            Status='CANCELLED'
        ).exclude(
            Q(InvoiceNo__startswith='INVM-') | Q(InvoiceNo__startswith='INVT-') | Q(InvoiceNo__startswith='INV-OFF-')
        )

        sales_qs = sales_qs.filter(
            Q(RouteTripId=dn_id) |
            (Q(RouteTripId__isnull=True) & (
                Q(CreatedAt__gte=dn_created_at) if dn_created_at else Q(SalesDate=dn_delivery_date)
            ))
        )
        if prev_dn and prev_dn.CreatedAt:
            sales_qs = sales_qs.filter(
                Q(RouteTripId=dn_id) |
                (Q(RouteTripId__isnull=True) & Q(CreatedAt__gt=prev_dn.CreatedAt))
            )
        if next_dn and next_dn.CreatedAt:
            sales_qs = sales_qs.filter(
                Q(RouteTripId=dn_id) |
                (Q(RouteTripId__isnull=True) & Q(CreatedAt__lt=next_dn.CreatedAt))
            )

        sales_list = list(sales_qs)
        sale_ids = [s.SalesId for s in sales_list]
        sale_refs = set()
        affected_ledgers = {24, 56, 20, 22, 23, 35}
        for s in sales_list:
            if s.CustomerLedger_id:
                affected_ledgers.add(s.CustomerLedger_id)
            if s.InvoiceNo:
                sale_refs.add(str(s.InvoiceNo).strip())
            if s.SalesNo:
                sale_refs.add(str(s.SalesNo).strip())

        # 3. Remove Sale Vouchers & SHIFT-VCH and revert Sales back to PENDING (keep Sales & StockMovements)
        if sale_ids:
            vouchers = Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Sales', ReferenceId__in=sale_ids)
            for v in vouchers:
                v.lines.all().delete()
            vouchers.delete()
            Sales.objects.filter(SalesId__in=sale_ids).exclude(Status='CANCELLED').update(
                IsApproved=False,
                Status='PENDING',
                ApprovedBy=None,
                ApprovedAt=None,
            )

        shift_vchs = Voucher.objects.filter(CompanyId=company_id, VoucherNo=f"SHIFT-VCH-{dn_id}")
        for sv in shift_vchs:
            sv.lines.all().delete()
        shift_vchs.delete()

        # 4. Collect shift Payments (receipts) and RouteExpense settlement payments
        pmt_ids_for_shift = set(
            Payment.objects.filter(DeliveryNoteId=dn_id).exclude(
                Status__in=['CANCELLED', 'REJECTED']
            ).values_list('PaymentId', flat=True)
        )
        if rvd_id:
            rvd_pmts = Payment.objects.filter(
                Narration__icontains=f"[RVD:{rvd_id}]"
            ).exclude(Status__in=['CANCELLED', 'REJECTED'])
            if dn_created_at:
                rvd_pmts = rvd_pmts.filter(CreatedAt__gte=dn_created_at)
            if next_dn and next_dn.CreatedAt:
                rvd_pmts = rvd_pmts.filter(CreatedAt__lt=next_dn.CreatedAt)
            pmt_ids_for_shift.update(rvd_pmts.values_list('PaymentId', flat=True))

        if sale_refs:
            alloc_pmt_ids = BillwiseAllocation.objects.filter(
                ReferenceTable__in=['Receipt', 'Payment'],
                BillReference__in=list(sale_refs)
            ).values_list('ReferenceId', flat=True)
            pmt_ids_for_shift.update(pid for pid in alloc_pmt_ids if pid)

        for sid in sale_ids:
            auto_pmts = Payment.objects.filter(
                Narration__icontains=f"Auto-receipt for Sale #{sid}"
            ).values_list('PaymentId', flat=True)
            pmt_ids_for_shift.update(auto_pmts)

        # Unlink RouteExpenses and collect their settlement EXP-PAY payments for deletion (keep RouteExpense rows)
        exp_pmt_ids = set()
        exp_qs = RouteExpense.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriver_id=rvd_id,
        )
        if dn_created_at:
            exp_qs = exp_qs.filter(Q(CreatedAt__gte=dn_created_at) | Q(ExpenseDate=dn_delivery_date))
        else:
            exp_qs = exp_qs.filter(ExpenseDate=dn_delivery_date)
        if next_dn and next_dn.CreatedAt:
            exp_qs = exp_qs.filter(CreatedAt__lt=next_dn.CreatedAt)

        for exp in exp_qs:
            if exp.Payment_id:
                exp_pmt_ids.add(exp.Payment_id)
                exp.Payment = None
                exp.save(update_fields=['Payment'])

        all_pmt_ids = pmt_ids_for_shift | exp_pmt_ids
        if all_pmt_ids:
            pmts_list = list(
                Payment.objects.filter(PaymentId__in=list(all_pmt_ids)).prefetch_related('lines__Ledger')
            )
            adj_pmt_ids = []
            revert_pmt_ids = []
            for pmt in pmts_list:
                if pmt.PartyLedger_id:
                    affected_ledgers.add(pmt.PartyLedger_id)
                for pl in pmt.lines.all():
                    if pl.Ledger_id:
                        affected_ledgers.add(pl.Ledger_id)
                if pmt.PaymentId in exp_pmt_ids or '[SHIFT_ADJ]' in (pmt.Narration or ''):
                    adj_pmt_ids.append(pmt.PaymentId)
                else:
                    revert_pmt_ids.append(pmt.PaymentId)

            # Delete accounting Vouchers for all shift payments & expense payments
            pmt_vchs = Voucher.objects.filter(
                Q(ReferenceTable__in=['Payment', 'Receipt'], ReferenceId__in=list(all_pmt_ids)) |
                Q(VoucherNo__in=[f"REC-VCH-{pid}" for pid in all_pmt_ids] + [f"EXP-PAY-{pid}" for pid in exp_pmt_ids])
            )
            for pv in pmt_vchs:
                pv.lines.all().delete()
            pmt_vchs.delete()

            # Delete settlement-only payments (expense payments & post-settlement adjustment receipts)
            if adj_pmt_ids:
                BillwiseAllocation.objects.filter(
                    ReferenceTable__in=['Receipt', 'Payment'],
                    ReferenceId__in=adj_pmt_ids
                ).delete()
                CustomerAdvance.objects.filter(Payment_id__in=adj_pmt_ids).delete()
                PaymentLine.objects.filter(Payment_id__in=adj_pmt_ids).delete()
                Payment.objects.filter(PaymentId__in=adj_pmt_ids).delete()

            # Revert driver receipts back to PENDING (remove REC- PaymentNo, keep TREC- ReferenceNumber & lines)
            if revert_pmt_ids:
                CustomerAdvance.objects.filter(Payment_id__in=revert_pmt_ids).delete()
                Payment.objects.filter(PaymentId__in=revert_pmt_ids).exclude(
                    Status__in=['CANCELLED', 'REJECTED']
                ).update(
                    Status='PENDING',
                    PaymentNo=None,
                )

        # 5. Revert Delivery Note status back to PENDING_APPROVAL
        dn.Status = 'PENDING_APPROVAL'
        dn.save(update_fields=['Status'])

        # 6. Re-sync all affected ledger balances
        sync_ledger_balances(*affected_ledgers)

    @action(detail=True, methods=['post'], url_path='settle')
    def settle(self, request, pk=None):
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        with transaction.atomic():
            dn = DeliveryNote.objects.select_for_update().filter(
                DeliveryNoteId=pk, CompanyId=company_id
            ).select_related(
                'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver', 'RouteVehicleDriver__Route'
            ).first()

            if not dn:
                return Response({'success': False, 'message': 'Shift delivery note record not found.'}, status=status.HTTP_404_NOT_FOUND)

            if str(dn.Status or '').upper() in ('COMPLETED', 'SETTLED', 'RECEIPT_PENDING', 'CANCELLED'):
                return Response(
                    {'success': False, 'message': f'Shift delivery note is already {dn.Status}.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            alloc = dn.RouteVehicleDriver
            shift_date = dn.DeliveryDate

            # 2. Update all Sales for this driver allocation and shift to COMPLETED / APPROVED
            next_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=dn.RouteVehicleDriver_id,
                DeliveryNoteId__gt=dn.DeliveryNoteId
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).order_by('DeliveryNoteId').first()

            prev_dn = DeliveryNote.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=dn.RouteVehicleDriver_id,
                DeliveryNoteId__lt=dn.DeliveryNoteId
            ).exclude(
                Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
            ).order_by('-DeliveryNoteId').first()

            sales_qs = Sales.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=dn.RouteVehicleDriver_id
            ).exclude(Status='CANCELLED')

            if dn.DeliveryNoteId:
                sales_qs = sales_qs.filter(
                    Q(RouteTripId=dn.DeliveryNoteId) |
                    (Q(RouteTripId__isnull=True) & (
                        Q(CreatedAt__gte=dn.CreatedAt) if dn.CreatedAt else Q(SalesDate=getattr(dn, 'DeliveryDate', date.today()))
                    ))
                )
            elif dn.CreatedAt:
                sales_qs = sales_qs.filter(CreatedAt__gte=dn.CreatedAt)
            else:
                sales_qs = sales_qs.filter(SalesDate=getattr(dn, 'DeliveryDate', date.today()))

            if prev_dn and prev_dn.CreatedAt:
                sales_qs = sales_qs.filter(
                    Q(RouteTripId=dn.DeliveryNoteId) |
                    (Q(RouteTripId__isnull=True) & Q(CreatedAt__gt=prev_dn.CreatedAt))
                )

            if next_dn and next_dn.CreatedAt:
                sales_qs = sales_qs.filter(
                    Q(RouteTripId=dn.DeliveryNoteId) |
                    (Q(RouteTripId__isnull=True) & Q(CreatedAt__lt=next_dn.CreatedAt))
                )

            # Evaluate sales for this shift BEFORE updating status so subsequent aggregations and vouchers succeed
            sales_list = list(sales_qs.exclude(Status='CANCELLED'))
            sales_ids = [s.SalesId for s in sales_list]

            if sales_ids:
                Sales.objects.filter(SalesId__in=sales_ids).update(
                    Status='COMPLETED',
                    IsApproved=True,
                    ApprovedBy=request.user if request.user.is_authenticated else None,
                    ApprovedAt=timezone.now()
                )
                for s in sales_list:
                    s.Status = 'COMPLETED'
                    s.IsApproved = True

            # 3. Empty the van completely: Transfer ALL remaining unsold filled cylinders & customer empty returns to Originating/Target Godown
            # Remove any provisional unloads created earlier during end_shift so definitive settlement movements apply accurately
            StockMovement.objects.filter(
                CompanyId=company_id,
                ReferenceId=dn.DeliveryNoteId,
                TransactionType__in=['VAN_UNLOAD_FULL', 'GODOWN_RETURN_FULL', 'VAN_UNLOAD_EMPTY', 'GODOWN_RETURN_EMPTY']
            ).delete()

            if True:
                from core.models import Godown, Unit
                godowns = list(Godown.objects.filter(CompanyId=company_id, IsActive=True))
                godowns_by_id = {g.GodownId: g for g in godowns}
                central_godown = next((g for g in godowns if g.IsCentral), None) or (godowns[0] if godowns else None)
                default_unit = Unit.objects.filter(UnitId=18).first() or Unit.objects.first()
                default_unit_id = default_unit.UnitId if default_unit else 18
                
                # Determine originating source godown from DeliveryNote GodownId or outward movement
                source_godown = None
                if dn.GodownId:
                    source_godown = Godown.objects.filter(CompanyId=company_id, GodownId=dn.GodownId).first()
                if not source_godown:
                    source_sm = StockMovement.objects.filter(
                        CompanyId=company_id,
                        ReferenceId=dn.DeliveryNoteId,
                        TransactionType='DELIVERY_NOTE',
                        OutQty__gt=0
                    ).first()
                    if source_sm and source_sm.RouteVehicleDriverId:
                        source_godown = Godown.objects.filter(CompanyId=company_id, RouteVehicleDriver_id=source_sm.RouteVehicleDriverId).first()
                if not source_godown:
                    source_godown = central_godown

                target_godown_id = request.data.get('godown_id') or request.data.get('destination_godown_id') or request.data.get('target_godown_id')
                if target_godown_id:
                    default_target_godown = godowns_by_id.get(int(target_godown_id)) or source_godown or central_godown
                else:
                    default_target_godown = source_godown or central_godown

                default_rvd_id = (default_target_godown.RouteVehicleDriver_id if default_target_godown and default_target_godown.RouteVehicleDriver_id else (central_godown.RouteVehicleDriver_id if central_godown else None)) or 1
                default_godown_name = default_target_godown.GodownName if default_target_godown else 'Main Godown'

                raw_splits = request.data.get('godown_splits') or {}
                splits_by_prod = {}
                if isinstance(raw_splits, dict):
                    for k, v in raw_splits.items():
                        try:
                            splits_by_prod[int(k)] = v
                        except:
                            pass
                elif isinstance(raw_splits, list):
                    for item in raw_splits:
                        pid = item.get('product_id') or item.get('ProductId')
                        if pid:
                            splits_by_prod[int(pid)] = item.get('splits', [])

                raw_adjusted_lines = request.data.get('adjusted_lines') or []
                adjusted_lines_map = {}
                if isinstance(raw_adjusted_lines, list):
                    for al in raw_adjusted_lines:
                        pid = al.get('product_id') or al.get('ProductId') or al.get('Product')
                        if pid:
                            try:
                                adjusted_lines_map[int(pid)] = {
                                    'unsold_full': Decimal(str(al.get('unsold_full') if al.get('unsold_full') is not None else al.get('filled_qty', al.get('FilledQty', 0)))),
                                    'empty_returned': Decimal(str(al.get('empty_returned') if al.get('empty_returned') is not None else al.get('empty_qty', al.get('EmptyQty', 0)))),
                                }
                            except Exception:
                                pass

                admin_remarks = request.data.get('remarks')
                if admin_remarks:
                    dn.Remarks = admin_remarks
                    dn.save(update_fields=['Remarks'])

                allocated_prod_ids = set()
                for dnl in dn.lines.all():
                    if dnl.Product_id:
                        allocated_prod_ids.add(dnl.Product_id)
                for sl in SalesLine.objects.filter(Sales_id__in=sales_ids):
                    if sl.Product_id:
                        allocated_prod_ids.add(sl.Product_id)

                is_cross_depot = bool(default_target_godown and source_godown and default_target_godown.GodownId != source_godown.GodownId)
                cross_depot_items = []
                safe_sync_sequence('StockMovement', 'StockMovementId')

                for p_id in allocated_prod_ids:
                    if not p_id:
                        continue
                    prod = Product.objects.filter(ProductId=p_id).first()
                    if not prod:
                        continue

                    # Check whether this product is a cylinder (accessories never generate empty cylinder movements)
                    p_cat_n = (prod.Category.CategoryName.lower() if prod.Category else '')
                    p_nm_n = (prod.ProductName or '').lower()
                    is_cylinder_prod = ('cylinder' in p_cat_n) or ('cylinder' in p_nm_n) or ('kg' in p_nm_n) or ('lpg' in p_nm_n)

                    # Direct calculation from this shift's delivery note and sales lines
                    dn_loaded = DeliveryNoteLine.objects.filter(DeliveryNote=dn, Product=prod).aggregate(s=Sum('Quantity'))['s'] or Decimal('0.00')
                    sale_delivered = SalesLine.objects.filter(Sales_id__in=sales_ids, Product=prod).aggregate(s=Sum('Quantity'))['s'] or Decimal('0.00')
                    sale_empty = SalesLine.objects.filter(Sales_id__in=sales_ids, Product=prod).aggregate(s=Sum('EmptyQuantity'))['s'] or Decimal('0.00')

                    if p_id in adjusted_lines_map:
                        bal_full = max(Decimal('0.00'), adjusted_lines_map[p_id]['unsold_full'])
                        bal_empty = max(Decimal('0.00'), adjusted_lines_map[p_id]['empty_returned']) if is_cylinder_prod else Decimal('0.00')
                    else:
                        bal_full = max(Decimal('0.00'), dn_loaded - sale_delivered)
                        bal_empty = sale_empty if is_cylinder_prod else Decimal('0.00')

                    prod_splits = splits_by_prod.get(p_id)
                    split_empty_total = (Decimal(str(sum(Decimal(str(sp.get('empty_qty') or 0)) for sp in (prod_splits or [])))) if (prod_splits and is_cylinder_prod) else Decimal('0.00'))
                    split_full_total = Decimal(str(sum(Decimal(str(sp.get('filled_qty') or 0)) for sp in (prod_splits or [])))) if prod_splits else Decimal('0.00')

                    van_full_unload = max(bal_full, split_full_total)
                    van_empty_unload = max(bal_empty, split_empty_total)

                    # 1. Unload from Van (ONLY if returning to same godown. For cross-depot transfers, stock stays in van until accepted at destination depot)
                    if not is_cross_depot:
                        if van_full_unload > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or default_unit_id,
                                RouteVehicleDriverId=alloc.RouteVehicleDriverId,
                                TransactionType='VAN_UNLOAD_FULL',
                                ReferenceId=dn.DeliveryNoteId,
                                TransactionNo=f"ERD-{dn.DeliveryNoteId}",
                                TransactionDate=shift_date,
                                InQty=Decimal('0.00'),
                                OutQty=van_full_unload,
                                Narration=f"Shift Return Unsold Full from Van {alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else ''}"
                            )

                        if van_empty_unload > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or default_unit_id,
                                RouteVehicleDriverId=alloc.RouteVehicleDriverId,
                                TransactionType='VAN_UNLOAD_EMPTY',
                                ReferenceId=dn.DeliveryNoteId,
                                TransactionNo=f"ERD-{dn.DeliveryNoteId}",
                                TransactionDate=shift_date,
                                InQty=Decimal('0.00'),
                                OutQty=van_empty_unload,
                                Narration=f"Shift Return Empty from Van {alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else ''}"
                            )

                    # 2. Inward to Target Godowns (Split or Direct or Cross-Depot Transfer)
                    if is_cross_depot:
                        full_to_xfer = split_full_total if split_full_total > 0 else bal_full
                        empty_to_xfer = split_empty_total if split_empty_total > 0 else bal_empty
                        if full_to_xfer > 0 or empty_to_xfer > 0:
                            cross_depot_items.append({'prod': prod, 'full': full_to_xfer, 'empty': empty_to_xfer})
                    elif prod_splits and len(prod_splits) > 0:
                        for sp in prod_splits:
                            sp_gid = int(sp.get('godown_id') or (default_target_godown.GodownId if default_target_godown else 1))
                            sp_g = godowns_by_id.get(sp_gid) or default_target_godown or central_godown
                            target_rvd = (sp_g.RouteVehicleDriver_id if sp_g and sp_g.RouteVehicleDriver_id else default_rvd_id) or 1
                            target_name = sp_g.GodownName if sp_g else default_godown_name
                            sp_full = Decimal(str(sp.get('filled_qty') or 0))
                            sp_empty = Decimal(str(sp.get('empty_qty') or 0)) if is_cylinder_prod else Decimal('0.00')

                            if sp_full > 0:
                                StockMovement.objects.create(
                                    CompanyId=company_id,
                                    Product=prod,
                                    Unit_id=prod.Unit_id or default_unit_id,
                                    RouteVehicleDriverId=target_rvd,
                                    TransactionType='GODOWN_RETURN_FULL',
                                    ReferenceId=dn.DeliveryNoteId,
                                    TransactionNo=f"ERD-{dn.DeliveryNoteId}",
                                    TransactionDate=shift_date,
                                    InQty=sp_full,
                                    OutQty=Decimal('0.00'),
                                    Narration=f"Split Return Full to {target_name} from Van {alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else ''}"
                                )
                            if sp_empty > 0:
                                StockMovement.objects.create(
                                    CompanyId=company_id,
                                    Product=prod,
                                    Unit_id=prod.Unit_id or default_unit_id,
                                    RouteVehicleDriverId=target_rvd,
                                    TransactionType='GODOWN_RETURN_EMPTY',
                                    ReferenceId=dn.DeliveryNoteId,
                                    TransactionNo=f"ERD-{dn.DeliveryNoteId}",
                                    TransactionDate=shift_date,
                                    InQty=sp_empty,
                                    OutQty=Decimal('0.00'),
                                    Narration=f"Split Return Empty to {target_name} from Van {alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else ''}"
                                )
                    else:
                        # Direct 100% to originating godown
                        if bal_full > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or default_unit_id,
                                RouteVehicleDriverId=default_rvd_id,
                                TransactionType='GODOWN_RETURN_FULL',
                                ReferenceId=dn.DeliveryNoteId,
                                TransactionNo=f"ERD-{dn.DeliveryNoteId}",
                                TransactionDate=shift_date,
                                InQty=bal_full,
                                OutQty=Decimal('0.00'),
                                Narration=f"Shift Return Full to {default_godown_name} from Van {alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else ''}"
                            )
                        if bal_empty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or default_unit_id,
                                RouteVehicleDriverId=default_rvd_id,
                                TransactionType='GODOWN_RETURN_EMPTY',
                                ReferenceId=dn.DeliveryNoteId,
                                TransactionNo=f"ERD-{dn.DeliveryNoteId}",
                                TransactionDate=shift_date,
                                InQty=bal_empty,
                                OutQty=Decimal('0.00'),
                                Narration=f"Shift Return Empty to {default_godown_name} from Van {alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else ''}"
                            )

                created_receipt_note_no = None
                created_transfer_dn_no = None
                if is_cross_depot and cross_depot_items:
                    today_str = date.today().strftime('%Y')
                    last_rn = ReceiptNote.objects.filter(ReceiptNoteNo__startswith=f"RN-{today_str}-").order_by('-ReceiptNoteId').first()
                    next_seq = 1
                    if last_rn and '-' in last_rn.ReceiptNoteNo:
                        try:
                            parts = last_rn.ReceiptNoteNo.split('-')
                            next_seq = int(parts[-1]) + 1
                        except Exception:
                            next_seq = ReceiptNote.objects.count() + 1
                    rn_no = f"RN-{today_str}-{next_seq:04d}"
                    while ReceiptNote.objects.filter(ReceiptNoteNo=rn_no).exists():
                        next_seq += 1
                        rn_no = f"RN-{today_str}-{next_seq:04d}"

                    last_tdn = DeliveryNote.objects.filter(DeliveryNoteNo__startswith=f"TDN-{today_str}-").order_by('-DeliveryNoteId').first()
                    next_tdn_seq = 1
                    if last_tdn and '-' in last_tdn.DeliveryNoteNo:
                        try:
                            parts = last_tdn.DeliveryNoteNo.split('-')
                            next_tdn_seq = int(parts[-1]) + 1
                        except Exception:
                            next_tdn_seq = DeliveryNote.objects.count() + 1
                    tdn_no = f"TDN-{today_str}-{next_tdn_seq:04d}"
                    while DeliveryNote.objects.filter(DeliveryNoteNo=tdn_no).exists():
                        next_tdn_seq += 1
                        tdn_no = f"TDN-{today_str}-{next_tdn_seq:04d}"

                    import json as _json
                    f_parts = [f"{it['prod'].ProductName} x {it['full'].normalize() if it['full'] % 1 != 0 else int(it['full'])}" for it in cross_depot_items if it['full'] > 0]
                    e_parts = [f"{it['prod'].ProductName} x {it['empty'].normalize() if it['empty'] % 1 != 0 else int(it['empty'])}" for it in cross_depot_items if it['empty'] > 0]
                    f_str = f"Filled: {', '.join(f_parts)}" if f_parts else "Filled: 0"
                    e_str = f"Empty: {', '.join(e_parts)}" if e_parts else "Empty: 0"
                    split_meta_json = _json.dumps({
                        str(it['prod'].ProductId): {'full': str(it['full']), 'empty': str(it['empty'])}
                        for it in cross_depot_items
                    }, separators=(',', ':'))
                    split_tag = f" [STOCK_SPLIT_JSON:{split_meta_json}]"
                    v_num = alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else 'Van'
                    d_nm = alloc.Driver.DriverName if alloc and alloc.Driver else 'Driver'
                    shift_cash_total = Decimal('0.00')
                    for s in sales_list:
                        if s.Status == 'CANCELLED':
                            continue
                        pm = (s.PaymentMethod or 'Cash').upper()
                        paid = Decimal(str(s.PaidAmount if s.PaidAmount is not None else s.GrandTotal or 0))
                        if pm == 'CASH':
                            shift_cash_total += paid
                        elif pm == 'SPLIT':
                            c_m = re.search(r'Cash:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '')
                            if c_m:
                                shift_cash_total += Decimal(c_m.group(1).replace(',', ''))
                            else:
                                shift_cash_total += paid
                    # Include standalone shift cash receipts (TREC-*) in remarks Cash Collected total
                    shift_sale_ids_set = {
                        str(x).strip().upper()
                        for s in sales_list if s.Status != 'CANCELLED'
                        for x in (s.SalesNo, s.InvoiceNo) if x
                    }
                    linked_r_pids = set(
                        BillwiseAllocation.objects.filter(
                            ReferenceTable__in=['Receipt', 'Payment'],
                            BillReference__in=shift_sale_ids_set
                        ).values_list('ReferenceId', flat=True)
                    ) if shift_sale_ids_set else set()
                    for sp in Payment.objects.filter(DeliveryNoteId=dn.DeliveryNoteId).exclude(Status='CANCELLED').prefetch_related('lines'):
                        if sp.PaymentId in linked_r_pids:
                            continue
                        sp_narr = (sp.Narration or '').upper()
                        if any(sid in sp_narr for sid in shift_sale_ids_set if sid):
                            continue
                        sp_ref = (sp.ReferenceNumber or sp.PaymentNo or '').strip().upper()
                        if sp_ref and sp_ref in shift_sale_ids_set:
                            continue
                        for spl in sp.lines.all():
                            sp_pm = (spl.PaymentMode or '').upper()
                            if not any(k in sp_pm for k in ['UPI', 'BANK', 'ONLINE']):
                                shift_cash_total += Decimal(str(spl.Amount or 0))
                    cash_str = f" • Cash Collected: ₹{shift_cash_total:,.2f}" if shift_cash_total > 0 else ""

                    transfer_dn = DeliveryNote.objects.create(
                        DeliveryNoteNo=tdn_no,
                        DeliveryDate=shift_date,
                        RouteVehicleDriver=alloc,
                        CompanyId=company_id,
                        GodownId=source_godown.GodownId if source_godown else 1,
                        CreatedById=getattr(request.user, 'UserId', None),
                        Remarks=f"Transfer Outward to {default_target_godown.GodownName} (Pending Receipt Note: {rn_no}) • Van {v_num} • {d_nm} | {f_str} • {e_str}{cash_str}",
                        Status='COMPLETED'
                    )

                    cross_rn = ReceiptNote.objects.create(
                        ReceiptNoteNo=rn_no,
                        ReceiptDate=shift_date,
                        RouteVehicleDriver=alloc,
                        CompanyId=company_id,
                        GodownId=default_target_godown.GodownId,
                        SourceGodownId=source_godown.GodownId if source_godown else 1,
                        CreatedById=getattr(request.user, 'UserId', None),
                        Remarks=f"Cross-Depot Shift Return: From {source_godown.GodownName if source_godown else 'Main Godown'} to {default_target_godown.GodownName} (Transfer DN: {tdn_no}) (Shift DN ID: {dn.DeliveryNoteId}) • Van {v_num} • {d_nm} | {f_str} • {e_str}{cash_str}{split_tag}",
                        Status='RECEIPT_PENDING'
                    )
                    for it in cross_depot_items:
                        tot_q = it['full'] + it['empty']
                        if tot_q > 0:
                            DeliveryNoteLine.objects.create(
                                DeliveryNote=transfer_dn,
                                Product=it['prod'],
                                Unit_id=it['prod'].Unit_id or default_unit_id,
                                Quantity=tot_q,
                                Rate=it['prod'].SalesPrice or Decimal('0.00'),
                                Amount=tot_q * (it['prod'].SalesPrice or Decimal('0.00'))
                            )
                            ReceiptNoteLine.objects.create(
                                ReceiptNote=cross_rn,
                                Product=it['prod'],
                                Unit_id=it['prod'].Unit_id or default_unit_id,
                                Quantity=tot_q,
                                Rate=it['prod'].SalesPrice or Decimal('0.00'),
                                Amount=tot_q * (it['prod'].SalesPrice or Decimal('0.00'))
                            )
                    created_receipt_note_no = rn_no
                    created_transfer_dn_no = tdn_no

            # Finalize Delivery Note status: RECEIPT_PENDING only if a cross-depot ReceiptNote was actually created
            if is_cross_depot and created_receipt_note_no:
                dn.Status = 'RECEIPT_PENDING'
            else:
                dn.Status = 'COMPLETED'
            dn.save(update_fields=['Status'])

            # 5. Generate Double-Entry Accounting Vouchers for Shift & Customer Accounts
            affected_ledgers = {24, 56, 20, 22, 23, 35}
            all_shift_sales = list(sales_qs.exclude(Status='CANCELLED'))
            for sale in all_shift_sales:
                sale.IsApproved = True
                sale.Status = 'COMPLETED'
                vch = post_sale_voucher(sale, company_id, sync_balances=False)
                if vch:
                    for vl in vch.lines.all():
                        if vl.Ledger_id:
                            affected_ledgers.add(vl.Ledger_id)
                if sale.CustomerLedger_id:
                    affected_ledgers.add(sale.CustomerLedger_id)

            # 6. Generate Double-Entry Accounting Vouchers for Shift Route Expenses
            shift_expenses_qs = RouteExpense.objects.filter(
                CompanyId=company_id,
                RouteVehicleDriver_id=dn.RouteVehicleDriver_id,
                Payment__isnull=True,
            )
            if dn.CreatedAt:
                shift_expenses_qs = shift_expenses_qs.filter(CreatedAt__gte=dn.CreatedAt)
                exp_next_dn = DeliveryNote.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver_id=dn.RouteVehicleDriver_id,
                    CreatedAt__gt=dn.CreatedAt
                ).exclude(
                    Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
                ).order_by('CreatedAt').first()
                if exp_next_dn and exp_next_dn.CreatedAt:
                    shift_expenses_qs = shift_expenses_qs.filter(CreatedAt__lt=exp_next_dn.CreatedAt)
            else:
                shift_expenses_qs = shift_expenses_qs.filter(ExpenseDate=dn.DeliveryDate)

            travelling_ledger = (
                Ledger.objects.filter(LedgerId=31).first()
                or Ledger.objects.filter(CompanyId=company_id, LedgerName__iexact='Travelling Expense').first()
                or Ledger.objects.filter(LedgerName__icontains='travel').first()
            )
            cash_led = (
                Ledger.objects.filter(LedgerId=24).first()
                or Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first()
                or Ledger.objects.filter(LedgerName__icontains='Cash').first()
            )
            bank_led = (
                Ledger.objects.filter(LedgerId=56).first()
                or Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Bank').first()
                or Ledger.objects.filter(LedgerName__icontains='Bank').first()
                or cash_led
            )

            for exp in shift_expenses_qs:
                exp_amt = Decimal(str(exp.Amount or 0))
                if exp_amt <= Decimal('0.00'):
                    continue

                pm_lower = (exp.PaymentMode or 'Cash').lower()
                exp_cash_or_bank = bank_led if ('upi' in pm_lower or 'bank' in pm_lower or 'online' in pm_lower) else cash_led
                if travelling_ledger and exp_cash_or_bank:
                    v_num = alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else ''
                    d_nm = alloc.Driver.DriverName if alloc and alloc.Driver else ''
                    r_nm = alloc.Route.RouteName if alloc and alloc.Route else ''
                    notes_str = f" | {exp.Notes}" if exp.Notes else ""
                    exp_narration = f"Trip Expense: {exp.Category} | Route: {r_nm} | Van: {v_num} | Driver: {d_nm}{notes_str}".strip()

                    payment = Payment.objects.create(
                        PartyLedger=travelling_ledger,
                        Amount=exp_amt,
                        Narration=exp_narration,
                        Status='APPROVED',
                    )
                    PaymentLine.objects.create(
                        Payment=payment,
                        LineNo=1,
                        PaymentMode=exp.PaymentMode or 'Cash',
                        Ledger=exp_cash_or_bank,
                        Amount=exp_amt,
                        Narration=f"{exp.PaymentMode or 'Cash'} payment for trip expense",
                    )
                    voucher = Voucher.objects.create(
                        VoucherNo=f"EXP-PAY-{payment.PaymentId}",
                        VoucherDate=shift_date,
                        VoucherType='PAYMENT',
                        ReferenceTable='Payment',
                        ReferenceId=payment.PaymentId,
                        CompanyId=company_id,
                        Narration=exp_narration,
                        IsCancelled=False,
                    )
                    VoucherLine.objects.create(
                        Voucher=voucher,
                        LineNo=1,
                        Ledger=travelling_ledger,
                        DebitAmount=exp_amt,
                        CreditAmount=Decimal('0.00'),
                        Narration=exp_narration,
                    )
                    VoucherLine.objects.create(
                        Voucher=voucher,
                        LineNo=2,
                        Ledger=exp_cash_or_bank,
                        DebitAmount=Decimal('0.00'),
                        CreditAmount=exp_amt,
                        Narration=f"Payment via {exp_cash_or_bank.LedgerName}",
                    )
                    exp.Payment = payment
                    exp.save(update_fields=['Payment'])

                    affected_ledgers.add(travelling_ledger.LedgerId)
                    affected_ledgers.add(exp_cash_or_bank.LedgerId)

            # 7. Approve and convert all temporary receipts (TREC) from this shift into official permanent receipts (REC)
            shift_sale_nos = set()
            shift_customer_ids = set()
            for s in all_shift_sales:
                if s.SalesNo:
                    shift_sale_nos.add(str(s.SalesNo).strip().upper())
                if s.InvoiceNo:
                    shift_sale_nos.add(str(s.InvoiceNo).strip().upper())
                if s.CustomerLedger_id:
                    shift_customer_ids.add(s.CustomerLedger_id)

            shift_alloc_pmt_ids = set()
            if shift_sale_nos:
                for bwa in BillwiseAllocation.objects.filter(ReferenceTable__in=['Receipt', 'Payment']):
                    b_ref = str(bwa.BillReference or '').strip().upper()
                    if b_ref in shift_sale_nos:
                        if bwa.ReferenceId:
                            shift_alloc_pmt_ids.add(bwa.ReferenceId)
                        if bwa.PaymentLine and bwa.PaymentLine.Payment_id:
                            shift_alloc_pmt_ids.add(bwa.PaymentLine.Payment_id)

            pending_pmts = Payment.objects.filter(Status='PENDING', PartyLedger__CompanyId=company_id)
            shift_pending_pmts = []
            for pm in pending_pmts:
                pm_dn_id = getattr(pm, 'DeliveryNoteId', None)
                if pm_dn_id and pm_dn_id == dn.DeliveryNoteId:
                    shift_pending_pmts.append(pm)
                    continue

                if pm.PaymentId in shift_alloc_pmt_ids:
                    shift_pending_pmts.append(pm)
                    continue

                if pm.Narration:
                    pm_narr = pm.Narration.upper()
                    if any(ref in pm_narr for ref in shift_sale_nos if ref):
                        shift_pending_pmts.append(pm)
                        continue
                    rvd_tag = f"[RVD:{dn.RouteVehicleDriver_id}]".upper()
                    in_shift_window = (
                        (not dn.CreatedAt or (pm.CreatedAt and pm.CreatedAt >= dn.CreatedAt))
                        and (not next_dn or not next_dn.CreatedAt or (pm.CreatedAt and pm.CreatedAt < next_dn.CreatedAt))
                    )
                    if rvd_tag in pm_narr and in_shift_window:
                        shift_pending_pmts.append(pm)
                        continue
                    driver_n = alloc.Driver.DriverName if (alloc and alloc.Driver) else ''
                    if driver_n and driver_n.upper() in pm_narr and in_shift_window:
                        shift_pending_pmts.append(pm)
                        continue

            safe_sync_sequence('Payment', 'PaymentId')
            safe_sync_sequence('PaymentLine', 'PaymentLineId')
            safe_sync_sequence('Voucher', 'VoucherId')
            safe_sync_sequence('VoucherLine', 'VoucherLineId')
            safe_sync_sequence('BillwiseAllocation', 'BillwiseAllocationId')
            safe_sync_sequence('CustomerAdvance', 'AdvanceId')

            pv_helper = PaymentViewSet()
            for pm in shift_pending_pmts:
                try:
                    if str(pm.Status).upper() == 'APPROVED':
                        continue

                    rec_no = pm.PaymentNo if (pm.PaymentNo and str(pm.PaymentNo).startswith('REC-')) else get_next_receipt_number()
                    pm.PaymentNo = rec_no
                    pm.Status = 'APPROVED'
                    update_fields = ['PaymentNo', 'Status', 'UpdatedAt']
                    if hasattr(pm, 'DeliveryNoteId') and not pm.DeliveryNoteId:
                        pm.DeliveryNoteId = dn.DeliveryNoteId
                        update_fields.append('DeliveryNoteId')
                    pm.save(update_fields=update_fields)

                    existing_vch = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=pm.PaymentId).first()

                    # Allocate receipt against pending sales bills or as customer advance
                    # Skip updating Sales.PaidAmount here when _post_voucher_for_payment will run right below
                    allocate_receipt_to_pending_bills_or_advance(
                        pm, company_id, update_sales_paid=bool(existing_vch)
                    )

                    # Ensure associated voucher reflects the permanent receipt number (REC-xxx)
                    if existing_vch:
                        existing_vch.VoucherNo = rec_no
                        existing_vch.save(update_fields=['VoucherNo'])
                    else:
                        pv_lines = list(pm.lines.all())
                        pv_allocs = []
                        for ba in BillwiseAllocation.objects.filter(ReferenceTable__in=['Receipt', 'Payment'], ReferenceId=pm.PaymentId):
                            pv_allocs.append((ba, ba.BillType, ba.BillReference, ba.AllocatedAmount))

                        g_name = (pm.PartyLedger.Group.GroupName or '').lower() if pm.PartyLedger and pm.PartyLedger.Group else ''
                        is_cust = (
                            (pm.PartyLedger and pm.PartyLedger.Group_id == 21)
                            or 'debtor' in g_name
                            or 'customer' in g_name
                            or any(b_t == 'SALES' for _, b_t, _, _ in pv_allocs)
                        )

                        vch_date = pm.CreatedAt.date() if pm.CreatedAt else shift_date
                        vch = pv_helper._post_voucher_for_payment(
                            payment=pm,
                            party=pm.PartyLedger,
                            amount=pm.Amount,
                            created_lines=pv_lines,
                            alloc_instances=pv_allocs,
                            company_id=company_id,
                            custom_payment_date=vch_date,
                            narration=pm.Narration,
                            is_customer_receipt=is_cust,
                        )
                        if vch:
                            for vl in vch.lines.all():
                                if vl.Ledger_id:
                                    affected_ledgers.add(vl.Ledger_id)
                    if pm.PartyLedger_id:
                        affected_ledgers.add(pm.PartyLedger_id)
                except Exception as pm_err:
                    logger.exception(f"Error approving shift pending payment {getattr(pm, 'PaymentId', None)}: {pm_err}")

            # Clean up any legacy shift-level bulk voucher to avoid double counting
            Voucher.objects.filter(VoucherNo=f"SHIFT-VCH-{dn.DeliveryNoteId}").delete()

            # Synchronize balances across all customer ledgers, cash, bank, and revenue accounts
            sync_ledger_balances(*affected_ledgers)

        resp_msg = f'Shift settlement for Delivery Note #{dn.DeliveryNoteNo} approved and verified into accounts.'
        if created_receipt_note_no:
            resp_msg = f'Shift settled! Transfer Delivery Note #{created_transfer_dn_no} created and forwarded to {default_target_godown.GodownName} as pending Receipt Note #{created_receipt_note_no} for physical receipt confirmation.'

        return Response({
            'success': True,
            'message': resp_msg,
            'receipt_note_no': created_receipt_note_no,
            'transfer_delivery_note_no': created_transfer_dn_no,
            'settlement_id': dn.DeliveryNoteId
        })

    @action(detail=False, methods=['get'], url_path='shift_status')
    def shift_status(self, request):
        allocation_id = getattr(request, 'query_params', getattr(request, 'GET', {})).get('allocation_id')
        driver_id = request.query_params.get('driver_id')
        company_id = getattr(request.user, 'CompanyId', 1) or 1

        dn_qs = DeliveryNote.objects.filter(CompanyId=company_id).exclude(
            Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')
        )
        if allocation_id:
            dn_qs = dn_qs.filter(RouteVehicleDriver_id=allocation_id)
        elif driver_id:
            dn_qs = dn_qs.filter(RouteVehicleDriver__DriverId=driver_id)

        latest_dn = dn_qs.order_by('-DeliveryNoteId').first()
        if latest_dn:
            is_settled = (latest_dn.Status in ('COMPLETED', 'SETTLED', 'RECEIPT_PENDING'))
            is_pending = (latest_dn.Status == 'PENDING_APPROVAL')
            has_ended = is_settled or is_pending

            return Response({
                'has_ended_shift': has_ended,
                'status': 'SETTLED' if is_settled else ('PENDING' if is_pending else 'ACTIVE'),
                'is_settled': is_settled,
                'waiting_for_next_allocation': is_settled,
                'shift_date': str(latest_dn.DeliveryDate),
                'settlement_id': latest_dn.DeliveryNoteId,
                'delivery_note_id': latest_dn.DeliveryNoteId,
            })

        return Response({
            'has_ended_shift': False,
            'status': 'ACTIVE',
            'is_settled': False,
            'waiting_for_next_allocation': False,
            'shift_date': str(date.today()),
        })

    @action(detail=True, methods=['get'], url_path='trip-sheet-pdf', permission_classes=[AllowAny])
    def trip_sheet_pdf(self, request, pk=None):
        u = getattr(request, 'user', None)
        company_id = getattr(u, 'CompanyId', 1) if u and getattr(u, 'is_authenticated', False) else 1
        if not company_id:
            company_id = 1

        dn = DeliveryNote.objects.filter(DeliveryNoteId=pk, CompanyId=company_id).select_related(
            'RouteVehicleDriver__Route', 'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver'
        ).first() or DeliveryNote.objects.filter(DeliveryNoteId=pk).select_related(
            'RouteVehicleDriver__Route', 'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver'
        ).first()
        alloc = dn.RouteVehicleDriver if dn else None

        if not alloc or not alloc.Route:
            return Response({'detail': 'Shift trip record not found.'}, status=status.HTTP_404_NOT_FOUND)

        route = alloc.Route
        dn_id = dn.DeliveryNoteId
        shift_resp = self.list(request, dn_id=dn_id)
        shift_list = shift_resp.data if isinstance(shift_resp.data, list) else []
        shift = shift_list[0] if shift_list else None

        if shift:
            pdf_products = []
            for pl in (shift.get('lines') or []):
                loaded_q = float(pl.get('LoadedQty') or 0)
                deliv_q = float(pl.get('DeliveredQty') or 0)
                bal_q = float(pl.get('FilledQty') or 0)
                emp_q = float(pl.get('EmptyQty') or 0)
                pdf_products.append({
                    'ProductId': pl.get('Product'),
                    'ProductName': pl.get('product_name') or 'Product',
                    'ProductCode': pl.get('product_code') or '—',
                    'AllocatedQty': loaded_q,
                    'DeliveredQty': deliv_q,
                    'BalanceQty': bal_q,
                    'EmptyQty': emp_q,
                    'Qty': bal_q + emp_q,
                })

            pdf_sales = []
            for s_item in (shift.get('sales') or []):
                pdf_sales.append({
                    'sales_no': s_item.get('InvoiceNo') or s_item.get('ReceiptNo') or '—',
                    'invoice_no': s_item.get('InvoiceNo') or s_item.get('ReceiptNo') or '—',
                    'customer_name': s_item.get('CustomerName') or 'Customer',
                    'payment_method': s_item.get('PaymentMethod') or 'Cash',
                    'grand_total': float(s_item.get('GrandTotal') or 0),
                    'amount_paid': float(s_item.get('PaidAmount') or 0),
                    'amount': float(s_item.get('PaidAmount') or 0),
                    'time': s_item.get('time') or '',
                    'lines': s_item.get('lines') or [],
                    'is_receipt': s_item.get('SalesId') is None,
                })
            for adj in (shift.get('adjustments') or []):
                pdf_sales.append({
                    'sales_no': adj.get('ReceiptNo') or f"REC-{adj.get('PaymentId')}",
                    'invoice_no': adj.get('ReceiptNo') or f"REC-{adj.get('PaymentId')}",
                    'customer_name': f"{adj.get('CustomerName') or 'Customer'} (Adj)",
                    'payment_method': adj.get('PaymentMethod') or 'Cash',
                    'grand_total': 0.0,
                    'amount_paid': float(adj.get('Amount') or 0),
                    'amount': float(adj.get('Amount') or 0),
                    'time': '',
                    'lines': [],
                    'is_receipt': True,
                })

            details_data = {
                'route_id': route.RouteId,
                'route_name': route.RouteName,
                'vehicle': {'vehicle_number': shift.get('vehicle_number') or 'Not Assigned'},
                'driver': {'name': shift.get('driver_name') or 'Not Assigned'},
                'status': shift.get('Status') or 'SETTLED',
                'products': pdf_products,
                'collection': {
                    'total_collection': float(shift.get('gross_amount') or 0),
                    'cash_collection': float(shift.get('cash_amount') or 0),
                    'bank_collection': float(shift.get('bank_amount') or 0),
                },
                'expense': {
                    'total_expense': float(shift.get('trip_expenses') or 0),
                    'cash_expense': float(shift.get('cash_expense') or 0),
                    'bank_expense': float(shift.get('bank_expense') or 0),
                    'net_cash': float(shift.get('net_cash') or 0),
                    'net_bank': float(shift.get('net_bank') or 0),
                },
                'recent_sales': pdf_sales,
            }
        else:
            rv = RouteViewSet()
            rv.request = request
            rv.format_kwarg = None
            rv.kwargs = {'pk': str(route.RouteId)}
            live_resp = rv.live_details(request, pk=route.RouteId, delivery_note_id=dn_id)
            details_data = live_resp.data

        from core.invoice_generator import generate_route_trip_sheet_pdf
        pdf_bytes = generate_route_trip_sheet_pdf(route, details_data, company_id=company_id)

        route_slug = "".join(c for c in (route.RouteName or f"route_{route.RouteId}") if c.isalnum() or c in (' ', '_', '-')).strip().replace(' ', '_')
        today_str = dn.DeliveryDate.strftime('%d_%m_%Y') if dn and dn.DeliveryDate else date.today().strftime('%d_%m_%Y')
        filename = f"Trip_Sheet_{route_slug}_{today_str}.pdf"

        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
        return response



