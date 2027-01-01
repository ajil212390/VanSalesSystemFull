from ._shared import *

def allocate_receipt_to_pending_bills_or_advance(payment, company_id=1, update_sales_paid=True):
    """
    Allocates a customer receipt (Payment) against the customer's unpaid sales invoices (FIFO).
    If no pending sales invoices exist, or if the receipt amount exceeds pending invoices,
    the unallocated balance is allocated as ADVANCE.
    Cleans up any bogus allocations pointing to non-invoice references like 'RCPT-' or 'EMTRTN-'.
    """
    try:
        if not payment or not payment.PartyLedger:
            return
        if str(getattr(payment, 'Status', '') or '').strip().upper() != 'APPROVED':
            return

        customer = payment.PartyLedger
        total_pmt_amt = Decimal(str(payment.Amount or 0))
        if total_pmt_amt <= Decimal('0.00'):
            return

        company_id = company_id or getattr(customer, 'CompanyId', 1) or 1

        # 1. Clean up bogus self-allocations where BillReference starts with 'RCPT-' or 'EMTRTN-'
        BillwiseAllocation.objects.filter(
            ReferenceTable__in=['Receipt', 'Payment'],
            ReferenceId=payment.PaymentId
        ).filter(
            Q(BillReference__istartswith='RCPT-') | Q(BillReference__istartswith='EMTRTN-')
        ).delete()

        first_line = payment.lines.first()
        if not first_line:
            safe_sync_sequence('PaymentLine', 'PaymentLineId')
            cash_led = (
                Ledger.objects.filter(LedgerId=24).first() or
                Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first() or
                Ledger.objects.filter(Group__GroupName__icontains='Cash').first()
            )
            first_line = PaymentLine.objects.create(
                Payment=payment, LineNo=1, PaymentMode='Cash',
                Ledger=cash_led or customer, Amount=total_pmt_amt, Narration=payment.Narration or 'Receipt'
            )

        # 2. Check existing genuine sales invoice allocations for this payment
        existing_allocs = BillwiseAllocation.objects.filter(
            ReferenceTable__in=['Receipt', 'Payment'],
            ReferenceId=payment.PaymentId
        )
        already_allocated = sum(
            Decimal(str(a.AllocatedAmount or 0))
            for a in existing_allocs
            if a.BillType == 'SALES' and not str(a.BillReference).startswith('RCPT-') and not str(a.BillReference).startswith('EMTRTN-')
        )
        unallocated = total_pmt_amt - already_allocated

        if unallocated <= Decimal('0.00'):
            return

        safe_sync_sequence('BillwiseAllocation', 'BillwiseAllocationId')

        # 3. Find customer's pending unpaid sales invoices in FIFO order (oldest SalesDate first)
        pending_sales = Sales.objects.filter(
            CompanyId=company_id,
            CustomerLedger=customer,
            Status__in=['LIVE', 'PENDING', 'APPROVED', 'COMPLETED']
        ).exclude(SalesNo__startswith='RCPT-').exclude(SalesNo__startswith='EMTRTN-').order_by('SalesDate', 'SalesId')

        for s in pending_sales:
            grand = Decimal(str(s.GrandTotal or 0))
            if grand <= Decimal('0.00'):
                continue

            # Calculate how much is already paid / allocated against this sale
            all_allocs = BillwiseAllocation.objects.filter(
                CompanyId=company_id,
                BillType='SALES',
                BillReference__in=[s.SalesNo, s.InvoiceNo]
            ).exclude(ReferenceId=payment.PaymentId).aggregate(tot=Sum('AllocatedAmount'))
            other_allocated = all_allocs['tot'] or Decimal('0.00')

            unpaid_on_sale = max(Decimal('0.00'), grand - other_allocated)
            if unpaid_on_sale > Decimal('0.00'):
                alloc_here = min(unallocated, unpaid_on_sale)
                BillwiseAllocation.objects.create(
                    PaymentLine=first_line,
                    ReferenceTable='Receipt',
                    ReferenceId=payment.PaymentId,
                    BillType='SALES',
                    BillReference=s.InvoiceNo or s.SalesNo,
                    BillDate=s.SalesDate,
                    AllocationType='Against Reference',
                    AllocatedAmount=alloc_here,
                    CompanyId=company_id
                )
                if update_sales_paid:
                    s.PaidAmount = min(grand, (s.PaidAmount or Decimal('0.00')) + alloc_here)
                    s.save(update_fields=['PaidAmount'])
                unallocated -= alloc_here
                if unallocated <= Decimal('0.00'):
                    break

        # 4. If any balance remains after allocating to all pending bills (or if no pending bills exist), allocate as ADVANCE
        if unallocated > Decimal('0.00'):
            adv_alloc = BillwiseAllocation.objects.filter(
                ReferenceTable__in=['Receipt', 'Payment'],
                ReferenceId=payment.PaymentId,
                BillType='ADVANCE'
            ).first()
            if adv_alloc:
                adv_alloc.AllocatedAmount = (adv_alloc.AllocatedAmount or Decimal('0.00')) + unallocated
                adv_alloc.save(update_fields=['AllocatedAmount'])
            else:
                BillwiseAllocation.objects.create(
                    PaymentLine=first_line,
                    ReferenceTable='Receipt',
                    ReferenceId=payment.PaymentId,
                    BillType='ADVANCE',
                    BillReference='ADVANCE',
                    BillDate=getattr(payment, 'PaymentDate', None) or (payment.CreatedAt.date() if payment.CreatedAt else date.today()),
                    AllocationType='Advance',
                    AllocatedAmount=unallocated,
                    CompanyId=company_id
                )
    except Exception as e:
        logger.exception("Error allocating receipt to pending bills or advance for payment %s: %s", getattr(payment, 'PaymentId', None), e)


def cleanup_payment_records(pmt, company_id=1, delete_record=True):
    """
    Reverses allocations, customer advances, and vouchers tied to a Payment/Receipt,
    and deletes (for provisional/cancelled receipts) or cancels the Payment record.
    Returns the set of LedgerIds whose balances should be re-synced.
    """
    affected_ledgers = set()
    if not pmt:
        return affected_ledgers

    company_id = company_id or (pmt.PartyLedger.CompanyId if pmt.PartyLedger else 1) or 1
    if pmt.PartyLedger_id:
        affected_ledgers.add(pmt.PartyLedger_id)
    for lid in pmt.lines.values_list('Ledger_id', flat=True):
        if lid:
            affected_ledgers.add(lid)

    # Reverse any CustomerAdvance created from this Payment
    advances = CustomerAdvance.objects.filter(Payment=pmt)
    for adv in advances:
        for adj in adv.adjustments.select_related('Sales').all():
            adj_sale = adj.Sales
            if adj_sale:
                adj_sale.PaidAmount = max(Decimal('0.00'), (adj_sale.PaidAmount or Decimal('0.00')) - (adj.AdjustmentAmount or Decimal('0.00')))
                adj_sale.save(update_fields=['PaidAmount'])
                if adj_sale.CustomerLedger_id:
                    affected_ledgers.add(adj_sale.CustomerLedger_id)
            adj.delete()
    advances.delete()

    # Reverse any BillwiseAllocation entries linked to this Payment (via ReferenceId or PaymentLine)
    alloc_qs = BillwiseAllocation.objects.filter(
        Q(PaymentLine__Payment=pmt) |
        Q(ReferenceTable__in=['Receipt', 'Payment'], ReferenceId=pmt.PaymentId)
    ).distinct()
    for alloc in alloc_qs:
        b_ref = str(alloc.BillReference or '').strip()
        if (alloc.BillType == 'SALES' or b_ref) and b_ref.upper() not in ['ADVANCE', 'CUSTOMER ADVANCE', 'OPENING', '']:
            matched_sale = Sales.objects.filter(CompanyId=company_id).filter(
                Q(SalesNo=b_ref) | Q(InvoiceNo=b_ref)
            ).first()
            if matched_sale:
                matched_sale.PaidAmount = max(
                    Decimal('0.00'),
                    (matched_sale.PaidAmount or Decimal('0.00')) - (alloc.AllocatedAmount or Decimal('0.00'))
                )
                matched_sale.save(update_fields=['PaidAmount'])
                if matched_sale.CustomerLedger_id:
                    affected_ledgers.add(matched_sale.CustomerLedger_id)
    alloc_qs.delete()

    # Clean up associated accounting Vouchers & lines
    vouchers = Voucher.objects.filter(
        Q(ReferenceTable__in=['Payment', 'Receipt'], ReferenceId=pmt.PaymentId) |
        Q(VoucherNo__in=[f"REC-VCH-{pmt.PaymentId}", f"PAY-VCH-{pmt.PaymentId}"])
    )
    for v in vouchers:
        for lid in v.lines.values_list('Ledger_id', flat=True):
            if lid:
                affected_ledgers.add(lid)
        v.lines.all().delete()
    vouchers.delete()

    pmt.lines.all().delete()
    if delete_record:
        pmt.delete()
    elif str(pmt.Status or '').upper() != 'CANCELLED':
        pmt.Status = 'CANCELLED'
        pmt.save(update_fields=['Status'])
    return affected_ledgers


def find_and_remove_payments_for_sale(sale, company_id=1, delete_record=True):
    """
    Finds all Payment receipts linked to a cancelled/deleted Sales record
    (via BillwiseAllocation or Narration) and removes/reverses them cleanly.
    """
    affected_ledgers = set()
    if not sale:
        return affected_ledgers

    company_id = company_id or sale.CompanyId or 1
    sale_refs = []
    for ref_val in [getattr(sale, 'SalesNo', None), getattr(sale, 'InvoiceNo', None)]:
        if ref_val and str(ref_val).strip():
            sale_refs.append(str(ref_val).strip())

    linked_pmt_ids = set()
    if sale_refs:
        bwa_qs = BillwiseAllocation.objects.filter(
            ReferenceTable__in=['Receipt', 'Payment'],
            BillReference__in=sale_refs
        )
        for rid, pl_pid in bwa_qs.values_list('ReferenceId', 'PaymentLine__Payment_id'):
            if rid:
                linked_pmt_ids.add(rid)
            if pl_pid:
                linked_pmt_ids.add(pl_pid)

        narr_q = Q()
        for r in sale_refs:
            narr_q |= Q(Narration__icontains=r)
        if sale.CustomerLedger_id:
            narr_matches = Payment.objects.filter(
                narr_q & (
                    Q(PartyLedger_id=sale.CustomerLedger_id) |
                    Q(Narration__istartswith='Sales Receipt for') |
                    Q(Narration__istartswith='Van Collection Receipt')
                )
            )
        else:
            narr_matches = Payment.objects.filter(
                narr_q & (
                    Q(Narration__istartswith='Sales Receipt for') |
                    Q(Narration__istartswith='Van Collection Receipt')
                )
            )
        linked_pmt_ids.update(narr_matches.values_list('PaymentId', flat=True))

    if linked_pmt_ids:
        for lpmt in Payment.objects.filter(PaymentId__in=linked_pmt_ids).prefetch_related('lines'):
            affected_ledgers.update(
                cleanup_payment_records(lpmt, company_id=company_id, delete_record=delete_record)
            )
    return affected_ledgers


def sync_sales_billwise_allocation(sale, voucher_line=None):
    """
    Synchronizes BillwiseAllocation records for a sales transaction.
    When a customer pays on a sale (PaidAmount > 0):
      1. Allocates against the sale invoice itself (BillType='SALES', BillReference=sale.SalesNo)
         for min(sale.PaidAmount, sale.GrandTotal).
      2. If customer paid excess (sale.PaidAmount > sale.GrandTotal),
         allocates the excess towards OPENING balance (BillType='OPENING', BillReference='OPENING').
      3. Sets ReferenceTable='Sales' and ReferenceId=sale.SalesId.
      4. Sets ReceiptLineId to the customer's credit VoucherLine if provided.
    """
    if not sale or sale.Status == 'CANCELLED':
        BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=sale.SalesId).delete()
        return

    paid_amt = Decimal(str(sale.PaidAmount or 0))
    if paid_amt <= Decimal('0.00') or not sale.CustomerLedger:
        BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=sale.SalesId).delete()
        return

    company_id = sale.CompanyId or 1
    gross_bill = Decimal(str(sale.GrandTotal or 0))
    bill_alloc_amt = min(paid_amt, gross_bill)
    excess_amt = max(Decimal('0.00'), paid_amt - gross_bill)
    receipt_vl_id = voucher_line.VoucherLineId if voucher_line else None

    safe_sync_sequence('BillwiseAllocation', 'BillwiseAllocationId')

    # Clean up prior allocations for this sale reference to avoid duplicate key or MultipleObjectsReturned
    BillwiseAllocation.objects.filter(
        CompanyId=company_id,
        ReferenceTable='Sales',
        ReferenceId=sale.SalesId
    ).delete()

    # 1. Allocation against the sale invoice itself
    if bill_alloc_amt > 0:
        BillwiseAllocation.objects.create(
            CompanyId=company_id,
            ReferenceTable='Sales',
            ReferenceId=sale.SalesId,
            BillType='SALES',
            PaymentLine=None,
            ReceiptLineId=receipt_vl_id,
            BillReference=sale.SalesNo,
            BillDate=sale.SalesDate,
            DueDate=None,
            AllocationType='Against Reference',
            AllocatedAmount=bill_alloc_amt,
        )

    # 2. Allocation for excess payment against opening balance
    if excess_amt > 0:
        BillwiseAllocation.objects.create(
            CompanyId=company_id,
            ReferenceTable='Sales',
            ReferenceId=sale.SalesId,
            BillType='OPENING',
            PaymentLine=None,
            ReceiptLineId=receipt_vl_id,
            BillReference='OPENING',
            BillDate=sale.SalesDate,
            DueDate=None,
            AllocationType='Against Reference',
            AllocatedAmount=excess_amt,
        )
    return


def get_next_receipt_number():
    from django.db import connection
    if connection.vendor == 'postgresql' and connection.in_atomic_block:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(8472001)")
    last_payments = Payment.objects.filter(PaymentNo__startswith='REC-').values_list('PaymentNo', flat=True)
    max_num = 0
    for p_no in last_payments:
        m = re.search(r'REC-(\d+)', str(p_no), re.IGNORECASE)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"REC-{max_num + 1:03d}"


def get_next_temp_receipt_number():
    from django.db import connection
    if connection.vendor == 'postgresql' and connection.in_atomic_block:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(8472002)")
    last_trecs = Payment.objects.filter(ReferenceNumber__startswith='TREC-').values_list('ReferenceNumber', flat=True)
    max_num = 0
    for t_no in last_trecs:
        m = re.search(r'TREC-(\d+)', str(t_no), re.IGNORECASE)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"TREC-{max_num + 1:03d}"


def get_route_invoice_prefix(route, doc_type='INV'):
    """
    Returns a clean, unique per-route invoice prefix such as 'INV-PER-', 'INV-KUT-',
    'INV-NAD-', 'INV-OFF-', 'INVM-', or 'INVT-' (or 'EMTRTN-PER-' for empty-only vouchers).
    Prefers explicit Route.RouteCode when set.
    """
    doc_type = (doc_type or 'INV').upper()
    if not route or not getattr(route, 'RouteName', None):
        return f"{doc_type}-OFF-"
    name = route.RouteName.strip()
    low = name.lower()
    if doc_type == 'INV':
        if 'office' in low or 'sale point' in low:
            return 'INV-OFF-'
        if 'thalassery' in low and 'godown' in low:
            return 'INVT-'
        if 'main' in low and 'godown' in low:
            return 'INVM-'

    explicit_code = re.sub(r'[^A-Za-z0-9]', '', getattr(route, 'RouteCode', '') or '').upper()
    if explicit_code:
        return f"{doc_type}-{explicit_code}-"

    words = re.findall(r'[A-Za-z0-9]+', name)
    code = words[0][:3].upper() if words else f"R{route.RouteId}"
    return f"{doc_type}-{code}-"


def generate_next_sequential_invoice_no(company_id, prefix, lock_route=None):
    """
    Generates the next sequential invoice number (e.g., INV-PER-0001) inside transaction.atomic().
    Locks the Route row (or Company row) with select_for_update() so concurrent requests
    never collide on the same sequence number.
    """
    if lock_route is not None:
        Route.objects.select_for_update().filter(RouteId=lock_route.RouteId).first()
    else:
        Company.objects.select_for_update().filter(CompanyId=company_id).first()

    existing = Sales.objects.filter(
        CompanyId=company_id,
        InvoiceNo__startswith=prefix
    ).values_list('InvoiceNo', flat=True)

    max_seq = 0
    pattern = re.compile(rf'^{re.escape(prefix)}(\d+)$', re.IGNORECASE)
    for inv in existing:
        if not inv:
            continue
        m = pattern.match(inv.strip())
        if m:
            try:
                val = int(m.group(1))
                if val > max_seq:
                    max_seq = val
            except ValueError:
                pass

    seq = max_seq + 1
    invoice_no = f"{prefix}{seq:04d}"
    while Sales.objects.filter(CompanyId=company_id, InvoiceNo=invoice_no).exists():
        seq += 1
        invoice_no = f"{prefix}{seq:04d}"
    return invoice_no





class PaymentViewSet(viewsets.ModelViewSet):
    """
    CRUD for Payments with Bill-Wise Allocations & Double-Entry Accounting Vouchers.
    """
    serializer_class = PaymentSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        ensure_payment_columns()
        user = self.request.user
        company_id = getattr(user, 'CompanyId', 0)
        qs = (
            Payment.objects
            .select_related('PartyLedger')
            .prefetch_related('lines__Ledger', 'lines__allocations')
            .filter(route_expenses__isnull=True)
            .exclude(Status__iexact='CANCELLED')
            .exclude(PartyLedger_id=31)
            .exclude(PartyLedger__LedgerName__icontains='travelling')
            .all()
        )
        if company_id:
            # Filter by ledgers belonging to the active company or unassigned
            qs = qs.filter(Q(PartyLedger__CompanyId=company_id) | Q(PartyLedger__CompanyId__isnull=True) | Q(PartyLedger__CompanyId=0))
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        if user_godown_id and user_role not in ('Administrator', 'Accountant'):
            qs = qs.filter(GodownId=user_godown_id)
        return qs.order_by('-PaymentId')

    @action(detail=False, methods=['get'], url_path='pending-bills')
    def pending_bills(self, request):
        """
        Calculates all pending / unpaid bills for a given Party / Supplier Ledger.
        Combines:
        1. Historical detailed bills from LedgerLine (imported or migration data).
        2. Lumpsum opening balance from Ledger.OpeningBalance (if unbilled balance exists).
        3. Regular live purchases from Purchase table.
        Pending Balance = Bill Amount - SUM(AllocatedAmount in BillwiseAllocation)
        """
        party_id = request.query_params.get('party_id')
        exclude_payment_id = request.query_params.get('exclude_payment_id')
        if not party_id:
            return Response({'detail': 'party_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        company_id = getattr(user, 'CompanyId', 0)

        party = Ledger.objects.filter(LedgerId=party_id).first()
        if not party:
            return Response({'detail': 'Party not found.'}, status=status.HTTP_404_NOT_FOUND)

        results = []

        g_name = (party.Group.GroupName or '').lower() if party.Group else ''
        is_debtor = (party.Group_id == 21 or 'debtor' in g_name or 'customer' in g_name)

        # Calculate actual ledger balance directly from voucher lines + opening balance
        v_agg = VoucherLine.objects.filter(Ledger_id=party_id, Voucher__IsCancelled=False).aggregate(
            tot_dr=Sum('DebitAmount'),
            tot_cr=Sum('CreditAmount')
        )
        tot_dr = v_agg['tot_dr'] or Decimal('0.00')
        tot_cr = v_agg['tot_cr'] or Decimal('0.00')
        op = party.OpeningBalance or Decimal('0.00')
        op_type = (party.OpeningBalanceType or ('DR' if is_debtor else 'CR')).upper()
        op_net = op if op_type == 'DR' else -op
        current_bal = op_net + tot_dr - tot_cr

        bills = []

        # 1. Detailed Opening Bills from LedgerLine
        detailed_sum = Decimal('0.00')
        ledger_lines = LedgerLine.objects.filter(Ledger_id=party_id)
        if company_id:
            ledger_lines = ledger_lines.filter(CompanyId=company_id)
        ledger_lines = ledger_lines.order_by('BillDate', 'LedgerLineId')
        for ll in ledger_lines:
            amt = Decimal(str(ll.Amount or 0))
            detailed_sum += amt
            bills.append({
                'PurchaseId': 0,
                'SalesId': 0,
                'BillReference': ll.BillNo,
                'InvoiceNo': ll.BillNo,
                'BillDate': str(ll.BillDate),
                'BillAmount': amt,
                'BillType': 'OPENING',
            })

        # 2. Residual Opening Balance from Ledger
        unbilled_ob = op - detailed_sum
        if unbilled_ob > Decimal('0.00'):
            b_date = party.CreatedAt.strftime('%Y-%m-%d') if party.CreatedAt else '2024-01-01'
            bills.append({
                'PurchaseId': 0,
                'SalesId': 0,
                'BillReference': 'OPENING',
                'InvoiceNo': 'Opening Balance',
                'BillDate': b_date,
                'BillAmount': unbilled_ob,
                'BillType': 'OPENING',
            })

        # 3. Regular Purchases (for creditors)
        if not is_debtor:
            purchases = Purchase.objects.filter(SupplierLedger_id=party_id)
            if company_id:
                purchases = purchases.filter(CompanyId=company_id)
            for p in purchases.order_by('PurchaseDate', 'PurchaseId'):
                amt = Decimal(str(p.GrandTotal or 0))
                bills.append({
                    'PurchaseId': p.PurchaseId,
                    'SalesId': 0,
                    'BillReference': p.PurchaseNo or str(p.PurchaseId),
                    'InvoiceNo': p.InvoiceNo or '-',
                    'BillDate': str(p.InvoiceDate or p.PurchaseDate),
                    'BillAmount': amt,
                    'BillType': 'PURCHASE',
                })

        # 4. Regular Sales (for debtors) - only approved sales impact accounts
        if is_debtor:
            sales = Sales.objects.filter(CustomerLedger_id=party_id, IsApproved=True).exclude(Status='CANCELLED')
            if company_id:
                sales = sales.filter(CompanyId=company_id)
            for s in sales.order_by('SalesDate', 'SalesId'):
                amt = Decimal(str(s.GrandTotal or 0))
                bills.append({
                    'PurchaseId': s.SalesId,
                    'SalesId': s.SalesId,
                    'BillReference': s.SalesNo or s.InvoiceNo or str(s.SalesId),
                    'InvoiceNo': s.InvoiceNo or s.SalesNo or '-',
                    'BillDate': str(s.SalesDate),
                    'BillAmount': amt,
                    'BillType': 'SALES',
                })

        # Collect all approved payments / allocations from BillwiseAllocation and VoucherLines
        explicit_allocs = {}
        alloc_qs = BillwiseAllocation.objects.filter(CompanyId=company_id).exclude(
            PaymentLine__Payment__Status__in=['PENDING', 'CANCELLED']
        )
        if is_debtor:
            alloc_qs = alloc_qs.filter(
                Q(PaymentLine__Payment__PartyLedger_id=party_id) |
                Q(ReceiptLineId__isnull=False, ReceiptLineId__in=VoucherLine.objects.filter(Ledger_id=party_id).values_list('VoucherLineId', flat=True)) |
                Q(ReferenceTable='Sales', ReferenceId__in=Sales.objects.filter(CustomerLedger_id=party_id, IsApproved=True).exclude(Status='CANCELLED').values_list('SalesId', flat=True))
            )
        else:
            alloc_qs = alloc_qs.filter(PaymentLine__Payment__PartyLedger_id=party_id)
        if exclude_payment_id:
            alloc_qs = alloc_qs.exclude(PaymentLine__Payment_id=exclude_payment_id)

        for a in alloc_qs.select_related('PaymentLine__Payment', 'PaymentLine__Ledger'):
            b_ref = a.BillReference
            if b_ref not in explicit_allocs:
                explicit_allocs[b_ref] = []
            pmt = a.PaymentLine.Payment if a.PaymentLine else None
            acct = a.PaymentLine.Ledger.LedgerName if a.PaymentLine and a.PaymentLine.Ledger else 'Cash'
            mode = a.PaymentLine.PaymentMode if a.PaymentLine else 'Cash'
            pmt_id = str(pmt.PaymentId).zfill(3) if pmt else '-'
            date_str = pmt.CreatedAt.strftime('%Y-%m-%d') if pmt and pmt.CreatedAt else (a.CreatedAt.strftime('%Y-%m-%d') if a.CreatedAt else '-')

            if not pmt and a.ReceiptLineId:
                vl = VoucherLine.objects.filter(VoucherLineId=a.ReceiptLineId).select_related('Voucher', 'Ledger').first()
                if vl and vl.Voucher:
                    pmt_id = vl.Voucher.VoucherNo
                    date_str = vl.Voucher.VoucherDate.strftime('%Y-%m-%d') if vl.Voucher.VoucherDate else date_str
                    debit_line = vl.Voucher.lines.filter(DebitAmount__gt=0).exclude(Ledger_id=party_id).select_related('Ledger').first()
                    if debit_line and debit_line.Ledger:
                        acct = debit_line.Ledger.LedgerName
                        mode = 'Cash' if 'cash' in acct.lower() else 'Bank'
            elif not pmt and a.ReferenceTable == 'Sales':
                pmt_id = f"SALE-{a.BillReference}"
                date_str = a.BillDate.strftime('%Y-%m-%d') if a.BillDate else date_str

            explicit_allocs[b_ref].append({
                'PaymentId': pmt.PaymentId if pmt else None,
                'PaymentNo': pmt_id,
                'Date': date_str,
                'Account': acct,
                'Mode': mode,
                'Amount': Decimal(str(a.AllocatedAmount)),
            })

        # Next: Collect VoucherLines that settled sales or made general collections
        sale_settled_credits = {}
        unallocated_pool = []

        party_vl_qs = VoucherLine.objects.filter(
            Ledger_id=party_id,
            Voucher__IsCancelled=False
        ).select_related('Voucher').order_by('Voucher__VoucherDate', 'VoucherLineId')

        for vl in party_vl_qs:
            v = vl.Voucher
            pay_amt = vl.CreditAmount if is_debtor else vl.DebitAmount
            if pay_amt <= Decimal('0.00'):
                continue

            counter_line = (
                v.lines.exclude(Ledger_id=party_id).filter(DebitAmount__gt=0).select_related('Ledger').first()
                if is_debtor else
                v.lines.exclude(Ledger_id=party_id).filter(CreditAmount__gt=0).select_related('Ledger').first()
            )
            acct_name = counter_line.Ledger.LedgerName if counter_line and counter_line.Ledger else 'Cash'
            pm_mode = 'Cash' if 'cash' in acct_name.lower() else ('Bank' if 'bank' in acct_name.lower() or 'upi' in acct_name.lower() else 'Direct')

            # Check if this voucher line is tied to a specific Sales invoice
            if is_debtor and v.ReferenceTable == 'Sales' and v.ReferenceId:
                if BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=v.ReferenceId).exists():
                    continue
                sale = Sales.objects.filter(SalesId=v.ReferenceId).first()
                if sale:
                    b_ref = sale.SalesNo or sale.InvoiceNo or str(sale.SalesId)
                    bill_total = Decimal(str(sale.GrandTotal or 0))
                    bill_cover = min(pay_amt, bill_total)
                    if b_ref not in sale_settled_credits:
                        sale_settled_credits[b_ref] = []
                    sale_settled_credits[b_ref].append({
                        'PaymentNo': v.VoucherNo,
                        'Date': str(v.VoucherDate),
                        'Account': acct_name,
                        'Mode': pm_mode,
                        'Amount': bill_cover,
                    })
                    excess = pay_amt - bill_cover
                    if excess > Decimal('0.00'):
                        unallocated_pool.append({
                            'PaymentNo': v.VoucherNo,
                            'Date': str(v.VoucherDate),
                            'Account': acct_name,
                            'Mode': pm_mode,
                            'RemainingAmount': excess,
                        })
                    continue

            # If it's a Payment with BillwiseAllocation, explicit_allocs already handles it
            if v.ReferenceTable == 'Payment' and v.ReferenceId:
                if BillwiseAllocation.objects.filter(PaymentLine__Payment_id=v.ReferenceId).exists():
                    continue

            unallocated_pool.append({
                'PaymentNo': v.VoucherNo,
                'Date': str(v.VoucherDate),
                'Account': acct_name,
                'Mode': pm_mode,
                'RemainingAmount': pay_amt,
            })

        # Calculate paid amount and pending balance for each bill chronologically
        bills.sort(key=lambda x: str(x.get('BillDate') or ''))

        for b in bills:
            b_ref = b['BillReference']
            total_bill = b['BillAmount']
            paid_so_far = Decimal('0.00')
            history = []

            # 1. Apply explicit allocations
            matched_allocs = list(explicit_allocs.get(b_ref, []))
            inv_no = b.get('InvoiceNo')
            if inv_no and inv_no != b_ref and inv_no in explicit_allocs:
                matched_allocs.extend(explicit_allocs[inv_no])

            for item in matched_allocs:
                paid_so_far += item['Amount']
                history.append({
                    'PaymentId': item.get('PaymentId'),
                    'PaymentNo': item.get('PaymentNo'),
                    'Date': item.get('Date'),
                    'Account': item.get('Account'),
                    'Mode': item.get('Mode'),
                    'Amount': float(item.get('Amount')),
                })

            # 2. Apply sale-settled credits
            matched_sale_credits = list(sale_settled_credits.get(b_ref, []))
            if inv_no and inv_no != b_ref and inv_no in sale_settled_credits:
                matched_sale_credits.extend(sale_settled_credits[inv_no])

            for item in matched_sale_credits:
                paid_so_far += item['Amount']
                history.append({
                    'PaymentId': None,
                    'PaymentNo': item['PaymentNo'],
                    'Date': item['Date'],
                    'Account': item['Account'],
                    'Mode': item['Mode'],
                    'Amount': float(item['Amount']),
                })

            # 3. Apply FIFO unallocated pool from vouchers
            if paid_so_far < total_bill:
                needed = total_bill - paid_so_far
                for pool_item in unallocated_pool:
                    avail = pool_item['RemainingAmount']
                    if avail <= Decimal('0.00'):
                        continue
                    alloc_from_pool = min(needed, avail)
                    paid_so_far += alloc_from_pool
                    pool_item['RemainingAmount'] -= alloc_from_pool
                    needed -= alloc_from_pool
                    history.append({
                        'PaymentId': None,
                        'PaymentNo': pool_item['PaymentNo'],
                        'Date': pool_item['Date'],
                        'Account': pool_item['Account'],
                        'Mode': pool_item['Mode'],
                        'Amount': float(alloc_from_pool),
                    })
                    if needed <= Decimal('0.00'):
                        break

            pending = total_bill - paid_so_far
            if pending > Decimal('0.00'):
                results.append({
                    'PurchaseId': b.get('PurchaseId', 0),
                    'SalesId': b.get('SalesId', 0),
                    'BillReference': b_ref,
                    'InvoiceNo': b.get('InvoiceNo', b_ref),
                    'BillDate': b.get('BillDate'),
                    'BillAmount': float(total_bill),
                    'PaidAmount': float(paid_so_far),
                    'PendingAmount': float(pending),
                    'PaymentHistory': history,
                    'BillType': b.get('BillType', 'SALES' if is_debtor else 'PURCHASE'),
                })

        # Sort all bills chronologically (Oldest first) to enable seamless FIFO
        results.sort(key=lambda x: str(x.get('BillDate') or ''))

        return Response(results, status=status.HTTP_200_OK)

    def _post_voucher_for_payment(self, payment, party, amount, created_lines, alloc_instances, company_id, custom_payment_date=None, narration=None, is_customer_receipt=True):
        if not party:
            if payment and payment.PartyLedger:
                party = payment.PartyLedger
            else:
                party = (
                    Ledger.objects.filter(CompanyId=company_id, Group_id=21).first() or
                    Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='debtor').first() or
                    Ledger.objects.filter(CompanyId=company_id, LedgerName__icontains='Cash').first() or
                    Ledger.objects.filter(CompanyId=company_id).first()
                )

        advance_amt = Decimal('0.00')
        bill_alloc_sum = Decimal('0.00')
        explicit_adv_sum = Decimal('0.00')
        for ba, b_type, b_ref, b_amt in alloc_instances:
            if b_type == 'ADVANCE' or b_ref == 'CUSTOMER ADVANCE':
                explicit_adv_sum += b_amt
            else:
                bill_alloc_sum += b_amt

        if is_customer_receipt:
            if explicit_adv_sum > Decimal('0.00'):
                advance_amt = explicit_adv_sum
            elif amount > bill_alloc_sum:
                advance_amt = amount - bill_alloc_sum

            if advance_amt > Decimal('0.00') and party:
                if not CustomerAdvance.objects.filter(Payment=payment).exists():
                    safe_sync_sequence('CustomerAdvance', 'AdvanceId')
                    adv_no = f"ADV-{payment.PaymentId:04d}"
                    adv_seq = 1
                    while CustomerAdvance.objects.filter(CompanyId=company_id, AdvanceNo=adv_no).exists():
                        adv_no = f"ADV-{payment.PaymentId:04d}-{adv_seq}"
                        adv_seq += 1
                    CustomerAdvance.objects.create(
                        CompanyId=company_id,
                        CustomerLedger=party,
                        Payment=payment,
                        AdvanceNo=adv_no,
                        AdvanceDate=custom_payment_date or (payment.CreatedAt.date() if payment.CreatedAt else date.today()),
                        TotalAmount=advance_amt,
                        RemainingAmount=advance_amt,
                        Status='ACTIVE',
                        Narration=f"Advance from {getattr(party, 'LedgerName', 'Customer')} via Receipt #{payment.PaymentId}",
                    )

        alloc_narr_parts = []
        for _, b_type, b_ref, b_amt in alloc_instances:
            if b_type == 'ADVANCE' or b_ref == 'CUSTOMER ADVANCE':
                alloc_narr_parts.append(f"Customer Advance (₹{b_amt:,.2f})")
            else:
                alloc_narr_parts.append(f"Agst Ref: {b_ref} (₹{b_amt:,.2f})")
        alloc_summary = f" [{', '.join(alloc_narr_parts)}]" if alloc_narr_parts else ""

        vch_type = 'RECEIPT' if is_customer_receipt else 'PAYMENT'
        vch_prefix = 'REC' if is_customer_receipt else 'PAY'
        party_name = getattr(party, 'LedgerName', '')
        action_desc = f"Receipt #{payment.PaymentId} from {party_name}{alloc_summary}" if is_customer_receipt else f"Payment #{payment.PaymentId} to {party_name}{alloc_summary}"

        vch_no = f"{vch_prefix}-VCH-{payment.PaymentId}"
        v_seq = 1
        while Voucher.objects.filter(CompanyId=company_id, VoucherType=vch_type, VoucherNo=vch_no).exists():
            vch_no = f"{vch_prefix}-VCH-{payment.PaymentId}-{v_seq}"
            v_seq += 1

        stale_vchs = Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Payment', ReferenceId=payment.PaymentId)
        for sv in stale_vchs:
            sv.lines.all().delete()
        stale_vchs.delete()

        voucher_narration = narration or action_desc
        if alloc_summary and alloc_summary not in voucher_narration:
            voucher_narration = f"{voucher_narration}{alloc_summary}"

        v_date = custom_payment_date or (payment.CreatedAt.date() if payment.CreatedAt else date.today())
        voucher = Voucher.objects.create(
            VoucherNo=vch_no,
            VoucherDate=v_date,
            VoucherType=vch_type,
            ReferenceTable='Payment',
            ReferenceId=payment.PaymentId,
            CompanyId=company_id,
            Narration=voucher_narration,
            IsCancelled=False,
        )

        party_id = party.LedgerId
        if is_customer_receipt:
            for idx, p_line in enumerate(created_lines):
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=idx + 1,
                    Ledger_id=p_line.Ledger_id,
                    DebitAmount=p_line.Amount,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"{p_line.PaymentMode} receipt from {party_name}",
                )
            cust_vl = VoucherLine.objects.create(
                Voucher=voucher,
                LineNo=len(created_lines) + 1,
                Ledger_id=party_id,
                DebitAmount=Decimal('0.00'),
                CreditAmount=amount,
                Narration=f"Collection from {party_name}{alloc_summary}",
            )

            for ba, b_type, b_ref, alloc_amt in alloc_instances:
                ba.ReceiptLineId = cust_vl.VoucherLineId
                ba.save(update_fields=['ReceiptLineId'])

                if (b_type == 'SALES' or b_ref) and b_ref not in ['CUSTOMER ADVANCE', 'ADVANCE']:
                    matched_sale = Sales.objects.filter(CustomerLedger_id=party_id, SalesNo=b_ref).first()
                    if not matched_sale and 'INV-' in str(b_ref):
                        matched_sale = Sales.objects.filter(InvoiceNo=b_ref).first()
                    if matched_sale:
                        curr_paid = matched_sale.PaidAmount or Decimal('0.00')
                        matched_sale.PaidAmount = min(matched_sale.GrandTotal, curr_paid + alloc_amt)
                        matched_sale.save(update_fields=['PaidAmount'])
        else:
            VoucherLine.objects.create(
                Voucher=voucher,
                LineNo=1,
                Ledger_id=party_id,
                DebitAmount=amount,
                CreditAmount=Decimal('0.00'),
                Narration=f"Payment to {party_name}{alloc_summary}",
            )
            for idx, p_line in enumerate(created_lines):
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=idx + 2,
                    Ledger_id=p_line.Ledger_id,
                    DebitAmount=Decimal('0.00'),
                    CreditAmount=p_line.Amount,
                    Narration=f"{p_line.PaymentMode} payment",
                )

        sync_ledger_balances(party_id, *[p_line.Ledger_id for p_line in created_lines])
        return voucher

    def create(self, request, *args, **kwargs):
        data = request.data
        party_id = data.get('PartyLedgerId')
        amount = Decimal(str(data.get('Amount') or 0))
        lines_data = data.get('lines', [])
        allocations_data = data.get('allocations', [])
        if not allocations_data and lines_data:
            for l in lines_data:
                if isinstance(l, dict) and 'allocations' in l:
                    allocations_data.extend(l['allocations'])

        party = Ledger.objects.filter(LedgerId=party_id).select_related('Group').first()
        if not party:
            return Response({'detail': 'Selected party ledger not found.'}, status=status.HTTP_400_BAD_REQUEST)
        if amount <= 0:
            return Response({'detail': 'Payment amount must be greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)

        total_alloc = sum(Decimal(str(a.get('AllocatedAmount') or 0)) for a in allocations_data)
        if total_alloc > amount:
            return Response(
                {'detail': 'Total allocated amount cannot exceed the voucher amount.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = request.user
        company_id = getattr(user, 'CompanyId', 0)

        with transaction.atomic():
            try:
                from django.db import connection
                with connection.cursor() as cursor:
                    for tbl, col, seq in [
                        ('Payment', 'PaymentId', 'Payment_PaymentId_seq'),
                        ('PaymentLine', 'PaymentLineId', 'PaymentLine_PaymentLineId_seq'),
                        ('BillwiseAllocation', 'BillwiseAllocationId', 'BillwiseAllocation_BillwiseAllocationId_seq'),
                    ]:
                        cursor.execute(f'SELECT COALESCE(MAX("{col}"), 0) FROM "{tbl}"')
                        m = cursor.fetchone()[0]
                        if m > 0:
                            cursor.execute(f'SELECT setval(\'"{seq}"\', {m}, true);')
                        else:
                            cursor.execute(f'SELECT setval(\'"{seq}"\', 1, false);')
            except Exception:
                pass

            explicit_voucher_type = (
                data.get('voucher_type')
                or data.get('VoucherType')
                or data.get('type')
            )
            if explicit_voucher_type:
                is_customer_receipt = str(explicit_voucher_type).strip().upper() == 'RECEIPT'
            else:
                g_name = (party.Group.GroupName or '').lower() if party.Group else ''
                is_customer_receipt = (
                    party.Group_id == 21
                    or 'debtor' in g_name
                    or 'customer' in g_name
                    or any(a.get('BillType') == 'SALES' for a in allocations_data)
                )

            is_temporary = (
                data.get('is_temporary') is True
                or data.get('IsTemporary') is True
                or str(data.get('status') or data.get('Status') or '').upper() == 'PENDING'
            )

            if is_customer_receipt:
                if is_temporary:
                    ref_no = get_next_temp_receipt_number()
                    pay_no = None
                    init_status = 'PENDING'
                else:
                    ref_no = data.get('ReferenceNumber') or None
                    pay_no = data.get('PaymentNo') or get_next_receipt_number()
                    init_status = 'APPROVED'
            else:
                ref_no = data.get('ReferenceNumber') or None
                pay_no = data.get('PaymentNo') or f"PAY-{Payment.objects.count() + 1:03d}"
                init_status = 'APPROVED'

            req_user = request.user
            req_godown_id = getattr(req_user, 'GodownId', None)
            req_role = getattr(req_user.UserRole, 'RoleName', '') if hasattr(req_user, 'UserRole') and req_user.UserRole else ''
            pmt_godown_id = req_godown_id if (req_godown_id and req_role not in ('Administrator', 'Accountant')) else (data.get('GodownId') or data.get('godown_id') or req_godown_id or 1)

            payment = Payment.objects.create(
                PartyLedger_id=party_id,
                Amount=amount,
                Narration=data.get('Narration') or '',
                PaymentNo=pay_no,
                ReferenceNumber=ref_no,
                Status=init_status,
                GodownId=pmt_godown_id,
            )
            custom_payment_date = safe_parse_date(data.get('payment_date') or data.get('PaymentDate') or data.get('Date') or data.get('date'))
            if custom_payment_date:
                dt = timezone.make_aware(datetime.combine(custom_payment_date, datetime.min.time())) if timezone.is_naive(datetime.combine(custom_payment_date, datetime.min.time())) else datetime.combine(custom_payment_date, datetime.min.time())
                payment.CreatedAt = dt
                Payment.objects.filter(pk=payment.pk).update(CreatedAt=dt)

            if not lines_data:
                mode = data.get('PaymentMode', 'Cash')
                ledger_id = data.get('PaymentLedgerId')
                if not ledger_id:
                    target_group = 16 if mode == 'Cash' else 17
                    fallback_ledger = Ledger.objects.filter(Group_id=target_group, CompanyId=company_id).first()
                    ledger_id = fallback_ledger.LedgerId if fallback_ledger else party_id

                lines_data = [{
                    'LineNo': 1,
                    'PaymentMode': mode,
                    'LedgerId': ledger_id,
                    'Amount': amount,
                    'InstrumentNumber': data.get('InstrumentNumber'),
                    'InstrumentDate': data.get('InstrumentDate') or None,
                    'TransactionReference': data.get('TransactionReference'),
                    'Narration': data.get('Narration'),
                }]

            created_lines = []
            for idx, l in enumerate(lines_data):
                line_lid = l.get('LedgerId') or data.get('PaymentLedgerId')
                if not line_lid:
                    pm = (l.get('PaymentMode') or data.get('PaymentMode') or 'Cash').lower()
                    target_group = 16 if pm == 'cash' else 17
                    fallback_ledger = Ledger.objects.filter(Group_id=target_group, CompanyId=company_id).first() or Ledger.objects.filter(LedgerId=24 if pm == 'cash' else 56).first()
                    line_lid = fallback_ledger.LedgerId if fallback_ledger else party_id

                p_line = PaymentLine.objects.create(
                    Payment=payment,
                    LineNo=l.get('LineNo', idx + 1),
                    PaymentMode=l.get('PaymentMode', 'Cash'),
                    Ledger_id=line_lid,
                    Amount=Decimal(str(l.get('Amount') or amount)),
                    InstrumentNumber=l.get('InstrumentNumber') or None,
                    InstrumentDate=l.get('InstrumentDate') or None,
                    BankName=l.get('BankName') or None,
                    BankBranch=l.get('BankBranch') or None,
                    ChequeStatus=l.get('ChequeStatus') or None,
                    ClearedDate=l.get('ClearedDate') or None,
                    TransactionReference=l.get('TransactionReference') or None,
                    Narration=l.get('Narration') or None,
                )
                created_lines.append(p_line)

            primary_line = created_lines[0]
            alloc_instances = []
            bill_alloc_sum = Decimal('0.00')
            explicit_adv_sum = Decimal('0.00')

            for alloc in allocations_data:
                alloc_amt = Decimal(str(alloc.get('AllocatedAmount') or 0))
                if alloc_amt > 0:
                    b_ref = alloc.get('BillReference')
                    b_type = alloc.get('BillType')
                    if b_ref == 'CUSTOMER ADVANCE' or b_type == 'ADVANCE':
                        explicit_adv_sum += alloc_amt
                        b_type = 'ADVANCE'
                        b_ref = 'CUSTOMER ADVANCE'
                    else:
                        bill_alloc_sum += alloc_amt
                        if not b_type:
                            if b_ref == 'OPENING' or alloc.get('PurchaseId') == 0 or LedgerLine.objects.filter(Ledger_id=party_id, BillNo=b_ref).exists():
                                b_type = 'OPENING'
                            elif is_customer_receipt or Sales.objects.filter(CustomerLedger_id=party_id, SalesNo=b_ref).exists():
                                b_type = 'SALES'
                            else:
                                b_type = 'PURCHASE'

                    ba = BillwiseAllocation.objects.create(
                        PaymentLine=primary_line,
                        ReceiptLineId=None,
                        ReferenceTable='Receipt' if is_customer_receipt else 'Payment',
                        ReferenceId=payment.PaymentId,
                        BillType=b_type,
                        BillReference=b_ref,
                        BillDate=alloc.get('BillDate') or None,
                        DueDate=alloc.get('DueDate') or None,
                        AllocationType=alloc.get('AllocationType', 'Advance' if b_type == 'ADVANCE' else 'Against Reference'),
                        AllocatedAmount=alloc_amt,
                        CompanyId=company_id,
                    )
                    alloc_instances.append((ba, b_type, b_ref, alloc_amt))

            if not is_temporary and is_customer_receipt:
                advance_amt = Decimal('0.00')
                if explicit_adv_sum > Decimal('0.00'):
                    advance_amt = explicit_adv_sum
                elif amount > bill_alloc_sum:
                    advance_amt = amount - bill_alloc_sum

                if advance_amt > Decimal('0.00') and explicit_adv_sum <= Decimal('0.00'):
                    ba = BillwiseAllocation.objects.create(
                        PaymentLine=primary_line,
                        ReceiptLineId=None,
                        ReferenceTable='Receipt',
                        ReferenceId=payment.PaymentId,
                        BillType='ADVANCE',
                        BillReference='CUSTOMER ADVANCE',
                        BillDate=custom_payment_date or payment.CreatedAt.date(),
                        DueDate=None,
                        AllocationType='Advance',
                        AllocatedAmount=advance_amt,
                        CompanyId=company_id,
                    )
                    alloc_instances.append((ba, 'ADVANCE', 'CUSTOMER ADVANCE', advance_amt))

            if not is_temporary:
                self._post_voucher_for_payment(
                    payment=payment,
                    party=party,
                    amount=amount,
                    created_lines=created_lines,
                    alloc_instances=alloc_instances,
                    company_id=company_id,
                    custom_payment_date=custom_payment_date,
                    narration=data.get('Narration'),
                    is_customer_receipt=is_customer_receipt,
                )

        serializer = self.get_serializer(payment)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        payment = self.get_object()
        if str(payment.Status).upper() == 'APPROVED':
            return Response({'detail': f'Receipt is already approved ({payment.PaymentNo or payment.PaymentId}).'}, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        company_id = getattr(user, 'CompanyId', 0)
        party = payment.PartyLedger
        amount = payment.Amount

        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=payment.pk)
            if str(payment.Status).upper() == 'APPROVED':
                return Response({'detail': f'Receipt is already approved ({payment.PaymentNo or payment.PaymentId}).'}, status=status.HTTP_400_BAD_REQUEST)
            rec_no = get_next_receipt_number()
            payment.PaymentNo = rec_no
            payment.Status = 'APPROVED'
            payment.save(update_fields=['PaymentNo', 'Status', 'UpdatedAt'])

            created_lines = list(payment.lines.all())
            alloc_instances = []
            for ba in BillwiseAllocation.objects.filter(ReferenceTable__in=['Receipt', 'Payment'], ReferenceId=payment.PaymentId):
                alloc_instances.append((ba, ba.BillType, ba.BillReference, ba.AllocatedAmount))

            g_name = (party.Group.GroupName or '').lower() if party.Group else ''
            is_customer_receipt = (
                party.Group_id == 21
                or 'debtor' in g_name
                or 'customer' in g_name
                or any(b_type == 'SALES' for _, b_type, _, _ in alloc_instances)
            )

            self._post_voucher_for_payment(
                payment=payment,
                party=party,
                amount=amount,
                created_lines=created_lines,
                alloc_instances=alloc_instances,
                company_id=company_id,
                custom_payment_date=payment.CreatedAt.date() if payment.CreatedAt else date.today(),
                narration=payment.Narration,
                is_customer_receipt=is_customer_receipt,
            )

        serializer = self.get_serializer(payment)
        return Response({
            'success': True,
            'message': f'Receipt {rec_no} approved and posted to General Ledger.',
            'receipt': serializer.data
        }, status=status.HTTP_200_OK)

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        data = request.data
        party_id = data.get('PartyLedgerId') or instance.PartyLedger_id
        amount = Decimal(str(data.get('Amount') or instance.Amount or 0))
        lines_data = data.get('lines', [])
        allocations_data = data.get('allocations', [])
        if not allocations_data and lines_data:
            for l in lines_data:
                if isinstance(l, dict) and 'allocations' in l:
                    allocations_data.extend(l['allocations'])

        party = Ledger.objects.filter(LedgerId=party_id).select_related('Group').first()
        if not party:
            return Response({'detail': 'Selected party ledger not found.'}, status=status.HTTP_400_BAD_REQUEST)
        if amount <= 0:
            return Response({'detail': 'Payment amount must be greater than 0.'}, status=status.HTTP_400_BAD_REQUEST)

        # Optional bill allocation validation (only if allocations provided)
        total_alloc = sum(Decimal(str(a.get('AllocatedAmount') or 0)) for a in allocations_data)
        if total_alloc > amount:
            return Response(
                {'detail': 'Total allocated amount cannot exceed the voucher amount.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = request.user
        company_id = getattr(user, 'CompanyId', 1) or (instance.PartyLedger.CompanyId if instance.PartyLedger else 1) or 1

        with transaction.atomic():
            old_party_id = instance.PartyLedger_id
            old_payment_ledger_ids = list(instance.lines.values_list('Ledger_id', flat=True))

            explicit_voucher_type = (
                data.get('voucher_type')
                or data.get('VoucherType')
                or data.get('type')
            )
            if explicit_voucher_type:
                is_customer_receipt = str(explicit_voucher_type).strip().upper() == 'RECEIPT'
            else:
                g_name = (party.Group.GroupName or '').lower() if party.Group else ''
                is_customer_receipt = (
                    party.Group_id == 21
                    or 'debtor' in g_name
                    or 'customer' in g_name
                    or any(a.get('BillType') == 'SALES' for a in allocations_data)
                )

            is_temporary = is_customer_receipt and (
                data.get('is_temporary') is True
                or data.get('IsTemporary') is True
                or str(data.get('status') or data.get('Status') or '').strip().upper() == 'PENDING'
                or (
                    'is_temporary' not in data and 'IsTemporary' not in data
                    and 'status' not in data and 'Status' not in data
                    and str(instance.Status or '').strip().upper() == 'PENDING'
                )
            )

            # Update Payment Header
            instance.PartyLedger_id = party_id
            instance.Amount = amount
            if 'Narration' in data:
                instance.Narration = data.get('Narration') or ''
            if is_temporary:
                instance.Status = 'PENDING'
                instance.PaymentNo = None
                if not instance.ReferenceNumber or not str(instance.ReferenceNumber).upper().startswith('TREC-'):
                    instance.ReferenceNumber = get_next_temp_receipt_number()
            else:
                instance.Status = 'APPROVED'
                if is_customer_receipt and (not instance.PaymentNo or not str(instance.PaymentNo).upper().startswith('REC-')):
                    instance.PaymentNo = get_next_receipt_number()
            custom_payment_date = safe_parse_date(data.get('payment_date') or data.get('PaymentDate') or data.get('Date') or data.get('date'))
            if custom_payment_date:
                dt = timezone.make_aware(datetime.combine(custom_payment_date, datetime.min.time())) if timezone.is_naive(datetime.combine(custom_payment_date, datetime.min.time())) else datetime.combine(custom_payment_date, datetime.min.time())
                instance.CreatedAt = dt
                instance.save(update_fields=['PartyLedger_id', 'Amount', 'Narration', 'Status', 'PaymentNo', 'ReferenceNumber'])
                Payment.objects.filter(pk=instance.pk).update(CreatedAt=dt)
            else:
                instance.save()

            # Clean old dependent vouchers & allocations & lines, restoring any allocated Sales PaidAmount
            vouchers = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=instance.PaymentId)
            for v in vouchers:
                v.lines.all().delete()
            vouchers.delete()

            for line in instance.lines.all():
                for alloc in line.allocations.all():
                    if alloc.BillType == 'SALES' or alloc.BillReference:
                        s = Sales.objects.filter(CompanyId=company_id).filter(
                            Q(SalesNo=alloc.BillReference) | Q(InvoiceNo=alloc.BillReference)
                        ).first()
                        if s:
                            s.PaidAmount = max(Decimal('0.00'), (s.PaidAmount or Decimal('0.00')) - alloc.AllocatedAmount)
                            s.save(update_fields=['PaidAmount'])
                line.allocations.all().delete()

            # Also delete any allocations referencing this Payment/Receipt directly
            BillwiseAllocation.objects.filter(
                Q(ReferenceTable__in=['Payment', 'Receipt'], ReferenceId=instance.PaymentId)
            ).delete()
            instance.lines.all().delete()

            # Recreate lines
            if not lines_data:
                mode = data.get('PaymentMode', 'Cash')
                ledger_id = data.get('PaymentLedgerId')
                if not ledger_id:
                    target_group = 16 if mode == 'Cash' else 17
                    fallback_ledger = Ledger.objects.filter(Group_id=target_group, CompanyId=company_id).first()
                    ledger_id = fallback_ledger.LedgerId if fallback_ledger else party_id

                lines_data = [{
                    'LineNo': 1,
                    'PaymentMode': mode,
                    'LedgerId': ledger_id,
                    'Amount': amount,
                    'InstrumentNumber': data.get('InstrumentNumber'),
                    'InstrumentDate': data.get('InstrumentDate') or None,
                    'TransactionReference': data.get('TransactionReference'),
                    'Narration': data.get('Narration'),
                }]

            created_lines = []
            for idx, l in enumerate(lines_data):
                line_lid = l.get('LedgerId') or data.get('PaymentLedgerId')
                if not line_lid:
                    pm = (l.get('PaymentMode') or data.get('PaymentMode') or 'Cash').lower()
                    target_group = 16 if pm == 'cash' else 17
                    fallback_ledger = Ledger.objects.filter(Group_id=target_group, CompanyId=company_id).first() or Ledger.objects.filter(LedgerId=24 if pm == 'cash' else 56).first()
                    line_lid = fallback_ledger.LedgerId if fallback_ledger else party_id

                p_line = PaymentLine.objects.create(
                    Payment=instance,
                    LineNo=l.get('LineNo', idx + 1),
                    PaymentMode=l.get('PaymentMode', 'Cash'),
                    Ledger_id=line_lid,
                    Amount=Decimal(str(l.get('Amount') or amount)),
                    InstrumentNumber=l.get('InstrumentNumber') or None,
                    InstrumentDate=l.get('InstrumentDate') or None,
                    BankName=l.get('BankName') or None,
                    BankBranch=l.get('BankBranch') or None,
                    ChequeStatus=l.get('ChequeStatus') or None,
                    ClearedDate=l.get('ClearedDate') or None,
                    TransactionReference=l.get('TransactionReference') or None,
                    Narration=l.get('Narration') or None,
                )
                created_lines.append(p_line)

            # Clean old CustomerAdvance if reverting to temporary receipt
            if is_temporary:
                old_advs = CustomerAdvance.objects.filter(Payment=instance)
                for adv in old_advs:
                    for adj in adv.adjustments.select_related('Sales').all():
                        if adj.Sales:
                            adj.Sales.PaidAmount = max(Decimal('0.00'), (adj.Sales.PaidAmount or Decimal('0.00')) - (adj.AdjustmentAmount or Decimal('0.00')))
                            adj.Sales.save(update_fields=['PaidAmount'])
                        adj.delete()
                old_advs.delete()

            # Recreate Billwise Allocations & Accounting Voucher only when approved (not temporary)
            primary_line = created_lines[0]
            alloc_instances = []
            bill_alloc_sum = Decimal('0.00')
            explicit_adv_sum = Decimal('0.00')

            if not is_temporary:
                for alloc in allocations_data:
                    alloc_amt = Decimal(str(alloc.get('AllocatedAmount') or 0))
                    if alloc_amt > 0:
                        b_ref = alloc.get('BillReference')
                        b_type = alloc.get('BillType')
                        if b_ref == 'CUSTOMER ADVANCE' or b_type == 'ADVANCE':
                            explicit_adv_sum += alloc_amt
                            b_type = 'ADVANCE'
                            b_ref = 'CUSTOMER ADVANCE'
                        else:
                            bill_alloc_sum += alloc_amt
                            if not b_type:
                                if b_ref == 'OPENING' or alloc.get('PurchaseId') == 0 or LedgerLine.objects.filter(Ledger_id=party_id, BillNo=b_ref).exists():
                                    b_type = 'OPENING'
                                elif is_customer_receipt or Sales.objects.filter(CustomerLedger_id=party_id, SalesNo=b_ref).exists():
                                    b_type = 'SALES'
                                else:
                                    b_type = 'PURCHASE'

                        ba = BillwiseAllocation.objects.create(
                            PaymentLine=primary_line,
                            ReceiptLineId=None,
                            ReferenceTable='Receipt' if is_customer_receipt else 'Payment',
                            ReferenceId=instance.PaymentId,
                            BillType=b_type,
                            BillReference=b_ref,
                            BillDate=alloc.get('BillDate') or None,
                            DueDate=alloc.get('DueDate') or None,
                            AllocationType=alloc.get('AllocationType', 'Advance' if b_type == 'ADVANCE' else 'Against Reference'),
                            AllocatedAmount=alloc_amt,
                            CompanyId=company_id,
                        )
                        alloc_instances.append((ba, b_type, b_ref, alloc_amt))

                # Auto-calculate Customer Advance for any unallocated receipt balance in update
                advance_amt = Decimal('0.00')
                if is_customer_receipt:
                    if explicit_adv_sum > Decimal('0.00'):
                        advance_amt = explicit_adv_sum
                    elif amount > bill_alloc_sum:
                        advance_amt = amount - bill_alloc_sum

                    if advance_amt > Decimal('0.00') and explicit_adv_sum <= Decimal('0.00'):
                        ba = BillwiseAllocation.objects.create(
                            PaymentLine=primary_line,
                            ReceiptLineId=None,
                            ReferenceTable='Receipt',
                            ReferenceId=instance.PaymentId,
                            BillType='ADVANCE',
                            BillReference='CUSTOMER ADVANCE',
                            BillDate=custom_payment_date or instance.CreatedAt.date(),
                            DueDate=None,
                            AllocationType='Advance',
                            AllocatedAmount=advance_amt,
                            CompanyId=company_id,
                        )
                        alloc_instances.append((ba, 'ADVANCE', 'CUSTOMER ADVANCE', advance_amt))

                    existing_adv = CustomerAdvance.objects.filter(Payment=instance).first()
                    if existing_adv:
                        utilized = existing_adv.TotalAmount - existing_adv.RemainingAmount
                        if advance_amt < utilized:
                            raise ValueError(f"Cannot reduce receipt: ₹{utilized:,.2f} of advance already adjusted against sales.")
                        existing_adv.TotalAmount = advance_amt
                        existing_adv.RemainingAmount = advance_amt - utilized
                        existing_adv.Status = 'ACTIVE' if existing_adv.RemainingAmount > Decimal('0.00') else 'UTILIZED'
                        existing_adv.CustomerLedger = party
                        if custom_payment_date:
                            existing_adv.AdvanceDate = custom_payment_date
                        existing_adv.save()
                    elif advance_amt > Decimal('0.00'):
                        CustomerAdvance.objects.create(
                            CompanyId=company_id,
                            CustomerLedger=party,
                            Payment=instance,
                            AdvanceNo=f"ADV-{instance.PaymentId:04d}",
                            AdvanceDate=custom_payment_date or instance.CreatedAt.date(),
                            TotalAmount=advance_amt,
                            RemainingAmount=advance_amt,
                            Status='ACTIVE',
                            Narration=f"Advance from {party.LedgerName} via Receipt #{instance.PaymentId}",
                        )

                # Build narrative string detailing allocated bills
                alloc_narr_parts = []
                for _, b_type, b_ref, b_amt in alloc_instances:
                    if b_type == 'ADVANCE' or b_ref == 'CUSTOMER ADVANCE':
                        alloc_narr_parts.append(f"Customer Advance (₹{b_amt:,.2f})")
                    else:
                        alloc_narr_parts.append(f"Agst Ref: {b_ref} (₹{b_amt:,.2f})")
                alloc_summary = f" [{', '.join(alloc_narr_parts)}]" if alloc_narr_parts else ""

                # Recreate Accounting Voucher
                vch_type = 'RECEIPT' if is_customer_receipt else 'PAYMENT'
                vch_prefix = 'REC' if is_customer_receipt else 'PAY'
                action_desc = f"Receipt #{instance.PaymentId} from {instance.PartyLedger.LedgerName}{alloc_summary}" if is_customer_receipt else f"Payment #{instance.PaymentId} to {instance.PartyLedger.LedgerName}{alloc_summary}"

                vch_no = f"{vch_prefix}-VCH-{instance.PaymentId}"
                v_seq = 1
                while Voucher.objects.filter(CompanyId=company_id, VoucherType=vch_type, VoucherNo=vch_no).exclude(ReferenceTable='Payment', ReferenceId=instance.PaymentId).exists():
                    vch_no = f"{vch_prefix}-VCH-{instance.PaymentId}-{v_seq}"
                    v_seq += 1

                voucher_narration = data.get('Narration') or action_desc
                if alloc_summary and alloc_summary not in voucher_narration:
                    voucher_narration = f"{voucher_narration}{alloc_summary}"

                voucher = Voucher.objects.create(
                    VoucherNo=vch_no,
                    VoucherDate=custom_payment_date or instance.CreatedAt.date(),
                    VoucherType=vch_type,
                    ReferenceTable='Payment',
                    ReferenceId=instance.PaymentId,
                    CompanyId=company_id,
                    Narration=voucher_narration,
                    IsCancelled=False,
                )

                if is_customer_receipt:
                    for idx, p_line in enumerate(created_lines):
                        VoucherLine.objects.create(
                            Voucher=voucher,
                            LineNo=idx + 1,
                            Ledger_id=p_line.Ledger_id,
                            DebitAmount=p_line.Amount,
                            CreditAmount=Decimal('0.00'),
                            Narration=f"{p_line.PaymentMode} receipt from {instance.PartyLedger.LedgerName}",
                        )
                    cust_vl = VoucherLine.objects.create(
                        Voucher=voucher,
                        LineNo=len(created_lines) + 1,
                        Ledger_id=party_id,
                        DebitAmount=Decimal('0.00'),
                        CreditAmount=amount,
                        Narration=f"Collection from {instance.PartyLedger.LedgerName}{alloc_summary}",
                    )

                    for ba, b_type, b_ref, alloc_amt in alloc_instances:
                        ba.ReceiptLineId = cust_vl.VoucherLineId
                        ba.save(update_fields=['ReceiptLineId'])

                        if (b_type == 'SALES' or b_ref) and b_ref not in ['CUSTOMER ADVANCE', 'ADVANCE']:
                            matched_sale = Sales.objects.filter(
                                CompanyId=company_id, CustomerLedger_id=party_id
                            ).filter(
                                Q(SalesNo=b_ref) | Q(InvoiceNo=b_ref)
                            ).first()
                            if matched_sale:
                                curr_paid = matched_sale.PaidAmount or Decimal('0.00')
                                matched_sale.PaidAmount = min(matched_sale.GrandTotal, curr_paid + alloc_amt)
                                matched_sale.save(update_fields=['PaidAmount'])
                else:
                    VoucherLine.objects.create(
                        Voucher=voucher,
                        LineNo=1,
                        Ledger_id=party_id,
                        DebitAmount=amount,
                        CreditAmount=Decimal('0.00'),
                        Narration=f"Payment to {instance.PartyLedger.LedgerName}{alloc_summary}",
                    )
                    for idx, p_line in enumerate(created_lines):
                        VoucherLine.objects.create(
                            Voucher=voucher,
                            LineNo=idx + 2,
                            Ledger_id=p_line.Ledger_id,
                            DebitAmount=Decimal('0.00'),
                            CreditAmount=p_line.Amount,
                            Narration=f"{p_line.PaymentMode} payment",
                        )

            # Sync Ledger Balances (both old and new ledgers)
            all_ledgers = set([old_party_id, party_id] + old_payment_ledger_ids + [p.Ledger_id for p in created_lines])
            sync_ledger_balances(*all_ledgers)

        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
        except Exception:
            return Response({'detail': 'Payment/Receipt voucher not found or already deleted.'}, status=status.HTTP_404_NOT_FOUND)

        # Protect collection receipts connected to an active driver shift that is currently in progress
        if instance.DeliveryNoteId and instance.DeliveryNoteId > 0:
            active_shift = DeliveryNote.objects.filter(
                pk=instance.DeliveryNoteId,
                Status__in=['LOADED', 'PENDING_APPROVAL']
            ).first()
            if active_shift and request.query_params.get('force') != 'true':
                return Response({'detail': 'Cannot delete collection receipt while driver shift is actively in progress.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = getattr(request.user, 'CompanyId', 1) or (instance.PartyLedger.CompanyId if instance.PartyLedger else 1) or 1

        try:
            with transaction.atomic():
                party_id = instance.PartyLedger_id
                payment_ledger_ids = list(instance.lines.values_list('Ledger_id', flat=True))
                line_ids = list(instance.lines.values_list('PaymentLineId', flat=True))

                # Unlink any route expenses
                RouteExpense.objects.filter(Payment=instance).update(Payment=None)

                # Reverse any customer advance adjustments applied to sales invoices
                advances = CustomerAdvance.objects.filter(Payment=instance)
                for adv in advances:
                    for adj in adv.adjustments.all():
                        s = adj.Sales
                        if s:
                            s.PaidAmount = max(Decimal('0.00'), (s.PaidAmount or Decimal('0.00')) - adj.AdjustmentAmount)
                            s.save(update_fields=['PaidAmount'])
                            Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Sales', ReferenceId=s.SalesId).delete()
                            from .sales import post_sale_voucher
                            post_sale_voucher(s, company_id)
                        adj.delete()
                advances.delete()

                # Delete accounting vouchers & lines
                vouchers = Voucher.objects.filter(
                    Q(ReferenceTable__in=['Payment', 'Receipt'], ReferenceId=instance.PaymentId) |
                    Q(VoucherNo__in=[f"REC-VCH-{instance.PaymentId}", f"PAY-VCH-{instance.PaymentId}"]),
                    CompanyId=company_id
                )
                for v in vouchers:
                    v.lines.all().delete()
                vouchers.delete()

                # Delete billwise allocations and restore Sales.PaidAmount or Purchase.PaidAmount
                for line in instance.lines.all():
                    for alloc in line.allocations.all():
                        if alloc.BillType == 'SALES' or (alloc.BillReference and not alloc.BillType):
                            s = Sales.objects.filter(CompanyId=company_id).filter(
                                Q(SalesNo=alloc.BillReference) | Q(InvoiceNo=alloc.BillReference)
                            ).first()
                            if s:
                                s.PaidAmount = max(Decimal('0.00'), (s.PaidAmount or Decimal('0.00')) - alloc.AllocatedAmount)
                                s.save(update_fields=['PaidAmount'])
                                Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Sales', ReferenceId=s.SalesId).delete()
                                from .sales import post_sale_voucher
                            post_sale_voucher(s, company_id)
                        elif alloc.BillType == 'PURCHASE':
                            p = Purchase.objects.filter(CompanyId=company_id).filter(
                                Q(PurchaseNo=alloc.BillReference) | Q(InvoiceNo=alloc.BillReference)
                            ).first()
                            if p and hasattr(p, 'PaidAmount'):
                                p.PaidAmount = max(Decimal('0.00'), (p.PaidAmount or Decimal('0.00')) - alloc.AllocatedAmount)
                                p.save(update_fields=['PaidAmount'])
                    line.allocations.all().delete()

                # Also delete any allocations referencing this Payment/Receipt directly
                BillwiseAllocation.objects.filter(
                    Q(PaymentLine_id__in=line_ids) |
                    Q(ReceiptLineId__in=line_ids) |
                    Q(ReferenceTable__in=['Payment', 'Receipt'], ReferenceId=instance.PaymentId)
                ).delete()

                # Delete lines & payment
                instance.lines.all().delete()
                instance.delete()

                # Sync ledger balances directly from remaining voucher lines
                sync_ledger_balances(party_id, *payment_ledger_ids)

                # Safely synchronize sequences for Payment, PaymentLine, and BillwiseAllocation
                try:
                    from django.db import connection
                    with connection.cursor() as cursor:
                        for tbl, col, seq in [
                            ('Payment', 'PaymentId', 'Payment_PaymentId_seq'),
                            ('PaymentLine', 'PaymentLineId', 'PaymentLine_PaymentLineId_seq'),
                            ('BillwiseAllocation', 'BillwiseAllocationId', 'BillwiseAllocation_BillwiseAllocationId_seq'),
                        ]:
                            cursor.execute(f'SELECT COALESCE(MAX("{col}"), 0) FROM "{tbl}"')
                            m = cursor.fetchone()[0]
                            if m > 0:
                                cursor.execute(f'SELECT setval(\'"{seq}"\', {m}, true);')
                            else:
                                cursor.execute(f'SELECT setval(\'"{seq}"\', 1, false);')
                except Exception:
                    pass

            return Response(status=status.HTTP_204_NO_CONTENT)
        except Exception as e:
            return Response({'detail': f'Failed to delete receipt voucher: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)


