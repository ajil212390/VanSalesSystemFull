from django.urls import path, re_path, include
from django.views.static import serve
from django.conf import settings
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from core.views import (
    LoginView, MeView,
    CompanyProfileView, StateListView, RoleListView,
    DriverViewSet, VehicleViewSet, RouteViewSet, RouteVehicleDriverViewSet, UserViewSet,
    CategoryViewSet, UnitViewSet, ProductViewSet,
    GroupViewSet, LedgerViewSet, ProductPriceAuditViewSet, CustomerProductPriceViewSet,
    PurchaseViewSet, PaymentViewSet, LedgerLineViewSet, DeliveryNoteViewSet, ReceiptNoteViewSet,
    EndRouteDriverViewSet, SalesViewSet, ConnectionPackageViewSet, GodownViewSet,
    FinancialYearViewSet, PaymentGroupViewSet, NotificationAlertsView
)


router = DefaultRouter()
router.register(r'godowns', GodownViewSet, basename='godown')
router.register(r'payment-groups', PaymentGroupViewSet, basename='payment-group')
router.register(r'financial-years', FinancialYearViewSet, basename='financial-year')
router.register(r'drivers', DriverViewSet, basename='driver')
router.register(r'vehicles', VehicleViewSet, basename='vehicle')
router.register(r'routes', RouteViewSet, basename='route')
router.register(r'allocations', RouteVehicleDriverViewSet, basename='allocation')
router.register(r'users', UserViewSet, basename='user')
router.register(r'categories', CategoryViewSet, basename='category')
router.register(r'units', UnitViewSet, basename='unit')
router.register(r'products', ProductViewSet, basename='product')
router.register(r'groups', GroupViewSet, basename='group')
router.register(r'ledgers', LedgerViewSet, basename='ledger')
router.register(r'price-audits', ProductPriceAuditViewSet, basename='price-audit')
router.register(r'customer-prices', CustomerProductPriceViewSet, basename='customer-price')
router.register(r'purchases', PurchaseViewSet, basename='purchase')
router.register(r'payments', PaymentViewSet, basename='payment')
router.register(r'ledger-lines', LedgerLineViewSet, basename='ledger-line')
router.register(r'delivery-notes', DeliveryNoteViewSet, basename='delivery-note')
router.register(r'receipt-notes', ReceiptNoteViewSet, basename='receipt-note')
router.register(r'end-route-drivers', EndRouteDriverViewSet, basename='end-route-driver')
router.register(r'sales', SalesViewSet, basename='sales')
router.register(r'connection-packages', ConnectionPackageViewSet, basename='connection-package')




urlpatterns = [
    # Authentication endpoints
    path('auth/login/', LoginView.as_view(), name='auth-login'),
    path('auth/refresh/', TokenRefreshView.as_view(), name='auth-refresh'),
    path('auth/me/', MeView.as_view(), name='auth-me'),

    # Company Profile
    path('company/', CompanyProfileView.as_view(), name='company-profile'),

    # Public and Supporting endpoints
    path('states/', StateListView.as_view(), name='states-list'),
    path('roles/', RoleListView.as_view(), name='roles-list'),
    path('notifications/alerts/', NotificationAlertsView.as_view(), name='notification-alerts'),
    # Supporting static/media access through API
    re_path(r'^media/(?P<path>.*)$', serve, {
        'document_root': settings.MEDIA_ROOT
    }),

    path ('', include(router.urls)),
]
