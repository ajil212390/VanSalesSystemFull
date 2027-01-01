from ._shared import *

from .payments import (
    allocate_receipt_to_pending_bills_or_advance, cleanup_payment_records,
    find_and_remove_payments_for_sale, sync_sales_billwise_allocation,
    get_next_receipt_number, get_next_temp_receipt_number,
    get_route_invoice_prefix, generate_next_sequential_invoice_no,
)

def rollback_sale_advance_adjustments(sale):
    """
    Rolls back any customer advances adjusted against this sale invoice.
    Restores the advance remaining amount and sets its status back to ACTIVE.
    """
    adjustments = AdvanceAdjustment.objects.filter(Sales=sale).select_related('Advance')
    for adj in adjustments:
        adv = adj.Advance
        if adv:
            adv.RemainingAmount += adj.AdjustmentAmount
            adv.Status = 'ACTIVE'
            adv.save(update_fields=['RemainingAmount', 'Status', 'UpdatedAt'])
    adjustments.delete()


def get_or_create_walkin_customer_ledger(company_id=1):
    """
    Returns a dedicated 'Walk-in Customer' ledger under Sundry Debtors for
    direct/ad-hoc walk-in sales so they never post onto an unrelated real customer.
    """
    walkin = (
        Ledger.objects.filter(
            CompanyId=company_id,
            LedgerName__iexact='Walk-in Customer'
        ).first()
        or Ledger.objects.filter(
            CompanyId=company_id,
            LedgerName__iexact='Walk-in / Direct Customer'
        ).first()
        or Ledger.objects.filter(
            CompanyId=company_id,
            LedgerName__iexact='Direct Customer'
        ).first()
    )
    if walkin:
        return walkin

    debtor_group = (
        Group.objects.filter(GroupId=21).first()
        or Group.objects.filter(GroupName__icontains='Sundry Debtors').first()
        or Group.objects.filter(GroupName__icontains='debtor').first()
    )
    if not debtor_group:
        return (
            Ledger.objects.filter(CompanyId=company_id, LedgerName__icontains='Cash').first()
            or Ledger.objects.filter(CompanyId=company_id).first()
        )

    safe_sync_sequence('Ledger', 'LedgerId')
    return Ledger.objects.create(
        CompanyId=company_id,
        LedgerName='Walk-in Customer',
        Group=debtor_group,
        OpeningBalance=Decimal('0.00'),
        OpeningBalanceType='DR',
    )


def get_or_create_connection_charge_product(company_id=1):
    """
    Returns a service Product for 'Connection Charge' so connection/fitting
    lines on package sales are never silently dropped from invoices or vouchers.
    """
    existing = (
        Product.objects.filter(CompanyId=company_id).filter(
            Q(ProductName__icontains='Connection Charge')
            | Q(ProductName__icontains='Connection Fee')
            | Q(ProductName__icontains='Fitting')
            | Q(ProductName__icontains='Installation')
        ).first()
        or Product.objects.filter(
            Q(ProductName__icontains='Connection Charge')
            | Q(ProductName__icontains='Connection Fee')
            | Q(ProductName__icontains='Fitting')
            | Q(ProductName__icontains='Installation')
        ).first()
    )
    if existing:
        return existing

    srv_cat = (
        Category.objects.filter(CompanyId=company_id, CategoryName__icontains='Service').first()
        or Category.objects.filter(CategoryName__icontains='Service').first()
    )
    if not srv_cat:
        safe_sync_sequence('Category', 'CategoryId')
        srv_cat = Category.objects.create(CompanyId=company_id, CategoryName='Services')

    nos_unit = (
        Unit.objects.filter(CompanyId=company_id, UnitName__iexact='NOS').first()
        or Unit.objects.filter(UnitName__iexact='NOS').first()
        or Unit.objects.filter(CompanyId=company_id).first()
        or Unit.objects.first()
    )
    if not nos_unit:
        safe_sync_sequence('Unit', 'UnitId')
        nos_unit = Unit.objects.create(CompanyId=company_id, UnitName='NOS', IsActive=True)

    safe_sync_sequence('Product', 'ProductId')
    return Product.objects.create(
        CompanyId=company_id,
        ProductCode='SRV-CONN',
        ProductName='Connection Charge',
        AppProductName='Connection Charge',
        Category=srv_cat,
        Unit=nos_unit,
        HSNCode='998719',
        GSTPercentage=Decimal('0.00'),
        IsActive=True,
    )


def get_or_create_connection_charge_ledger(company_id=1):
    """
    Returns a dedicated 'Connection Charge Income' ledger under an Income group
    so connection/fitting charges are tracked separately from product sales.
    """
    existing = (
        Ledger.objects.filter(CompanyId=company_id, LedgerName__iexact='Connection Charge Income').first()
        or Ledger.objects.filter(CompanyId=company_id, LedgerName__iexact='Connection Charges').first()
        or Ledger.objects.filter(CompanyId=company_id, LedgerName__iexact='Connection Charge').first()
        or Ledger.objects.filter(CompanyId=company_id, LedgerName__icontains='Connection Charge').first()
    )
    if existing:
        return existing

    income_group = (
        Group.objects.filter(GroupName__icontains='Direct Income').first()
        or Group.objects.filter(GroupName__icontains='Indirect Income').first()
        or Group.objects.filter(Nature='Income').first()
        or Group.objects.filter(GroupName__icontains='Sales').first()
    )
    if not income_group:
        return None

    safe_sync_sequence('Ledger', 'LedgerId')
    return Ledger.objects.create(
        CompanyId=company_id,
        LedgerName='Connection Charge Income',
        Group=income_group,
        OpeningBalance=Decimal('0.00'),
        OpeningBalanceType='CR',
    )


def post_sale_voucher(sale, company_id=1, sync_balances=True):
    """
    Creates or updates the double-entry accounting vouchers for an approved sale:
    1. Sales Voucher (SALE-...): Dr Customer Ledger, Cr Sales Account, Cr GST Output.
       Strictly balanced (Total Debit == Total Credit == Gross Bill).
       Appears in Voucher table.
    2. Customer Receipt (REC-...) & Payment record:
       When payment was received on spot (PaidAmount > 0):
       - Payment record in Payment table (visible in /receipts section).
       - Receipt Voucher (REC-...) in Voucher table: Dr Cash/Bank, Cr Customer.
       - BillwiseAllocation linking Receipt to Sales invoice.
    3. Guarantees 100% strict double-entry balance and consistency across
       Voucher table, Receipts section, and Customer Ledgers.
    """
    affected_ledgers = set()

    if not sale.IsApproved or sale.Status == 'CANCELLED':
        # Clean up Sales voucher
        old_vch = Voucher.objects.filter(
            CompanyId=company_id,
            ReferenceTable='Sales',
            ReferenceId=sale.SalesId
        ).first()
        if old_vch:
            affected_ledgers.update(old_vch.lines.values_list('Ledger_id', flat=True))
            old_vch.lines.all().delete()
            old_vch.delete()

        # Clean up associated Payment, Payment voucher, and BillwiseAllocation
        affected_ledgers.update(
            find_and_remove_payments_for_sale(sale, company_id=company_id, delete_record=True)
        )
        BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=sale.SalesId).delete()

        if sync_balances and affected_ledgers:
            sync_ledger_balances(*affected_ledgers)
        return None

    gross_bill = Decimal(str(sale.GrandTotal or 0))
    paid_amt = Decimal(str(sale.PaidAmount or 0))
    sales_no_str = str(sale.SalesNo or '')

    # Pure Empty Return Voucher (EMTRTN): zero monetary value, no accounting voucher needed
    if sales_no_str.startswith('EMTRTN-') or (gross_bill <= Decimal('0.00') and paid_amt <= Decimal('0.00')):
        old_vch = Voucher.objects.filter(
            CompanyId=company_id,
            ReferenceTable='Sales',
            ReferenceId=sale.SalesId
        ).first()
        if old_vch:
            affected_ledgers.update(old_vch.lines.values_list('Ledger_id', flat=True))
            old_vch.lines.all().delete()
            old_vch.delete()
            if sync_balances and affected_ledgers:
                sync_ledger_balances(*affected_ledgers)
        return None

    is_money_receipt = sales_no_str.startswith('RCPT-') or (gross_bill <= Decimal('0.00') and paid_amt > Decimal('0.00'))

    # Determine valid sale date
    sale_date = sale.SalesDate
    if not sale_date:
        c_at = getattr(sale, 'CreatedAt', None)
        sale_date = c_at.date() if isinstance(c_at, datetime) else date.today()

    # Resolve Ledgers safely (route walk-in/direct sales to dedicated 'Walk-in Customer' ledger)
    customer = sale.CustomerLedger
    if not customer:
        customer = get_or_create_walkin_customer_ledger(company_id)

    pm = (sale.PaymentMethod or 'CASH').upper()
    cash_led = (
        Ledger.objects.filter(LedgerId=24).first() or
        Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Cash').first() or
        Ledger.objects.filter(Group__GroupName__icontains='Cash').first()
    )

    pg_bank_led = None
    if sale.RouteVehicleDriver and sale.RouteVehicleDriver.PaymentGroup and sale.RouteVehicleDriver.PaymentGroup.BankLedger:
        pg_bank_led = sale.RouteVehicleDriver.PaymentGroup.BankLedger
    elif sale.DriverName:
        rvd_match = RouteVehicleDriver.objects.filter(Driver__DriverName=sale.DriverName, IsActive=True).first()
        if rvd_match and rvd_match.PaymentGroup and rvd_match.PaymentGroup.BankLedger:
            pg_bank_led = rvd_match.PaymentGroup.BankLedger

    bank_led = (
        pg_bank_led or
        Ledger.objects.filter(LedgerId=56).first() or
        Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Bank').first() or
        Ledger.objects.filter(Group__GroupName__icontains='Bank').first()
    )

    sales_led = (
        Ledger.objects.filter(CompanyId=company_id, Group__GroupName__icontains='Sales').first() or
        Ledger.objects.filter(LedgerId=20).first() or
        Ledger.objects.filter(Group__GroupName='Sales Accounts').first() or
        Ledger.objects.filter(LedgerName__icontains='Sales').first() or
        Ledger.objects.filter(Group__Nature='Income').first()
    )

    cgst_led = (
        Ledger.objects.filter(LedgerId=22).first() or
        Ledger.objects.filter(CompanyId=company_id, LedgerName__icontains='CGST Output').first() or
        Ledger.objects.filter(LedgerName__icontains='CGST Output').first()
    )
    sgst_led = (
        Ledger.objects.filter(LedgerId=23).first() or
        Ledger.objects.filter(CompanyId=company_id, LedgerName__icontains='SGST Output').first() or
        Ledger.objects.filter(LedgerName__icontains='SGST Output').first()
    )
    igst_led = (
        Ledger.objects.filter(LedgerId=35).first() or
        Ledger.objects.filter(CompanyId=company_id, LedgerName__icontains='IGST Output').first() or
        Ledger.objects.filter(LedgerName__icontains='IGST Output').first()
    )

    cash_or_bank = bank_led if ('UPI' in pm or 'BANK' in pm or 'ONLINE' in pm or 'CARD' in pm) else (cash_led or bank_led)

    tax = Decimal(str(sale.TaxAmount or 0))
    subtotal = Decimal(str(sale.SubTotal or 0))
    if subtotal <= Decimal('0.00') and gross_bill > Decimal('0.00'):
        subtotal = max(Decimal('0.00'), gross_bill - tax)

    is_intra = (not customer or not customer.StateId or customer.StateId in [12, 32])

    sales_voucher = None

    # ==========================================
    # 1. SALES VOUCHER (Invoice Double-Entry)
    # Dr Customer Ledger (Gross Bill)
    # Cr Sales Account (SubTotal)
    # Cr CGST / SGST / IGST (Tax)
    # ==========================================
    if gross_bill > Decimal('0.00') and not is_money_receipt:
        sales_voucher = Voucher.objects.filter(
            CompanyId=company_id,
            ReferenceTable='Sales',
            ReferenceId=sale.SalesId
        ).first()

        cust_label = customer.LedgerName if customer else 'Customer'
        bill_ref = sale.InvoiceNo or sale.SalesNo
        s_narr = f"Sales Invoice {bill_ref} - {cust_label}"

        if not sales_voucher:
            safe_sync_sequence('Voucher', 'VoucherId')
            base_vno = f"SALE-{sale.SalesNo}"[:50]
            v_no = base_vno
            cnt = 1
            while Voucher.objects.filter(CompanyId=company_id, VoucherNo=v_no).exists():
                v_no = f"SALE-{sale.SalesNo}-{cnt}"[:50]
                cnt += 1
            sales_voucher = Voucher.objects.create(
                CompanyId=company_id,
                VoucherNo=v_no,
                VoucherDate=sale_date,
                VoucherType='SALES',
                ReferenceTable='Sales',
                ReferenceId=sale.SalesId,
                Narration=s_narr,
                IsCancelled=False,
            )
        else:
            sales_voucher.VoucherDate = sale_date
            sales_voucher.VoucherType = 'SALES'
            sales_voucher.Narration = s_narr
            sales_voucher.save(update_fields=['VoucherDate', 'VoucherType', 'Narration'])
            affected_ledgers.update(sales_voucher.lines.values_list('Ledger_id', flat=True))
            sales_voucher.lines.all().delete()

        safe_sync_sequence('VoucherLine', 'VoucherLineId')

        # Build detailed item narrative & separate Connection Charge taxable amount
        prod_items = []
        conn_charge_taxable = Decimal('0.00')
        for line in sale.lines.select_related('Product', 'Product__Category', 'Unit').all():
            pname = line.Product.ProductName if line.Product else (line.ProductName or 'LPG Cylinder')
            q_num = int(line.Quantity) if line.Quantity == int(line.Quantity) else line.Quantity
            u_str = f" {line.Unit.UnitName}" if line.Unit and line.Unit.UnitName else " NOS"
            l_amt_dec = Decimal(str(getattr(line, 'Total', getattr(line, 'TotalAmount', 0)) or 0))
            l_tax_dec = Decimal(str(getattr(line, 'TaxAmount', 0) or 0))
            prod_items.append(f"{pname} ({q_num}{u_str} @ Rs. {float(l_amt_dec):,.2f})")

            cat_n = line.Product.Category.CategoryName.lower() if (line.Product and line.Product.Category) else ''
            p_n = (pname or '').lower()
            is_conn_srv = any(k in p_n for k in ('connection charge', 'connection fee', 'fitting', 'installation', 'labor', 'labour')) or ('service' in cat_n)
            if is_conn_srv and l_amt_dec > Decimal('0.00'):
                conn_charge_taxable += max(Decimal('0.00'), l_amt_dec - l_tax_dec)

        if len(prod_items) == 1:
            line_narr = f"Sales: {prod_items[0]}"
        elif len(prod_items) > 1:
            line_narr = "Sales:\n" + "\n".join(f"• {it}" for it in prod_items)
        else:
            line_narr = f"Sales Invoice #{bill_ref}"

        # Line 1: Debit Customer for gross bill
        v_line = 1
        target_cust = customer or cash_or_bank
        if target_cust:
            affected_ledgers.add(target_cust.LedgerId)
            VoucherLine.objects.create(
                Voucher=sales_voucher, LineNo=v_line, Ledger=target_cust,
                DebitAmount=gross_bill, CreditAmount=Decimal('0.00'),
                Narration=line_narr
            )
            v_line += 1

        # Credit Taxes
        tax_credited = Decimal('0.00')
        if is_intra:
            half_tax = (tax / Decimal('2.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            other_half = (tax - half_tax).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            if half_tax > 0 and cgst_led:
                affected_ledgers.add(cgst_led.LedgerId)
                VoucherLine.objects.create(
                    Voucher=sales_voucher, LineNo=v_line, Ledger=cgst_led,
                    DebitAmount=Decimal('0.00'), CreditAmount=half_tax,
                    Narration=f"CGST Output {sale.SalesNo}"
                )
                tax_credited += half_tax
                v_line += 1
            if other_half > 0 and sgst_led:
                affected_ledgers.add(sgst_led.LedgerId)
                VoucherLine.objects.create(
                    Voucher=sales_voucher, LineNo=v_line, Ledger=sgst_led,
                    DebitAmount=Decimal('0.00'), CreditAmount=other_half,
                    Narration=f"SGST Output {sale.SalesNo}"
                )
                tax_credited += other_half
                v_line += 1
        else:
            if tax > 0 and igst_led:
                affected_ledgers.add(igst_led.LedgerId)
                VoucherLine.objects.create(
                    Voucher=sales_voucher, LineNo=v_line, Ledger=igst_led,
                    DebitAmount=Decimal('0.00'), CreditAmount=tax,
                    Narration=f"IGST Output {sale.SalesNo}"
                )
                tax_credited += tax
                v_line += 1

        # Line 2+: Credit Connection Charge Income (if any) & Sales Account for balanced taxable total
        cr_sales_amt = gross_bill - tax_credited
        cr_conn_amt = min(cr_sales_amt, conn_charge_taxable.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)) if conn_charge_taxable > Decimal('0.00') else Decimal('0.00')
        if cr_conn_amt > Decimal('0.00'):
            conn_led = get_or_create_connection_charge_ledger(company_id) or sales_led or customer
            if conn_led:
                affected_ledgers.add(conn_led.LedgerId)
                VoucherLine.objects.create(
                    Voucher=sales_voucher, LineNo=v_line, Ledger=conn_led,
                    DebitAmount=Decimal('0.00'), CreditAmount=cr_conn_amt,
                    Narration=f"Connection Charge {sale.SalesNo}"
                )
                v_line += 1
                cr_sales_amt -= cr_conn_amt

        target_sales = sales_led or customer
        if cr_sales_amt > Decimal('0.00') and target_sales:
            affected_ledgers.add(target_sales.LedgerId)
            VoucherLine.objects.create(
                Voucher=sales_voucher, LineNo=v_line, Ledger=target_sales,
                DebitAmount=Decimal('0.00'), CreditAmount=cr_sales_amt,
                Narration=f"Sales Taxable {sale.SalesNo}"
            )
            v_line += 1
    elif is_money_receipt:
        # If pure money receipt, ensure no old sales invoice voucher lingers
        old_vch = Voucher.objects.filter(
            CompanyId=company_id,
            ReferenceTable='Sales',
            ReferenceId=sale.SalesId
        ).first()
        if old_vch:
            affected_ledgers.update(old_vch.lines.values_list('Ledger_id', flat=True))
            old_vch.lines.all().delete()
            old_vch.delete()

    # ==========================================
    # 2. CUSTOMER RECEIPT & RECEIPT VOUCHER
    # When cash/bank was collected on spot:
    # 1. Payment model (shows in /receipts)
    # 2. Receipt Voucher (REC-...) (shows in Voucher table)
    #    Dr Cash / Bank
    #    Cr Customer Ledger
    # 3. BillwiseAllocation linking Receipt to Sales
    # ==========================================
    adj_from_advance = AdvanceAdjustment.objects.filter(Sales=sale).aggregate(tot=Sum('AdjustmentAmount'))['tot'] or Decimal('0.00')
    cash_paid_spot = max(Decimal('0.00'), paid_amt - adj_from_advance)

    if cash_paid_spot > 0 and customer:
        bill_ref = sale.InvoiceNo or sale.SalesNo
        receipt_title = "Van Collection Receipt" if is_money_receipt else f"Sales Receipt for {bill_ref}"
        pay_narr = f"{receipt_title} | Driver: {sale.DriverName or ''} | Route: {sale.RouteName or ''}"

        safe_sync_sequence('Payment', 'PaymentId')
        pay_rec_filter = Q(PartyLedger=customer, PartyLedger__CompanyId=company_id)
        ref_filter = Q(Narration__icontains=sale.SalesNo)
        if sale.InvoiceNo:
            ref_filter |= Q(Narration__icontains=sale.InvoiceNo)
        pay_rec = Payment.objects.filter(pay_rec_filter & ref_filter).first()

        assigned_rec_no = None
        if sale.IsApproved:
            if pay_rec and pay_rec.PaymentNo and str(pay_rec.PaymentNo).startswith('REC-'):
                assigned_rec_no = pay_rec.PaymentNo
            else:
                assigned_rec_no = get_next_receipt_number()

        if not pay_rec:
            pay_rec = Payment.objects.create(
                PartyLedger=customer,
                Amount=cash_paid_spot,
                Narration=pay_narr,
                PaymentNo=assigned_rec_no,
                ReferenceNumber=get_next_temp_receipt_number() if not sale.IsApproved else None,
                Status='APPROVED' if sale.IsApproved else 'PENDING',
                DeliveryNoteId=sale.RouteTripId,
                GodownId=sale.GodownId,
            )
        else:
            pay_rec.PartyLedger = customer
            pay_rec.Amount = cash_paid_spot
            pay_rec.Narration = pay_narr
            if sale.RouteTripId and not pay_rec.DeliveryNoteId:
                pay_rec.DeliveryNoteId = sale.RouteTripId
            if sale.IsApproved:
                pay_rec.Status = 'APPROVED'
                if assigned_rec_no:
                    pay_rec.PaymentNo = assigned_rec_no
            pay_rec.save()

        if sale_date:
            dt = timezone.make_aware(datetime.combine(sale_date, datetime.min.time())) if timezone.is_naive(datetime.combine(sale_date, datetime.min.time())) else datetime.combine(sale_date, datetime.min.time())
            Payment.objects.filter(pk=pay_rec.pk).update(CreatedAt=dt)

        # Check existing lines before deleting to preserve split if already recorded
        prev_c_split = Decimal('0.00')
        prev_u_split = Decimal('0.00')
        for ex_l in pay_rec.lines.all():
            m_l = (ex_l.PaymentMode or '').upper()
            if m_l == 'CASH':
                prev_c_split += ex_l.Amount
            elif m_l in ['BANK', 'UPI', 'ONLINE']:
                prev_u_split += ex_l.Amount

        # Rebuild Payment Lines & Billwise Allocations cleanly
        BillwiseAllocation.objects.filter(ReferenceTable='Receipt', ReferenceId=pay_rec.PaymentId).delete()
        pay_rec.lines.all().delete()
        safe_sync_sequence('PaymentLine', 'PaymentLineId')
        safe_sync_sequence('BillwiseAllocation', 'BillwiseAllocationId')

        # Split check
        c_split = Decimal('0.00')
        u_split = Decimal('0.00')
        if pm == 'SPLIT' and (cash_led or bank_led):
            c_m = re.search(r'Cash[:\s\-\=]+[₹Rs\.]*\s*([\d,]+\.?\d*)', sale.Notes or '', re.IGNORECASE)
            u_m = re.search(r'(?:UPI|Bank|Online)[:\s\-\=]+[₹Rs\.]*\s*([\d,]+\.?\d*)', sale.Notes or '', re.IGNORECASE)
            c_split = Decimal(c_m.group(1).replace(',', '')) if c_m else Decimal('0.00')
            u_split = Decimal(u_m.group(1).replace(',', '')) if u_m else Decimal('0.00')
            if c_split <= Decimal('0.00') and u_split <= Decimal('0.00'):
                if prev_c_split > Decimal('0.00') or prev_u_split > Decimal('0.00'):
                    c_split = prev_c_split
                    u_split = prev_u_split
                else:
                    # Fallback 50/50 split so it never turns into 100% Cash
                    c_split = (cash_paid_spot / Decimal('2.00')).quantize(Decimal('0.01'))
                    u_split = cash_paid_spot - c_split
            elif c_split > Decimal('0.00') and u_split <= Decimal('0.00') and cash_paid_spot > c_split:
                u_split = cash_paid_spot - c_split
            elif u_split > Decimal('0.00') and c_split <= Decimal('0.00') and cash_paid_spot > u_split:
                c_split = cash_paid_spot - u_split

            if (c_split + u_split) != cash_paid_spot and (c_split > 0 or u_split > 0):
                if c_split > 0:
                    u_split = max(Decimal('0.00'), cash_paid_spot - c_split)
                else:
                    c_split = max(Decimal('0.00'), cash_paid_spot - u_split)

            if c_split > 0 and cash_led:
                pl1 = PaymentLine.objects.create(
                    Payment=pay_rec, LineNo=1, PaymentMode='Cash',
                    Ledger=cash_led, Amount=c_split, Narration=f"Cash Split for {bill_ref}"
                )
                BillwiseAllocation.objects.create(
                    PaymentLine=pl1, ReferenceTable='Receipt', ReferenceId=pay_rec.PaymentId,
                    BillType='SALES', BillReference=bill_ref, BillDate=sale_date,
                    AllocationType='Against Reference', AllocatedAmount=c_split, CompanyId=company_id
                )
            if u_split > 0 and bank_led:
                pl2 = PaymentLine.objects.create(
                    Payment=pay_rec, LineNo=2, PaymentMode='Bank',
                    Ledger=bank_led, Amount=u_split, Narration=f"UPI Split for {bill_ref}"
                )
                BillwiseAllocation.objects.create(
                    PaymentLine=pl2, ReferenceTable='Receipt', ReferenceId=pay_rec.PaymentId,
                    BillType='SALES', BillReference=bill_ref, BillDate=sale_date,
                    AllocationType='Against Reference', AllocatedAmount=u_split, CompanyId=company_id
                )
        else:
            p_mode = 'Bank' if ('UPI' in pm or 'BANK' in pm) else 'Cash'
            target_led = cash_or_bank or customer
            pl = PaymentLine.objects.create(
                Payment=pay_rec, LineNo=1, PaymentMode=p_mode,
                Ledger=target_led, Amount=cash_paid_spot, Narration=f"{p_mode} Receipt for {bill_ref}"
            )
            BillwiseAllocation.objects.create(
                PaymentLine=pl, ReferenceTable='Receipt', ReferenceId=pay_rec.PaymentId,
                BillType='SALES', BillReference=bill_ref, BillDate=sale_date,
                AllocationType='Against Reference', AllocatedAmount=cash_paid_spot, CompanyId=company_id
            )

        # 3. Create or update Receipt Voucher in Voucher Table (ReferenceTable='Payment', ReferenceId=pay_rec.PaymentId)
        safe_sync_sequence('Voucher', 'VoucherId')
        rcpt_vch = Voucher.objects.filter(
            CompanyId=company_id,
            ReferenceTable='Payment',
            ReferenceId=pay_rec.PaymentId
        ).first()

        base_rvno = pay_rec.PaymentNo or f"REC-{sale.SalesNo}"[:50]
        if not rcpt_vch:
            rv_no = base_rvno
            rcnt = 1
            while Voucher.objects.filter(CompanyId=company_id, VoucherNo=rv_no).exists():
                rv_no = f"{base_rvno}-{rcnt}"[:50]
                rcnt += 1
            rcpt_vch = Voucher.objects.create(
                CompanyId=company_id,
                VoucherNo=rv_no,
                VoucherDate=sale_date,
                VoucherType='RECEIPT',
                ReferenceTable='Payment',
                ReferenceId=pay_rec.PaymentId,
                Narration=f"Receipt for Sales {bill_ref} ({pm})",
                IsCancelled=False,
            )
        else:
            rcpt_vch.VoucherDate = sale_date
            rcpt_vch.VoucherType = 'RECEIPT'
            rcpt_vch.Narration = f"Receipt for Sales {bill_ref} ({pm})"
            rcpt_vch.save(update_fields=['VoucherDate', 'VoucherType', 'Narration'])
            affected_ledgers.update(rcpt_vch.lines.values_list('Ledger_id', flat=True))
            rcpt_vch.lines.all().delete()

        safe_sync_sequence('VoucherLine', 'VoucherLineId')
        # Debit Cash/Bank
        r_line = 1
        if pm == 'SPLIT' and (c_split > 0 or u_split > 0):
            if c_split > 0 and cash_led:
                affected_ledgers.add(cash_led.LedgerId)
                VoucherLine.objects.create(
                    Voucher=rcpt_vch, LineNo=r_line, Ledger=cash_led,
                    DebitAmount=c_split, CreditAmount=Decimal('0.00'), Narration="Cash Split Receipt"
                )
                r_line += 1
            if u_split > 0 and bank_led:
                affected_ledgers.add(bank_led.LedgerId)
                VoucherLine.objects.create(
                    Voucher=rcpt_vch, LineNo=r_line, Ledger=bank_led,
                    DebitAmount=u_split, CreditAmount=Decimal('0.00'), Narration="UPI Split Receipt"
                )
                r_line += 1
        else:
            target_cash_bank = cash_or_bank or customer
            affected_ledgers.add(target_cash_bank.LedgerId)
            VoucherLine.objects.create(
                Voucher=rcpt_vch, LineNo=r_line, Ledger=target_cash_bank,
                DebitAmount=cash_paid_spot, CreditAmount=Decimal('0.00'), Narration=f"Collection ({pm})"
            )
            r_line += 1

        # Credit Customer Ledger
        affected_ledgers.add(customer.LedgerId)
        VoucherLine.objects.create(
            Voucher=rcpt_vch, LineNo=r_line, Ledger=customer,
            DebitAmount=Decimal('0.00'), CreditAmount=cash_paid_spot, Narration=f"Receipt credited for {bill_ref}"
        )
    else:
        # If no cash collected on delivery, delete any obsolete receipt & voucher
        stale_pays = Payment.objects.filter(
            Q(Narration__icontains=sale.SalesNo) | (Q(Narration__icontains=sale.InvoiceNo) if sale.InvoiceNo else Q())
        )
        for stale_pay in stale_pays:
            stale_vchs = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=stale_pay.PaymentId)
            for sv in stale_vchs:
                affected_ledgers.update(sv.lines.values_list('Ledger_id', flat=True))
                sv.lines.all().delete()
            stale_vchs.delete()
            BillwiseAllocation.objects.filter(ReferenceTable='Receipt', ReferenceId=stale_pay.PaymentId).delete()
            stale_pay.lines.all().delete()
            stale_pay.delete()

    sync_sales_billwise_allocation(sale, None)

    if sync_balances and affected_ledgers:
        sync_ledger_balances(*affected_ledgers)
    return sales_voucher


class SalesViewSet(viewsets.ModelViewSet):
    """
    Handles sales records, invoice generation, status tracking, and audit approvals.
    """
    serializer_class = SalesSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_permissions(self):
        if self.action in ['invoice_pdf', 'detail_invoice_pdf', 'invoice_pdf_detail']:
            return [AllowAny()]
        return super().get_permissions()

    def get_queryset(self):
        ensure_sales_columns()
        company_id = getattr(self.request.user, 'CompanyId', 1) or 1
        qs = Sales.objects.filter(CompanyId=company_id).select_related(
            'RouteVehicleDriver__Route', 'RouteVehicleDriver__Vehicle', 'RouteVehicleDriver__Driver',
            'RouteVehicleDriver__PaymentGroup',
            'CustomerLedger', 'ApprovedBy'
        ).prefetch_related('lines__Product', 'lines__Unit', 'edit_history').order_by('-SalesDate', '-SalesId')

        user = getattr(self.request, 'user', None)
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        if user_godown_id and user_role not in ('Administrator', 'Accountant'):
            qs = qs.filter(GodownId=user_godown_id)

        # Exclude pure collection receipts (RCPT- and TREC-), which belong strictly in Receipts (Payment) register
        include_receipts = self.request.query_params.get('include_receipts') == 'true'
        if not include_receipts:
            qs = qs.exclude(SalesNo__startswith='RCPT-').exclude(SalesNo__startswith='TREC-')

        pg_id = self.request.query_params.get('payment_group_id')
        if pg_id:
            if pg_id.upper() == 'UNASSIGNED':
                qs = qs.filter(RouteVehicleDriver__PaymentGroup__isnull=True)
            else:
                qs = qs.filter(RouteVehicleDriver__PaymentGroup_id=pg_id)

        alloc_id = self.request.query_params.get('allocation_id')
        if alloc_id:
            qs = qs.filter(RouteVehicleDriver_id=alloc_id)

        sales_date = self.request.query_params.get('date') or self.request.query_params.get('sales_date')
        if sales_date:
            parsed = safe_parse_date(sales_date)
            if parsed:
                qs = qs.filter(SalesDate=parsed)

        st = self.request.query_params.get('status')
        if st:
            qs = qs.filter(Status__iexact=st)
        else:
            include_cancelled = self.request.query_params.get('include_cancelled') == 'true'
            if not include_cancelled:
                qs = qs.exclude(Status='CANCELLED')

        is_app = self.request.query_params.get('is_approved')
        if is_app is not None:
            if is_app.lower() in ['true', '1']:
                qs = qs.filter(IsApproved=True)
            elif is_app.lower() in ['false', '0']:
                qs = qs.filter(IsApproved=False)

        q = self.request.query_params.get('search')
        if q:
            qs = qs.filter(
                Q(SalesNo__icontains=q) |
                Q(InvoiceNo__icontains=q) |
                Q(CustomerLedger__LedgerName__icontains=q) |
                Q(RouteName__icontains=q) |
                Q(DriverName__icontains=q) |
                Q(VehicleName__icontains=q)
            )

        return qs

    def create(self, request, *args, **kwargs):
        ensure_sales_columns()
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        data = request.data
        sales_date = safe_parse_date(data.get('SalesDate')) or date.today()
        customer_id = data.get('CustomerLedger') or data.get('CustomerLedgerId')
        customer = Ledger.objects.filter(LedgerId=customer_id).first() if customer_id else None

        # 1. Resolve Dispensing Godown for physical stock movement
        from core.models import Godown
        user = request.user
        user_godown_id = getattr(user, 'GodownId', None)
        user_role = getattr(user.UserRole, 'RoleName', '') if hasattr(user, 'UserRole') and user.UserRole else ''
        godown_id = data.get('GodownId') or data.get('godown_id')
        if user_godown_id and user_role not in ('Administrator', 'Accountant'):
            godown_id = user_godown_id
        g_obj = None
        if godown_id:
            g_obj = Godown.objects.filter(GodownId=godown_id, CompanyId=company_id).first()
        if not g_obj:
            g_obj = Godown.objects.filter(CompanyId=company_id, IsCentral=True).first() or Godown.objects.filter(CompanyId=company_id).first()

        godown_rvd_id = g_obj.RouteVehicleDriver_id if (g_obj and g_obj.RouteVehicleDriver_id) else 1

        # 2. Resolve Sale RouteVehicleDriver attribution (keeps selected Route/POS intact)
        rvd = None
        rvd_id = data.get('RouteVehicleDriver') or data.get('RouteVehicleDriverId')
        if rvd_id:
            rvd = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=rvd_id).first()
        if not rvd:
            route_id = data.get('RouteId') or data.get('route_id')
            if route_id:
                rvd = RouteVehicleDriver.objects.filter(Route_id=route_id, IsActive=True).first()
        if not rvd:
            if g_obj and g_obj.RouteVehicleDriver:
                rvd = g_obj.RouteVehicleDriver
            else:
                rvd = RouteVehicleDriver.objects.filter(RouteVehicleDriverId=1).first() or RouteVehicleDriver.objects.first()

        pm = (data.get('PaymentMethod') or 'CASH').upper()
        notes = data.get('Notes', '')
        lines_data = data.get('lines', [])

        # Location-specific invoice numbering compliant with GST Rule 46(b)
        # Allows distinct consecutive sequence per godown/location/route:
        # - Thalassery Godown Sales: INVT-0001
        # - Main Godown Direct Sales: INVM-0001
        # - Van / Route Deliveries: INV-<ROUTE>-0001
        # - Office Sales: INV-OFF-0001
        is_van_route = rvd and rvd.Vehicle and not ('godown' in (rvd.Vehicle.VehicleNumber or '').lower())
        if is_van_route and rvd and rvd.Route:
            prefix = get_route_invoice_prefix(rvd.Route, doc_type='INV')
        elif g_obj and (g_obj.GodownCode == 'THALASSERY' or 'thalassery' in (g_obj.GodownName or '').lower()):
            prefix = 'INVT-'
        elif g_obj and (g_obj.IsCentral or 'main' in (g_obj.GodownName or '').lower()):
            prefix = 'INVM-'
        else:
            prefix = 'INV-OFF-'

        custom_inv = data.get('InvoiceNo') or data.get('SalesNo')

        with transaction.atomic():
            if custom_inv and str(custom_inv).strip():
                invoice_no = str(custom_inv).strip()
                sales_no = invoice_no
            else:
                invoice_no = generate_next_sequential_invoice_no(
                    company_id,
                    prefix,
                    lock_route=(rvd.Route if (is_van_route and rvd and rvd.Route) else None),
                )
                sales_no = invoice_no
            tot_deliv = Decimal('0')
            tot_empty = Decimal(str(data.get('TotalEmptyQty') or 0))
            tot_taxable = Decimal('0')
            tot_cgst = Decimal('0')
            tot_sgst = Decimal('0')
            tot_gross = Decimal('0')

            sale = Sales.objects.create(
                SalesNo=sales_no,
                InvoiceNo=invoice_no,
                SalesDate=sales_date,
                RouteVehicleDriver=rvd,
                RouteName=rvd.Route.RouteName if rvd and rvd.Route else (data.get('RouteName') or 'Office Sale Point'),
                DriverName=rvd.Driver.DriverName if rvd and rvd.Driver else (data.get('DriverName') or 'Admin'),
                VehicleName=rvd.Vehicle.VehicleNumber if rvd and rvd.Vehicle else (data.get('VehicleName') or 'OFFICE'),
                CustomerLedger=customer,
                PaymentMethod=pm,
                Notes=notes,
                SubTotal=Decimal('0'),
                TaxAmount=Decimal('0'),
                GrandTotal=Decimal('0'),
                PaidAmount=Decimal('0'),
                TotalDeliveredQty=Decimal('0'),
                TotalEmptyQty=tot_empty,
                Status='COMPLETED',
                IsApproved=True,
                ApprovedBy=request.user if request.user.is_authenticated else None,
                ApprovedAt=timezone.now(),
                CompanyId=company_id,
                GodownId=g_obj.GodownId if g_obj else None
            )

            is_intra = (not customer or not customer.StateId or customer.StateId in [12, 32])

            for idx, item in enumerate(lines_data, 1):
                p_id = item.get('Product') or item.get('ProductId') or item.get('product_id')
                prod = Product.objects.filter(ProductId=p_id).first() if p_id else None
                if not prod:
                    item_desc = str(item.get('ProductName') or item.get('product_name') or item.get('name') or item.get('description') or '').lower()
                    if 'fitting' in item_desc or 'installation' in item_desc or 'labor' in item_desc or 'labour' in item_desc or 'connection charge' in item_desc or 'connection fee' in item_desc:
                        prod = get_or_create_connection_charge_product(company_id)
                if not prod:
                    continue

                cat_n = prod.Category.CategoryName.lower() if prod.Category else ''
                p_n = prod.ProductName.lower()
                is_cylinder = ('cylinder' in cat_n) or ('cylinder' in p_n) or ('kg' in p_n) or ('lpg' in p_n)
                is_service = ('service' in cat_n) or ('fitting' in p_n) or ('installation' in p_n) or ('labor' in p_n) or ('labour' in p_n) or ('connection charge' in p_n) or ('connection fee' in p_n)

                raw_qty = item.get('Quantity') if item.get('Quantity') is not None else item.get('qty')
                qty = Decimal(str(raw_qty if raw_qty is not None else 0))
                empty_qty = Decimal(str(item.get('EmptyQuantity') or item.get('empty_qty') or 0))
                raw_rate = item.get('SalesPrice') if item.get('SalesPrice') is not None else item.get('rate')
                rate = Decimal(str(raw_rate or 0))

                cpp = CustomerProductPrice.objects.filter(CustomerLedger=customer, Product=prod).first() if customer else None
                cust_special_rate = Decimal(str(cpp.SpecialPrice)) if (cpp and cpp.SpecialPrice and cpp.SpecialPrice > Decimal('0.00')) else None
                default_prod_rate = Decimal(str(prod.SalesPrice or 0))

                if cust_special_rate is not None and (rate <= Decimal('0.00') or rate == default_prod_rate):
                    rate = cust_special_rate
                elif rate <= Decimal('0.00'):
                    rate = default_prod_rate

                line_gross = qty * rate
                gst_p = Decimal(str(item.get('TaxPercent') or prod.GSTPercentage or 0))

                if gst_p > 0 and line_gross > 0:
                    tfactor = Decimal('1.00') + (gst_p / Decimal('100.00'))
                    line_taxable = (line_gross / tfactor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    unit_taxable = (rate / tfactor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    line_tax = line_gross - line_taxable
                    if is_intra:
                        line_cgst = (line_tax / Decimal('2.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        line_sgst = line_tax - line_cgst
                    else:
                        line_cgst = Decimal('0.00')
                        line_sgst = Decimal('0.00')
                else:
                    line_taxable = line_gross
                    unit_taxable = rate
                    line_tax = Decimal('0.00')
                    line_cgst = Decimal('0.00')
                    line_sgst = Decimal('0.00')

                if is_cylinder:
                    _cat_n = prod.Category.CategoryName.lower() if (prod.Category and prod.Category.CategoryName) else ''
                    _p_n = (prod.ProductName or '').lower()
                    _is_cyl = ('cylinder' in _cat_n) or ('cylinder' in _p_n) or ('kg' in _p_n) or ('lpg' in _p_n)
                    if _is_cyl:
                        tot_deliv += qty
                        tot_empty += empty_qty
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

                # Stock Movement: SALE OUT directly from the dispensing Godown (only for physical products, NOT services)
                if not is_service and qty > 0:
                    StockMovement.objects.create(
                    CompanyId=company_id,
                    Product=prod,
                    Unit=prod.Unit,
                    RouteVehicleDriverId=godown_rvd_id,
                    TransactionType='DIRECT_SALE',
                    ReferenceId=int(customer.LedgerId if customer else 0),
                    TransactionNo=sale.SalesNo,
                    TransactionDate=sale.SalesDate,
                    InQty=Decimal('0.00'),
                    OutQty=qty,
                    OutCostRate=unit_taxable,
                    OutCostAmount=line_gross,
                    Narration=f"Sale to {customer.LedgerName if customer else 'Customer'} | {pm} | Amount: {line_gross}"
                )

                _sc_cat_n = prod.Category.CategoryName.lower() if (prod.Category and prod.Category.CategoryName) else ''
                _sc_p_n = (prod.ProductName or '').lower()
                _sc_is_cyl = ('cylinder' in _sc_cat_n) or ('cylinder' in _sc_p_n) or ('kg' in _sc_p_n) or ('lpg' in _sc_p_n)
                if empty_qty > 0 and _sc_is_cyl:
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=prod,
                        Unit=prod.Unit,
                        RouteVehicleDriverId=godown_rvd_id,
                        TransactionType='GODOWN_RETURN_EMPTY',
                        ReferenceId=int(customer.LedgerId if customer else 0),
                        TransactionNo=sale.SalesNo,
                        TransactionDate=sale.SalesDate,
                        InQty=empty_qty,
                        OutQty=Decimal('0.00'),
                        InCostRate=Decimal('0.00'),
                        InCostAmount=Decimal('0.00'),
                        Narration=f"Empty cylinder returned on sale #{sale.SalesNo} | From {customer.LedgerName if customer else 'Customer'}"
                    )

            if tot_empty == Decimal('0'):
                tot_empty = Decimal(str(data.get('TotalEmptyQty') or 0))
            custom_total = Decimal(str(data.get('GrandTotal') or 0))
            sale.GrandTotal = custom_total if custom_total > 0 else tot_gross
            sale.SubTotal = tot_taxable
            sale.TaxAmount = tot_cgst + tot_sgst
            sale.TotalDeliveredQty = tot_deliv
            sale.TotalEmptyQty = tot_empty

            # Payment method & Paid Amount handling with Customer Advance Adjustment
            advance_to_adjust = Decimal(str(data.get('advance_to_adjust') or data.get('AdvanceAdjusted') or 0))
            if advance_to_adjust < Decimal('0.00'):
                advance_to_adjust = Decimal('0.00')

            actual_advance_adjusted = Decimal('0.00')
            if customer and advance_to_adjust > Decimal('0.00'):
                active_advances = CustomerAdvance.objects.filter(
                    CustomerLedger=customer,
                    Status='ACTIVE',
                    RemainingAmount__gt=0
                ).order_by('AdvanceDate', 'AdvanceId').select_for_update()

                total_avail = sum(adv.RemainingAmount for adv in active_advances)
                needed_advance = min(advance_to_adjust, total_avail, sale.GrandTotal)

                if needed_advance > Decimal('0.00'):
                    # Synchronize sequence for AdvanceAdjustment
                    try:
                        from django.db import connection
                        with connection.cursor() as cursor:
                            cursor.execute('SELECT COALESCE(MAX("AdjustmentId"), 0) FROM "AdvanceAdjustment"')
                            m = cursor.fetchone()[0]
                            if m > 0:
                                cursor.execute(f'SELECT setval(\'"AdvanceAdjustment_AdjustmentId_seq"\', {m}, true);')
                            else:
                                cursor.execute('SELECT setval(\'"AdvanceAdjustment_AdjustmentId_seq"\', 1, false);')
                    except Exception:
                        pass

                    for adv in active_advances:
                        if needed_advance <= Decimal('0.00'):
                            break
                        take = min(adv.RemainingAmount, needed_advance)
                        adv.RemainingAmount -= take
                        if adv.RemainingAmount <= Decimal('0.00'):
                            adv.Status = 'UTILIZED'
                        adv.save(update_fields=['RemainingAmount', 'Status', 'UpdatedAt'])

                        AdvanceAdjustment.objects.create(
                            CompanyId=company_id,
                            Advance=adv,
                            Sales=sale,
                            CustomerLedger=customer,
                            AdjustmentAmount=take,
                            AdjustmentDate=sale.SalesDate,
                            Narration=f"Adjusted advance {adv.AdvanceNo} against invoice {sale.SalesNo}"
                        )
                        actual_advance_adjusted += take
                        needed_advance -= take

            pm = (data.get('PaymentMethod') or 'CREDIT').upper()
            sale.PaymentMethod = pm

            paid_now_input = data.get('PaidNow') or data.get('paid_now') or data.get('CashPaid')
            if paid_now_input is not None:
                cash_paid = max(Decimal('0.00'), Decimal(str(paid_now_input)))
            else:
                raw_paid = data.get('PaidAmount')
                if raw_paid is not None:
                    try:
                        p_val = Decimal(str(raw_paid))
                        # If raw_paid includes advance, subtract actual_advance_adjusted to get cash paid
                        if p_val >= (sale.GrandTotal - actual_advance_adjusted) and pm in ['CASH', 'UPI', 'BANK']:
                            cash_paid = max(Decimal('0.00'), sale.GrandTotal - actual_advance_adjusted)
                        elif p_val > actual_advance_adjusted:
                            cash_paid = p_val - actual_advance_adjusted
                        elif p_val == actual_advance_adjusted:
                            cash_paid = Decimal('0.00')
                        else:
                            cash_paid = p_val
                    except Exception:
                        cash_paid = Decimal('0.00')
                elif pm in ['CASH', 'UPI', 'BANK']:
                    cash_paid = max(Decimal('0.00'), sale.GrandTotal - actual_advance_adjusted)
                else:
                    cash_paid = Decimal('0.00')

            total_paid = cash_paid + actual_advance_adjusted
            sale.PaidAmount = min(sale.GrandTotal, total_paid)
            sale.save()

            post_sale_voucher(sale, company_id)

        serializer = self.get_serializer(sale)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        sale = self.get_object()
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        sale.IsApproved = True
        sale.Status = 'COMPLETED'
        sale.ApprovedBy = request.user if request.user.is_authenticated else None
        sale.ApprovedAt = timezone.now()
        sale.save(update_fields=['IsApproved', 'Status', 'ApprovedBy', 'ApprovedAt'])
        post_sale_voucher(sale, company_id)
        return Response({'success': True, 'message': f'Sale {sale.SalesNo} approved and entered into accounts successfully.'})

    @action(detail=True, methods=['post'], url_path='apply-advance')
    def apply_advance(self, request, pk=None):
        """
        Standard ERP action: Applies available CustomerAdvance against an existing sales invoice.
        Creates an AdvanceAdjustment record, updates remaining advance amount,
        increments sale.PaidAmount, and syncs voucher entries on today's date.
        """
        sale = self.get_object()
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        customer = sale.CustomerLedger

        if not customer:
            return Response({'success': False, 'message': 'Customer ledger is required to apply advance.'}, status=status.HTTP_400_BAD_REQUEST)

        unpaid = Decimal(str(sale.GrandTotal or 0)) - Decimal(str(sale.PaidAmount or 0))
        if unpaid <= Decimal('0.00'):
            return Response({'success': False, 'message': f'Sale invoice {sale.SalesNo} is already fully paid.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            active_advances = CustomerAdvance.objects.filter(
                CustomerLedger=customer,
                Status__in=['ACTIVE', 'PARTIALLY_UTILIZED'],
                RemainingAmount__gt=0
            ).order_by('AdvanceDate', 'AdvanceId').select_for_update()

            total_avail = sum(adv.RemainingAmount for adv in active_advances)
            if total_avail <= Decimal('0.00'):
                return Response({'success': False, 'message': f'No active advance available for {customer.LedgerName}.'}, status=status.HTTP_400_BAD_REQUEST)

            take_total = min(unpaid, total_avail)
            needed = take_total

            # Synchronize sequence for AdvanceAdjustment
            try:
                from django.db import connection
                with connection.cursor() as cursor:
                    cursor.execute('SELECT COALESCE(MAX("AdjustmentId"), 0) FROM "AdvanceAdjustment"')
                    m = cursor.fetchone()[0]
                    if m > 0:
                        cursor.execute(f'SELECT setval(\'"AdvanceAdjustment_AdjustmentId_seq"\', {m}, true);')
                    else:
                        cursor.execute('SELECT setval(\'"AdvanceAdjustment_AdjustmentId_seq"\', 1, false);')
            except Exception:
                pass

            today = timezone.now().date()
            for adv in active_advances:
                if needed <= Decimal('0.00'):
                    break
                take = min(adv.RemainingAmount, needed)
                adv.RemainingAmount -= take
                if adv.RemainingAmount <= Decimal('0.00'):
                    adv.Status = 'UTILIZED'
                else:
                    adv.Status = 'PARTIALLY_UTILIZED'
                adv.save(update_fields=['RemainingAmount', 'Status', 'UpdatedAt'])

                AdvanceAdjustment.objects.create(
                    CompanyId=company_id,
                    Advance=adv,
                    Sales=sale,
                    CustomerLedger=customer,
                    AdjustmentAmount=take,
                    AdjustmentDate=today,
                    Narration=f"Applied advance {adv.AdvanceNo} against invoice {sale.SalesNo}"
                )
                needed -= take

            sale.PaidAmount = (Decimal(str(sale.PaidAmount or 0))) + take_total
            sale.save(update_fields=['PaidAmount', 'UpdatedAt'])

            post_sale_voucher(sale, company_id)

        return Response({
            'success': True,
            'message': f'Successfully applied ₹{take_total:,.2f} advance to invoice {sale.SalesNo}.',
            'adjusted_amount': float(take_total),
            'paid_amount': float(sale.PaidAmount),
            'grand_total': float(sale.GrandTotal),
            'balance_due': max(0.0, float(sale.GrandTotal - sale.PaidAmount)),
        })

    @action(detail=False, methods=['post'], url_path='bulk-approve')
    def bulk_approve(self, request):
        sale_ids = request.data.get('sales_ids', [])
        if not sale_ids:
            return Response({'success': False, 'message': 'No sales selected.'}, status=status.HTTP_400_BAD_REQUEST)
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        sales = Sales.objects.filter(
            CompanyId=company_id,
            SalesId__in=sale_ids
        )
        count = 0
        for s in sales:
            s.IsApproved = True
            s.Status = 'COMPLETED'
            s.ApprovedBy = request.user if request.user.is_authenticated else None
            s.ApprovedAt = timezone.now()
            s.save(update_fields=['IsApproved', 'Status', 'ApprovedBy', 'ApprovedAt'])
            post_sale_voucher(s, company_id)
            count += 1
        return Response({'success': True, 'count': count, 'message': f'{count} sales approved and entered into accounts successfully.'})

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        data = request.data
        lines_data = data.get('lines', [])
        if isinstance(lines_data, str):
            try:
                import json
                lines_data = json.loads(lines_data)
            except Exception:
                pass
        if not lines_data:
            return Response({'detail': 'Please add at least one line item.'}, status=status.HTTP_400_BAD_REQUEST)

        company_id = instance.CompanyId or getattr(request.user, 'CompanyId', 1) or 1
        customer_id = data.get('CustomerLedger') or data.get('CustomerLedgerId') or instance.CustomerLedger_id
        customer = Ledger.objects.filter(LedgerId=customer_id).first() if customer_id else None

        old_grand_total = instance.GrandTotal
        old_pm = instance.PaymentMethod

        sales_date_raw = data.get('SalesDate')
        if sales_date_raw:
            parsed_d = safe_parse_date(sales_date_raw)
            if parsed_d:
                instance.SalesDate = parsed_d

        if 'InvoiceNo' in data and data.get('InvoiceNo'):
            instance.InvoiceNo = str(data.get('InvoiceNo')).strip()
        if 'SalesNo' in data and data.get('SalesNo'):
            instance.SalesNo = str(data.get('SalesNo')).strip()

        pm = (data.get('PaymentMethod') or instance.PaymentMethod or 'CASH').upper()
        instance.PaymentMethod = pm
        instance.CustomerLedger = customer

        # Track edit audit trail
        editor_name = getattr(request.user, 'Username', getattr(request.user, 'username', 'Admin')) if request.user.is_authenticated else 'Admin'
        instance.IsEdited = True
        instance.EditedBy = editor_name
        instance.EditedAt = timezone.now()
        instance.EditReason = data.get('EditReason') or data.get('notes') or 'Invoice edited via Sales Form'

        notes = data.get('Notes', instance.Notes)
        cash_split = Decimal(str(data.get('cash_amount') or data.get('CashAmount') or 0))
        upi_split = Decimal(str(data.get('upi_amount') or data.get('UpiAmount') or data.get('bank_amount') or 0))
        if pm == 'SPLIT':
            if cash_split > 0 or upi_split > 0:
                notes = f"Cash: ₹{cash_split:,.2f} • UPI: ₹{upi_split:,.2f}"
                if data.get('Notes') and 'Cash:' not in str(data.get('Notes')):
                    notes += f" | {data.get('Notes')}"
        instance.Notes = notes

        with transaction.atomic():
            # 1. Clean existing lines and stock movements
            instance.lines.all().delete()
            StockMovement.objects.filter(
                CompanyId=company_id,
                TransactionNo__in=[instance.SalesNo, instance.InvoiceNo]
            ).delete()

            # Clean old accounting vouchers for this sale
            old_vouchers = Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Sales', ReferenceId=instance.SalesId)
            affected_ledgers = {customer_id, instance.CustomerLedger_id}
            for v in old_vouchers:
                for vl in v.lines.all():
                    if vl.Ledger_id:
                        affected_ledgers.add(vl.Ledger_id)
                v.lines.all().delete()
                v.delete()

            # 2. Recreate lines & calculate gross, tax, delivered qty
            tot_deliv = Decimal('0')
            tot_empty = Decimal('0')
            tot_taxable = Decimal('0')
            tot_cgst = Decimal('0')
            tot_sgst = Decimal('0')
            tot_gross = Decimal('0')

            godown_rvd_id = instance.RouteVehicleDriver_id or 1
            is_intra = (not customer or not customer.StateId or customer.StateId in [12, 32])

            for idx, item in enumerate(lines_data, 1):
                p_id = item.get('Product') or item.get('ProductId') or item.get('product_id')
                prod = Product.objects.filter(ProductId=p_id).first() if p_id else None
                if not prod:
                    continue
                raw_qty = item.get('Quantity') if item.get('Quantity') is not None else item.get('qty')
                qty = Decimal(str(raw_qty if raw_qty is not None else 0))
                empty_qty = Decimal(str(item.get('EmptyQuantity') or item.get('empty_qty') or 0))
                raw_rate = item.get('SalesPrice') if item.get('SalesPrice') is not None else item.get('rate')
                rate = Decimal(str(raw_rate or 0))

                cpp = CustomerProductPrice.objects.filter(CustomerLedger=customer, Product=prod).first() if customer else None
                cust_special_rate = Decimal(str(cpp.SpecialPrice)) if (cpp and cpp.SpecialPrice and cpp.SpecialPrice > Decimal('0.00')) else None
                default_prod_rate = Decimal(str(prod.SalesPrice or 0))

                if cust_special_rate is not None and (rate <= Decimal('0.00') or rate == default_prod_rate):
                    rate = cust_special_rate
                elif rate <= Decimal('0.00'):
                    rate = default_prod_rate

                line_gross = qty * rate
                gst_p = Decimal(str(item.get('TaxPercent') or prod.GSTPercentage or 0))

                if gst_p > 0 and line_gross > 0:
                    tfactor = Decimal('1.00') + (gst_p / Decimal('100.00'))
                    line_taxable = (line_gross / tfactor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    unit_taxable = (rate / tfactor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    line_tax = line_gross - line_taxable
                    if is_intra:
                        line_cgst = (line_tax / Decimal('2.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        line_sgst = line_tax - line_cgst
                    else:
                        line_cgst = Decimal('0.00')
                        line_sgst = Decimal('0.00')
                else:
                    line_taxable = line_gross
                    unit_taxable = rate
                    line_tax = Decimal('0.00')
                    line_cgst = Decimal('0.00')
                    line_sgst = Decimal('0.00')

                tot_deliv += qty
                tot_empty += empty_qty
                tot_taxable += line_taxable
                tot_cgst += line_cgst
                tot_sgst += line_sgst
                tot_gross += line_gross

                SalesLine.objects.create(
                    Sales=instance,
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

                # Recreate stock movement (skip services for DIRECT_SALE and non-cylinders for GODOWN_RETURN_EMPTY)
                _su_cat_n = prod.Category.CategoryName.lower() if (prod.Category and prod.Category.CategoryName) else ''
                _su_p_n = (prod.ProductName or '').lower()
                _su_is_service = ('service' in _su_cat_n) or ('fitting' in _su_p_n) or ('installation' in _su_p_n) or ('labor' in _su_p_n) or ('labour' in _su_p_n) or ('connection charge' in _su_p_n) or ('connection fee' in _su_p_n)
                _su_is_cyl = ('cylinder' in _su_cat_n) or ('cylinder' in _su_p_n) or ('kg' in _su_p_n) or ('lpg' in _su_p_n)
                if qty > 0 and not _su_is_service:
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=prod,
                        Unit=prod.Unit,
                        RouteVehicleDriverId=godown_rvd_id,
                        TransactionType='DIRECT_SALE',
                        ReferenceId=int(customer.LedgerId if customer else 0),
                        TransactionNo=instance.SalesNo,
                        TransactionDate=instance.SalesDate,
                        InQty=Decimal('0.00'),
                        OutQty=qty,
                        OutCostRate=unit_taxable,
                        OutCostAmount=line_gross,
                        Narration=f"Sale to {customer.LedgerName if customer else 'Customer'} | {pm} | Amount: {line_gross}"
                    )
                if empty_qty > 0 and _su_is_cyl:
                    StockMovement.objects.create(
                        CompanyId=company_id,
                        Product=prod,
                        Unit=prod.Unit,
                        RouteVehicleDriverId=godown_rvd_id,
                        TransactionType='GODOWN_RETURN_EMPTY',
                        ReferenceId=int(customer.LedgerId if customer else 0),
                        TransactionNo=instance.SalesNo,
                        TransactionDate=instance.SalesDate,
                        InQty=empty_qty,
                        OutQty=Decimal('0.00'),
                        InCostRate=Decimal('0.00'),
                        InCostAmount=Decimal('0.00'),
                        Narration=f"Empty cylinder returned on sale #{instance.SalesNo}"
                    )

            if tot_empty == Decimal('0'):
                tot_empty = Decimal(str(data.get('TotalEmptyQty') or 0))
            custom_total = Decimal(str(data.get('GrandTotal') or 0))
            instance.GrandTotal = custom_total if custom_total > 0 else tot_gross
            instance.SubTotal = tot_taxable
            instance.TaxAmount = tot_cgst + tot_sgst
            instance.TotalDeliveredQty = tot_deliv
            instance.TotalEmptyQty = tot_empty

            # Paid amount calculation
            if pm == 'SPLIT':
                if cash_split + upi_split > 0:
                    instance.PaidAmount = min(instance.GrandTotal, cash_split + upi_split)
                else:
                    instance.PaidAmount = instance.GrandTotal
            elif pm in ['CASH', 'UPI', 'BANK']:
                raw_paid = data.get('PaidAmount')
                if raw_paid is not None:
                    instance.PaidAmount = min(instance.GrandTotal, Decimal(str(raw_paid)))
                else:
                    instance.PaidAmount = instance.GrandTotal
            elif pm == 'CREDIT':
                raw_paid = data.get('PaidAmount')
                instance.PaidAmount = min(instance.GrandTotal, Decimal(str(raw_paid))) if raw_paid else Decimal('0.00')

            instance.save()

            # Record Edit History
            SaleEditHistory.objects.create(
                Sales=instance,
                EditedBy=editor_name,
                EditedAt=timezone.now(),
                OldGrandTotal=old_grand_total,
                NewGrandTotal=instance.GrandTotal,
                OldPaymentMethod=old_pm,
                NewPaymentMethod=instance.PaymentMethod,
                Notes=instance.EditReason,
                CompanyId=company_id
            )

            # Re-post accounting voucher and billwise allocation
            post_sale_voucher(instance, company_id)
            if instance.PaidAmount and instance.PaidAmount > 0 and customer:
                sync_sales_billwise_allocation(instance, None)

            # Recalculate balances
            affected_ledgers.update({20, 22, 23, 24, 35, 56})
            if customer:
                affected_ledgers.add(customer.LedgerId)
            sync_ledger_balances(*[l for l in affected_ledgers if l])

        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def perform_update(self, serializer):
        sale = serializer.save()
        if sale.Status == 'CANCELLED':
            rollback_sale_advance_adjustments(sale)
            BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=sale.SalesId).delete()
        elif sale.PaidAmount and sale.PaidAmount > 0 and sale.CustomerLedger:
            sync_sales_billwise_allocation(sale, None)

    def perform_destroy(self, instance):
        company_id = instance.CompanyId or 1
        cust_id = instance.CustomerLedger_id
        # Rollback advance adjustments
        rollback_sale_advance_adjustments(instance)
        # Delete billwise allocations
        BillwiseAllocation.objects.filter(ReferenceTable='Sales', ReferenceId=instance.SalesId).delete()
        # Delete vouchers and lines
        vouchers = Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Sales', ReferenceId=instance.SalesId)
        for v in vouchers:
            v.lines.all().delete()
            v.delete()
        # Delete stock movements
        StockMovement.objects.filter(
            CompanyId=company_id,
            TransactionNo__in=[instance.SalesNo, instance.InvoiceNo]
        ).delete()
        # Delete lines and sale instance
        instance.lines.all().delete()
        instance.delete()
        # Recalculate balances
        if cust_id:
            sync_ledger_balances(cust_id, 20, 22, 23, 24, 35, 56)
        else:
            sync_ledger_balances(20, 22, 23, 24, 35, 56)

    @action(detail=False, methods=['get'], url_path='invoice-pdf', permission_classes=[AllowAny])
    def invoice_pdf(self, request):
        """
        Public / authenticated endpoint to stream official GST Tax Invoice PDF.
        Lookup via ?ticket_id=... or ?sales_id=...
        """
        ticket_id = request.query_params.get('ticket_id') or request.query_params.get('ticketNo')
        sales_id = request.query_params.get('sales_id')

        sale = None
        if sales_id:
            try:
                sale = Sales.objects.filter(SalesId=int(sales_id)).first()
            except (ValueError, TypeError):
                pass

        if not sale and ticket_id:
            cleaned_ticket = str(ticket_id).lstrip('#').strip()
            sale = Sales.objects.filter(Q(SalesNo__iexact=cleaned_ticket) | Q(InvoiceNo__iexact=cleaned_ticket)).first()
            if not sale:
                # Also check StockMovement TransactionNo
                sm = StockMovement.objects.filter(TransactionNo__iexact=cleaned_ticket).first()
                if sm and sm.RouteVehicleDriverId:
                    sale = Sales.objects.filter(
                        RouteVehicleDriver_id=sm.RouteVehicleDriverId,
                        SalesDate=sm.TransactionDate
                    ).order_by('-SalesId').first()

            if not sale:
                pmt = Payment.objects.filter(
                    Q(ReferenceNumber__iexact=cleaned_ticket) | Q(PaymentNo__iexact=cleaned_ticket)
                ).first()
                if not pmt and any(k in cleaned_ticket.upper() for k in ['TREC-', 'RCPT-', 'REC-']):
                    try:
                        num_match = re.search(r'\d+', cleaned_ticket)
                        if num_match:
                            p_id = int(num_match.group(0))
                            pmt = Payment.objects.filter(PaymentId=p_id).first()
                    except Exception:
                        pass

                if pmt:
                    class ReceiptSaleAdapter:
                        def __init__(self, p):
                            self.SalesId = p.PaymentId
                            self.SalesNo = p.ReferenceNumber or p.PaymentNo or f"TREC-{p.PaymentId}"
                            self.InvoiceNo = self.SalesNo
                            self.SalesDate = p.CreatedAt.date() if p.CreatedAt else date.today()
                            self.CreatedAt = p.CreatedAt
                            self.CompanyId = getattr(p.PartyLedger, 'CompanyId', 1) if p.PartyLedger else 1
                            self.CustomerLedger = p.PartyLedger
                            self.CustomerPhone = (p.PartyLedger.MobileNumber or p.PartyLedger.PhoneNumber or '') if p.PartyLedger else ''
                            self.TotalDeliveredQty = 0
                            self.TotalEmptyQty = 0
                            self.GrandTotal = p.Amount
                            self.SubTotal = p.Amount
                            self.TaxAmount = Decimal('0.00')
                            self.PaidAmount = p.Amount
                            self.VehicleName = 'Van Delivery'
                            self.DriverName = 'Route Driver'
                            self.RouteName = 'Route Delivery'
                            self.RouteVehicleDriver = None
                            self.AdvanceAdjusted = Decimal('0.00')
                            self.advance_adjustments = None
                            self.EditedAt = None
                            self.IsEdited = False

                            if getattr(p, 'DeliveryNoteId', None):
                                try:
                                    from core.models import DeliveryNote
                                    dn = DeliveryNote.objects.filter(DeliveryNoteId=p.DeliveryNoteId).first()
                                    if dn and dn.RouteVehicleDriver:
                                        self.RouteVehicleDriver = dn.RouteVehicleDriver
                                        self.VehicleName = dn.RouteVehicleDriver.Vehicle.VehicleNumber if dn.RouteVehicleDriver.Vehicle else 'Van Delivery'
                                        self.DriverName = dn.RouteVehicleDriver.Driver.DriverName if dn.RouteVehicleDriver.Driver else 'Route Driver'
                                        self.RouteName = dn.RouteVehicleDriver.Route.RouteName if dn.RouteVehicleDriver.Route else 'Route Delivery'
                                except Exception:
                                    pass

                            lines_list = list(p.lines.all())
                            c_amt = sum(pl.Amount for pl in lines_list if 'CASH' in (pl.PaymentMode or '').upper())
                            u_amt = sum(pl.Amount for pl in lines_list if any(x in (pl.PaymentMode or '').upper() for x in ['UPI', 'BANK', 'ONLINE']))
                            if c_amt > 0 and u_amt > 0:
                                self.PaymentMethod = 'SPLIT'
                                self.Notes = f"Split: Cash: {c_amt}, UPI: {u_amt}"
                            elif u_amt > 0:
                                self.PaymentMethod = 'UPI'
                                self.Notes = p.Narration or ''
                            else:
                                self.PaymentMethod = 'Cash'
                                self.Notes = p.Narration or ''
                            self.lines = SalesLine.objects.none()
                            self.IsApproved = p.Status == 'APPROVED'
                            self.Status = p.Status

                    sale = ReceiptSaleAdapter(pmt)

        if not sale:
            return Response({'detail': f'Sale invoice not found for reference "{ticket_id or sales_id}".'}, status=status.HTTP_404_NOT_FOUND)

        try:
            from core.invoice_generator import generate_tax_invoice_pdf
            pdf_bytes = generate_tax_invoice_pdf(sale)
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            filename = f"Tax_Invoice_{sale.SalesNo}.pdf"
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
            return response
        except Exception as e:
            return Response({'detail': f'Error generating invoice PDF: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['get'], url_path='invoice-pdf', permission_classes=[AllowAny])
    def detail_invoice_pdf(self, request, pk=None):
        sale = Sales.objects.filter(SalesId=pk).first()
        if not sale:
            return Response({'detail': f'Sale invoice #{pk} not found.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            from core.invoice_generator import generate_tax_invoice_pdf
            pdf_bytes = generate_tax_invoice_pdf(sale)
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            filename = f"Tax_Invoice_{sale.SalesNo}.pdf"
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            response['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
            return response
        except Exception as e:
            return Response({'detail': f'Error generating invoice PDF: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'], url_path='customer-statement-pdf', permission_classes=[AllowAny])
    def customer_statement_pdf(self, request):
        """
        Generates and streams an official Customer Account Statement PDF.
        Lookup via ?customer_id=... or ?ledger_id=...
        """
        cust_id = request.query_params.get('customer_id') or request.query_params.get('ledger_id')
        if not cust_id:
            return Response({'detail': 'Please provide a valid "customer_id".'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            cust_id = int(cust_id)
        except ValueError:
            return Response({'detail': 'Invalid customer_id format.'}, status=status.HTTP_400_BAD_REQUEST)

        customer = Ledger.objects.filter(LedgerId=cust_id).first()
        if not customer:
            return Response({'detail': f'Customer account #{cust_id} not found.'}, status=status.HTTP_404_NOT_FOUND)

        company_id = getattr(customer, 'CompanyId', 1) or 1
        from_date = request.query_params.get('from_date') or None
        to_date = request.query_params.get('to_date') or None

        sales_qs = Sales.objects.filter(CustomerLedger=customer, IsApproved=True).exclude(Status='CANCELLED').order_by('SalesDate', 'SalesId')
        receipts_qs = Payment.objects.filter(PartyLedger=customer, Status='APPROVED').order_by('CreatedAt', 'PaymentId')

        try:
            from core.invoice_generator import generate_customer_statement_pdf
            pdf_bytes = generate_customer_statement_pdf(
                customer, sales_qs, receipts_qs, company_id=company_id, from_date=from_date, to_date=to_date
            )
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            clean_name = "".join(c for c in customer.LedgerName if c.isalnum() or c in (' ', '_', '-')).strip().replace(' ', '_')
            filename = f"Statement_{clean_name}_{date.today().strftime('%Y%m%d')}.pdf"
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
        except Exception as e:
            return Response({'detail': f'Error generating statement PDF: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get', 'post'], url_path='collections-statement-pdf', permission_classes=[AllowAny])
    def collections_statement_pdf(self, request):
        """
        Generates and streams an official Collections & Cash Inflow Statement PDF.
        Supports POST with filtered records payload directly from frontend,
        as well as GET query params (type, preset, from_date, to_date, mode).
        """
        try:
            from core.invoice_generator import generate_collections_statement_pdf
            company_id = 1
            if hasattr(request, 'user') and getattr(request.user, 'CompanyId', None):
                company_id = request.user.CompanyId

            if request.method == 'POST':
                data = request.data or {}
                records = data.get('records', [])
                source_type = data.get('source_type', 'ALL')
                period_text = data.get('period_label', 'All Records to Date')
                summary_stats = data.get('summary_stats', None)
            else:
                source_type = request.query_params.get('type', 'ALL')
                period_text = request.query_params.get('period_label') or 'All Records to Date'
                from_date = request.query_params.get('from_date') or None
                to_date = request.query_params.get('to_date') or None

                records = []
                if source_type in ('ALL', 'SALE'):
                    s_qs = Sales.objects.filter(IsApproved=True).exclude(Status='CANCELLED').filter(PaidAmount__gt=0)
                    if from_date:
                        s_qs = s_qs.filter(SalesDate__gte=from_date)
                    if to_date:
                        s_qs = s_qs.filter(SalesDate__lte=to_date)
                    for s in s_qs.order_by('-SalesDate', '-SalesId')[:500]:
                        records.append({
                            'date': str(s.SalesDate or ''),
                            'ref': s.InvoiceNo or s.SalesNo or f"INV-{s.SalesId}",
                            'source': 'SALE',
                            'party_name': getattr(s.CustomerLedger, 'LedgerName', None) or s.CustomerName or 'Direct Buyer',
                            'route_name': s.RouteName or 'Office',
                            'payment_mode': (s.PaymentMethod or 'CASH').upper(),
                            'amount': float(s.PaidAmount or 0),
                        })

                if source_type in ('ALL', 'RECEIPT'):
                    p_qs = (
                        Payment.objects
                        .filter(PartyLedger__isnull=False, Status='APPROVED', route_expenses__isnull=True)
                        .exclude(PartyLedger_id=31)
                        .exclude(PartyLedger__LedgerName__icontains='travelling')
                    )
                    if from_date:
                        p_qs = p_qs.filter(CreatedAt__date__gte=from_date)
                    if to_date:
                        p_qs = p_qs.filter(CreatedAt__date__lte=to_date)
                    for p in p_qs.order_by('-CreatedAt', '-PaymentId')[:500]:
                        p_date = p.CreatedAt.strftime('%Y-%m-%d') if p.CreatedAt else ''
                        records.append({
                            'date': p_date,
                            'ref': p.PaymentNo or p.VoucherNo or f"REC-{p.PaymentId}",
                            'source': 'RECEIPT',
                            'party_name': getattr(p.PartyLedger, 'LedgerName', None) or 'Customer',
                            'route_name': getattr(p, 'RouteName', None) or 'Office',
                            'payment_mode': (getattr(p, 'PaymentMode', None) or 'CASH').upper(),
                            'amount': float(p.Amount or 0),
                        })

                summary_stats = None

            pdf_bytes = generate_collections_statement_pdf(
                records=records,
                source_type=source_type,
                period_text=period_text,
                company_id=company_id,
                summary_stats=summary_stats,
            )

            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            clean_type = source_type.lower()
            filename = f"Collections_Statement_{clean_type}_{date.today().strftime('%Y%m%d')}.pdf"
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
        except Exception as e:
            return Response({'detail': f'Error generating collections statement PDF: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def destroy(self, request, *args, **kwargs):
        sale = self.get_object()
        company_id = getattr(request.user, 'CompanyId', 1) or 1
        with transaction.atomic():
            t_nos = []
            if sale.SalesNo:
                t_nos.append(sale.SalesNo)
            if sale.InvoiceNo:
                t_nos.append(sale.InvoiceNo)

            # 1. Reverse StockMovements
            StockMovement.objects.filter(
                CompanyId=company_id,
                TransactionNo__in=t_nos
            ).delete()

            # 2. Cancel and reverse Vouchers
            vouchers = Voucher.objects.filter(CompanyId=company_id, ReferenceTable='Sales', ReferenceId=sale.SalesId)
            for v in vouchers:
                v.IsCancelled = True
                v.save(update_fields=['IsCancelled'])
                v_ledgers = v.lines.values_list('Ledger_id', flat=True)
                sync_ledger_balances(*v_ledgers)

            # 3. Soft-delete by setting status CANCELLED and clean up associated receipts & vouchers
            sale.Status = 'CANCELLED'
            sale.save(update_fields=['Status'])
            post_sale_voucher(sale, company_id=company_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


