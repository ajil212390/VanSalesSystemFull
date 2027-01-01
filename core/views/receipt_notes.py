from ._shared import *
from ._shared import _split_sales_cash_bank

from .payments import get_next_receipt_number, get_next_temp_receipt_number, sync_sales_billwise_allocation
from .sales import post_sale_voucher
from .end_routes import EndRouteDriverViewSet

class ReceiptNoteViewSet(viewsets.ModelViewSet):
    """
    Handles Godown Receipt Notes (check-ins of unsold stock and empty cylinder returns).
    Completely decoupled from DeliveryNote: wires directly to ReceiptNote and ReceiptNoteLine tables.
    """
    serializer_class = ReceiptNoteSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_permissions(self):
        if getattr(self, 'action', None) in ['receipt_note_pdf', 'pdf']:
            return [AllowAny()]
        return super().get_permissions()

    def get_queryset(self):
        user = self.request.user
        company_id = getattr(user, 'CompanyId', 1) or 1
        qs = ReceiptNote.objects.filter(CompanyId=company_id)
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        if user_godown_id and user_role not in ('Administrator',):
            # Scoped depot managers only see receipts strictly inwarding into their godown
            qs = qs.filter(GodownId=user_godown_id)
        return qs.select_related(
            'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Route', 'RouteVehicleDriver__Driver'
        ).prefetch_related('lines__Product').order_by('-ReceiptDate', '-ReceiptNoteId')

    def list(self, request, *args, **kwargs):
        notes_qs = self.get_queryset()
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        from core.models import Godown
        godowns_map = {g.GodownId: g.GodownName for g in Godown.objects.filter(CompanyId=company_id)}
        results = []

        for n in notes_qs:
            alloc = n.RouteVehicleDriver
            veh_no = alloc.Vehicle.VehicleNumber if alloc and alloc.Vehicle else 'Delivery Van'
            r_name = alloc.Route.RouteName if alloc and alloc.Route else 'Route'
            d_name = alloc.Driver.DriverName if alloc and alloc.Driver else 'Driver'

            # 1. Find referenced Delivery Note (from remarks or shift association)
            m_dn = re.search(r'\(Shift DN ID:\s*(\d+)\)', n.Remarks or '')
            ref_dn = None
            if m_dn:
                try:
                    ref_dn = DeliveryNote.objects.filter(CompanyId=company_id, DeliveryNoteId=int(m_dn.group(1))).first()
                except Exception:
                    pass
            if not ref_dn and alloc:
                ref_dn = DeliveryNote.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver=alloc,
                    DeliveryDate=n.ReceiptDate
                ).exclude(Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')).first()
                if not ref_dn:
                    ref_dn = DeliveryNote.objects.filter(
                        CompanyId=company_id,
                        RouteVehicleDriver=alloc
                    ).exclude(Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')).order_by('-DeliveryDate', '-DeliveryNoteId').first()

            dn_ref = ref_dn.DeliveryNoteNo if ref_dn else '—'

            # 2. Financial & Cylinder Breakdown: Scope to Shift Sales & Delivery Notes
            gross_amt = 0.0
            cash_amt = 0.0
            bank_amt = 0.0
            trip_expenses = 0.0
            net_cash = 0.0
            net_bank = 0.0
            net_balance = 0.0

            empty_breakdown = []
            full_breakdown = []
            total_empties = 0
            total_full = 0
            total_loaded = 0
            total_delivered = 0
            lines_list = []
            shift_sales_list = []

            rem_text = n.Remarks or ''
            is_supp_refill = ('[SUPPLIER REFILL' in rem_text or 'Supplier' in rem_text) and not m_dn

            if is_supp_refill:
                ref_dn = None
                dn_ref = 'Refill Outward'
                dest_part = 'Supplier'
                src_part = 'Godown'
                if 'To:' in rem_text:
                    try:
                        dest_part = rem_text.split('To:')[1].split('•')[0].split('|')[0].strip()
                    except Exception:
                        pass
                if 'From:' in rem_text:
                    try:
                        src_part = rem_text.split('From:')[1].split('•')[0].split('|')[0].strip()
                    except Exception:
                        pass
                veh_no = 'Supplier Refill'
                r_name = f"To: {dest_part}"
                d_name = dest_part

                for line in n.lines.all():
                    p_name = line.Product.ProductName if line.Product else 'Gas Cylinder'
                    q = int(line.Quantity)
                    empty_breakdown.append({'product': p_name, 'qty': q})
                    total_empties += q
                    lines_list.append({
                        'product_name': p_name,
                        'LoadedQty': 0,
                        'DeliveredQty': 0,
                        'FilledQty': 0,
                        'EmptyQty': q,
                    })
            elif ref_dn:
                # Scoped sales for this delivery note shift
                sales_qs = Sales.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver_id=ref_dn.RouteVehicleDriver_id
                ).exclude(Status='CANCELLED')

                if ref_dn.DeliveryNoteId:
                    sales_qs = sales_qs.filter(
                        Q(RouteTripId=ref_dn.DeliveryNoteId) |
                        (Q(RouteTripId__isnull=True) & (
                            Q(CreatedAt__gte=ref_dn.CreatedAt) if ref_dn.CreatedAt else Q(SalesDate=ref_dn.DeliveryDate)
                        ))
                    )
                elif ref_dn.CreatedAt:
                    sales_qs = sales_qs.filter(CreatedAt__gte=ref_dn.CreatedAt)
                else:
                    sales_qs = sales_qs.filter(SalesDate=ref_dn.DeliveryDate)

                next_dn = DeliveryNote.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver_id=ref_dn.RouteVehicleDriver_id,
                    DeliveryNoteId__gt=ref_dn.DeliveryNoteId
                ).exclude(Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')).order_by('DeliveryNoteId').first()

                prev_dn = DeliveryNote.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver_id=ref_dn.RouteVehicleDriver_id,
                    DeliveryNoteId__lt=ref_dn.DeliveryNoteId
                ).exclude(Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')).order_by('-DeliveryNoteId').first()

                if prev_dn and prev_dn.CreatedAt:
                    sales_qs = sales_qs.filter(
                        Q(RouteTripId=ref_dn.DeliveryNoteId) |
                        (Q(RouteTripId__isnull=True) & Q(CreatedAt__gt=prev_dn.CreatedAt))
                    )

                if next_dn and next_dn.CreatedAt:
                    sales_qs = sales_qs.filter(
                        Q(RouteTripId=ref_dn.DeliveryNoteId) |
                        (Q(RouteTripId__isnull=True) & Q(CreatedAt__lt=next_dn.CreatedAt))
                    )

                c_coll, b_coll = _split_sales_cash_bank(sales_qs)

                # Include standalone route collection receipts (e.g. TREC-* cash/UPI receipts) for this shift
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
                        DeliveryNoteId=ref_dn.DeliveryNoteId
                    ).exclude(Status='CANCELLED').prefetch_related('lines')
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

                # Build itemized sales & receipts list for the Receipt Note inspection modal
                for s in sales_qs.select_related('CustomerLedger').order_by('-SalesId'):
                    g_tot = float(s.GrandTotal or 0)
                    p_amt = float(s.PaidAmount if s.PaidAmount is not None else 0)
                    shift_sales_list.append({
                        'id': f'sale-{s.SalesId}',
                        'invoice_no': s.InvoiceNo or s.SalesNo or f'SAL-{s.SalesId}',
                        'customer_name': s.CustomerLedger.LedgerName if s.CustomerLedger else 'Walk-in Customer',
                        'payment_method': (s.PaymentMethod or 'Cash').upper(),
                        'grand_total': g_tot,
                        'paid_amount': p_amt,
                        'is_receipt': False,
                        'status': s.Status or 'COMPLETED',
                    })
                for sp in shift_standalone_pmts:
                    sp_modes = [((spl.PaymentMode or 'Cash').upper()) for spl in sp.lines.all()]
                    sp_mode_label = 'SPLIT' if (any('UPI' in m or 'BANK' in m or 'ONLINE' in m for m in sp_modes) and any('CASH' in m for m in sp_modes)) else ('UPI' if any('UPI' in m or 'BANK' in m or 'ONLINE' in m for m in sp_modes) else 'CASH')
                    sp_amt = float(sp.Amount or 0)
                    shift_sales_list.append({
                        'id': f'rcpt-{sp.PaymentId}',
                        'invoice_no': sp.PaymentNo or sp.ReferenceNumber or f'TREC-{sp.PaymentId}',
                        'customer_name': sp.PartyLedger.LedgerName if sp.PartyLedger else 'Customer',
                        'payment_method': sp_mode_label,
                        'grand_total': sp_amt,
                        'paid_amount': sp_amt,
                        'is_receipt': True,
                        'status': sp.Status or 'PENDING',
                    })

                cash_amt = c_coll
                bank_amt = b_coll
                gross_amt = float(sales_qs.aggregate(s=Sum('PaidAmount'))['s'] or 0) + sum(float(sp.Amount or 0) for sp in shift_standalone_pmts)

                trip_expenses_qs = RouteExpense.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver_id=ref_dn.RouteVehicleDriver_id
                )
                if ref_dn.CreatedAt:
                    trip_expenses_qs = trip_expenses_qs.filter(CreatedAt__gte=ref_dn.CreatedAt)
                if next_dn and next_dn.CreatedAt:
                    trip_expenses_qs = trip_expenses_qs.filter(CreatedAt__lt=next_dn.CreatedAt)

                trip_expenses = float(trip_expenses_qs.aggregate(s=Sum('Amount'))['s'] or 0)
                cash_exp = 0.0
                bank_exp = 0.0
                for te in trip_expenses_qs:
                    pm = (getattr(te, 'PaymentMode', 'Cash') or 'Cash').lower()
                    amt = float(te.Amount or 0)
                    if pm == 'cash':
                        cash_exp += amt
                    else:
                        bank_exp += amt

                net_cash = cash_amt - cash_exp
                net_bank = bank_amt - bank_exp
                net_balance = gross_amt - trip_expenses

                prod_map = {}
                for dnl in ref_dn.lines.all():
                    p = dnl.Product
                    p_id = dnl.Product_id
                    if not p_id:
                        continue
                    if p_id not in prod_map:
                        prod_map[p_id] = {
                            'product_name': p.ProductName if p else 'Cylinder',
                            'LoadedQty': 0,
                            'DeliveredQty': 0,
                            'FilledQty': 0,
                            'EmptyQty': 0,
                        }
                    prod_map[p_id]['LoadedQty'] += int(dnl.Quantity or 0)

                lines_qs = SalesLine.objects.filter(Sales__in=sales_qs).select_related('Product')
                for l in lines_qs:
                    p = l.Product
                    p_id = l.Product_id
                    if not p_id:
                        continue
                    if p_id not in prod_map:
                        prod_map[p_id] = {
                            'product_name': p.ProductName if p else (l.ProductName or 'Cylinder'),
                            'LoadedQty': 0,
                            'DeliveredQty': 0,
                            'FilledQty': 0,
                            'EmptyQty': 0,
                        }
                    prod_map[p_id]['DeliveredQty'] += int(l.Quantity or 0)
                    prod_map[p_id]['EmptyQty'] += int(l.EmptyQuantity or 0)

                for p_id, p_info in prod_map.items():
                    p_info['FilledQty'] = max(0, p_info['LoadedQty'] - p_info['DeliveredQty'])

                total_loaded = sum(p['LoadedQty'] for p in prod_map.values())
                total_delivered = sum(p['DeliveredQty'] for p in prod_map.values())
                total_full = sum(p['FilledQty'] for p in prod_map.values())
                total_empties = sum(p['EmptyQty'] for p in prod_map.values())
                lines_list = list(prod_map.values())

                for p_info in lines_list:
                    if p_info['FilledQty'] > 0:
                        full_breakdown.append({'product': p_info['product_name'], 'qty': p_info['FilledQty']})
                    if p_info['EmptyQty'] > 0:
                        empty_breakdown.append({'product': p_info['product_name'], 'qty': p_info['EmptyQty']})
            else:
                # Fallback to remarks parsing if ref_dn not found
                if 'Filled:' in rem_text and 'Empty:' in rem_text:
                    try:
                        f_m = re.search(r'Filled:\s*([^•|]+)', rem_text)
                        if f_m:
                            f_section = f_m.group(1).strip()
                            if f_section and f_section != '0':
                                for part in f_section.split(','):
                                    if 'x' in part:
                                        p_nm, q_s = part.rsplit('x', 1)
                                        cnt = int(float(q_s.strip()))
                                        if cnt > 0:
                                            full_breakdown.append({'product': p_nm.strip(), 'qty': cnt})
                                            total_full += cnt

                        e_m = re.search(r'Empty:\s*([^•|]+)', rem_text)
                        if e_m:
                            e_section = e_m.group(1).strip()
                            if e_section and e_section != '0':
                                for part in e_section.split(','):
                                    if 'x' in part:
                                        p_nm, q_s = part.rsplit('x', 1)
                                        cnt = int(float(q_s.strip()))
                                        if cnt > 0:
                                            empty_breakdown.append({'product': p_nm.strip(), 'qty': cnt})
                                            total_empties += cnt
                    except Exception:
                        pass

                if not empty_breakdown and not full_breakdown:
                    for line in n.lines.all():
                        p_name = line.Product.ProductName if line.Product else 'Gas Cylinder'
                        q = int(line.Quantity)
                        empty_breakdown.append({'product': p_name, 'qty': q})
                        total_empties += q

                c_m = re.search(r'Cash Collected:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', rem_text)
                if c_m:
                    try:
                        cash_amt = float(c_m.group(1).replace(',', ''))
                        gross_amt = cash_amt
                        net_cash = cash_amt
                        net_balance = cash_amt
                    except Exception:
                        pass

                # Synthesize lines_list from breakdown
                all_pnames = set([x['product'] for x in full_breakdown] + [x['product'] for x in empty_breakdown])
                for p_nm in all_pnames:
                    f_q = next((x['qty'] for x in full_breakdown if x['product'] == p_nm), 0)
                    e_q = next((x['qty'] for x in empty_breakdown if x['product'] == p_nm), 0)
                    lines_list.append({
                        'product_name': p_nm,
                        'LoadedQty': f_q,
                        'DeliveredQty': 0,
                        'FilledQty': f_q,
                        'EmptyQty': e_q,
                    })

            godown_name = godowns_map.get(n.GodownId, f"Godown #{n.GodownId}" if n.GodownId else '')
            source_godown_name = godowns_map.get(n.SourceGodownId, f"Godown #{n.SourceGodownId}" if n.SourceGodownId else '')
            can_verify = (user_role in ('Administrator',) or (user_godown_id and user_godown_id == n.GodownId))

            results.append({
                'id': str(n.ReceiptNoteId),
                'receiptNoteId': n.ReceiptNoteId,
                'deliveryNoteId': n.ReceiptNoteId,
                'noteNumber': n.ReceiptNoteNo,
                'date': n.ReceiptDate.strftime('%Y-%m-%d'),
                'time': n.CreatedAt.strftime('%I:%M %p') if (hasattr(n, 'CreatedAt') and n.CreatedAt) else '',
                'vehicleNumber': veh_no,
                'routeName': r_name,
                'driverName': d_name,
                'deliveryNoteRef': dn_ref,
                'loadedTotal': total_loaded,
                'deliveredTotal': total_delivered,
                'emptyCylindersTotal': total_empties,
                'filledCylindersTotal': total_full,
                'emptyBreakdown': empty_breakdown,
                'filledBreakdown': full_breakdown,
                'lines': lines_list,
                'sales': shift_sales_list,
                'grossCollected': gross_amt,
                'cashCollected': cash_amt,
                'bankCollected': bank_amt,
                'tripExpenses': trip_expenses,
                'netBalance': net_balance,
                'netCash': net_cash,
                'netBank': net_bank,
                'godownId': n.GodownId,
                'godownName': godown_name,
                'sourceGodownId': n.SourceGodownId,
                'sourceGodownName': source_godown_name,
                'canVerify': can_verify,
                'status': 'pending' if n.Status == 'RECEIPT_PENDING' else 'settled',
                'notes': n.Remarks or '',
            })

        return Response(results)




    def create(self, request, *args, **kwargs):
        data = request.data
        source_type = (data.get('source_type') or 'VAN').upper()
        dest_type = (data.get('destination_type') or 'GODOWN').upper()
        source_id = data.get('source_id') or data.get('allocation_id')
        dest_id = data.get('destination_id') or data.get('godown_id') or data.get('supplier_id')
        movement_purpose = data.get('movement_purpose') or ('SUPPLIER_REFILL' if dest_type == 'SUPPLIER' else 'RETURN')

        delivery_date = safe_parse_date(data.get('delivery_date') or data.get('ReceiptDate') or data.get('date')) or date.today()
        items = data.get('items', [])
        empty_items = data.get('empty_items', [])
        remarks = data.get('remarks', '')
        auto_settle = data.get('auto_settle', True)
        company_id = getattr(request.user, 'CompanyId', 1) or 1

        if not items and empty_items:
            items = [
                {
                    'product_id': it.get('product_id') or it.get('ProductId'),
                    'empty_qty': it.get('qty') or it.get('quantity') or 0,
                    'filled_qty': it.get('filled_qty') or 0
                }
                for it in empty_items
            ]

        from core.models import Godown
        # 1. Resolve Source
        alloc = None
        source_name = 'Fleet Van'
        source_rvd_id = 1
        if source_type == 'GODOWN':
            src_g = Godown.objects.filter(CompanyId=company_id, GodownId=source_id).first() or Godown.objects.filter(GodownId=source_id).first()
            if src_g:
                source_name = src_g.GodownName
                source_rvd_id = src_g.RouteVehicleDriver_id or 1
            alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=source_rvd_id).select_related('Route', 'Vehicle', 'Driver').first()
            if not alloc:
                alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=1).first()
        else:
            if source_id:
                alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=source_id).select_related('Route', 'Vehicle', 'Driver').first()
            if not alloc:
                alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=1).first()
            if alloc:
                source_rvd_id = alloc.RouteVehicleDriverId
                v_num = alloc.Vehicle.VehicleNumber if alloc.Vehicle else 'Van'
                d_name = alloc.Driver.DriverName if alloc.Driver else 'Driver'
                source_name = f"Van {v_num} • {d_name}"

        # 2. Resolve Destination
        dest_name = 'Central Godown'
        target_godown_rvd_id = 1
        if dest_type == 'SUPPLIER':
            supplier = Ledger.objects.filter(CompanyId=company_id, LedgerId=dest_id).first() or Ledger.objects.filter(LedgerId=dest_id).first()
            if supplier:
                dest_name = supplier.LedgerName
            else:
                dest_name = "Supplier"
        elif dest_type == 'GODOWN':
            dst_g = Godown.objects.filter(CompanyId=company_id, GodownId=dest_id).first() or Godown.objects.filter(GodownId=dest_id).first()
            if dst_g:
                dest_name = dst_g.GodownName
                target_godown_rvd_id = dst_g.RouteVehicleDriver_id or 1
        elif dest_type == 'VAN':
            dst_alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=dest_id).select_related('Vehicle', 'Driver').first()
            if dst_alloc:
                v_num = dst_alloc.Vehicle.VehicleNumber if dst_alloc.Vehicle else 'Van'
                d_name = dst_alloc.Driver.DriverName if dst_alloc.Driver else 'Driver'
                dest_name = f"Van {v_num} • {d_name}"
                target_godown_rvd_id = dst_alloc.RouteVehicleDriverId

        today_str = date.today().strftime('%Y')
        last_rn = ReceiptNote.objects.filter(ReceiptNoteNo__startswith=f"RN-{today_str}-").order_by('-ReceiptNoteId').first()
        next_seq = 1
        if last_rn and '-' in last_rn.ReceiptNoteNo:
            try:
                parts = last_rn.ReceiptNoteNo.split('-')
                next_seq = int(parts[-1]) + 1
            except:
                next_seq = ReceiptNote.objects.count() + 1

        rn_no = f"RN-{today_str}-{next_seq:04d}"
        while ReceiptNote.objects.filter(ReceiptNoteNo=rn_no).exists():
            next_seq += 1
            rn_no = f"RN-{today_str}-{next_seq:04d}"

        # Build structured breakdown for Filled & Empty
        filled_summary = []
        empty_summary = []

        for it in items:
            p_id = it.get('product_id') or it.get('ProductId')
            f_qty = int(float(it.get('filled_qty') or 0))
            e_qty = int(float(it.get('empty_qty') or it.get('qty') or 0))
            if p_id and (f_qty > 0 or e_qty > 0):
                p_obj = Product.objects.filter(ProductId=p_id).first()
                p_name = p_obj.ProductName if p_obj else f"Product {p_id}"
                if f_qty > 0:
                    filled_summary.append(f"{p_name} x {f_qty}")
                if e_qty > 0:
                    empty_summary.append(f"{p_name} x {e_qty}")

        other_items = data.get('other_items', [])
        other_summary = []
        for oit in other_items:
            p_id = oit.get('product_id') or oit.get('ProductId')
            qty = int(float(oit.get('qty') or oit.get('quantity') or 0))
            if p_id and qty > 0:
                p_obj = Product.objects.filter(ProductId=p_id).first()
                p_name = p_obj.ProductName if p_obj else f"Product {p_id}"
                other_summary.append(f"{p_name} x {qty}")

        filled_part = f"Filled: {', '.join(filled_summary)}" if filled_summary else "Filled: 0"
        empty_part = f"Empty: {', '.join(empty_summary)}" if empty_summary else "Empty: 0"
        purpose_tag = "[SUPPLIER REFILL OUTWARD]" if dest_type == 'SUPPLIER' else "[STOCK RECEIPT / INWARD]"
        final_remarks = f"From: {source_name} • To: {dest_name} • {purpose_tag} | {filled_part} • {empty_part}"
        if other_summary:
            final_remarks += f" • Other Returns: {', '.join(other_summary)}"
        if remarks:
            final_remarks += f" • {remarks}"

        note_status = 'SETTLED' if auto_settle else 'RECEIPT_PENDING'

        with transaction.atomic():
            rn = ReceiptNote.objects.create(
                ReceiptNoteNo=rn_no,
                ReceiptDate=delivery_date,
                RouteVehicleDriver=alloc,
                CompanyId=company_id,
                Remarks=final_remarks,
                Status=note_status
            )

            for it in items:
                p_id = it.get('product_id') or it.get('ProductId')
                f_qty = Decimal(str(it.get('filled_qty') or 0))
                e_qty = Decimal(str(it.get('empty_qty') or it.get('qty') or 0))
                total_item_qty = f_qty + e_qty

                if not p_id or total_item_qty <= 0:
                    continue
                prod = Product.objects.filter(ProductId=p_id).first()
                if not prod:
                    continue

                line = ReceiptNoteLine.objects.create(
                    ReceiptNote=rn,
                    Product=prod,
                    Unit_id=prod.Unit_id or 1,
                    Quantity=total_item_qty,
                    Rate=prod.SalesPrice or Decimal('0.00'),
                    Amount=total_item_qty * (prod.SalesPrice or Decimal('0.00'))
                )

                if auto_settle:
                    if dest_type == 'SUPPLIER':
                        # Outward to supplier for refilling
                        if e_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or 1,
                                RouteVehicleDriverId=source_rvd_id,
                                TransactionType='SUPPLIER_EMPTY_DISPATCH',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=Decimal('0.00'),
                                OutQty=e_qty,
                                Narration=f"Empty Cylinders sent for refill to {dest_name}: {rn.ReceiptNoteNo}"
                            )
                    else:
                        # Standard Van to Godown / Godown to Godown check-in
                        if e_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or 1,
                                RouteVehicleDriverId=source_rvd_id,
                                TransactionType='RECEIPT_NOTE_RETURN',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=Decimal('0.00'),
                                OutQty=e_qty,
                                Narration=f"Return Empties: {rn.ReceiptNoteNo}"
                            )
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or 1,
                                RouteVehicleDriverId=target_godown_rvd_id,
                                TransactionType='RECEIPT_NOTE_RETURN',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=e_qty,
                                OutQty=Decimal('0.00'),
                                Narration=f"Received Empties from {source_name}"
                            )

                        if f_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or 1,
                                RouteVehicleDriverId=source_rvd_id,
                                TransactionType='RECEIPT_NOTE_RETURN',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=Decimal('0.00'),
                                OutQty=f_qty,
                                Narration=f"Return Full Cylinders: {rn.ReceiptNoteNo}"
                            )
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=prod,
                                Unit_id=prod.Unit_id or 1,
                                RouteVehicleDriverId=target_godown_rvd_id,
                                TransactionType='RECEIPT_NOTE_RETURN',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=f_qty,
                                OutQty=Decimal('0.00'),
                                Narration=f"Received Full Cylinders from {source_name}"
                            )

            for oit in other_items:
                p_id = oit.get('product_id') or oit.get('ProductId')
                qty = Decimal(str(oit.get('qty') or oit.get('quantity') or 0))
                if not p_id or qty <= 0:
                    continue
                prod = Product.objects.filter(ProductId=p_id).first()
                if not prod:
                    continue
                line = ReceiptNoteLine.objects.create(
                    ReceiptNote=rn,
                    Product=prod,
                    Unit_id=prod.Unit_id or 1,
                    Quantity=qty,
                    Rate=prod.SalesPrice or Decimal('0.00'),
                    Amount=qty * (prod.SalesPrice or Decimal('0.00'))
                )
                if auto_settle:
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=prod,
                        Unit_id=prod.Unit_id or 1,
                        RouteVehicleDriverId=source_rvd_id,
                        TransactionType='RECEIPT_NOTE_RETURN',
                        ReferenceId=rn.ReceiptNoteId,
                        ReferenceLineId=line.ReceiptNoteLineId,
                        TransactionNo=rn.ReceiptNoteNo,
                        TransactionDate=rn.ReceiptDate,
                        InQty=Decimal('0.00'),
                        OutQty=qty,
                        Narration=f"Shift Return Items to Godown: {rn.ReceiptNoteNo}"
                    )
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=prod,
                        Unit_id=prod.Unit_id or 1,
                        RouteVehicleDriverId=target_godown_rvd_id,
                        TransactionType='RECEIPT_NOTE_RETURN',
                        ReferenceId=rn.ReceiptNoteId,
                        ReferenceLineId=line.ReceiptNoteLineId,
                        TransactionNo=rn.ReceiptNoteNo,
                        TransactionDate=rn.ReceiptDate,
                        InQty=qty,
                        OutQty=Decimal('0.00'),
                        Narration=f"Shift Return Items from {source_name}"
                    )

        return Response({
            'success': True,
            'id': str(rn.ReceiptNoteId),
            'receiptNoteId': rn.ReceiptNoteId,
            'deliveryNoteId': rn.ReceiptNoteId,
            'noteNumber': rn.ReceiptNoteNo,
            'status': 'settled' if auto_settle else 'pending',
            'message': f'Receipt Note {rn.ReceiptNoteNo} created and {"settled into Godown" if auto_settle else "queued for verification"}.'
        }, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        company_id = instance.CompanyId or getattr(request.user, 'CompanyId', 1) or 1
        rn_no = instance.ReceiptNoteNo
        remarks = instance.Remarks or ''
        m_dn = re.search(r'\(Shift DN ID:\s*(\d+)\)', remarks)
        shift_dn_id = int(m_dn.group(1)) if m_dn else None

        with transaction.atomic():
            StockMovement.objects.filter(
                Q(TransactionType__in=[
                    'RECEIPT_NOTE_RETURN',
                    'RECEIPT_NOTE',
                    'VAN_UNLOAD_FULL',
                    'VAN_UNLOAD_EMPTY',
                    'GODOWN_RETURN_FULL',
                    'GODOWN_RETURN_EMPTY',
                    'SUPPLIER_EMPTY_DISPATCH',
                    'TRANSFER_IN',
                ]) &
                (Q(ReferenceId=instance.ReceiptNoteId) | Q(TransactionNo=rn_no)),
                CompanyId=company_id
            ).delete()
            instance.lines.all().delete()
            instance.delete()

            # Also remove any linked cross-depot Transfer Delivery Note (TDN-...)
            linked_tdns = DeliveryNote.objects.filter(
                CompanyId=company_id,
                DeliveryNoteNo__startswith='TDN-',
                Remarks__icontains=f"Pending Receipt Note: {rn_no}"
            )
            for tdn in linked_tdns:
                StockMovement.objects.filter(
                    CompanyId=company_id,
                    ReferenceId=tdn.DeliveryNoteId,
                    TransactionType__in=['DELIVERY_NOTE', 'DELIVERY_NOTE_OUT', 'TRANSFER_OUT']
                ).delete()
                tdn.lines.all().delete()
            linked_tdns.delete()

            # If this Receipt Note came from a cross-depot End Allocation shift, revert that shift back to PENDING_APPROVAL
            reverted_shift_no = None
            if shift_dn_id:
                shift_dn = DeliveryNote.objects.select_for_update().filter(
                    CompanyId=company_id,
                    DeliveryNoteId=shift_dn_id
                ).first()
                if shift_dn and (shift_dn.Status or '').upper() in ('COMPLETED', 'SETTLED', 'RECEIPT_PENDING'):
                    reverted_shift_no = shift_dn.DeliveryNoteNo
                    EndRouteDriverViewSet.revert_approved_shift_dn(shift_dn, company_id)

        if reverted_shift_no:
            return Response(
                {
                    'deleted': True,
                    'reverted_shift_id': shift_dn_id,
                    'message': f'Receipt Note {rn_no} deleted, godown stock reversed, and shift {reverted_shift_no} moved back to Pending End Allocations.'
                },
                status=status.HTTP_200_OK
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['get'], url_path='pdf', permission_classes=[AllowAny], authentication_classes=[])
    def receipt_note_pdf(self, request, pk=None):
        u = getattr(request, 'user', None)
        company_id = getattr(u, 'CompanyId', 1) if u and getattr(u, 'is_authenticated', False) else 1
        rn = ReceiptNote.objects.filter(ReceiptNoteId=pk).select_related(
            'RouteVehicleDriver__Route', 'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver'
        ).prefetch_related('lines__Product').first()

        if not rn:
            return Response({'detail': f'Receipt note #{pk} not found.'}, status=status.HTTP_404_NOT_FOUND)

        from core.invoice_generator import generate_receipt_note_pdf
        pdf_bytes = generate_receipt_note_pdf(rn, company_id=company_id)
        filename = f"Receipt_Note_{rn.ReceiptNoteNo}.pdf"
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
        return response

    @action(detail=False, methods=['post'], url_path='process_receipt_note')
    def process_receipt_note(self, request):
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        receipt_id = request.data.get('receipt_note_id') or request.data.get('delivery_note_id') or request.data.get('receipt_id')
        rn = ReceiptNote.objects.filter(ReceiptNoteId=receipt_id, CompanyId=company_id, Status='RECEIPT_PENDING').first()
        if not rn:
            return Response({'success': False, 'message': 'Receipt Note not found or already processed.'}, status=status.HTTP_404_NOT_FOUND)

        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        if user_godown_id and user_role not in ('Administrator',):
            if rn.GodownId and rn.GodownId != user_godown_id:
                return Response({
                    'success': False,
                    'message': f'Unauthorized: This Receipt Note belongs to destination depot #{rn.GodownId}. Only that godown manager or an Administrator can verify and accept it into stock.'
                }, status=status.HTTP_403_FORBIDDEN)

        alloc_id = rn.RouteVehicleDriver_id

        from core.models import Godown
        godowns = list(Godown.objects.filter(CompanyId=company_id, IsActive=True))
        godowns_by_id = {g.GodownId: g for g in godowns}
        central_godown = next((g for g in godowns if g.IsCentral), None) or (godowns[0] if godowns else None)

        target_godown_id = request.data.get('godown_id') or rn.GodownId
        default_target_godown = godowns_by_id.get(int(target_godown_id)) if target_godown_id else central_godown
        default_rvd_id = default_target_godown.RouteVehicleDriver_id if default_target_godown else 1
        default_godown_name = default_target_godown.GodownName if default_target_godown else 'Main Godown'

        is_cross_depot = bool(rn.SourceGodownId or ('Cross-Depot' in (rn.Remarks or '')))

        # Parse filled and empty breakdown from remarks if present (prefer lossless JSON tag over legacy regex)
        f_by_prod = {}
        e_by_prod = {}
        f_by_pid = {}
        e_by_pid = {}
        rem_text = rn.Remarks or ''
        json_m = re.search(r'\[STOCK_SPLIT_JSON:(\{.*?\})\]', rem_text)
        if json_m:
            try:
                import json as _json
                split_meta = _json.loads(json_m.group(1))
                for k_pid, vals in (split_meta or {}).items():
                    pid_int = int(k_pid)
                    f_by_pid[pid_int] = Decimal(str(vals.get('full') or 0))
                    e_by_pid[pid_int] = Decimal(str(vals.get('empty') or 0))
            except Exception:
                pass
        if not f_by_pid and not e_by_pid and 'Filled:' in rem_text and 'Empty:' in rem_text:
            try:
                f_m = re.search(r'Filled:\s*([^•|]+)', rem_text)
                if f_m:
                    f_sec = f_m.group(1).strip()
                    if f_sec and f_sec != '0':
                        for part in f_sec.split(','):
                            if 'x' in part:
                                p_nm, q_s = part.rsplit('x', 1)
                                f_by_prod[p_nm.strip().lower()] = Decimal(str(q_s.strip()))
                e_m = re.search(r'Empty:\s*([^•|]+)', rem_text)
                if e_m:
                    e_sec = e_m.group(1).strip()
                    if e_sec and e_sec != '0':
                        for part in e_sec.split(','):
                            if 'x' in part:
                                p_nm, q_s = part.rsplit('x', 1)
                                e_by_prod[p_nm.strip().lower()] = Decimal(str(q_s.strip()))
            except Exception:
                pass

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

        with transaction.atomic():
            for line in rn.lines.all():
                qty = line.Quantity
                if qty > 0:
                    p_name_lower = (line.Product.ProductName if line.Product else '').strip().lower()
                    cat_n = line.Product.Category.CategoryName.lower() if line.Product and line.Product.Category else ''
                    is_cyl = ('cylinder' in cat_n) or ('cylinder' in p_name_lower) or ('kg' in p_name_lower) or ('lpg' in p_name_lower)
                    if line.Product_id and (line.Product_id in f_by_pid or line.Product_id in e_by_pid):
                        f_qty = f_by_pid.get(line.Product_id, Decimal('0.00'))
                        e_qty = e_by_pid.get(line.Product_id, Decimal('0.00')) if is_cyl else Decimal('0.00')
                    else:
                        f_qty = f_by_prod.get(p_name_lower, Decimal('0.00'))
                        e_qty = e_by_prod.get(p_name_lower, Decimal('0.00')) if is_cyl else Decimal('0.00')
                    if f_qty == 0 and e_qty == 0:
                        # Fallback: treat as empties only if cylinder, else full (accessories)
                        if is_cyl:
                            e_qty = qty
                        else:
                            f_qty = qty

                    # 1. Van Outward: Unload from Van (For cross-depot transfers, stock remained in van until now)
                    if is_cross_depot and alloc_id:
                        if f_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=line.Product,
                                Unit=line.Unit,
                                RouteVehicleDriverId=alloc_id,
                                TransactionType='VAN_UNLOAD_FULL',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=Decimal('0.00'),
                                OutQty=f_qty,
                                Narration=f"Cross-Depot Shift Return Unsold Full from Van into {default_godown_name}: {rn.ReceiptNoteNo}"
                            )
                        if e_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=line.Product,
                                Unit=line.Unit,
                                RouteVehicleDriverId=alloc_id,
                                TransactionType='VAN_UNLOAD_EMPTY',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=Decimal('0.00'),
                                OutQty=e_qty,
                                Narration=f"Cross-Depot Shift Return Empty from Van into {default_godown_name}: {rn.ReceiptNoteNo}"
                            )
                    elif not is_cross_depot and alloc_id:
                        if f_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=line.Product,
                                Unit=line.Unit,
                                RouteVehicleDriverId=alloc_id,
                                TransactionType='VAN_UNLOAD_FULL',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=Decimal('0.00'),
                                OutQty=f_qty,
                                Narration=f"Shift Return Unsold Full to {default_godown_name}: {rn.ReceiptNoteNo}"
                            )
                        if e_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=line.Product,
                                Unit=line.Unit,
                                RouteVehicleDriverId=alloc_id,
                                TransactionType='VAN_UNLOAD_EMPTY',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=Decimal('0.00'),
                                OutQty=e_qty,
                                Narration=f"Shift Return Empty to {default_godown_name}: {rn.ReceiptNoteNo}"
                            )

                    # 2. Godown Inward (Split or Direct)
                    prod_splits = splits_by_prod.get(line.Product_id) if line.Product_id else None
                    if prod_splits and len(prod_splits) > 0:
                        for sp in prod_splits:
                            sp_gid = int(sp.get('godown_id') or 1)
                            sp_g = godowns_by_id.get(sp_gid) or central_godown
                            target_rvd = sp_g.RouteVehicleDriver_id if sp_g else 1
                            target_name = sp_g.GodownName if sp_g else 'Godown'
                            sp_f_qty = Decimal(str(sp.get('filled_qty') or 0))
                            sp_e_qty = Decimal(str(sp.get('empty_qty') or sp.get('qty') or 0)) if is_cyl else Decimal('0.00')

                            if sp_f_qty > 0:
                                StockMovement.objects.create(
                                    CompanyId=company_id,
                                    Product=line.Product,
                                    Unit=line.Unit,
                                    RouteVehicleDriverId=target_rvd,
                                    TransactionType='GODOWN_RETURN_FULL',
                                    ReferenceId=rn.ReceiptNoteId,
                                    ReferenceLineId=line.ReceiptNoteLineId,
                                    TransactionNo=rn.ReceiptNoteNo,
                                    TransactionDate=rn.ReceiptDate,
                                    InQty=sp_f_qty,
                                    OutQty=Decimal('0.00'),
                                    Narration=f"Receipt Note Inward Full ({sp_f_qty}) into {target_name} from {rn.ReceiptNoteNo}"
                                )
                            if sp_e_qty > 0:
                                StockMovement.objects.create(
                                    CompanyId=company_id,
                                    Product=line.Product,
                                    Unit=line.Unit,
                                    RouteVehicleDriverId=target_rvd,
                                    TransactionType='GODOWN_RETURN_EMPTY',
                                    ReferenceId=rn.ReceiptNoteId,
                                    ReferenceLineId=line.ReceiptNoteLineId,
                                    TransactionNo=rn.ReceiptNoteNo,
                                    TransactionDate=rn.ReceiptDate,
                                    InQty=sp_e_qty,
                                    OutQty=Decimal('0.00'),
                                    Narration=f"Receipt Note Inward Empty ({sp_e_qty}) into {target_name} from {rn.ReceiptNoteNo}"
                                )
                    else:
                        if f_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=line.Product,
                                Unit=line.Unit,
                                RouteVehicleDriverId=default_rvd_id,
                                TransactionType='GODOWN_RETURN_FULL',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=f_qty,
                                OutQty=Decimal('0.00'),
                                Narration=f"Receipt Note Inward Full into {default_godown_name} from {rn.ReceiptNoteNo}"
                            )
                        if e_qty > 0:
                            StockMovement.objects.create(
                                CompanyId=company_id,
                                Product=line.Product,
                                Unit=line.Unit,
                                RouteVehicleDriverId=default_rvd_id,
                                TransactionType='GODOWN_RETURN_EMPTY',
                                ReferenceId=rn.ReceiptNoteId,
                                ReferenceLineId=line.ReceiptNoteLineId,
                                TransactionNo=rn.ReceiptNoteNo,
                                TransactionDate=rn.ReceiptDate,
                                InQty=e_qty,
                                OutQty=Decimal('0.00'),
                                Narration=f"Receipt Note Inward Empty into {default_godown_name} from {rn.ReceiptNoteNo}"
                            )

            rn.Status = 'SETTLED'
            rn.save(update_fields=['Status'])

            # Mark originating Delivery Note as COMPLETED upon acceptance
            orig_dn = None
            m_dn = re.search(r'\(Shift DN ID:\s*(\d+)\)', rn.Remarks or '')
            if m_dn:
                try:
                    orig_dn = DeliveryNote.objects.filter(CompanyId=company_id, DeliveryNoteId=int(m_dn.group(1))).first()
                except Exception:
                    pass
            if not orig_dn and alloc_id:
                orig_dn = DeliveryNote.objects.filter(
                    CompanyId=company_id,
                    RouteVehicleDriver_id=alloc_id,
                    Status='RECEIPT_PENDING'
                ).order_by('-DeliveryNoteId').first()
                if not orig_dn:
                    orig_dn = DeliveryNote.objects.filter(
                        CompanyId=company_id,
                        RouteVehicleDriver_id=alloc_id
                    ).exclude(Q(DeliveryNoteNo__startswith='TDN-') | Q(Remarks__startswith='Transfer Outward')).order_by('-DeliveryDate', '-DeliveryNoteId').first()
            if orig_dn and orig_dn.Status != 'COMPLETED':
                orig_dn.Status = 'COMPLETED'
                orig_dn.save(update_fields=['Status'])

        return Response({
            'success': True,
            'message': f'Receipt Note {rn.ReceiptNoteNo} successfully verified and inwarded into {default_godown_name}.'
        })

    @action(detail=False, methods=['get'], url_path='allocated-products')
    def allocated_products(self, request):
        allocation_id = getattr(request, 'query_params', getattr(request, 'GET', {})).get('allocation_id')
        if not allocation_id:
            return Response([])

        company_id = getattr(request.user, 'CompanyId', 1) or 1
        alloc = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=allocation_id).first()
        if not alloc:
            return Response([])

        prod_ids = set()
        dn_lines = DeliveryNoteLine.objects.filter(
            DeliveryNote__CompanyId=company_id,
            DeliveryNote__RouteVehicleDriver=alloc
        ).values_list('Product_id', flat=True).distinct()
        prod_ids.update(dn_lines)

        sm_prods = StockMovement.objects.filter(
            CompanyId=company_id,
            RouteVehicleDriverId=alloc.RouteVehicleDriverId
        ).values_list('Product_id', flat=True).distinct()
        prod_ids.update(sm_prods)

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

    @action(detail=False, methods=['get'], url_path='godown-empty-stock')
    def godown_empty_stock(self, request):
        """
        Returns real-time available empty cylinder stock for a godown.
        Exclusively returns active gas cylinder products.
        """
        godown_id = getattr(request, 'query_params', getattr(request, 'GET', {})).get('godown_id')
        company_id = getattr(request.user, 'CompanyId', 1) or 1

        from core.models import Godown
        g = None
        if godown_id:
            try:
                g = Godown.objects.filter(CompanyId=company_id, GodownId=int(godown_id)).first() or Godown.objects.filter(GodownId=int(godown_id)).first()
            except (ValueError, TypeError):
                g = None
        if not g:
            g = Godown.objects.filter(CompanyId=company_id, IsCentral=True).first() or Godown.objects.filter(IsCentral=True).first() or Godown.objects.filter(CompanyId=company_id).first()

        g_rvd = g.RouteVehicleDriver_id if g and g.RouteVehicleDriver_id else 1

        # Only cylinder products
        cyl_products = Product.objects.filter(
            CompanyId=company_id,
            IsActive=True
        ).exclude(
            Q(Category__CategoryName__iexact='SERVICES') |
            Q(Category__CategoryName__iexact='SERVICE') |
            Q(ProductCode__istartswith='SRV-') |
            Q(ProductName__icontains='Fitting') |
            Q(ProductName__icontains='Installation') |
            Q(ProductName__icontains='Regulator') |
            Q(ProductName__icontains='Stove') |
            Q(ProductName__icontains='Burner') |
            Q(ProductName__icontains='Pipe') |
            Q(ProductName__icontains='Hose') |
            Q(ProductName__icontains='Lighter') |
            Q(ProductName__icontains='Trolley') |
            Q(Category__CategoryName__icontains='Stove') |
            Q(Category__CategoryName__icontains='Accessory') |
            Q(Category__CategoryName__icontains='Accessories')
        ).select_related('Unit', 'Category').order_by('ProductName')

        results = []
        for p in cyl_products:
            cat_n = p.Category.CategoryName.lower() if p.Category else ''
            p_n = p.ProductName.lower()
            is_cyl = ('cylinder' in cat_n) or ('cylinder' in p_n) or ('kg' in p_n) or ('lpg' in p_n)
            if not is_cyl:
                continue

            emp_in = StockMovement.objects.filter(
                CompanyId=company_id,
                Product=p,
                RouteVehicleDriverId=g_rvd,
            ).filter(
                Q(TransactionType__in=['GODOWN_RETURN_EMPTY', 'VAN_UNLOAD_EMPTY', 'RECEIPT_NOTE_EMPTY_RETURN', 'VAN_EMPTY_RETURN', 'OPENING_EMPTY', 'ADJUSTMENT_EMPTY_IN', 'GODOWN_TRANSFER_EMPTY_IN']) |
                Q(TransactionType='DELIVERY_NOTE_EMPTY', InQty__gt=0)
            ).aggregate(tot=Sum('InQty'))['tot'] or Decimal('0.00')

            emp_out = StockMovement.objects.filter(
                CompanyId=company_id,
                Product=p,
                RouteVehicleDriverId=g_rvd,
            ).filter(
                Q(TransactionType__in=['PURCHASE_EMPTY_RETURN', 'FACTORY_EMPTY_RETURN', 'ADJUSTMENT_EMPTY_OUT', 'GODOWN_TRANSFER_EMPTY_OUT', 'SUPPLIER_EMPTY_DISPATCH']) |
                Q(TransactionType='DELIVERY_NOTE_EMPTY', OutQty__gt=0)
            ).aggregate(tot=Sum('OutQty'))['tot'] or Decimal('0.00')

            bal = max(0, int(emp_in - emp_out))

            results.append({
                'product_id': p.ProductId,
                'product_name': p.ProductName,
                'product_code': p.ProductCode or '',
                'unit_id': p.Unit_id,
                'unit_name': p.Unit.UnitName if p.Unit else 'Cyl',
                'empty_qty': bal,
                'is_cylinder': True,
            })

        # Sort: cylinders with available empty stock first, then by name
        results.sort(key=lambda x: (-x['empty_qty'], x['product_name']))
        return Response(results)


