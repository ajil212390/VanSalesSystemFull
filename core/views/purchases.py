from ._shared import *

class PurchaseViewSet(viewsets.ModelViewSet):
    """
    Multi-table atomic transaction ViewSet for Purchases:
    - Purchase (voucher header)
    - PurchaseLine (item lines)
    - StockMovement (inwards stock allocation to godown)
    - Voucher (double-entry journal header)
    - VoucherLine (debit/credit accounting entries)
    """
    serializer_class = PurchaseSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        user = self.request.user
        company_id = getattr(user, 'CompanyId', 0)
        qs = Purchase.objects.select_related('SupplierLedger').prefetch_related('lines__Product', 'lines__Unit').all()
        if company_id:
            qs = qs.filter(CompanyId=company_id)
        return qs.order_by('-PurchaseDate', '-PurchaseId')

    def _get_system_ledger(self, company_id, group_id):
        ledger = Ledger.objects.filter(Group_id=group_id, CompanyId=company_id).first()
        if not ledger:
            ledger = Ledger.objects.filter(Group_id=group_id).first()
        return ledger

    def _get_ledger_by_name(self, company_id, name, fallback_group_id=None):
        ledger = Ledger.objects.filter(LedgerName__iexact=name, CompanyId=company_id).first()
        if not ledger and fallback_group_id:
            ledger = self._get_system_ledger(company_id, fallback_group_id)
        return ledger


    def create(self, request, *args, **kwargs):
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

        supplier_id = data.get('SupplierLedgerId')
        if not supplier_id:
            return Response({'detail': 'Supplier / Party Ledger is required.'}, status=status.HTTP_400_BAD_REQUEST)

        # Validate that the selected supplier is Sundry Creditor, Bank, or Cash (Strictly NO Sundry Debtors)
        supplier_ledger = Ledger.objects.filter(LedgerId=supplier_id).first()
        if not supplier_ledger:
            return Response({'detail': 'Selected supplier ledger does not exist.'}, status=status.HTTP_400_BAD_REQUEST)

        ALLOWED_PURCHASE_GROUPS = [16, 17, 24, 25]  # Cash, Bank Accounts, Sundry Creditors, Bank OD
        grp_id = supplier_ledger.Group_id
        grp_name = (supplier_ledger.Group.GroupName if supplier_ledger.Group else '').lower()
        if grp_id == 21 or 'debtor' in grp_name or 'customer' in grp_name:
            return Response(
                {'detail': 'Invalid supplier ledger. Sundry Debtors (Customers) cannot be selected as a supplier in a Purchase Invoice. Please select a Sundry Creditor, Bank, or Cash account.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if grp_id and grp_id not in ALLOWED_PURCHASE_GROUPS and 'creditor' not in grp_name and 'cash' not in grp_name and 'bank' not in grp_name:
            return Response(
                {'detail': 'Invalid supplier ledger. Only Sundry Creditors, Bank, or Cash accounts can be selected for purchase invoices.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        company_id = getattr(request.user, 'CompanyId', 1) or 1

        with transaction.atomic():
            sub_total = Decimal(str(data.get('SubTotal') or 0))
            tax_amount = Decimal(str(data.get('TaxAmount') or 0))
            grand_total = Decimal(str(data.get('GrandTotal') or 0))
            round_off = Decimal(str(data.get('RoundOff') or 0))

            purchase_no = data.get('PurchaseNo')
            if not purchase_no or not str(purchase_no).strip():
                existing = Purchase.objects.filter(CompanyId=company_id).values_list('PurchaseNo', flat=True)
                max_num = 0
                for pno in existing:
                    digits = ''.join(c for c in str(pno) if c.isdigit())
                    if digits:
                        try:
                            val = int(digits)
                            if val > max_num:
                                max_num = val
                        except ValueError:
                            pass
                purchase_no = f"{max_num + 1:03d}"
            else:
                digits = ''.join(c for c in str(purchase_no) if c.isdigit())
                purchase_no = digits if digits else "001"

            purchase_date = safe_parse_date(data.get('PurchaseDate') or data.get('purchase_date') or data.get('date')) or date.today()
            invoice_date = safe_parse_date(data.get('InvoiceDate') or data.get('invoice_date'))
            purchase = Purchase.objects.create(
                PurchaseNo=purchase_no,
                PurchaseDate=purchase_date,
                SupplierLedger_id=supplier_id,
                InvoiceNo=data.get('InvoiceNo') or None,
                InvoiceDate=invoice_date,
                Notes=data.get('Notes') or '',
                SubTotal=sub_total,
                TaxAmount=tax_amount,
                GrandTotal=grand_total,
                RoundOff=round_off,
                CompanyId=company_id,
                SalesOrderNo=data.get('SalesOrderNo') or None,
                SalesOrderDate=safe_parse_date(data.get('SalesOrderDate')),
                DeliveryNo=data.get('DeliveryNo') or None,
                DeliveryDate=safe_parse_date(data.get('DeliveryDate')),
                ModeOfTransport=data.get('ModeOfTransport') or None,
                TruckNo=data.get('TruckNo') or None,
                TransporterName=data.get('TransporterName') or None,
                TankerSealNo=data.get('TankerSealNo') or None,
                EWayBillNo=data.get('EWayBillNo') or None,
                EWayBillValidDate=safe_parse_date(data.get('EWayBillValidDate')),
                PartyName=data.get('PartyName') or None,
                PartyPhone=data.get('PartyPhone') or None,
                PartyAddress=data.get('PartyAddress') or None,
                PartyState=data.get('PartyState') or None,
                PartyPincode=data.get('PartyPincode') or None,
            )

            for idx, item in enumerate(lines_data):
                p_id = item.get('ProductId')
                prod = Product.objects.filter(ProductId=p_id).first() if p_id else None
                qty = Decimal(str(item.get('Quantity') or 0))
                rate = Decimal(str(item.get('CostPrice') or item.get('Rate') or 0))
                raw_tax = item.get('TaxPercent')
                if raw_tax is None or str(raw_tax).strip() == '':
                    raw_tax = item.get('GSTPercent')
                if raw_tax is None or str(raw_tax).strip() == '':
                    raw_tax = prod.GSTPercentage if prod else 0
                try:
                    tax_pct = Decimal(str(raw_tax or 0))
                except Exception:
                    tax_pct = Decimal('0.00')
                alt_unit_id = item.get('AltUnitId') or (prod.AltUnit_id if prod else None)
                unit_conv = Decimal(str(item.get('UnitConversion') or (prod.UnitConversion if prod else 1) or 1))
                alt_qty = Decimal(str(item.get('AltQuantity') or 0))

                if alt_qty > 0:
                    calc_qty = alt_qty
                elif alt_unit_id and unit_conv and unit_conv > 0 and unit_conv != Decimal('1'):
                    calc_qty = qty * unit_conv
                else:
                    calc_qty = qty

                taxable = Decimal(str(item.get('TaxableAmount') if item.get('TaxableAmount') is not None else (calc_qty * rate)))
                line_tax = Decimal(str(item.get('TaxAmount') if item.get('TaxAmount') is not None else ((taxable * tax_pct) / Decimal('100'))))
                total = Decimal(str(item.get('Total') if item.get('Total') is not None else (taxable + line_tax)))

                p_line = PurchaseLine.objects.create(
                    Purchase=purchase,
                    LineNo=idx + 1,
                    Product_id=p_id,
                    ProductName=item.get('ProductName') or (prod.ProductName if prod else ''),
                    Unit_id=item.get('UnitId') or (prod.Unit_id if prod else 1),
                    AltUnitId=alt_unit_id,
                    UnitConversion=Decimal(str(item.get('UnitConversion') or 1)),
                    CostPrice=rate,
                    TaxPercent=tax_pct,
                    TaxAmount=line_tax,
                    Quantity=qty,
                    Total=total,
                    DiscPercent=Decimal(str(item.get('DiscPercent') or 0)),
                    DiscAmount=Decimal(str(item.get('DiscAmount') or 0)),
                    CompanyId=company_id,
                )

                # StockMovement: Allocate to godown RouteVehicleDriverId=1
                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product_id=p_id,
                    Unit_id=p_line.Unit_id,
                    AltUnitId=alt_unit_id,
                    UnitConversion=Decimal(str(item.get('UnitConversion') or 1)),
                    RouteVehicleDriverId=1,
                    TransactionType='PURCHASE',
                    ReferenceId=purchase.PurchaseId,
                    ReferenceLineId=p_line.PurchaseLineId,
                    TransactionNo=purchase.PurchaseNo,
                    TransactionDate=purchase.PurchaseDate,
                    InQty=qty,
                    InCostRate=rate,
                    InCostAmount=taxable,
                    OutQty=0,
                    Narration=f"Purchase {purchase.PurchaseNo}: {item.get('ProductName', '')}",
                )

                # Update product master with latest purchase price (and GST rate) everywhere
                if prod and rate > 0:
                    prod.PurchasePrice = rate
                    fields_to_update = ['PurchasePrice']
                    if tax_pct is not None and tax_pct >= 0:
                        prod.GSTPercentage = tax_pct
                        fields_to_update.append('GSTPercentage')
                    prod.save(update_fields=fields_to_update)

            # Accounting Voucher
            voucher = Voucher.objects.create(
                VoucherNo=f"PUR-VCH-{purchase.PurchaseId}",
                VoucherDate=purchase.PurchaseDate,
                VoucherType='PURCHASE',
                ReferenceTable='Purchase',
                ReferenceId=purchase.PurchaseId,
                CompanyId=company_id,
                Narration=f"Purchase Inv #{purchase.InvoiceNo or purchase.PurchaseNo} from {purchase.SupplierLedger.LedgerName}",
                IsCancelled=False,
            )

            purchase_ledger = self._get_ledger_by_name(company_id, "Purchase", fallback_group_id=11)
            cgst_input_ledger = self._get_ledger_by_name(company_id, "CGST Input", fallback_group_id=3)
            sgst_input_ledger = self._get_ledger_by_name(company_id, "SGST Input", fallback_group_id=3)
            igst_input_ledger = self._get_ledger_by_name(company_id, "IGST Input", fallback_group_id=3)
            round_ledger = self._get_ledger_by_name(company_id, "Round Off", fallback_group_id=15)

            # Determine tax split
            cgst_amt = Decimal(str(data.get('CGSTAmount') or 0))
            sgst_amt = Decimal(str(data.get('SGSTAmount') or 0))
            igst_amt = Decimal(str(data.get('IGSTAmount') or 0))

            if cgst_amt == 0 and sgst_amt == 0 and igst_amt == 0 and tax_amount > 0:
                supplier = purchase.SupplierLedger
                is_intra = (not supplier or not supplier.StateId or supplier.StateId in [12, 32])
                if is_intra:
                    cgst_amt = (tax_amount / Decimal('2')).quantize(Decimal('0.01'))
                    sgst_amt = tax_amount - cgst_amt
                else:
                    igst_amt = tax_amount

            # Line 1: Credit Supplier
            VoucherLine.objects.create(
                Voucher=voucher,
                LineNo=1,
                Ledger_id=supplier_id,
                DebitAmount=Decimal('0.00'),
                CreditAmount=grand_total,
                Narration=f"Purchase {purchase.PurchaseNo}",
            )

            line_no = 2
            # Line 2: Debit Purchase Account
            if purchase_ledger:
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=line_no,
                    Ledger=purchase_ledger,
                    DebitAmount=sub_total,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"Purchase {purchase.PurchaseNo} goods",
                )
                line_no += 1

            # Line 3: Debit CGST Input
            if cgst_amt > 0 and cgst_input_ledger:
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=line_no,
                    Ledger=cgst_input_ledger,
                    DebitAmount=cgst_amt,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"CGST Input on {purchase.PurchaseNo}",
                )
                line_no += 1

            # Line 4: Debit SGST Input
            if sgst_amt > 0 and sgst_input_ledger:
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=line_no,
                    Ledger=sgst_input_ledger,
                    DebitAmount=sgst_amt,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"SGST Input on {purchase.PurchaseNo}",
                )
                line_no += 1

            # Line 5: Debit IGST Input
            if igst_amt > 0 and igst_input_ledger:
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=line_no,
                    Ledger=igst_input_ledger,
                    DebitAmount=igst_amt,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"IGST Input on {purchase.PurchaseNo}",
                )
                line_no += 1

            # Line 6: Round off adjustment
            if round_off != 0 and round_ledger:
                if round_off > 0:
                    VoucherLine.objects.create(
                        Voucher=voucher,
                        LineNo=line_no,
                        Ledger=round_ledger,
                        DebitAmount=round_off,
                        CreditAmount=Decimal('0.00'),
                        Narration="Round off adjustment",
                    )
                else:
                    VoucherLine.objects.create(
                        Voucher=voucher,
                        LineNo=line_no,
                        Ledger=round_ledger,
                        DebitAmount=Decimal('0.00'),
                        CreditAmount=abs(round_off),
                        Narration="Round off adjustment",
                    )

            # Sync All Involved Ledgers (Double-Entry Balance)
            affected_ledgers = {supplier_id}
            for l in [purchase_ledger, cgst_input_ledger, sgst_input_ledger, igst_input_ledger, round_ledger]:
                if l:
                    affected_ledgers.add(l.LedgerId)
            sync_ledger_balances(*affected_ledgers)

        serializer = self.get_serializer(purchase)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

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
        supplier_id = data.get('SupplierLedgerId') or instance.SupplierLedger_id
        if supplier_id:
            supplier_ledger = Ledger.objects.filter(LedgerId=supplier_id).first()
            if supplier_ledger:
                ALLOWED_PURCHASE_GROUPS = [16, 17, 24, 25]
                grp_id = supplier_ledger.Group_id
                grp_name = (supplier_ledger.Group.GroupName if supplier_ledger.Group else '').lower()
                if grp_id == 21 or 'debtor' in grp_name or 'customer' in grp_name:
                    return Response(
                        {'detail': 'Invalid supplier ledger. Sundry Debtors (Customers) cannot be selected as a supplier in a Purchase Invoice. Please select a Sundry Creditor, Bank, or Cash account.'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                if grp_id and grp_id not in ALLOWED_PURCHASE_GROUPS and 'creditor' not in grp_name and 'cash' not in grp_name and 'bank' not in grp_name:
                    return Response(
                        {'detail': 'Invalid supplier ledger. Only Sundry Creditors, Bank, or Cash accounts can be selected for purchase invoices.'},
                        status=status.HTTP_400_BAD_REQUEST
                    )

        # Validate that stock from this purchase has not already been dispatched beyond the new quantity
        old_lines_map = {pl.Product_id: Decimal(str(pl.Quantity or 0)) for pl in instance.lines.all() if pl.Product_id}
        for item in lines_data:
            p_id = item.get('ProductId') or item.get('product_id')
            new_qty = Decimal(str(item.get('Quantity') or 0))
            if p_id in old_lines_map:
                old_qty = old_lines_map[p_id]
                if new_qty < old_qty:
                    diff = old_qty - new_qty
                    prod = Product.objects.filter(ProductId=p_id).first()
                    g_movs = StockMovement.objects.filter(
                        CompanyId=company_id,
                        Product_id=p_id,
                        RouteVehicleDriverId=1
                    )
                    f_in = g_movs.filter(
                        Q(TransactionType__in=['PURCHASE', 'GODOWN_RETURN_FULL', 'RECEIPT_NOTE_RETURN', 'OPENING_STOCK', 'ADJUSTMENT_IN', 'GODOWN_TRANSFER_IN', 'VAN_UNLOAD_FULL']) |
                        Q(TransactionType='DELIVERY_NOTE', InQty__gt=0)
                    ).aggregate(tot_in=Sum('InQty'))['tot_in'] or Decimal('0.00')
                    f_out = g_movs.filter(
                        Q(TransactionType__in=['PURCHASE_RETURN', 'ADJUSTMENT_OUT', 'DIRECT_SALE', 'VAN_SALE', 'SALE', 'GODOWN_TRANSFER_OUT']) |
                        Q(TransactionType='DELIVERY_NOTE', OutQty__gt=0)
                    ).aggregate(tot_out=Sum('OutQty'))['tot_out'] or Decimal('0.00')
                    current_godown_stock = max(Decimal('0.00'), f_in - f_out)
                    if diff > current_godown_stock:
                        p_name = prod.ProductName if prod else 'Item'
                        return Response({
                            'detail': f'Cannot reduce purchase quantity for {p_name} by {diff}: Stock has already been allocated to delivery vans. Current available godown stock is only {current_godown_stock}.'
                        }, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            sub_total = Decimal(str(data.get('SubTotal') or 0))
            tax_amount = Decimal(str(data.get('TaxAmount') or 0))
            grand_total = Decimal(str(data.get('GrandTotal') or 0))
            round_off = Decimal(str(data.get('RoundOff') or 0))

            if 'PurchaseNo' in data and data.get('PurchaseNo'):
                digits = ''.join(c for c in str(data.get('PurchaseNo')) if c.isdigit())
                if digits:
                    instance.PurchaseNo = digits
            pdate_val = data.get('PurchaseDate') or data.get('purchase_date') or data.get('date')
            if pdate_val:
                parsed_pdate = safe_parse_date(pdate_val)
                if parsed_pdate:
                    instance.PurchaseDate = parsed_pdate
            instance.SupplierLedger_id = supplier_id
            instance.InvoiceNo = data.get('InvoiceNo', instance.InvoiceNo)
            inv_date_val = data.get('InvoiceDate') or data.get('invoice_date')
            if inv_date_val:
                instance.InvoiceDate = safe_parse_date(inv_date_val)
            instance.Notes = data.get('Notes', instance.Notes)
            instance.SubTotal = sub_total
            instance.TaxAmount = tax_amount
            instance.GrandTotal = grand_total
            instance.RoundOff = round_off
            instance.SalesOrderNo = data.get('SalesOrderNo', instance.SalesOrderNo)
            if 'SalesOrderDate' in data:
                instance.SalesOrderDate = safe_parse_date(data.get('SalesOrderDate'))
            instance.DeliveryNo = data.get('DeliveryNo', instance.DeliveryNo)
            if 'DeliveryDate' in data:
                instance.DeliveryDate = safe_parse_date(data.get('DeliveryDate'))
            instance.ModeOfTransport = data.get('ModeOfTransport', instance.ModeOfTransport)
            instance.TruckNo = data.get('TruckNo', instance.TruckNo)
            instance.TransporterName = data.get('TransporterName', instance.TransporterName)
            instance.TankerSealNo = data.get('TankerSealNo', instance.TankerSealNo)
            instance.EWayBillNo = data.get('EWayBillNo', instance.EWayBillNo)
            if 'EWayBillValidDate' in data:
                instance.EWayBillValidDate = safe_parse_date(data.get('EWayBillValidDate'))
            instance.PartyName = data.get('PartyName', instance.PartyName)
            instance.PartyPhone = data.get('PartyPhone', instance.PartyPhone)
            instance.PartyAddress = data.get('PartyAddress', instance.PartyAddress)
            instance.PartyState = data.get('PartyState', instance.PartyState)
            instance.PartyPincode = data.get('PartyPincode', instance.PartyPincode)
            instance.save()

            # Clean old dependent lines & collect affected ledgers
            StockMovement.objects.filter(TransactionType='PURCHASE', ReferenceId=instance.PurchaseId).delete()
            vouchers = Voucher.objects.filter(ReferenceTable='Purchase', ReferenceId=instance.PurchaseId)
            affected_ledger_ids = {supplier_id, instance.SupplierLedger_id}
            for v in vouchers:
                for vl in v.lines.all():
                    if vl.Ledger_id:
                        affected_ledger_ids.add(vl.Ledger_id)
                v.lines.all().delete()
            vouchers.delete()
            instance.lines.all().delete()

            # Recreate lines & stock
            for idx, item in enumerate(lines_data):
                p_id = item.get('ProductId')
                prod = Product.objects.filter(ProductId=p_id).first() if p_id else None
                qty = Decimal(str(item.get('Quantity') or 0))
                rate = Decimal(str(item.get('CostPrice') or item.get('Rate') or 0))
                raw_tax = item.get('TaxPercent')
                if raw_tax is None or str(raw_tax).strip() == '':
                    raw_tax = item.get('GSTPercent')
                if raw_tax is None or str(raw_tax).strip() == '':
                    raw_tax = prod.GSTPercentage if prod else 0
                try:
                    tax_pct = Decimal(str(raw_tax or 0))
                except Exception:
                    tax_pct = Decimal('0.00')
                alt_unit_id = item.get('AltUnitId') or item.get('UnitId')
                unit_conv = Decimal(str(item.get('UnitConversion') or 1))
                alt_qty = Decimal(str(item.get('AltQuantity') or 0))

                if alt_qty > 0:
                    calc_qty = alt_qty
                elif alt_unit_id and unit_conv and unit_conv > 0 and unit_conv != Decimal('1'):
                    calc_qty = qty * unit_conv
                else:
                    calc_qty = qty

                taxable = Decimal(str(item.get('TaxableAmount') if item.get('TaxableAmount') is not None else (calc_qty * rate)))
                line_tax = Decimal(str(item.get('TaxAmount') if item.get('TaxAmount') is not None else ((taxable * tax_pct) / Decimal('100'))))
                total = Decimal(str(item.get('Total') if item.get('Total') is not None else (taxable + line_tax)))

                p_line = PurchaseLine.objects.create(
                    Purchase=instance,
                    LineNo=idx + 1,
                    Product_id=item.get('ProductId'),
                    ProductName=item.get('ProductName'),
                    Unit_id=item.get('UnitId'),
                    AltUnitId=alt_unit_id,
                    UnitConversion=Decimal(str(item.get('UnitConversion') or 1)),
                    CostPrice=rate,
                    TaxPercent=tax_pct,
                    TaxAmount=line_tax,
                    Quantity=qty,
                    Total=total,
                    DiscPercent=Decimal(str(item.get('DiscPercent') or 0)),
                    DiscAmount=Decimal(str(item.get('DiscAmount') or 0)),
                    CompanyId=company_id,
                )

                StockMovement.objects.create(
                    CompanyId=company_id,
                    Product_id=item.get('ProductId'),
                    Unit_id=item.get('UnitId'),
                    AltUnitId=alt_unit_id,
                    UnitConversion=Decimal(str(item.get('UnitConversion') or 1)),
                    RouteVehicleDriverId=1,
                    TransactionType='PURCHASE',
                    ReferenceId=instance.PurchaseId,
                    ReferenceLineId=p_line.PurchaseLineId,
                    TransactionNo=instance.PurchaseNo,
                    TransactionDate=instance.PurchaseDate,
                    InQty=qty,
                    InCostRate=rate,
                    InCostAmount=taxable,
                    OutQty=0,
                    Narration=f"Purchase {instance.PurchaseNo}: {item.get('ProductName', '')}",
                )

                # Update product master with latest purchase price (and GST rate) everywhere
                if prod and rate > 0:
                    prod.PurchasePrice = rate
                    fields_to_update = ['PurchasePrice']
                    if tax_pct is not None and tax_pct >= 0:
                        prod.GSTPercentage = tax_pct
                        fields_to_update.append('GSTPercentage')
                    prod.save(update_fields=fields_to_update)

            # Recreate Voucher
            voucher = Voucher.objects.create(
                VoucherNo=f"PUR-VCH-{instance.PurchaseId}",
                VoucherDate=instance.PurchaseDate,
                VoucherType='PURCHASE',
                ReferenceTable='Purchase',
                ReferenceId=instance.PurchaseId,
                CompanyId=company_id,
                Narration=f"Purchase Inv #{instance.InvoiceNo or instance.PurchaseNo} from {instance.SupplierLedger.LedgerName}",
                IsCancelled=False,
            )

            purchase_ledger = self._get_ledger_by_name(company_id, "Purchase", fallback_group_id=11)
            cgst_input_ledger = self._get_ledger_by_name(company_id, "CGST Input", fallback_group_id=3)
            sgst_input_ledger = self._get_ledger_by_name(company_id, "SGST Input", fallback_group_id=3)
            igst_input_ledger = self._get_ledger_by_name(company_id, "IGST Input", fallback_group_id=3)
            round_ledger = self._get_ledger_by_name(company_id, "Round Off", fallback_group_id=15)

            # Determine tax split
            cgst_amt = Decimal(str(data.get('CGSTAmount') or 0))
            sgst_amt = Decimal(str(data.get('SGSTAmount') or 0))
            igst_amt = Decimal(str(data.get('IGSTAmount') or 0))

            if cgst_amt == 0 and sgst_amt == 0 and igst_amt == 0 and tax_amount > 0:
                supplier = instance.SupplierLedger
                is_intra = (not supplier or not supplier.StateId or supplier.StateId in [12, 32])
                if is_intra:
                    cgst_amt = (tax_amount / Decimal('2')).quantize(Decimal('0.01'))
                    sgst_amt = tax_amount - cgst_amt
                else:
                    igst_amt = tax_amount

            VoucherLine.objects.create(
                Voucher=voucher,
                LineNo=1,
                Ledger_id=supplier_id,
                DebitAmount=Decimal('0.00'),
                CreditAmount=grand_total,
                Narration=f"Purchase {instance.PurchaseNo}",
            )

            line_no = 2
            if purchase_ledger:
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=line_no,
                    Ledger=purchase_ledger,
                    DebitAmount=sub_total,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"Purchase {instance.PurchaseNo} goods",
                )
                line_no += 1

            if cgst_amt > 0 and cgst_input_ledger:
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=line_no,
                    Ledger=cgst_input_ledger,
                    DebitAmount=cgst_amt,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"CGST Input on {instance.PurchaseNo}",
                )
                line_no += 1

            if sgst_amt > 0 and sgst_input_ledger:
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=line_no,
                    Ledger=sgst_input_ledger,
                    DebitAmount=sgst_amt,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"SGST Input on {instance.PurchaseNo}",
                )
                line_no += 1

            if igst_amt > 0 and igst_input_ledger:
                VoucherLine.objects.create(
                    Voucher=voucher,
                    LineNo=line_no,
                    Ledger=igst_input_ledger,
                    DebitAmount=igst_amt,
                    CreditAmount=Decimal('0.00'),
                    Narration=f"IGST Input on {instance.PurchaseNo}",
                )
                line_no += 1

            if round_off != 0 and round_ledger:
                if round_off > 0:
                    VoucherLine.objects.create(
                        Voucher=voucher,
                        LineNo=line_no,
                        Ledger=round_ledger,
                        DebitAmount=round_off,
                        CreditAmount=Decimal('0.00'),
                        Narration="Round off adjustment",
                    )
                else:
                    VoucherLine.objects.create(
                        Voucher=voucher,
                        LineNo=line_no,
                        Ledger=round_ledger,
                        DebitAmount=Decimal('0.00'),
                        CreditAmount=abs(round_off),
                        Narration="Round off adjustment",
                    )

            # Sync All Involved Ledgers (both old and new)
            for l in [purchase_ledger, cgst_input_ledger, sgst_input_ledger, igst_input_ledger, round_ledger]:
                if l:
                    affected_ledger_ids.add(l.LedgerId)
            sync_ledger_balances(*affected_ledger_ids)

        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        company_id = instance.CompanyId or getattr(request.user, 'CompanyId', 1) or 1
        godown_rvd_ids, _, _, _ = get_godown_internal_ids(company_id)

        # Validate that stock from this purchase has not already been allocated or dispatched to vans
        for pl in instance.lines.all().select_related('Product'):
            if not pl.Product:
                continue
            line_qty = Decimal(str(pl.Quantity or 0))

            # 1. Total available physical stock across all godowns
            g_movs = StockMovement.objects.filter(
                CompanyId=company_id,
                Product=pl.Product
            ).filter(
                Q(RouteVehicleDriverId__in=godown_rvd_ids) |
                Q(TransactionType__iexact='PURCHASE', ReferenceId=instance.PurchaseId) |
                Q(TransactionType__iexact='PURCHASE', TransactionNo=instance.PurchaseNo)
            )
            f_in = g_movs.filter(
                Q(TransactionType__in=['PURCHASE', 'GODOWN_RETURN_FULL', 'RECEIPT_NOTE_RETURN', 'OPENING_STOCK', 'ADJUSTMENT_IN', 'GODOWN_TRANSFER_IN', 'VAN_UNLOAD_FULL']) |
                Q(TransactionType='DELIVERY_NOTE', InQty__gt=0)
            ).aggregate(tot_in=Sum('InQty'))['tot_in'] or Decimal('0.00')
            f_out = g_movs.filter(
                Q(TransactionType__in=['PURCHASE_RETURN', 'ADJUSTMENT_OUT', 'DIRECT_SALE', 'VAN_SALE', 'SALE', 'GODOWN_TRANSFER_OUT']) |
                Q(TransactionType='DELIVERY_NOTE', OutQty__gt=0)
            ).aggregate(tot_out=Sum('OutQty'))['tot_out'] or Decimal('0.00')
            current_godown_stock = max(Decimal('0.00'), f_in - f_out)

            # 2. Check active van allocations currently holding this stock in transit
            van_movs = StockMovement.objects.filter(
                CompanyId=company_id,
                Product=pl.Product
            ).exclude(
                RouteVehicleDriverId__in=godown_rvd_ids
            ).aggregate(
                tot_in=Sum('InQty'),
                tot_out=Sum('OutQty')
            )
            van_held = max(Decimal('0.00'), (van_movs['tot_in'] or Decimal('0.00')) - (van_movs['tot_out'] or Decimal('0.00')))

            # Only block if delivery vans actually hold active dispatched stock for this product
            if van_held > 0 and line_qty > current_godown_stock:
                return Response({
                    'detail': f'Cannot delete purchase #{instance.PurchaseNo}: {pl.Product.ProductName} stock ({line_qty}) is currently loaded on delivery vans ({van_held} in transit). Please delete or settle the van delivery notes first.'
                }, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            supplier_id = instance.SupplierLedger_id
            StockMovement.objects.filter(
                CompanyId=company_id
            ).filter(
                Q(TransactionType__iexact='PURCHASE') &
                (Q(ReferenceId=instance.PurchaseId) | Q(TransactionNo=instance.PurchaseNo))
            ).delete()
            vouchers = Voucher.objects.filter(ReferenceTable='Purchase', ReferenceId=instance.PurchaseId)
            affected_ledger_ids = {supplier_id} if supplier_id else set()
            for v in vouchers:
                for vl in v.lines.all():
                    if vl.Ledger_id:
                        affected_ledger_ids.add(vl.Ledger_id)
                v.lines.all().delete()
            vouchers.delete()
            instance.lines.all().delete()
            company_id = instance.CompanyId
            instance.delete()
            round_ledger = self._get_ledger_by_name(company_id, "Round Off", fallback_group_id=15)
            if round_ledger:
                affected_ledger_ids.add(round_ledger.LedgerId)
            sync_ledger_balances(*affected_ledger_ids)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'], url_path='supplier-statement-pdf', permission_classes=[AllowAny])
    def supplier_statement_pdf(self, request):
        """
        Generates and streams an official Supplier Account Statement PDF.
        Lookup via ?supplier_id=... or ?ledger_id=... with optional &from_date=...&to_date=...
        """
        supp_id = request.query_params.get('supplier_id') or request.query_params.get('ledger_id')
        if not supp_id:
            return Response({'detail': 'Please provide a valid "supplier_id".'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            supp_id = int(supp_id)
        except ValueError:
            return Response({'detail': 'Invalid supplier_id format.'}, status=status.HTTP_400_BAD_REQUEST)

        supplier = Ledger.objects.filter(LedgerId=supp_id).first()
        if not supplier:
            return Response({'detail': f'Supplier account #{supp_id} not found.'}, status=status.HTTP_404_NOT_FOUND)

        company_id = getattr(supplier, 'CompanyId', 1) or 1
        from_date = request.query_params.get('from_date') or None
        to_date = request.query_params.get('to_date') or None

        purchases_qs = Purchase.objects.filter(SupplierLedger=supplier).order_by('PurchaseDate', 'PurchaseId')
        payments_qs = Payment.objects.filter(PartyLedger=supplier).order_by('CreatedAt', 'PaymentId')

        try:
            from core.invoice_generator import generate_supplier_statement_pdf
            pdf_bytes = generate_supplier_statement_pdf(
                supplier, purchases_qs, payments_qs, company_id=company_id, from_date=from_date, to_date=to_date
            )
            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            clean_name = "".join(c for c in supplier.LedgerName if c.isalnum() or c in (' ', '_', '-')).strip().replace(' ', '_')
            filename = f"Supplier_Statement_{clean_name}_{date.today().strftime('%Y%m%d')}.pdf"
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            return response
        except Exception as e:
            return Response({'detail': f'Error generating supplier statement PDF: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

