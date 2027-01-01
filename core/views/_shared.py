import re
import time
import logging
from datetime import date, datetime, timedelta

logger = logging.getLogger(__name__)
from decimal import Decimal, ROUND_HALF_UP
from django.db import models, transaction, IntegrityError
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework import status, viewsets
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.throttling import AnonRateThrottle
from drf_spectacular.utils import extend_schema
from django.db.models import Sum, F, Q


def safe_parse_date(val):
    if not val:
        return None
    if isinstance(val, (date, datetime)):
        return val if isinstance(val, date) else val.date()
    val_str = str(val).strip().split('T')[0].split(' ')[0]
    if not val_str:
        return None
    # 1. Try ISO YYYY-MM-DD
    if re.match(r'^\d{4}-\d{1,2}-\d{1,2}$', val_str):
        try:
            return datetime.strptime(val_str, '%Y-%m-%d').date()
        except ValueError:
            pass
    # 2. Try common international and Indian date formats
    for fmt in ('%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y', '%m/%d/%Y', '%Y/%m/%d', '%d/%m/%y', '%d-%m-%y'):
        try:
            return datetime.strptime(val_str, fmt).date()
        except ValueError:
            pass
    return None


from core.models import (
    State, UserRole, Company, Driver, Route, Vehicle, RouteVehicleDriver,
    User, Category, Unit, Product, Group, Ledger, ProductPriceAudit, CustomerProductPrice, PriceUpdateHistory,
    Purchase, PurchaseLine, Sales, SalesLine, StockMovement, Voucher, VoucherLine,
    Payment, PaymentLine, BillwiseAllocation, LedgerLine, RouteExpense,
    DeliveryNote, DeliveryNoteLine,
    ReceiptNote, ReceiptNoteLine,
    SaleEditHistory, ConnectionPackage, ConnectionPackageItem,
    CustomerAdvance, AdvanceAdjustment
)


from core.serializers import (
    LoginSerializer, RegisterSerializer, UserMeSerializer,
    CompanySerializer, StateSerializer, UserRoleSerializer,
    DriverSerializer, RouteSerializer, VehicleSerializer, RouteVehicleDriverSerializer,
    UserManagementSerializer, CategorySerializer, UnitSerializer, ProductSerializer,
    GroupSerializer, LedgerSerializer, ProductPriceAuditSerializer, CustomerProductPriceSerializer, PriceUpdateHistorySerializer,
    PurchaseSerializer, PurchaseLineSerializer, PaymentSerializer, PaymentLineSerializer, BillwiseAllocationSerializer,
    LedgerLineSerializer,
    SaleEditHistorySerializer, ConnectionPackageSerializer, ConnectionPackageItemSerializer
)

from core.permissions import HasModulePermission, MODULE_COMPANY


def _split_sales_cash_bank(sales_iterable):
    """Sums actual PaidAmount into (cash_total, bank_total) across Cash, Split, and any Bank/UPI/PaymentGroup."""
    c_total = 0.0
    b_total = 0.0
    for s in sales_iterable:
        paid = float(s.PaidAmount if s.PaidAmount is not None else 0)
        if paid <= 0:
            continue
        pm = (s.PaymentMethod or 'CASH').strip().upper()
        if pm == 'SPLIT':
            c_m = re.search(r'Cash:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '', re.IGNORECASE)
            u_m = re.search(r'(?:UPI|Bank|Online):\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '', re.IGNORECASE)
            c_val = float(c_m.group(1).replace(',', '')) if c_m else 0.0
            u_val = float(u_m.group(1).replace(',', '')) if u_m else 0.0
            if c_val <= 0 and u_val <= 0:
                c_val = paid
            elif c_val > 0 and u_val <= 0 and paid > c_val:
                u_val = paid - c_val
            elif u_val > 0 and c_val <= 0 and paid > u_val:
                c_val = paid - u_val
            elif (c_val + u_val) > 0 and abs((c_val + u_val) - paid) > 0.01:
                scale = paid / (c_val + u_val)
                c_val *= scale
                u_val *= scale
            c_total += c_val
            b_total += u_val
        elif 'CASH' in pm:
            c_total += paid
        else:
            b_total += paid
    return c_total, b_total


def safe_sync_sequence(table_name, pk_col):
    """
    Safely adjusts PostgreSQL sequence to MAX(pk_col) using an isolated savepoint.
    Never crashes and never aborts the parent transaction.
    """
    try:
        from django.db import connection, transaction
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT pg_get_serial_sequence('\"{table_name}\"', '{pk_col}')")
                res = cursor.fetchone()
                if res and res[0]:
                    seq = res[0]
                    cursor.execute(f'SELECT COALESCE(MAX("{pk_col}"), 0) FROM "{table_name}"')
                    max_id = cursor.fetchone()[0]
                    if max_id > 0:
                        cursor.execute("SELECT setval(%s, %s, true)", [seq, max_id])
    except Exception:
        pass


def sanitize_sale_edit_history(histories, current_grand_total):
    """
    Sanitizes sale edit history records to ensure a continuous, mathematically sound audit trail.
    Heals any legacy records where NewGrandTotal was accidentally saved as PaidAmount.
    """
    h_list = list(histories)
    if not h_list:
        return []
    from decimal import Decimal
    gt = Decimal(str(current_grand_total or 0))
    for i in range(len(h_list)):
        h = h_list[i]
        target_new = gt if i == len(h_list) - 1 else getattr(h_list[i + 1], 'OldGrandTotal', 0)
        target_old = getattr(h_list[i - 1], 'NewGrandTotal', 0) if i > 0 else getattr(h, 'OldGrandTotal', 0)

        if target_new and Decimal(str(target_new)) > Decimal('0.00') and getattr(h, 'NewGrandTotal', 0) != target_new:
            h.NewGrandTotal = target_new
        if target_old and Decimal(str(target_old)) > Decimal('0.00') and getattr(h, 'OldGrandTotal', 0) != target_old:
            h.OldGrandTotal = target_old

    h_list.reverse()
    return h_list


def sync_ledger_balances(*ledger_ids):
    """
    Recalculates DebitBalance, CreditBalance, and CurrentBalance for the given ledger IDs
    directly from actual non-cancelled VoucherLines + OpeningBalance.
    If no ledger_ids provided, recalculates for ALL ledgers.
    Guarantees balances never drift, go negative unexpectedly, or corrupt on voucher deletion.
    """
    ids = sorted(list(set(int(lid) for lid in ledger_ids if lid)))
    if ids:
        ledgers = Ledger.objects.filter(LedgerId__in=ids).order_by('LedgerId')
    else:
        ledgers = Ledger.objects.all().order_by('LedgerId')

    for l in ledgers:
        v_agg = VoucherLine.objects.filter(Ledger=l, Voucher__IsCancelled=False).aggregate(
            tot_dr=Sum('DebitAmount'),
            tot_cr=Sum('CreditAmount')
        )
        tot_dr = v_agg['tot_dr'] or Decimal('0.00')
        tot_cr = v_agg['tot_cr'] or Decimal('0.00')
        op = l.OpeningBalance or Decimal('0.00')
        op_net = op if (l.OpeningBalanceType or 'DR').upper() == 'DR' else -op
        curr = op_net + tot_dr - tot_cr

        Ledger.objects.filter(LedgerId=l.LedgerId).update(
            DebitBalance=tot_dr,
            CreditBalance=tot_cr,
            CurrentBalance=curr
        )


_sales_columns_checked = False


def ensure_sales_columns():
    global _sales_columns_checked
    if _sales_columns_checked:
        return
    try:
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute("""
                ALTER TABLE "Sales" ADD COLUMN IF NOT EXISTS "GodownId" bigint;
                UPDATE "Sales" s
                SET "GodownId" = dn."GodownId"
                FROM "DeliveryNote" dn
                WHERE s."RouteTripId" = dn."DeliveryNoteId"
                  AND s."GodownId" IS NULL
                  AND dn."GodownId" IS NOT NULL;
                UPDATE "Sales" s
                SET "GodownId" = g."GodownId"
                FROM "Godown" g
                WHERE s."RouteVehicleDriverId" = g."RouteVehicleDriverId"
                  AND s."GodownId" IS NULL;
                UPDATE "Sales" s
                SET "GodownId" = u."GodownId"
                FROM "User" u
                WHERE s."ApprovedById" = u."UserId"
                  AND s."GodownId" IS NULL
                  AND u."GodownId" IS NOT NULL;
                UPDATE "Sales" s
                SET "GodownId" = g."GodownId"
                FROM "Godown" g
                WHERE s."GodownId" IS NULL
                  AND UPPER(COALESCE(s."InvoiceNo", '')) LIKE 'INVT-%'
                  AND LOWER(g."GodownName") LIKE '%thalassery%';
                UPDATE "Sales" s
                SET "GodownId" = COALESCE(
                    (SELECT g."GodownId" FROM "Godown" g WHERE g."IsCentral" = TRUE LIMIT 1),
                    1
                )
                WHERE s."GodownId" IS NULL;
            """)
        _sales_columns_checked = True
    except Exception:
        pass


_payment_columns_checked = False


def ensure_payment_columns():
    global _payment_columns_checked
    if _payment_columns_checked:
        return
    try:
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute("""
                ALTER TABLE "Payment" ADD COLUMN IF NOT EXISTS "PaymentNo" varchar(100);
                ALTER TABLE "Payment" ADD COLUMN IF NOT EXISTS "ReferenceNumber" varchar(100);
                ALTER TABLE "Payment" ADD COLUMN IF NOT EXISTS "Status" varchar(50) DEFAULT 'APPROVED';
                ALTER TABLE "Payment" ADD COLUMN IF NOT EXISTS "DeliveryNoteId" bigint;
                ALTER TABLE "Payment" ADD COLUMN IF NOT EXISTS "GodownId" bigint;
                UPDATE "Payment" p
                SET "GodownId" = dn."GodownId"
                FROM "DeliveryNote" dn
                WHERE p."DeliveryNoteId" = dn."DeliveryNoteId"
                  AND p."GodownId" IS NULL
                  AND dn."GodownId" IS NOT NULL;
                UPDATE "Payment" SET "Status" = 'PENDING'
                WHERE ("Status" IS NULL OR TRIM("Status") = '') AND "ReferenceNumber" LIKE 'TREC-%';
                UPDATE "Payment" SET "Status" = 'APPROVED'
                WHERE "Status" IS NULL OR TRIM("Status") = '';
            """)

        # Clean up: Supplier Payments (Sundry Creditors like Super Gas) must NEVER have REC- numbers!
        from core.models import Ledger
        supplier_ledger_ids = set(
            Ledger.objects.filter(
                Q(Group_id=24) | Q(Group__GroupName__icontains='creditor') | Q(Group__GroupName__icontains='supplier')
            ).values_list('LedgerId', flat=True)
        )
        if supplier_ledger_ids:
            # Fix any supplier payments that mistakenly got REC- numbers
            corrupted_supplier_pmts = Payment.objects.filter(
                PartyLedger_id__in=supplier_ledger_ids
            ).exclude(
                Status__in=['CANCELLED', 'REJECTED', 'VOID']
            ).filter(
                Q(PaymentNo__startswith='REC-') | Q(PaymentNo__isnull=True) | Q(PaymentNo='')
            )
            for sp in corrupted_supplier_pmts:
                sp.PaymentNo = f"PAY-{sp.PaymentId:03d}"
                sp.Status = 'APPROVED'
                sp.save(update_fields=['PaymentNo', 'Status'])
                vch = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=sp.PaymentId).first()
                if vch:
                    vch.VoucherType = 'PAYMENT'
                    if not vch.VoucherNo or vch.VoucherNo.startswith('REC-'):
                        vch.VoucherNo = f"PAY-VCH-{sp.PaymentId}"
                    vch.save(update_fields=['VoucherType', 'VoucherNo'])

        # Auto-assign sequential PaymentNo (REC-001, REC-002...) ONLY to approved customer receipts that lack a PaymentNo
        existing_pmts = Payment.objects.filter(
            route_expenses__isnull=True
        ).exclude(
            PartyLedger_id=31
        ).exclude(
            PartyLedger__LedgerName__icontains='travelling'
        ).exclude(
            PartyLedger_id__in=supplier_ledger_ids
        ).exclude(
            Status__in=['PENDING', 'CANCELLED', 'REJECTED', 'VOID']
        ).order_by('PaymentId')

        for p in existing_pmts:
            p_stat = str(p.Status or '').strip().upper()
            p_ref = str(p.ReferenceNumber or '').strip().upper()
            if p_stat != 'APPROVED' or p_ref.startswith('TREC-'):
                continue
            if not p.PaymentNo:
                p.PaymentNo = get_next_receipt_number()
                p.save(update_fields=['PaymentNo'])

        # Fix any historical split payments that ended up with only 1 line
        split_sales = Sales.objects.filter(
            Q(PaymentMethod__iexact='SPLIT') | Q(Notes__icontains='SPLIT') | Q(Notes__icontains='Cash:')
        ).exclude(Status='CANCELLED')
        for s in split_sales:
            p_rec = Payment.objects.filter(
                Q(Narration__icontains=s.SalesNo) | (Q(Narration__icontains=s.InvoiceNo) if s.InvoiceNo else Q())
            ).exclude(Status='CANCELLED').first()
            if p_rec and p_rec.lines.count() <= 1:
                c_m = re.search(r'Cash[:\s\-\=]+[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '', re.IGNORECASE)
                u_m = re.search(r'(?:UPI|Bank|Online)[:\s\-\=]+[₹Rs\.]*\s*([\d,]+\.?\d*)', s.Notes or '', re.IGNORECASE)
                c_val = Decimal(c_m.group(1).replace(',', '')) if c_m else Decimal('0.00')
                u_val = Decimal(u_m.group(1).replace(',', '')) if u_m else Decimal('0.00')
                if c_val <= 0 and u_val <= 0:
                    c_val = (p_rec.Amount / Decimal('2.00')).quantize(Decimal('0.01'))
                    u_val = p_rec.Amount - c_val
                elif c_val > 0 and u_val <= 0 and p_rec.Amount > c_val:
                    u_val = p_rec.Amount - c_val
                elif u_val > 0 and c_val <= 0 and p_rec.Amount > u_val:
                    c_val = p_rec.Amount - u_val

                if c_val > 0 and u_val > 0:
                    c_led = Ledger.objects.filter(LedgerId=24).first() or Ledger.objects.filter(Group__GroupName__icontains='Cash').first()
                    b_led = Ledger.objects.filter(LedgerId=56).first() or Ledger.objects.filter(Group__GroupName__icontains='Bank').first()
                    if c_led and b_led:
                        p_rec.lines.all().delete()
                        BillwiseAllocation.objects.filter(ReferenceTable='Receipt', ReferenceId=p_rec.PaymentId).delete()
                        b_ref = s.InvoiceNo or s.SalesNo
                        pl1 = PaymentLine.objects.create(
                            Payment=p_rec, LineNo=1, PaymentMode='Cash',
                            Ledger=c_led, Amount=c_val, Narration=f"Cash Split for {b_ref}"
                        )
                        BillwiseAllocation.objects.create(
                            PaymentLine=pl1, ReferenceTable='Receipt', ReferenceId=p_rec.PaymentId,
                            BillType='SALES', BillReference=b_ref, BillDate=s.SalesDate,
                            AllocationType='Against Reference', AllocatedAmount=c_val, CompanyId=s.CompanyId or 1
                        )
                        pl2 = PaymentLine.objects.create(
                            Payment=p_rec, LineNo=2, PaymentMode='Bank',
                            Ledger=b_led, Amount=u_val, Narration=f"UPI Split for {b_ref}"
                        )
                        BillwiseAllocation.objects.create(
                            PaymentLine=pl2, ReferenceTable='Receipt', ReferenceId=p_rec.PaymentId,
                            BillType='SALES', BillReference=b_ref, BillDate=s.SalesDate,
                            AllocationType='Against Reference', AllocatedAmount=u_val, CompanyId=s.CompanyId or 1
                        )
                        rc_vch = Voucher.objects.filter(ReferenceTable='Payment', ReferenceId=p_rec.PaymentId).first()
                        if rc_vch:
                            rc_vch.lines.all().delete()
                            VoucherLine.objects.create(
                                Voucher=rc_vch, LineNo=1, Ledger=c_led,
                                DebitAmount=c_val, CreditAmount=Decimal('0.00'), Narration="Cash Split Receipt"
                            )
                            VoucherLine.objects.create(
                                Voucher=rc_vch, LineNo=2, Ledger=b_led,
                                DebitAmount=u_val, CreditAmount=Decimal('0.00'), Narration="UPI Split Receipt"
                            )
                            VoucherLine.objects.create(
                                Voucher=rc_vch, LineNo=3, Ledger=p_rec.PartyLedger,
                                DebitAmount=Decimal('0.00'), CreditAmount=p_rec.Amount, Narration="Collection (SPLIT)"
                            )

        # Heal any historical SaleEditHistory rows where NewGrandTotal was saved as PaidAmount
        try:
            from core.models import SaleEditHistory
            for s in Sales.objects.filter(edit_history__isnull=False).distinct():
                h_list = list(s.edit_history.all().order_by('EditId'))
                if not h_list:
                    continue
                s_gt = s.GrandTotal or Decimal('0.00')
                for i in range(len(h_list)):
                    eh = h_list[i]
                    t_new = s_gt if i == len(h_list) - 1 else getattr(h_list[i + 1], 'OldGrandTotal', 0)
                    t_old = getattr(h_list[i - 1], 'NewGrandTotal', 0) if i > 0 else getattr(eh, 'OldGrandTotal', 0)
                    dirty = False
                    if t_new and Decimal(str(t_new)) > Decimal('0.00') and eh.NewGrandTotal != t_new:
                        eh.NewGrandTotal = t_new
                        dirty = True
                    if t_old and Decimal(str(t_old)) > Decimal('0.00') and eh.OldGrandTotal != t_old:
                        eh.OldGrandTotal = t_old
                        dirty = True
                    if dirty:
                        eh.save(update_fields=['OldGrandTotal', 'NewGrandTotal'])
        except Exception:
            pass

        _payment_columns_checked = True
    except Exception:
        pass




def get_godown_internal_ids(company_id):
    """
    Returns sets of internal RVD, Driver, Vehicle, and Route IDs associated with Godowns
    so they can be filtered out from operational drivers, vehicles, routes, and van allocations.
    """
    from core.models import Godown, RouteVehicleDriver
    godowns = list(Godown.objects.filter(CompanyId=company_id))
    godown_rvd_ids = {g.RouteVehicleDriver_id for g in godowns if g.RouteVehicleDriver_id}
    godown_rvd_ids.add(1)

    rvds = RouteVehicleDriver.objects.filter(RouteVehicleDriverId__in=godown_rvd_ids)
    godown_driver_ids = {r.Driver_id for r in rvds if r.Driver_id}
    godown_vehicle_ids = {r.Vehicle_id for r in rvds if r.Vehicle_id}
    godown_route_ids = {r.Route_id for r in rvds if r.Route_id}

    return godown_rvd_ids, godown_driver_ids, godown_vehicle_ids, godown_route_ids




from core.models import (
    DeliveryNote, DeliveryNoteLine,
    ReceiptNote, ReceiptNoteLine, ReceiptNote, ReceiptNoteLine,
    Sales, SalesLine
)
from core.serializers import (
    DeliveryNoteSerializer, DeliveryNoteLineSerializer,
    ReceiptNoteSerializer, ReceiptNoteLineSerializer,
    EndRouteDriverSerializer, EndRouteDriverLineSerializer, SalesSerializer, SalesLineSerializer
)
from rest_framework.decorators import action


from core.models import Godown
from core.serializers import GodownSerializer

from core.models import FinancialYear
from core.serializers import FinancialYearSerializer
from rest_framework.decorators import action

import os
import time
import base64
from django.conf import settings
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from core.models import PaymentGroup
from core.serializers import PaymentGroupSerializer


