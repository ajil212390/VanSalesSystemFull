from ._shared import *

from .payments import cleanup_payment_records, find_and_remove_payments_for_sale, allocate_receipt_to_pending_bills_or_advance
from .sales import post_sale_voucher, rollback_sale_advance_adjustments

class GroupViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Read-only list of chart of accounts groups (e.g. Sundry Debtors, Bank Accounts, etc.)
    """
    serializer_class = GroupSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        company_id = self.request.user.CompanyId
        from django.db.models import Q
        return Group.objects.filter(Q(CompanyId=company_id) | Q(CompanyId=0)).select_related('ParentGroup').order_by('SortOrder', 'GroupName')


class LedgerViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Ledgers scoped to the active company.
    """
    serializer_class = LedgerSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_permissions(self):
        if self.action in ['customers', 'suppliers', 'list', 'sync_balances', 'receivables_summary_pdf', 'payables_summary_pdf'] and (
            self.action in ['customers', 'suppliers', 'sync_balances', 'receivables_summary_pdf', 'payables_summary_pdf']
            or self.request.query_params.get('AccountType', '').upper() in ('CUSTOMER', 'DEBTOR', 'SUNDRY_DEBTOR')
            or self.request.query_params.get('is_customer')
        ):
            return [AllowAny()]
        return super().get_permissions()

    def get_queryset(self):
        user = getattr(self.request, 'user', None)
        company_id = getattr(user, 'CompanyId', 1) or 1

        qs = (
            Ledger.objects
            .filter(CompanyId=company_id)
            .select_related('Group', 'Route')
            .order_by('LedgerName')
        )

        # Optional group filter
        group_id = self.request.query_params.get('group')
        if group_id:
            qs = qs.filter(Group_id=group_id)

        # Optional route filter (Delivery Route for Sundry Debtors)
        route_id = self.request.query_params.get('route') or self.request.query_params.get('RouteId') or self.request.query_params.get('route_id')
        if route_id:
            qs = qs.filter(Route_id=route_id)

        # Optional nature filter (Asset, Liability, Income, Expense)
        nature = self.request.query_params.get('nature')
        if nature:
            qs = qs.filter(Group__Nature=nature)

        # Optional customer / debtor filter (for Mobile Driver App & Sundry Debtors)
        acc_type = self.request.query_params.get('AccountType') or self.request.query_params.get('account_type')
        is_customer = self.request.query_params.get('is_customer')
        if is_customer or (acc_type and acc_type.upper() in ('CUSTOMER', 'DEBTOR', 'SUNDRY_DEBTOR')):
            qs = qs.filter(Q(Group__GroupName__icontains='debtor') | Q(Group__GroupName__icontains='customer'))

        # Optional supplier / creditor filter (Strictly excluding Sundry Debtors)
        is_supplier = self.request.query_params.get('is_supplier')
        if is_supplier or (acc_type and acc_type.upper() in ('SUPPLIER', 'CREDITOR', 'SUNDRY_CREDITOR')):
            qs = qs.filter(
                Q(Group_id__in=[16, 17, 24, 25]) |
                Q(Group__GroupName__icontains='creditor') |
                Q(Group__GroupName__icontains='cash') |
                Q(Group__GroupName__icontains='bank')
            ).exclude(Q(Group_id=21) | Q(Group__GroupName__icontains='debtor') | Q(Group__GroupName__icontains='customer'))

        return qs

    def list(self, request, *args, **kwargs):
        user = getattr(request, 'user', None)
        company_id = getattr(user, 'CompanyId', 1) or 1

        # 1. Self-healing: Check for any valid, non-cancelled sales whose vouchers are missing or have no lines
        try:
            valid_sales = Sales.objects.filter(
                Q(IsApproved=True) | Q(Status='COMPLETED')
            ).exclude(Status='CANCELLED')

            vch_with_lines = set(Voucher.objects.filter(
                ReferenceTable='Sales', lines__isnull=False
            ).values_list('ReferenceId', flat=True).distinct())

            missing_sales = [s for s in valid_sales if s.SalesId not in vch_with_lines]
            recalculated = False
            if missing_sales:
                for s in missing_sales[:100]:
                    if not s.IsApproved:
                        s.IsApproved = True
                        s.Status = 'COMPLETED'
                        s.save(update_fields=['IsApproved', 'Status'])
                    cid = s.CompanyId or company_id
                    post_sale_voucher(s, cid, sync_balances=False)
                recalculated = True

            # 2. Check if any ledger with non-cancelled voucher lines has zero DebitBalance & CreditBalance
            out_of_sync = Ledger.objects.filter(
                voucher_lines__Voucher__IsCancelled=False,
                DebitBalance=Decimal('0.00'),
                CreditBalance=Decimal('0.00')
            ).exists()

            if recalculated or out_of_sync:
                sync_ledger_balances()
        except Exception:
            pass

        return super().list(request, *args, **kwargs)

    @action(detail=False, methods=['post', 'get'], url_path='sync-balances', permission_classes=[AllowAny])
    def sync_balances(self, request):
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        safe_sync_sequence('Voucher', 'VoucherId')
        safe_sync_sequence('VoucherLine', 'VoucherLineId')
        safe_sync_sequence('Payment', 'PaymentId')
        safe_sync_sequence('PaymentLine', 'PaymentLineId')
        safe_sync_sequence('BillwiseAllocation', 'BillwiseAllocationId')

        # Synchronize ALL existing valid sales into Accounts with Double-Entry Vouchers & Receipts
        sales_qs = Sales.objects.filter(
            Q(IsApproved=True) | Q(Status='COMPLETED')
        ).exclude(Status='CANCELLED').order_by('SalesDate', 'SalesId')

        count = 0
        failed = []
        for s in sales_qs:
            try:
                if not s.IsApproved:
                    s.IsApproved = True
                    s.Status = 'COMPLETED'
                    s.save(update_fields=['IsApproved', 'Status'])
                cid = s.CompanyId or company_id
                post_sale_voucher(s, cid, sync_balances=False)
                count += 1
            except Exception as e:
                import traceback
                traceback.print_exc()
                failed.append(f"Sale #{s.SalesId} ({s.SalesNo}): {str(e)}")

        try:
            sync_ledger_balances()
        except Exception as e:
            failed.append(f"sync_ledger_balances: {str(e)}")

        return Response({
            'success': True,
            'synced_sales': count,
            'failed_count': len(failed),
            'failed_details': failed[:20],
            'message': f'Successfully synchronized {count} existing sales into Accounts with Double-Entry Vouchers and Customer Receipts.'
        })


    @action(detail=False, methods=['get'], url_path='suppliers', permission_classes=[AllowAny])
    def suppliers(self, request):
        """
        Specialized endpoint returning Sundry Creditors, Bank, and Cash accounts for purchases.
        Strictly excludes Sundry Debtors (Customers).
        """
        user = getattr(request, 'user', None)
        company_id = getattr(user, 'CompanyId', 1) or 1
        only_creditors = (
            request.query_params.get('only_creditors') == 'true' or
            request.query_params.get('creditors_only') == 'true' or
            request.query_params.get('type') == 'creditor'
        )
        allowed_groups = [24, 25] if only_creditors else [16, 17, 24, 25]
        filter_q = Q(Group_id__in=allowed_groups) | Q(Group__GroupName__icontains='creditor')
        if not only_creditors:
            filter_q |= Q(Group__GroupName__icontains='cash') | Q(Group__GroupName__icontains='bank')

        supplier_ledgers = (
            Ledger.objects.filter(CompanyId=company_id)
            .filter(filter_q)
            .exclude(Q(Group_id=21) | Q(Group__GroupName__icontains='debtor') | Q(Group__GroupName__icontains='customer'))
            .select_related('Group')
            .order_by('LedgerName')
        )
        if only_creditors:
            supplier_ledgers = supplier_ledgers.exclude(
                Q(Group_id__in=[16, 17]) |
                Q(Group__GroupName__icontains='cash') |
                Q(Group__GroupName__icontains='bank') |
                Q(LedgerName__iexact='cash') |
                Q(LedgerName__icontains='bank') |
                Q(LedgerName__icontains='sbi')
            )
        data = []
        for l in supplier_ledgers:
            data.append({
                'LedgerId': l.LedgerId,
                'LedgerName': l.LedgerName,
                'Group': l.Group_id,
                'group_id': l.Group_id,
                'GroupName': l.Group.GroupName if l.Group else 'Sundry Creditors',
                'group_name': l.Group.GroupName if l.Group else 'Sundry Creditors',
                'GSTIN': getattr(l, 'GSTIN', '') or '',
                'StateId': getattr(l, 'StateId', None),
                'MobileNumber': getattr(l, 'MobileNumber', '') or '',
                'PhoneNumber': getattr(l, 'PhoneNumber', '') or '',
                'AddressLine1': getattr(l, 'AddressLine1', '') or '',
                'City': getattr(l, 'City', '') or '',
                'Pincode': getattr(l, 'Pincode', '') or '',
            })
        return Response(data)

    @action(detail=False, methods=['get'], url_path='customers', permission_classes=[AllowAny])
    def customers(self, request):
        """
        Specialized endpoint returning Sundry Debtors (Customers) for driver mobile app.
        Includes contact details, current outstanding balance, and assigned delivery RouteId.
        """
        user = getattr(request, 'user', None)
        company_id = getattr(user, 'CompanyId', 1) or 1

        # Self-healing: if any approved sales are missing vouchers, post them and sync balances
        unposted = (
            Sales.objects.filter(CompanyId=company_id, IsApproved=True)
            .exclude(Status='CANCELLED')
            .exclude(SalesId__in=Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Sales').values('ReferenceId'))
        )
        if unposted.exists():
            aff = set()
            for s in unposted[:50]:
                vch = post_sale_voucher(s, company_id, sync_balances=False)
                if vch:
                    for vl in vch.lines.all():
                        if vl.Ledger_id:
                            aff.add(vl.Ledger_id)
                if s.CustomerLedger_id:
                    aff.add(s.CustomerLedger_id)
            if aff:
                sync_ledger_balances(*aff)

        debtor_ledgers = (
            Ledger.objects.filter(CompanyId=company_id)
            .filter(Q(Group__GroupName__icontains='debtor') | Q(Group__GroupName__icontains='customer'))
            .select_related('Group', 'Route')
            .order_by('LedgerName')
        )
        route_id = request.query_params.get('route_id') or request.query_params.get('RouteId') or request.query_params.get('route')
        if route_id:
            debtor_ledgers = debtor_ledgers.filter(Route_id=route_id)

        adv_map = {
            row['CustomerLedger']: float(row['tot_adv'] or 0)
            for row in CustomerAdvance.objects.filter(
                CompanyId=company_id,
                Status__in=['ACTIVE', 'PARTIALLY_UTILIZED'],
                RemainingAmount__gt=0
            ).values('CustomerLedger').annotate(tot_adv=Sum('RemainingAmount'))
        }

        # Include live unapproved shift credit sales in customer outstanding
        pending_sales_map = {}
        for row in Sales.objects.filter(CompanyId=company_id, IsApproved=False).exclude(Status='CANCELLED').values('CustomerLedger').annotate(tot_due=Sum(F('GrandTotal') - F('PaidAmount'))):
            if row['CustomerLedger']:
                pending_sales_map[row['CustomerLedger']] = float(row['tot_due'] or 0)

        # Deduct live route collection receipts (status=PENDING) from customer outstanding
        pending_pmt_map = {}
        for row in Payment.objects.filter(PartyLedger__isnull=False, Status='PENDING').values('PartyLedger').annotate(tot_pmt=Sum('Amount')):
            if row['PartyLedger']:
                pending_pmt_map[row['PartyLedger']] = float(row['tot_pmt'] or 0)

        # Pre-fetch all customer-specific product prices in one query (avoid N+1)
        special_prices_map = {}
        for cp in CustomerProductPrice.objects.filter(CustomerLedger__in=debtor_ledgers).values('CustomerLedger_id', 'Product_id', 'SpecialPrice'):
            cid = cp['CustomerLedger_id']
            pid = cp['Product_id']
            sp_val = float(cp['SpecialPrice'] or 0)
            if cid and pid and sp_val > 0:
                special_prices_map.setdefault(cid, {})[str(pid)] = sp_val

        data = []
        for l in debtor_ledgers:
            adv_rem = adv_map.get(l.LedgerId, 0.0)
            cur_bal = float(l.CurrentBalance or 0)
            pend_sale = pending_sales_map.get(l.LedgerId, 0.0)
            pend_pmt = pending_pmt_map.get(l.LedgerId, 0.0)
            # Net position: CurrentBalance already includes approved Receipt vouchers (including CustomerAdvance),
            # so only adjust for live unapproved shift sales and pending receipts to avoid double-subtracting advances.
            effective_balance = cur_bal + pend_sale - pend_pmt

            data.append({
                'LedgerId': l.LedgerId,
                'LedgerName': l.LedgerName,
                'CustomerCode': getattr(l, 'CustomerCode', None),
                'GroupName': l.Group.GroupName if l.Group else 'Sundry Debtors',
                'RouteId': l.Route_id,
                'Route': l.Route_id,
                'RouteName': l.Route.RouteName if l.Route else None,
                'Phone': (getattr(l, 'MobileNumber', '') or getattr(l, 'PhoneNumber', '') or ''),
                'MobileNumber': getattr(l, 'MobileNumber', '') or '',
                'PhoneNumber': getattr(l, 'PhoneNumber', '') or '',
                'AddressLine1': getattr(l, 'AddressLine1', '') or '',
                'CurrentBalance': effective_balance,
                'AdvanceBalance': adv_rem,
                'BalanceType': 'DR' if effective_balance > 0 else ('CR' if effective_balance < 0 else ''),
                'special_prices': special_prices_map.get(l.LedgerId, {})
            })
        return Response(data)

    @action(detail=True, methods=['get'], url_path='advance-balance', permission_classes=[AllowAny])
    def advance_balance(self, request, pk=None):
        ledger = self.get_object()
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        from core.models import CustomerAdvance, AdvanceAdjustment
        from django.db.models import Sum

        active_advances = CustomerAdvance.objects.filter(
            CompanyId=company_id,
            CustomerLedger=ledger,
            Status__in=['ACTIVE', 'PARTIALLY_UTILIZED'],
            RemainingAmount__gt=0
        ).order_by('AdvanceDate', 'AdvanceId')

        avail = sum(Decimal(str(a.RemainingAmount or 0)) for a in active_advances)
        tot = CustomerAdvance.objects.filter(
            CompanyId=company_id,
            CustomerLedger=ledger
        ).exclude(Status='CANCELLED').aggregate(t=Sum('TotalAmount'))['t'] or Decimal('0.00')

        recent_adjustments = AdvanceAdjustment.objects.filter(
            CompanyId=company_id,
            CustomerLedger=ledger
        ).select_related('Sales', 'Advance').order_by('-AdjustmentDate', '-AdjustmentId')[:20]

        return Response({
            'customer_id': ledger.LedgerId,
            'customer_name': ledger.LedgerName,
            'available_advance': float(avail),
            'total_advance_recorded': float(tot),
            'active_advances': [
                {
                    'advance_id': a.AdvanceId,
                    'payment_id': a.Payment_id,
                    'advance_no': a.AdvanceNo,
                    'date': str(a.AdvanceDate),
                    'total_amount': float(a.TotalAmount),
                    'remaining_amount': float(a.RemainingAmount),
                    'status': a.Status,
                }
                for a in active_advances
            ],
            'recent_utilizations': [
                {
                    'adjustment_id': adj.AdjustmentId,
                    'sales_id': adj.Sales_id,
                    'sales_no': adj.Sales.SalesNo if adj.Sales else '-',
                    'amount': float(adj.AdjustmentAmount),
                    'date': str(adj.AdjustmentDate),
                    'advance_no': adj.Advance.AdvanceNo if adj.Advance else '-',
                }
                for adj in recent_adjustments
            ]
        })

    @action(detail=True, methods=['get'], url_path='statement', permission_classes=[AllowAny])
    def statement(self, request, pk=None):
        ensure_payment_columns()
        ledger = self.get_object()
        company_id = getattr(request.user, 'CompanyId', 1) or ledger.CompanyId or 1

        # Automatically post vouchers for any approved sales for this ledger that missed voucher posting
        unposted_sales = Sales.objects.filter(CustomerLedger=ledger, IsApproved=True).exclude(Status='CANCELLED')
        vch_with_lines = set(Voucher.objects.filter(ReferenceTable='Sales', lines__isnull=False).values_list('ReferenceId', flat=True).distinct())
        needs_sync = False
        for s in unposted_sales:
            if s.SalesId not in vch_with_lines:
                post_sale_voucher(s, s.CompanyId or company_id, sync_balances=False)
                needs_sync = True
        if needs_sync:
            sync_ledger_balances(ledger.LedgerId)

        vl_qs = VoucherLine.objects.filter(
            Ledger=ledger,
            Voucher__IsCancelled=False
        ).select_related('Voucher').prefetch_related('Voucher__lines__Ledger').order_by('Voucher__VoucherDate', 'VoucherLineId')

        # Prefetch related sales and purchases for rich Tally-style particulars and shared invoice references
        sales_ids = [v.ReferenceId for v in [vl.Voucher for vl in vl_qs] if v and str(v.ReferenceTable or '').lower() == 'sales' and v.ReferenceId]
        sales_map = {
            s.SalesId: s
            for s in Sales.objects.filter(
                Q(CustomerLedger=ledger) | Q(SalesId__in=sales_ids)
            )
            .select_related('CustomerLedger', 'RouteVehicleDriver__PaymentGroup__BankLedger')
            .prefetch_related('lines__Product__Category', 'lines__Unit')
        }
        purchases_map = {p.PurchaseId: p for p in Purchase.objects.filter(SupplierLedger=ledger).prefetch_related('lines__Product', 'lines__Unit')}

        # Pre-build mapping from bill reference (e.g. INV-87995, INV-80210) to exact Receipt Number (e.g. REC-007, REC-002)
        # matching what appears in the Receipts list (/receipts) where receipts are numbered sequentially REC-001, REC-002...
        bill_to_receipt_map = {}
        payment_vch_map = {}
        payments_map = {}
        try:
            all_receipt_pmts = list(
                Payment.objects
                .filter(route_expenses__isnull=True, Status='APPROVED')
                .exclude(PartyLedger_id=31)
                .exclude(PartyLedger__LedgerName__icontains='travelling')
                .order_by('PaymentId')
                .prefetch_related('lines__allocations', 'lines__Ledger')
            )
            for idx, pm in enumerate(all_receipt_pmts):
                clean_r_no = getattr(pm, 'PaymentNo', None) or (f"REC-{idx + 1:03d}" if getattr(pm, 'Status', '') == 'APPROVED' else getattr(pm, 'ReferenceNumber', None)) or f"REC-{idx + 1:03d}"
                payment_vch_map[pm.PaymentId] = clean_r_no
                payments_map[pm.PaymentId] = pm

                for p_line in pm.lines.all():
                    for alloc in p_line.allocations.all():
                        b_ref = str(alloc.BillReference or '').strip().upper()
                        if b_ref:
                            bill_to_receipt_map[b_ref] = clean_r_no
                            bill_to_receipt_map[b_ref.replace('INV-', '').replace('SALE-', '')] = clean_r_no
                if pm.Narration:
                    for m_ref in re.findall(r'(INV(?:-[A-Z0-9]+)*-\d+|INV-?\d+|SALE-?\d+)', pm.Narration, re.IGNORECASE):
                        m_up = m_ref.upper()
                        bill_to_receipt_map[m_up] = clean_r_no
                        bill_to_receipt_map[m_up.replace('INV-', '').replace('SALE-', '')] = clean_r_no

            for bwa in BillwiseAllocation.objects.filter(ReferenceTable__in=['Receipt', 'Payment']):
                b_ref = str(bwa.BillReference or '').strip().upper()
                if b_ref:
                    clean_r_no = payment_vch_map.get(bwa.ReferenceId) or f"REC-{bwa.ReferenceId:03d}"
                    bill_to_receipt_map[b_ref] = clean_r_no
                    bill_to_receipt_map[b_ref.replace('INV-', '').replace('SALE-', '')] = clean_r_no
        except Exception:
            pass

        def get_receipt_no_for_sale(sale, fallback_ref):
            clean_s_ref = str(fallback_ref or '').strip().upper()
            inv_no = str(sale.InvoiceNo or '').strip().upper() if sale else ''
            sales_no = str(sale.SalesNo or '').strip().upper() if sale else ''
            stripped_ref = re.sub(r'^(?:REC-VCH-|REC-|VCH-)', '', clean_s_ref)

            for key in [
                clean_s_ref,
                stripped_ref,
                inv_no,
                clean_s_ref.replace('INV-', '').replace('SALE-', ''),
                stripped_ref.replace('INV-', '').replace('SALE-', ''),
                inv_no.replace('INV-', '').replace('SALE-', ''),
                sales_no,
            ]:
                if key and key in bill_to_receipt_map:
                    return bill_to_receipt_map[key]

            clean_digits = re.sub(r'\D', '', clean_s_ref)
            if clean_digits and clean_digits in bill_to_receipt_map:
                return bill_to_receipt_map[clean_digits]

            if re.match(r'^REC-\d+$', clean_s_ref):
                return clean_s_ref

            if clean_digits:
                return f"REC-{clean_digits}"
            return f"REC-{stripped_ref or clean_s_ref}"

        entries = []
        for vl in vl_qs:
            v = vl.Voucher
            ref_no = v.VoucherNo
            vtype = v.VoucherType
            particulars = vl.Narration or v.Narration or v.VoucherType
            item_name = ''
            full_qty = None
            empty_qty = None

            if v.ReferenceTable == 'Sales' and v.ReferenceId in sales_map:
                s = sales_map[v.ReferenceId]
                clean_ref = s.InvoiceNo or s.SalesNo or ref_no
                ref_no = clean_ref

                if vl.DebitAmount > 0:
                    vtype = 'Sales'
                    particulars = 'To SALE'
                    s_lines = list(s.lines.all())
                    def _get_line_disp(line):
                        if line.Product:
                            return line.Product.AppProductName or line.Product.ProductName or (line.ProductName or 'Item')
                        p_name = line.ProductName or 'Item'
                        return p_name.replace('LPG ', '').replace(' GAS CYLINDER', '').replace(' CYLINDER', '').strip()

                    def _is_cyl(line):
                        prod = line.Product
                        cat_n = ''
                        if prod and getattr(prod, 'Category', None):
                            cat_n = (getattr(prod.Category, 'CategoryName', '') or '').upper()
                            if getattr(prod.Category, 'ParentCategory', None):
                                cat_n += f" {getattr(prod.Category, 'ParentCategory', '')}".upper()
                        pn = ((getattr(prod, 'ProductName', '') if prod else '') or line.ProductName or '').upper()
                        if 'CYLINDER' in cat_n or 'CYLINDER' in pn:
                            return True
                        if any(k in pn for k in ['04KG', '12KG', '17KG', '19KG', '47.5KG', '5KG', '14.2KG']):
                            return True
                        if 'LPG' in pn and ('KG' in pn or 'GAS' in pn):
                            return True
                        return False

                    if s_lines:
                        # Separate cylinder lines from non-cylinder lines so totals never mix
                        tot_lines_amount = sum(Decimal(str(l.Total or 0)) for l in s_lines)
                        for idx, l in enumerate(s_lines):
                            is_cylinder = _is_cyl(l)
                            l_disp = _get_line_disp(l)
                            if is_cylinder:
                                l_full = int(l.Quantity) if l.Quantity == int(l.Quantity) else float(l.Quantity)
                                l_empty = int(l.EmptyQuantity) if l.EmptyQuantity == int(l.EmptyQuantity) else float(l.EmptyQuantity)
                            else:
                                l_full = None
                                l_empty = None

                            if len(s_lines) == 1:
                                l_debit = float(vl.DebitAmount or 0)
                            elif tot_lines_amount > 0 and idx == len(s_lines) - 1:
                                already_allocated = sum(round(float(s_lines[i].Total or 0) / float(tot_lines_amount) * float(vl.DebitAmount), 2) for i in range(len(s_lines) - 1))
                                l_debit = round(float(vl.DebitAmount) - already_allocated, 2)
                            elif tot_lines_amount > 0:
                                l_debit = round(float(l.Total or 0) / float(tot_lines_amount) * float(vl.DebitAmount), 2)
                            else:
                                l_debit = round(float(vl.DebitAmount) / len(s_lines), 2)

                            entries.append({
                                'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                                'ref': ref_no,
                                'vch_no': ref_no,
                                'voucher_type': 'Sales',
                                'particulars': particulars,
                                'item_name': l_disp,
                                'full_qty': l_full if (l_full is not None and l_full > 0) else None,
                                'empty_qty': l_empty if (l_empty is not None and l_empty > 0) else None,
                                'qty': int(l.Quantity) if l.Quantity == int(l.Quantity) else float(l.Quantity),
                                'is_cylinder': is_cylinder,
                                'debit': l_debit,
                                'credit': 0.0,
                                'sales_id': s.SalesId,
                            })
                    else:
                        entries.append({
                            'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                            'ref': ref_no,
                            'vch_no': ref_no,
                            'voucher_type': 'Sales',
                            'particulars': particulars,
                            'item_name': '',
                            'full_qty': None,
                            'empty_qty': None,
                            'is_cylinder': False,
                            'debit': float(vl.DebitAmount or 0),
                            'credit': 0.0,
                            'sales_id': s.SalesId,
                        })
                elif vl.CreditAmount > 0:
                    # Credits on a Sales voucher for non-customer accounts (Sales, CGST Output, SGST Output, etc.)
                    # are revenue/tax postings, NOT customer receipts.
                    if s.CustomerLedger_id != ledger.LedgerId:
                        cust_label = s.CustomerLedger.LedgerName if s.CustomerLedger else 'Walk-in Customer'
                        entries.append({
                            'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                            'ref': clean_ref,
                            'vch_no': clean_ref,
                            'voucher_type': 'Sales',
                            'particulars': f"By {cust_label}",
                            'item_name': '',
                            'full_qty': None,
                            'empty_qty': None,
                            'debit': 0.0,
                            'credit': float(vl.CreditAmount or 0),
                        })
                    else:
                        vtype = 'Receipt'
                        # Handle split receipts: if an older voucher had a single combined split line, expand to 2 lines
                        if (s.PaymentMethod or '').upper() == 'SPLIT':
                            c_m = re.search(r'Cash[:\s\-\=]+[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '', re.IGNORECASE)
                            u_m = re.search(r'(?:UPI|Bank|Online)[:\s\-\=]+[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '', re.IGNORECASE)
                            c_split = Decimal(c_m.group(1).replace(',', '')) if c_m else Decimal('0.00')
                            u_split = Decimal(u_m.group(1).replace(',', '')) if u_m else Decimal('0.00')
                            paid_amt = Decimal(str(vl.CreditAmount))
                            if c_split <= Decimal('0.00') and u_split <= Decimal('0.00'):
                                c_split = (paid_amt / Decimal('2.00')).quantize(Decimal('0.01'))
                                u_split = paid_amt - c_split
                            elif c_split > Decimal('0.00') and u_split <= Decimal('0.00') and paid_amt > c_split:
                                u_split = paid_amt - c_split
                            elif u_split > Decimal('0.00') and c_split <= Decimal('0.00') and paid_amt > u_split:
                                c_split = paid_amt - u_split
                            if (c_split + u_split) != paid_amt and (c_split > 0 or u_split > 0):
                                if c_split > 0:
                                    c_split = min(c_split, paid_amt)
                                    u_split = max(Decimal('0.00'), paid_amt - c_split)
                                else:
                                    u_split = min(u_split, paid_amt)
                                    c_split = max(Decimal('0.00'), paid_amt - u_split)

                            bank_label = 'SBI' if ('sbi' in (s.Notes or '').lower()) else ('PAYTM' if 'paytm' in (s.Notes or '').lower() else 'Bank / UPI')
                            if s.RouteVehicleDriver and s.RouteVehicleDriver.PaymentGroup and s.RouteVehicleDriver.PaymentGroup.BankLedger:
                                bank_label = s.RouteVehicleDriver.PaymentGroup.BankLedger.LedgerName

                            rcpt_no = get_receipt_no_for_sale(s, clean_ref)
                            pay_match = Payment.objects.filter(Q(Narration__icontains=s.InvoiceNo) | Q(Narration__icontains=s.SalesNo)).first()
                            if pay_match and pay_match.PaymentNo:
                                rcpt_no = pay_match.PaymentNo

                            if c_split > 0:
                                entries.append({
                                    'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                                    'ref': rcpt_no,
                                    'vch_no': rcpt_no,
                                    'voucher_type': 'Receipt',
                                    'particulars': "By Cash",
                                    'item_name': '',
                                    'full_qty': None,
                                    'empty_qty': None,
                                    'debit': 0.0,
                                    'credit': float(c_split),
                                    'sales_id': s.SalesId,
                                    'payment_id': pay_match.PaymentId if pay_match else None,
                                })
                            if u_split > 0:
                                entries.append({
                                    'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                                    'ref': rcpt_no,
                                    'vch_no': rcpt_no,
                                    'voucher_type': 'Receipt',
                                    'particulars': f"By {bank_label}",
                                    'item_name': '',
                                    'full_qty': None,
                                    'empty_qty': None,
                                    'debit': 0.0,
                                    'credit': float(u_split),
                                    'sales_id': s.SalesId,
                                    'payment_id': pay_match.PaymentId if pay_match else None,
                                })
                        else:
                            pm_str = (s.PaymentMethod or 'CASH').upper()
                            if 'CASH' in pm_str:
                                part_narr = "By Cash"
                            elif 'PAYTM' in pm_str or 'SBI' in pm_str:
                                part_narr = f"By {s.PaymentMethod}"
                            else:
                                part_narr = "By Bank / UPI" if ('UPI' in pm_str or 'BANK' in pm_str) else f"By {s.PaymentMethod}"

                            rcpt_no = get_receipt_no_for_sale(s, clean_ref)
                            pay_match = Payment.objects.filter(Q(Narration__icontains=s.InvoiceNo) | Q(Narration__icontains=s.SalesNo)).first()
                            if pay_match and pay_match.PaymentNo:
                                rcpt_no = pay_match.PaymentNo

                            entries.append({
                                'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                                'ref': rcpt_no,
                                'vch_no': rcpt_no,
                                'voucher_type': 'Receipt',
                                'particulars': part_narr,
                                'item_name': '',
                                'full_qty': None,
                                'empty_qty': None,
                                'debit': 0.0,
                                'credit': float(vl.CreditAmount or 0),
                                'sales_id': s.SalesId,
                                'payment_id': pay_match.PaymentId if pay_match else None,
                            })

            elif v.ReferenceTable == 'Purchase' and v.ReferenceId in purchases_map:
                p = purchases_map[v.ReferenceId]
                clean_ref = p.InvoiceNo or p.PurchaseNo or ref_no
                ref_no = clean_ref
                p_lines = list(p.lines.all())
                p_item_name = ''
                p_full_qty = None
                if len(p_lines) == 1:
                    l0 = p_lines[0]
                    p_item_name = l0.Product.ProductName if l0.Product else (l0.ProductName or 'Item')
                    p_full_qty = int(l0.Quantity) if l0.Quantity == int(l0.Quantity) else float(l0.Quantity)
                elif len(p_lines) > 1:
                    p_item_name = ", ".join(l.Product.ProductName if l.Product else (l.ProductName or 'Item') for l in p_lines)
                    p_full_qty = sum(int(l.Quantity) if l.Quantity == int(l.Quantity) else float(l.Quantity) for l in p_lines)

                if vl.CreditAmount > 0:
                    entries.append({
                        'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                        'ref': clean_ref,
                        'vch_no': clean_ref,
                        'voucher_type': 'Purchase',
                        'particulars': 'By PURCHASE',
                        'item_name': p_item_name,
                        'full_qty': p_full_qty if p_full_qty else None,
                        'empty_qty': None,
                        'debit': 0.0,
                        'credit': float(vl.CreditAmount or 0),
                    })
                else:
                    entries.append({
                        'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                        'ref': clean_ref,
                        'vch_no': clean_ref,
                        'voucher_type': 'Payment',
                        'particulars': vl.Narration or f"Payment for #{clean_ref}",
                        'item_name': '',
                        'full_qty': None,
                        'empty_qty': None,
                        'debit': float(vl.DebitAmount or 0),
                        'credit': 0.0,
                    })

            else:
                counter_lines = [l for l in v.lines.all() if l.Ledger_id != ledger.LedgerId]
                debit_lines = [l for l in counter_lines if (l.DebitAmount or 0) > 0]
                clean_vno = str(v.VoucherNo).replace('SALE-', '').replace('VCH-', '')

                if vl.CreditAmount > 0 and (v.VoucherType or '').upper() != 'SALES' and str(v.ReferenceTable or '').lower() != 'sales':
                    vtype_disp = 'Receipt'
                    pay_obj = payments_map.get(v.ReferenceId) if v.ReferenceTable == 'Payment' else None
                    if not pay_obj and v.ReferenceTable == 'Payment':
                        pay_obj = Payment.objects.filter(pk=v.ReferenceId).prefetch_related('lines__Ledger').first()

                    # Determine clean sequential receipt number (e.g. REC-008)
                    rcpt_no = None
                    if pay_obj:
                        rcpt_no = pay_obj.PaymentNo or (f"REC-{pay_obj.PaymentId:03d}" if pay_obj.Status == 'APPROVED' else pay_obj.ReferenceNumber)
                    if not rcpt_no and v.ReferenceTable == 'Payment' and v.ReferenceId in payment_vch_map:
                        rcpt_no = payment_vch_map[v.ReferenceId]
                    if not rcpt_no:
                        if str(v.VoucherNo).startswith('REC-') and not 'INV-' in str(v.VoucherNo):
                            rcpt_no = str(v.VoucherNo)
                        else:
                            rcpt_no = get_receipt_no_for_sale(None, v.VoucherNo)

                    clean_vno = rcpt_no or clean_vno

                    resolved_pmt_id = pay_obj.PaymentId if pay_obj else (v.ReferenceId if v.ReferenceTable in ('Payment', 'Receipt') else None)

                    # Check if this receipt is a SPLIT payment
                    # Case A: Voucher lines has multiple debit legs (e.g. Dr Cash, Dr SBI, Cr Customer)
                    if len(debit_lines) > 1:
                        for dl in debit_lines:
                            acc_name = dl.Ledger.LedgerName if dl.Ledger else 'Bank'
                            part = 'By Cash' if 'cash' in acc_name.lower() else f"By {acc_name}"
                            entries.append({
                                'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                                'ref': clean_vno,
                                'vch_no': clean_vno,
                                'voucher_type': 'Receipt',
                                'particulars': part,
                                'item_name': '',
                                'full_qty': None,
                                'empty_qty': None,
                                'debit': 0.0,
                                'credit': float(dl.DebitAmount or 0),
                                'payment_id': resolved_pmt_id,
                            })
                    # Case B: Payment object has multiple PaymentLine records (Cash + Bank)
                    elif pay_obj and pay_obj.lines.count() > 1:
                        for pl in pay_obj.lines.all():
                            acc_name = pl.Ledger.LedgerName if pl.Ledger else ('Cash' if (pl.PaymentMode or '').upper() == 'CASH' else 'Bank')
                            part = 'By Cash' if 'cash' in acc_name.lower() else f"By {acc_name}"
                            entries.append({
                                'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                                'ref': clean_vno,
                                'vch_no': clean_vno,
                                'voucher_type': 'Receipt',
                                'particulars': part,
                                'item_name': '',
                                'full_qty': None,
                                'empty_qty': None,
                                'debit': 0.0,
                                'credit': float(pl.Amount or 0),
                                'payment_id': resolved_pmt_id,
                            })
                    # Case C: Single payment leg
                    else:
                        counter_line = debit_lines[0] if debit_lines else (counter_lines[0] if counter_lines else None)
                        counter_name = counter_line.Ledger.LedgerName if counter_line and counter_line.Ledger else ''
                        if not counter_name and pay_obj and pay_obj.lines.exists():
                            pl0 = pay_obj.lines.first()
                            counter_name = pl0.Ledger.LedgerName if pl0.Ledger else pl0.PaymentMode

                        if 'cash' in counter_name.lower():
                            part = 'By Cash'
                        elif counter_name:
                            part = f"By {counter_name}"
                        else:
                            part = 'By Bank / UPI'

                        entries.append({
                            'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                            'ref': clean_vno,
                            'vch_no': clean_vno,
                            'voucher_type': 'Receipt',
                            'particulars': part,
                            'item_name': '',
                            'full_qty': None,
                            'empty_qty': None,
                            'debit': 0.0,
                            'credit': float(vl.CreditAmount or 0),
                            'payment_id': resolved_pmt_id,
                        })
                elif vl.DebitAmount > 0 and v.VoucherType == 'SALES':
                    vtype_disp = 'Sales'
                    part = 'To SALE'
                    entries.append({
                        'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                        'ref': v.VoucherNo,
                        'vch_no': v.VoucherNo,
                        'voucher_type': vtype_disp,
                        'particulars': part,
                        'item_name': '',
                        'full_qty': None,
                        'empty_qty': None,
                        'debit': float(vl.DebitAmount or 0),
                        'credit': 0.0,
                    })
                else:
                    counter_line = counter_lines[0] if counter_lines else None
                    counter_name = counter_line.Ledger.LedgerName if counter_line and counter_line.Ledger else ''
                    vtype_disp = v.VoucherType.title() if v.VoucherType else 'Journal'
                    part = vl.Narration or v.Narration or counter_name or v.VoucherType
                    entries.append({
                        'date': v.VoucherDate.strftime('%Y-%m-%d') if v.VoucherDate else '',
                        'ref': v.VoucherNo,
                        'vch_no': v.VoucherNo,
                        'voucher_type': vtype_disp,
                        'particulars': part,
                        'item_name': '',
                        'full_qty': None,
                        'empty_qty': None,
                        'debit': float(vl.DebitAmount or 0),
                        'credit': float(vl.CreditAmount or 0),
                    })

        if not entries:
            purchases = Purchase.objects.filter(SupplierLedger=ledger).prefetch_related('lines__Product', 'lines__Unit').order_by('PurchaseDate', 'PurchaseId')
            for p in purchases:
                clean_ref = p.InvoiceNo or p.PurchaseNo or f"PUR-{p.PurchaseId}"
                p_lines = list(p.lines.all())
                p_item = ''
                p_qty = None
                if len(p_lines) == 1:
                    l0 = p_lines[0]
                    p_item = l0.Product.ProductName if l0.Product else (l0.ProductName or 'Item')
                    p_qty = int(l0.Quantity) if l0.Quantity == int(l0.Quantity) else float(l0.Quantity)
                elif len(p_lines) > 1:
                    p_item = ", ".join(l.Product.ProductName if l.Product else (l.ProductName or 'Item') for l in p_lines)
                    p_qty = sum(int(l.Quantity) if l.Quantity == int(l.Quantity) else float(l.Quantity) for l in p_lines)

                entries.append({
                    'date': p.PurchaseDate.strftime('%Y-%m-%d') if p.PurchaseDate else '',
                    'ref': clean_ref,
                    'vch_no': clean_ref,
                    'voucher_type': 'Purchase',
                    'particulars': 'By PURCHASE',
                    'item_name': p_item,
                    'full_qty': p_qty if p_qty else None,
                    'empty_qty': None,
                    'debit': 0.0,
                    'credit': float(p.GrandTotal or 0),
                })
            sales = Sales.objects.filter(CustomerLedger=ledger, IsApproved=True).exclude(Status='CANCELLED').prefetch_related('lines__Product', 'lines__Unit').order_by('SalesDate', 'SalesId')
            for s in sales:
                clean_ref = s.InvoiceNo or s.SalesNo or f"INV-{s.SalesId}"
                s_lines = list(s.lines.all())
                s_item = ''
                s_full = None
                s_empty = None
                def _get_line_disp2(line):
                    if line.Product:
                        return line.Product.AppProductName or line.Product.ProductName or (line.ProductName or 'Item')
                    p_name = line.ProductName or 'Item'
                    return p_name.replace('LPG ', '').replace(' GAS CYLINDER', '').replace(' CYLINDER', '').strip()

                if len(s_lines) == 1:
                    l0 = s_lines[0]
                    s_item = _get_line_disp2(l0)
                    s_full = int(l0.Quantity) if l0.Quantity == int(l0.Quantity) else float(l0.Quantity)
                    s_empty = int(l0.EmptyQuantity) if l0.EmptyQuantity == int(l0.EmptyQuantity) else float(l0.EmptyQuantity)
                elif len(s_lines) > 1:
                    s_item = ", ".join(_get_line_disp2(l) for l in s_lines)
                    s_full = sum(int(l.Quantity) if l.Quantity == int(l.Quantity) else float(l.Quantity) for l in s_lines)
                    s_empty = sum(int(l.EmptyQuantity) if l.EmptyQuantity == int(l.EmptyQuantity) else float(l.EmptyQuantity) for l in s_lines)

                entries.append({
                    'date': s.SalesDate.strftime('%Y-%m-%d') if s.SalesDate else '',
                    'ref': clean_ref,
                    'vch_no': clean_ref,
                    'voucher_type': 'Sales',
                    'particulars': 'To SALE',
                    'item_name': s_item,
                    'full_qty': s_full if s_full else None,
                    'empty_qty': s_empty if s_empty else None,
                    'debit': float(s.GrandTotal or 0),
                    'credit': 0.0,
                })
                if s.PaidAmount and s.PaidAmount > 0:
                    pm_str = (s.PaymentMethod or 'CASH').upper()
                    if pm_str == 'SPLIT':
                        c_m = re.search(r'Cash:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '', re.IGNORECASE)
                        u_m = re.search(r'(?:UPI|Bank|Online):\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '', re.IGNORECASE)
                        c_split = Decimal(c_m.group(1).replace(',', '')) if c_m else Decimal('0.00')
                        u_split = Decimal(u_m.group(1).replace(',', '')) if u_m else Decimal('0.00')
                        paid_amt = Decimal(str(s.PaidAmount))
                        if c_split <= Decimal('0.00') and u_split <= Decimal('0.00'):
                            c_split = paid_amt
                        elif c_split > Decimal('0.00') and u_split <= Decimal('0.00') and paid_amt > c_split:
                            u_split = paid_amt - c_split
                        elif u_split > Decimal('0.00') and c_split <= Decimal('0.00') and paid_amt > u_split:
                            c_split = paid_amt - u_split
                        if (c_split + u_split) != paid_amt and (c_split > 0 or u_split > 0):
                            if c_split > 0:
                                u_split = max(Decimal('0.00'), paid_amt - c_split)
                            else:
                                c_split = max(Decimal('0.00'), paid_amt - u_split)

                        bank_label = 'PAYTM SBI' if ('paytm' in (s.Notes or '').lower() or 'sbi' in (s.Notes or '').lower()) else 'Bank / UPI'
                        rcpt_no = get_receipt_no_for_sale(s, clean_ref)
                        if c_split > 0:
                            entries.append({
                                'date': s.SalesDate.strftime('%Y-%m-%d') if s.SalesDate else '',
                                'ref': rcpt_no,
                                'vch_no': rcpt_no,
                                'voucher_type': 'Receipt',
                                'particulars': "By Cash",
                                'item_name': '',
                                'full_qty': None,
                                'empty_qty': None,
                                'debit': 0.0,
                                'credit': float(c_split),
                            })
                        if u_split > 0:
                            entries.append({
                                'date': s.SalesDate.strftime('%Y-%m-%d') if s.SalesDate else '',
                                'ref': rcpt_no,
                                'vch_no': rcpt_no,
                                'voucher_type': 'Receipt',
                                'particulars': f"By {bank_label}",
                                'item_name': '',
                                'full_qty': None,
                                'empty_qty': None,
                                'debit': 0.0,
                                'credit': float(u_split),
                            })
                    else:
                        if 'CASH' in pm_str:
                            part_narr = "By Cash"
                        elif 'PAYTM' in pm_str or 'SBI' in pm_str:
                            part_narr = f"By {s.PaymentMethod}"
                        else:
                            part_narr = "By Bank / UPI" if ('UPI' in pm_str or 'BANK' in pm_str) else f"By {s.PaymentMethod}"

                        rcpt_no = get_receipt_no_for_sale(s, clean_ref)
                        entries.append({
                            'date': s.SalesDate.strftime('%Y-%m-%d') if s.SalesDate else '',
                            'ref': rcpt_no,
                            'vch_no': rcpt_no,
                            'voucher_type': 'Receipt',
                            'particulars': part_narr,
                            'item_name': '',
                            'full_qty': None,
                            'empty_qty': None,
                            'debit': 0.0,
                            'credit': float(s.PaidAmount),
                        })
            try:
                payments = Payment.objects.filter(PartyLedger=ledger, Status='APPROVED').order_by('CreatedAt', 'PaymentId')
                for pm in payments:
                    vch = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=pm.PaymentId, IsCancelled=False).first()
                    is_rcpt = (vch and vch.VoucherType == 'RECEIPT') or pm.lines.filter(PaymentMode__icontains='receipt').exists()
                    clean_no = payment_vch_map.get(pm.PaymentId) or pm.PaymentNo or f"REC-{pm.PaymentId:03d}"
                    entries.append({
                        'date': pm.CreatedAt.strftime('%Y-%m-%d') if pm.CreatedAt else '',
                        'ref': vch.VoucherNo if vch else (pm.PaymentNo or f"REC-{pm.PaymentId}"),
                        'vch_no': clean_no,
                        'voucher_type': 'Receipt' if is_rcpt else 'Payment',
                        'particulars': pm.Narration or ('By Cash' if is_rcpt else 'Payment'),
                        'item_name': '',
                        'full_qty': None,
                        'empty_qty': None,
                        'debit': 0.0 if is_rcpt else float(pm.Amount or 0),
                        'credit': float(pm.Amount or 0) if is_rcpt else 0.0,
                    })
            except Exception:
                pass

        entries.sort(key=lambda x: x.get('date') or '')
        ledger.refresh_from_db()

        return Response({
            'ledger': {
                'LedgerId': ledger.LedgerId,
                'LedgerName': ledger.LedgerName,
                'group_name': ledger.Group.GroupName if ledger.Group else '',
                'group_nature': ledger.Group.Nature if ledger.Group else '',
                'OpeningBalance': float(ledger.OpeningBalance or 0),
                'OpeningBalanceType': ledger.OpeningBalanceType or 'DR',
                'DebitBalance': float(ledger.DebitBalance or 0),
                'CreditBalance': float(ledger.CreditBalance or 0),
                'CurrentBalance': float(ledger.CurrentBalance or 0),
                'GSTIN': ledger.GSTIN or '',
                'PhoneNumber': ledger.PhoneNumber or ledger.MobileNumber or '',
                'Address': f"{ledger.AddressLine1 or ''} {ledger.City or ''}".strip(),
            },
            'entries': entries
        })

    @action(detail=True, methods=['get', 'post'], url_path='statement-pdf', permission_classes=[AllowAny])
    def statement_pdf(self, request, pk=None):
        """
        Generates and streams an official, audit-compliant Statement of Account PDF for any ledger.
        """
        ledger = self.get_object()
        company_id = getattr(request.user, 'CompanyId', 1) or ledger.CompanyId or 1
        from_date = request.query_params.get('from_date') or (request.data.get('from_date') if request.method == 'POST' else None) or None
        to_date = request.query_params.get('to_date') or (request.data.get('to_date') if request.method == 'POST' else None) or None
        summary_stats = request.data.get('summary_stats') if request.method == 'POST' else None
        entries_data = request.data.get('entries') if request.method == 'POST' else None

        if not entries_data:
            stmt_resp = self.statement(request, pk=pk)
            entries_data = stmt_resp.data.get('entries', [])
            if from_date:
                entries_data = [e for e in entries_data if (e.get('date') or '') >= from_date]
            if to_date:
                entries_data = [e for e in entries_data if (e.get('date') or '') <= to_date]

        try:
            from core.invoice_generator import generate_ledger_statement_pdf
            pdf_bytes = generate_ledger_statement_pdf(
                ledger, entries_data, company_id=company_id, from_date=from_date, to_date=to_date, summary_stats=summary_stats
            )
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            clean_name = "".join(c for c in ledger.LedgerName if c.isalnum() or c in (' ', '_', '-')).strip().replace(' ', '_')
            filename = f"Statement_{clean_name}_{date.today().strftime('%Y%m%d')}.pdf"
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
        except Exception as e:
            return Response({'detail': f'Error generating statement PDF: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get', 'post'], url_path='ledger-report-pdf', permission_classes=[AllowAny])
    def ledger_report_pdf(self, request):
        """
        Generates and streams an official Chart of Accounts / Ledger Analysis Summary PDF report.
        """
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        group_filter = request.query_params.get('group', 'ALL') or (request.data.get('group_filter') if request.method == 'POST' else 'ALL') or 'ALL'
        route_filter = request.query_params.get('route', 'ALL') or (request.data.get('route_filter') if request.method == 'POST' else 'ALL') or 'ALL'
        group_name = (request.data.get('group_name') if request.method == 'POST' else None) or request.query_params.get('group_name', '')
        route_name = (request.data.get('route_name') if request.method == 'POST' else None) or request.query_params.get('route_name', '')
        summary_stats = request.data.get('summary_stats') if request.method == 'POST' else None
        ledgers_data = request.data.get('ledgers') if request.method == 'POST' else None

        if not ledgers_data:
            qs = self.get_queryset()
            if group_filter and group_filter != 'ALL':
                qs = qs.filter(Group_id=group_filter)
            if route_filter and route_filter != 'ALL':
                qs = qs.filter(Route_id=route_filter)
            serializer = self.get_serializer(qs, many=True)
            ledgers_data = serializer.data

        try:
            from core.invoice_generator import generate_ledger_report_pdf
            pdf_bytes = generate_ledger_report_pdf(
                ledgers_data,
                company_id=company_id,
                group_filter=group_filter,
                route_filter=route_filter,
                group_name=group_name or '',
                route_name=route_name or '',
                summary_stats=summary_stats
            )
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            clean_name = f"{group_name}_{route_name}".strip('_') if (group_name or route_name) else "Ledger_Analysis"
            clean_name = re.sub(r'[^a-zA-Z0-9_-]', '_', clean_name)
            filename = f"{clean_name}_Report_{date.today().strftime('%Y%m%d')}.pdf"
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
        except Exception as e:
            import traceback
            traceback.print_exc()
            return Response({'detail': f'Error generating ledger report PDF: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        if response.status_code == status.HTTP_201_CREATED:
            bills = request.data.get('bills') or request.data.get('ledger_lines', [])
            ledger_id = response.data.get('LedgerId')
            company_id = getattr(request.user, 'CompanyId', 0)
            for b in bills:
                b_no = str(b.get('BillNo') or '').strip()
                try:
                    amt = Decimal(str(b.get('Amount') or 0))
                except Exception:
                    amt = Decimal('0.00')
                if b_no and amt > 0:
                    b_date = safe_parse_date(b.get('BillDate')) or date.today()
                    d_date = safe_parse_date(b.get('DueDate'))
                    LedgerLine.objects.create(
                        Ledger_id=ledger_id,
                        BillNo=b_no,
                        BillDate=b_date,
                        DueDate=d_date,
                        Amount=amt,
                        Narration=str(b.get('Narration') or '').strip(),
                        CompanyId=company_id
                    )
        return response

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        response = super().update(request, *args, **kwargs)
        if response.status_code == status.HTTP_200_OK:
            bills = request.data.get('bills')
            if bills is not None:
                ledger_id = response.data.get('LedgerId')
                company_id = getattr(request.user, 'CompanyId', 0)
                LedgerLine.objects.filter(Ledger_id=ledger_id).delete()
                for b in bills:
                    b_no = str(b.get('BillNo') or '').strip()
                    try:
                        amt = Decimal(str(b.get('Amount') or 0))
                    except Exception:
                        amt = Decimal('0.00')
                    if b_no and amt > 0:
                        b_date = safe_parse_date(b.get('BillDate')) or date.today()
                        d_date = safe_parse_date(b.get('DueDate'))
                        LedgerLine.objects.create(
                            Ledger_id=ledger_id,
                            BillNo=b_no,
                            BillDate=b_date,
                            DueDate=d_date,
                            Amount=amt,
                            Narration=str(b.get('Narration') or '').strip(),
                            CompanyId=company_id
                        )
        return response

    def perform_create(self, serializer):
        op_bal = serializer.validated_data.get('OpeningBalance') or 0
        op_type = serializer.validated_data.get('OpeningBalanceType') or 'DR'

        dr_bal = serializer.validated_data.get('DebitBalance')
        cr_bal = serializer.validated_data.get('CreditBalance')
        curr_bal = serializer.validated_data.get('CurrentBalance')

        if dr_bal is None:
            dr_bal = op_bal if op_type == 'DR' else 0
        if cr_bal is None:
            cr_bal = op_bal if op_type == 'CR' else 0
        if curr_bal is None:
            curr_bal = op_bal if op_type == 'DR' else -op_bal

        instance = serializer.save(
            CompanyId=self.request.user.CompanyId,
            CurrentBalance=curr_bal,
            DebitBalance=dr_bal,
            CreditBalance=cr_bal,
            IsSystem=False
        )
        sync_ledger_balances(instance.LedgerId)

    def perform_update(self, serializer):
        instance = serializer.instance
        dr_bal = serializer.validated_data.get('DebitBalance', instance.DebitBalance)
        cr_bal = serializer.validated_data.get('CreditBalance', instance.CreditBalance)
        curr_bal = serializer.validated_data.get('CurrentBalance', instance.CurrentBalance)

        serializer.save(
            CurrentBalance=curr_bal,
            DebitBalance=dr_bal,
            CreditBalance=cr_bal,
        )
        sync_ledger_balances(instance.LedgerId)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        force = request.query_params.get('force') == 'true' or (isinstance(request.data, dict) and request.data.get('force') is True)
        serializer = self.get_serializer(instance)
        block_reason = serializer.get_delete_block_reason(instance)
        if block_reason and not force:
            return Response({"detail": block_reason}, status=status.HTTP_400_BAD_REQUEST)

        if force:
            with transaction.atomic():
                # 1. Cascade Sales
                sales = Sales.objects.filter(CustomerLedger_id=instance.LedgerId)
                for s in sales:
                    BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=s.SalesId).delete()
                    for v in Voucher.objects.filter(ReferenceTable='Sales', ReferenceId=s.SalesId):
                        v.lines.all().delete()
                        v.delete()
                    StockMovement.objects.filter(TransactionNo__in=[s.SalesNo, s.InvoiceNo]).delete()
                    s.lines.all().delete()
                    s.delete()

                # 2. Cascade Purchases
                purchases = Purchase.objects.filter(SupplierLedger_id=instance.LedgerId)
                for p in purchases:
                    BillwiseAllocation.objects.filter(ReferenceTable='Purchase', ReferenceId=p.PurchaseId).delete()
                    for v in Voucher.objects.filter(ReferenceTable='Purchase', ReferenceId=p.PurchaseId):
                        v.lines.all().delete()
                        v.delete()
                    p.lines.all().delete()
                    p.delete()

                # 3. Clean up any remaining voucher lines / vouchers
                vl_vouchers = list(VoucherLine.objects.filter(Ledger=instance).values_list('Voucher_id', flat=True))
                VoucherLine.objects.filter(Ledger=instance).delete()
                for vid in vl_vouchers:
                    v = Voucher.objects.filter(VoucherId=vid).first()
                    if v and not v.lines.exists():
                        v.delete()

                # 4. Clean up ledger lines and instance
                instance.ledger_lines.all().delete()
                instance.delete()

                # 5. Recalculate all ledger balances
                sync_ledger_balances()
            return Response(status=status.HTTP_204_NO_CONTENT)

        return super().destroy(request, *args, **kwargs)

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        """
        Bulk import complete ledger records with optional opening bills from a single Excel/CSV payload.
        Payload: { "ledgers": [ { "LedgerName": "...", "GroupName": "...", "OpeningBalance": 1000, "OpeningBalanceType": "DR", "bills": [...] }, ... ] }
        """
        ledgers_data = request.data.get('ledgers', [])
        if not ledgers_data or not isinstance(ledgers_data, list):
            return Response({'detail': 'Please provide a non-empty "ledgers" array.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 0)

        # Pre-fetch existing groups and states for fast lookup
        from django.db.models import Q
        groups = {g.GroupName.strip().lower(): g for g in Group.objects.filter(Q(CompanyId=company_id) | Q(CompanyId=0))}
        states_by_name = {s.StateName.strip().lower(): s.StateId for s in State.objects.all()}
        states_by_code = {s.GSTStateCode.strip(): s.StateId for s in State.objects.all() if s.GSTStateCode}

        default_group = groups.get('sundry debtors') or groups.get('sundry creditors') or list(groups.values())[0]

        created_count = 0
        updated_count = 0
        total_bills_count = 0
        errors = []

        with transaction.atomic():
            for idx, item in enumerate(ledgers_data):
                ledger_name = str(item.get('LedgerName') or '').strip()
                if not ledger_name:
                    errors.append({'row': idx + 1, 'error': 'Ledger name is missing or blank.'})
                    continue

                # 1. Match Group
                group_val = str(item.get('GroupName') or item.get('Group') or '').strip().lower()
                matched_group = groups.get(group_val)
                if not matched_group:
                    for gname, gobj in groups.items():
                        if group_val and (group_val in gname or gname in group_val):
                            matched_group = gobj
                            break
                if not matched_group:
                    matched_group = default_group

                # 2. Match State
                state_val = str(item.get('State') or item.get('StateName') or '').strip()
                state_id = item.get('StateId')
                if not state_id and state_val:
                    state_id = states_by_name.get(state_val.lower()) or states_by_code.get(state_val)

                # 3. Opening balance & type
                try:
                    op_bal = Decimal(str(item.get('OpeningBalance') or 0))
                except Exception:
                    op_bal = Decimal('0.00')

                op_type = str(item.get('OpeningBalanceType') or 'DR').strip().upper()
                if op_type not in ('DR', 'CR'):
                    op_type = 'DR'

                bills = item.get('bills', [])
                if isinstance(bills, list) and bills:
                    # If op_bal is 0 and bills exist, calculate total from bills
                    if op_bal == 0:
                        sum_bills = Decimal('0.00')
                        for b in bills:
                            try:
                                sum_bills += Decimal(str(b.get('Amount') or 0))
                            except Exception:
                                pass
                        if sum_bills > 0:
                            op_bal = sum_bills

                # 4. Find existing ledger by name or create
                ledger = Ledger.objects.filter(LedgerName__iexact=ledger_name, CompanyId=company_id).first()
                is_new = False
                if not ledger:
                    is_new = True
                    ledger = Ledger(
                        LedgerName=ledger_name,
                        CompanyId=company_id,
                        IsSystem=False
                    )

                ledger.Group = matched_group
                ledger.OpeningBalance = op_bal
                ledger.OpeningBalanceType = op_type
                ledger.DebitBalance = op_bal if op_type == 'DR' else Decimal('0.00')
                ledger.CreditBalance = op_bal if op_type == 'CR' else Decimal('0.00')
                ledger.CurrentBalance = op_bal if op_type == 'DR' else -op_bal

                # Optional fields
                ledger.AddressLine1 = str(item.get('AddressLine1') or item.get('Address') or '').strip() or None
                ledger.AddressLine2 = str(item.get('AddressLine2') or '').strip() or None
                ledger.AddressLine3 = str(item.get('AddressLine3') or '').strip() or None
                ledger.City = str(item.get('City') or '').strip() or None
                ledger.Pincode = str(item.get('Pincode') or item.get('Pin') or '').strip() or None
                ledger.PhoneNumber = str(item.get('PhoneNumber') or item.get('Phone') or '').strip() or None
                ledger.MobileNumber = str(item.get('MobileNumber') or item.get('Mobile') or '').strip() or None
                ledger.Email = str(item.get('Email') or '').strip() or None
                raw_gst_type = str(item.get('GSTRegistrationType') or '').strip().lower()
                if 'comp' in raw_gst_type:
                    gst_type = 'Composition'
                elif 'reg' in raw_gst_type:
                    gst_type = 'Regular'
                elif 'unreg' in raw_gst_type or 'cons' in raw_gst_type:
                    gst_type = 'Unregistered'
                elif item.get('GSTIN'):
                    gst_type = 'Regular'
                else:
                    gst_type = 'Unregistered'
                ledger.GSTRegistrationType = gst_type

                gstin = str(item.get('GSTIN') or '').strip().upper()
                ledger.GSTIN = gstin if len(gstin) == 15 else None

                pan = str(item.get('PAN') or '').strip().upper()
                ledger.PAN = pan if len(pan) == 10 else None

                ledger.IsBillWise = bool(item.get('IsBillWise', True if bills else False))
                try:
                    ledger.CreditPeriodDays = int(item.get('CreditPeriodDays') or 0)
                except Exception:
                    ledger.CreditPeriodDays = 0

                try:
                    ledger.CreditLimit = Decimal(str(item.get('CreditLimit') or 0))
                except Exception:
                    ledger.CreditLimit = Decimal('0.00')

                ledger.Narration = str(item.get('Narration') or '').strip() or None
                ledger.IsActive = bool(item.get('IsActive', True))
                if state_id:
                    ledger.StateId = state_id

                ledger.save()

                if is_new:
                    created_count += 1
                else:
                    updated_count += 1

                # 5. Save Opening Bills into LedgerLine
                if isinstance(bills, list) and bills:
                    LedgerLine.objects.filter(Ledger=ledger).delete()
                    for b in bills:
                        b_no = str(b.get('BillNo') or '').strip()
                        try:
                            amt = Decimal(str(b.get('Amount') or 0))
                        except Exception:
                            amt = Decimal('0.00')
                        if b_no and amt > 0:
                            b_date = safe_parse_date(b.get('BillDate')) or date.today()
                            d_date = safe_parse_date(b.get('DueDate'))
                            LedgerLine.objects.create(
                                Ledger=ledger,
                                BillNo=b_no,
                                BillDate=b_date,
                                DueDate=d_date,
                                Amount=amt,
                                Narration=str(b.get('Narration') or '').strip(),
                                CompanyId=company_id
                            )
                            total_bills_count += 1

                sync_ledger_balances(ledger.LedgerId)

        return Response({
            'success': True,
            'created_count': created_count,
            'updated_count': updated_count,
            'total_bills_count': total_bills_count,
            'errors': errors
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get', 'post'], url_path='receivables-summary-pdf', permission_classes=[AllowAny])
    def receivables_summary_pdf(self, request):
        """
        Generates and streams an official Receivables Summary (Sundry Debtors) Report PDF.
        Supports POST with filtered debtors list directly from frontend,
        as well as GET query params with dynamic database aggregation.
        """
        try:
            from core.invoice_generator import generate_receivables_summary_pdf
            company_id = 1
            if hasattr(request, 'user') and getattr(request.user, 'CompanyId', None):
                company_id = request.user.CompanyId

            if request.method == 'POST':
                data = request.data or {}
                debtors = data.get('debtors', [])
                summary_stats = data.get('summary', None)
                search_query = data.get('search', '')
            else:
                search_query = request.query_params.get('search', '')
                debtors = []
                all_debtors = Ledger.objects.filter(
                    CompanyId=company_id
                ).filter(
                    Q(Group__GroupName__icontains='debtor') | Q(Group__GroupName__icontains='customer')
                ).select_related('Group').order_by('LedgerName')

                from core.models import Sales, Payment, CustomerAdvance
                from django.db.models import Sum

                for d in all_debtors:
                    if search_query:
                        sq = search_query.lower()
                        if (sq not in (d.LedgerName or '').lower() and
                            sq not in (getattr(d, 'MobileNumber', '') or '').lower() and
                            sq not in (getattr(d, 'PhoneNumber', '') or '').lower() and
                            sq not in (getattr(d, 'City', '') or '').lower()):
                            continue

                    op_bal = float(d.OpeningBalance or 0)
                    op_type = (d.OpeningBalanceType or 'DR').upper()
                    sales_billed = float(
                        Sales.objects.filter(CustomerLedger=d, IsApproved=True).exclude(Status='CANCELLED').aggregate(t=Sum('GrandTotal'))['t'] or 0
                    )
                    collections = float(
                        Payment.objects.filter(PartyLedger=d, Status='APPROVED').aggregate(t=Sum('Amount'))['t'] or 0
                    )
                    sales_paid = float(
                        Sales.objects.filter(CustomerLedger=d, IsApproved=True).exclude(Status='CANCELLED').aggregate(t=Sum('PaidAmount'))['t'] or 0
                    )
                    adv_adj = float(
                        AdvanceAdjustment.objects.filter(CustomerLedger=d).aggregate(t=Sum('AdjustmentAmount'))['t'] or 0
                    )
                    alloc_receipts = float(
                        BillwiseAllocation.objects.filter(
                            PaymentLine__Payment__PartyLedger=d,
                            ReferenceTable='Sales'
                        ).exclude(
                            PaymentLine__Payment__Status__in=['PENDING', 'CANCELLED']
                        ).aggregate(t=Sum('AllocatedAmount'))['t'] or 0
                    )
                    cash_sales_paid = max(0.0, sales_paid - adv_adj - alloc_receipts)
                    total_collections = collections + cash_sales_paid
                    adv_bal = float(
                        CustomerAdvance.objects.filter(CustomerLedger=d, Status__in=['ACTIVE', 'PARTIALLY_UTILIZED']).aggregate(t=Sum('RemainingAmount'))['t'] or 0
                    )
                    op_net = op_bal if op_type == 'DR' else -op_bal
                    net_receivable = op_net + sales_billed - total_collections

                    debtors.append({
                        'name': d.LedgerName,
                        'phone': getattr(d, 'MobileNumber', '') or getattr(d, 'PhoneNumber', '') or '',
                        'city': getattr(d, 'City', '') or '',
                        'openingBal': op_bal,
                        'openingType': op_type,
                        'salesBilled': sales_billed,
                        'collectionsReceived': total_collections,
                        'netReceivable': net_receivable,
                        'advanceBalance': adv_bal,
                    })
                summary_stats = None

            pdf_bytes = generate_receivables_summary_pdf(
                debtors_data=debtors,
                company_id=company_id,
                summary_stats=summary_stats,
                search_query=search_query
            )

            date_str = datetime.now().strftime('%Y%m%d_%H%M')
            filename = f"Receivables_Report_{date_str}.pdf"
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
        except Exception as e:
            import traceback
            traceback.print_exc()
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get', 'post'], url_path='payables-summary-pdf', permission_classes=[AllowAny])
    def payables_summary_pdf(self, request):
        """
        Generates and streams an official Payables Summary (Sundry Creditors) Report PDF.
        Supports POST with filtered creditors list directly from frontend,
        as well as GET query params with dynamic database aggregation.
        """
        try:
            from core.invoice_generator import generate_payables_summary_pdf
            company_id = 1
            if hasattr(request, 'user') and getattr(request.user, 'CompanyId', None):
                company_id = request.user.CompanyId

            if request.method == 'POST':
                data = request.data or {}
                creditors = data.get('creditors', [])
                summary_stats = data.get('summary', None)
                search_query = data.get('search', '')
            else:
                search_query = request.query_params.get('search', '')
                creditors = []
                all_creditors = Ledger.objects.filter(
                    CompanyId=company_id
                ).filter(
                    Q(Group__GroupName__icontains='creditor') | Q(Group_id__in=[16, 17, 24, 25])
                ).exclude(
                    Q(Group_id=21) | Q(Group__GroupName__icontains='debtor') | Q(Group__GroupName__icontains='customer')
                ).select_related('Group').order_by('LedgerName')

                from core.models import Purchase, Payment
                from django.db.models import Sum

                for c in all_creditors:
                    if search_query:
                        sq = search_query.lower()
                        if (sq not in (c.LedgerName or '').lower() and
                            sq not in (getattr(c, 'MobileNumber', '') or '').lower() and
                            sq not in (getattr(c, 'PhoneNumber', '') or '').lower() and
                            sq not in (getattr(c, 'City', '') or '').lower()):
                            continue

                    op_bal = float(c.OpeningBalance or 0)
                    op_type = (c.OpeningBalanceType or 'CR').upper()
                    purchases_billed = float(
                        Purchase.objects.filter(SupplierLedger=c).aggregate(t=Sum('GrandTotal'))['t'] or 0
                    )
                    payments_paid = float(
                        Payment.objects.filter(PartyLedger=c).aggregate(t=Sum('Amount'))['t'] or 0
                    )
                    op_net = op_bal if op_type == 'CR' else -op_bal
                    net_payable = op_net + purchases_billed - payments_paid

                    creditors.append({
                        'name': c.LedgerName,
                        'phone': getattr(c, 'MobileNumber', '') or getattr(c, 'PhoneNumber', '') or '',
                        'city': getattr(c, 'City', '') or '',
                        'openingBal': op_bal,
                        'openingType': op_type,
                        'purchasesBilled': purchases_billed,
                        'paymentsPaid': payments_paid,
                        'payableBalance': net_payable,
                    })
                summary_stats = None

            pdf_bytes = generate_payables_summary_pdf(
                creditors_data=creditors,
                company_id=company_id,
                summary_stats=summary_stats,
                search_query=search_query
            )

            date_str = datetime.now().strftime('%Y%m%d_%H%M')
            filename = f"Payables_Report_{date_str}.pdf"
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
        except Exception as e:
            import traceback
            traceback.print_exc()
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




class LedgerLineViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing historical opening bills per Ledger (Party / Supplier).
    Supports bulk creation from Excel or individual bill management.
    """
    serializer_class = LedgerLineSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        company_id = getattr(user, 'CompanyId', 0)
        qs = LedgerLine.objects.all()
        if company_id:
            qs = qs.filter(CompanyId=company_id)

        ledger_id = self.request.query_params.get('ledger_id')
        if ledger_id:
            qs = qs.filter(Ledger_id=ledger_id)

        return qs.order_by('BillDate', 'LedgerLineId')

    def perform_create(self, serializer):
        user = self.request.user
        company_id = getattr(user, 'CompanyId', 0)
        serializer.save(CompanyId=company_id)

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        """
        Allows bulk importing multiple opening bills for one or more ledgers.
        Payload: { "bills": [ { "Ledger": 14, "BillNo": "INV-101", "BillDate": "2024-01-15", "Amount": 15000, "Narration": "..." }, ... ] }
        """
        bills = request.data.get('bills', [])
        if not bills or not isinstance(bills, list):
            return Response({'detail': 'Please provide a "bills" array.'}, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        company_id = getattr(user, 'CompanyId', 0)

        created_records = []
        errors = []

        with transaction.atomic():
            for idx, b in enumerate(bills):
                serializer = self.get_serializer(data=b)
                if serializer.is_valid():
                    obj = serializer.save(CompanyId=company_id)
                    created_records.append(serializer.data)
                else:
                    errors.append({'index': idx, 'bill': b, 'errors': serializer.errors})

            if errors:
                transaction.set_rollback(True)
                return Response({'detail': 'Validation failed for some bills.', 'errors': errors}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            'detail': f'Successfully imported {len(created_records)} opening bills.',
            'imported': created_records
        }, status=status.HTTP_201_CREATED)


