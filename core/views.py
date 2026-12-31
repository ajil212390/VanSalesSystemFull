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


class AuthAnonThrottle(AnonRateThrottle):
    rate = '300/min'


class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AuthAnonThrottle]

    @extend_schema(request=LoginSerializer, responses={200: LoginSerializer})
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.validated_data, status=status.HTTP_200_OK)


class RegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [AuthAnonThrottle]

    @extend_schema(request=RegisterSerializer, responses={201: LoginSerializer})
    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.save()
        return Response(data, status=status.HTTP_201_CREATED)


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: UserMeSerializer})
    def get(self, request):
        serializer = UserMeSerializer(request.user)
        return Response(serializer.data, status=status.HTTP_200_OK)


class CompanyProfileView(APIView):
    permission_classes = [IsAuthenticated, HasModulePermission]
    required_module = MODULE_COMPANY

    @extend_schema(responses={200: CompanySerializer})
    def get(self, request):
        company = request.user.company
        if not company:
            return Response({"non_field_errors": ["No company associated with current user."]}, status=status.HTTP_404_NOT_FOUND)
        serializer = CompanySerializer(company)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=CompanySerializer, responses={200: CompanySerializer})
    def patch(self, request):
        role_name = getattr(request.user.UserRole, 'RoleName', '')
        if role_name not in ('Administrator', 'Manager'):
            return Response(
                {"non_field_errors": ["Only Administrator and Manager can update company details."]},
                status=status.HTTP_403_FORBIDDEN
            )

        company = request.user.company
        if not company:
            return Response({"non_field_errors": ["No company found."]}, status=status.HTTP_404_NOT_FOUND)

        serializer = CompanySerializer(company, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


class StateListView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(responses={200: StateSerializer(many=True)})
    def get(self, request):
        states = State.objects.filter(IsActive=True).order_by('StateName')
        serializer = StateSerializer(states, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class RoleListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: UserRoleSerializer(many=True)})
    def get(self, request):
        roles = UserRole.objects.filter(IsActive=True).order_by('UserRoleId')
        serializer = UserRoleSerializer(roles, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)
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

        cash_collection = float(
            shift_sales_qs.filter(PaymentMethod__iexact='Cash').aggregate(s=Sum('PaidAmount'))['s'] or 0
        )
        bank_collection = float(
            shift_sales_qs.filter(
                Q(PaymentMethod__icontains='Bank')
                | Q(PaymentMethod__icontains='UPI')
                | Q(PaymentMethod__icontains='Online')
                | Q(PaymentMethod__icontains='Card')
                | Q(PaymentMethod__icontains='Digital')
                | Q(PaymentMethod__icontains='Cheque')
            ).aggregate(s=Sum('PaidAmount'))['s'] or 0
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


class UserViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Staff Users scoped to the logged-in user's company.
    Restricted to Administrator and Manager roles.
    """
    serializer_class = UserManagementSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        role_name = getattr(self.request.user.UserRole, 'RoleName', '')
        if role_name not in ('Administrator', 'Manager'):
            return User.objects.none()
        return (
            User.objects
            .filter(CompanyId=self.request.user.CompanyId)
            .select_related('UserRole')
            .order_by('-UserId')
        )

    def create(self, request, *args, **kwargs):
        role_name = getattr(request.user.UserRole, 'RoleName', '')
        if role_name not in ('Administrator', 'Manager'):
            return Response(
                {"detail": "Only Administrator and Manager can create staff users."},
                status=status.HTTP_403_FORBIDDEN
            )
        return super().create(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.UserId == request.user.UserId:
            return Response(
                {"detail": "You cannot delete your own user account."},
                status=status.HTTP_400_BAD_REQUEST
            )
        try:
            return super().destroy(request, *args, **kwargs)
        except Exception:
            return Response(
                {"detail": "Cannot delete this user because it is referenced by other records."},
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
                Q(TransactionType__in=['PURCHASE_EMPTY_RETURN', 'FACTORY_EMPTY_RETURN', 'ADJUSTMENT_EMPTY_OUT', 'GODOWN_TRANSFER_EMPTY_OUT']) |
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
                    parts = narr.replace('Sold to ', '').split(' • ')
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
        with transaction.atomic():
            # Delete all associated stock movements strictly for this specific Delivery Note
            StockMovement.objects.filter(
                CompanyId=instance.CompanyId or 1,
                TransactionType__in=['DELIVERY_NOTE', 'DELIVERY_NOTE_OUT', 'DELIVERY_NOTE_IN'],
                ReferenceId=instance.DeliveryNoteId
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
        items = data.get('items', [])
        payment_method = data.get('payment_method', 'Cash')
        amount_collected = Decimal(str(data.get('amount_collected') or 0))
        cash_amount = Decimal(str(data.get('cash_amount') or 0))
        upi_amount = Decimal(str(data.get('upi_amount') or 0))
        total_collected = (cash_amount + upi_amount) if (cash_amount + upi_amount) > Decimal('0.00') else amount_collected
        total_deliv_check = sum(Decimal(str(item.get('qty') or item.get('quantity') or item.get('deliveryQty') or 0)) for item in items)
        total_empty_check = sum(Decimal(str(item.get('empty_qty') or item.get('emptyReturnQty') or item.get('empty_quantity') or 0)) for item in items)
        is_empties_only = (total_deliv_check == 0 and total_empty_check > 0)
        is_money_only = (not items or (total_deliv_check == 0 and total_empty_check == 0)) and total_collected > Decimal('0.00')

        if not allocation_id:
            return Response({'success': False, 'message': 'allocation_id is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if not items and not is_money_only:
            return Response({'success': False, 'message': 'At least one item or payment collection amount required.'}, status=status.HTTP_400_BAD_REQUEST)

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

                # Empty Cylinders Return IN to Van
                if p_item['empty_qty'] > 0:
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
        collected_amount = Decimal(str(raw_paid or 0)) if raw_paid is not None else Decimal('0.00')
        new_payment_method = data.get('payment_method') or data.get('paymentMethod')
        cash_amount = Decimal(str(data.get('cash_amount') or 0))
        upi_amount = Decimal(str(data.get('upi_amount') or 0))
        items = data.get('items', [])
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

        if sale.Status in ['SETTLED', 'APPROVED']:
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
            StockMovement.objects.filter(CompanyId=company_id, TransactionNo=sale.SalesNo).delete()
            customer_name = sale.CustomerLedger.LedgerName if sale.CustomerLedger else 'Customer'
            for line in sale.lines.all():
                if line.Quantity > 0:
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
                if line.EmptyQuantity > 0:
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
            if is_credit or (collected_amount == Decimal('0.00') and not is_split):
                sale.PaidAmount = Decimal('0.00')
                sale.PaymentMethod = 'Credit'
                sale.Notes = f"Payment: CREDIT | Customer: {cust_label}"
                split_breakdown = ""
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

                # Link this payment strictly to THIS sale (and ADVANCE for any overpayment) without touching other sales or capping PaidAmount
                BillwiseAllocation.objects.filter(
                    ReferenceTable__in=['Receipt', 'Payment'],
                    ReferenceId=linked_pmt.PaymentId
                ).delete()
                first_pmt_line = linked_pmt.lines.first()
                gross_sale_total = Decimal(str(sale.GrandTotal or 0))
                paid_here = Decimal(str(sale.PaidAmount or 0))
                sale_alloc_amt = min(paid_here, gross_sale_total) if gross_sale_total > Decimal('0.00') else Decimal('0.00')
                excess_here = max(Decimal('0.00'), paid_here - sale_alloc_amt)
                if sale_alloc_amt > Decimal('0.00'):
                    BillwiseAllocation.objects.create(
                        PaymentLine=first_pmt_line,
                        ReferenceTable='Receipt',
                        ReferenceId=linked_pmt.PaymentId,
                        BillType='SALES',
                        BillReference=bill_ref,
                        BillDate=sale.SalesDate,
                        AllocationType='Against Reference',
                        AllocatedAmount=sale_alloc_amt,
                        CompanyId=company_id
                    )
                if excess_here > Decimal('0.00'):
                    BillwiseAllocation.objects.create(
                        PaymentLine=first_pmt_line,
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

                c_coll = float(sales_qs.filter(PaymentMethod__iexact='Cash').aggregate(s=Sum('PaidAmount'))['s'] or 0)
                b_coll = float(sales_qs.filter(PaymentMethod__in=['UPI', 'Bank', 'Online', 'Card', 'Digital', 'CHEQUE', 'Cheque', 'bank', 'upi']).aggregate(s=Sum('PaidAmount'))['s'] or 0)

                for ss in sales_qs.filter(PaymentMethod__iexact='SPLIT'):
                    c_m = re.search(r'Cash:\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', ss.Notes or '')
                    u_m = re.search(r'(?:UPI|Bank|Online):\s*[₹Rs\.]*\s*([\d,]+\.?\d*)', ss.Notes or '')
                    c_val = float(c_m.group(1).replace(',', '')) if c_m else 0.0
                    u_val = float(u_m.group(1).replace(',', '')) if u_m else 0.0
                    paid = float(ss.PaidAmount if ss.PaidAmount is not None else ss.GrandTotal or 0)
                    if c_val <= 0 and u_val <= 0:
                        c_val = paid
                    elif c_val > 0 and u_val <= 0 and paid > c_val:
                        u_val = paid - c_val
                    elif u_val > 0 and c_val <= 0 and paid > u_val:
                        c_val = paid - u_val
                    c_coll += c_val
                    b_coll += u_val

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

        # Parse filled and empty breakdown from remarks if present
        f_by_prod = {}
        e_by_prod = {}
        rem_text = rn.Remarks or ''
        if 'Filled:' in rem_text and 'Empty:' in rem_text:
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
                    f_qty = f_by_prod.get(p_name_lower, Decimal('0.00'))
                    e_qty = e_by_prod.get(p_name_lower, Decimal('0.00'))
                    if f_qty == 0 and e_qty == 0:
                        # Fallback: treat as empties if cylinder, else full
                        cat_n = line.Product.Category.CategoryName.lower() if line.Product and line.Product.Category else ''
                        if 'cylinder' in cat_n:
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
                            Narration=f"Shift Return to Godown: {rn.ReceiptNoteNo}"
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
                            sp_e_qty = Decimal(str(sp.get('empty_qty') or sp.get('qty') or 0))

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
            c_coll = 0.0
            b_coll = 0.0
            for s in sales_qs:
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
                    c_coll += c_val
                    b_coll += u_val
                elif 'CASH' in pm:
                    c_coll += paid
                else:
                    b_coll += paid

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
            for p_id, p_info in prod_map.items():
                if dn.Status in ('COMPLETED', 'SETTLED'):
                    sm_f = StockMovement.objects.filter(
                        CompanyId=company_id, ReferenceId=dn.DeliveryNoteId, Product_id=p_id, TransactionType='VAN_UNLOAD_FULL'
                    ).aggregate(s=Sum('OutQty'))['s']
                    sm_e = StockMovement.objects.filter(
                        CompanyId=company_id, ReferenceId=dn.DeliveryNoteId, Product_id=p_id, TransactionType='VAN_UNLOAD_EMPTY'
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

                    # Direct calculation from this shift's delivery note and sales lines
                    dn_loaded = DeliveryNoteLine.objects.filter(DeliveryNote=dn, Product=prod).aggregate(s=Sum('Quantity'))['s'] or Decimal('0.00')
                    sale_delivered = SalesLine.objects.filter(Sales_id__in=sales_ids, Product=prod).aggregate(s=Sum('Quantity'))['s'] or Decimal('0.00')
                    sale_empty = SalesLine.objects.filter(Sales_id__in=sales_ids, Product=prod).aggregate(s=Sum('EmptyQuantity'))['s'] or Decimal('0.00')

                    if p_id in adjusted_lines_map:
                        bal_full = max(Decimal('0.00'), adjusted_lines_map[p_id]['unsold_full'])
                        bal_empty = max(Decimal('0.00'), adjusted_lines_map[p_id]['empty_returned'])
                    else:
                        bal_full = max(Decimal('0.00'), dn_loaded - sale_delivered)
                        bal_empty = sale_empty

                    prod_splits = splits_by_prod.get(p_id)
                    split_empty_total = Decimal(str(sum(Decimal(str(sp.get('empty_qty') or 0)) for sp in (prod_splits or [])))) if prod_splits else Decimal('0.00')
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
                            sp_empty = Decimal(str(sp.get('empty_qty') or 0))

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
                                Narration=f"Shift Return Empty to {default_godown_name} from {default_godown_name}"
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

                    f_parts = [f"{it['prod'].ProductName} x {int(it['full'])}" for it in cross_depot_items if it['full'] > 0]
                    e_parts = [f"{it['prod'].ProductName} x {int(it['empty'])}" for it in cross_depot_items if it['empty'] > 0]
                    f_str = f"Filled: {', '.join(f_parts)}" if f_parts else "Filled: 0"
                    e_str = f"Empty: {', '.join(e_parts)}" if e_parts else "Empty: 0"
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
                        Remarks=f"Cross-Depot Shift Return: From {source_godown.GodownName if source_godown else 'Main Godown'} to {default_target_godown.GodownName} (Transfer DN: {tdn_no}) (Shift DN ID: {dn.DeliveryNoteId}) • Van {v_num} • {d_nm} | {f_str} • {e_str}{cash_str}",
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

                qty = Decimal(str(item.get('Quantity') or item.get('qty') or 1))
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

                if empty_qty > 0:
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
            tot_empty = Decimal(str(data.get('TotalEmptyQty') or instance.TotalEmptyQty or 0))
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
                qty = Decimal(str(item.get('Quantity') or item.get('qty') or 1))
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

                # Recreate stock movement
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
                if empty_qty > 0:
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




