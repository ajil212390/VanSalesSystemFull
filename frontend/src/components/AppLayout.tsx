import React, { useState, useEffect, useMemo } from 'react';
import {
  AppShell,
  Burger,
  Group,
  Title,
  Text,
  Button,
  NavLink,
  Menu,
  Box,
  Tooltip,
  ActionIcon,
  Popover,
  Stack,
  Avatar,
  Divider,
  UnstyledButton,
  ScrollArea,
  Indicator,
  Badge,
} from '@mantine/core';
import {
  IconLayoutDashboard,
  IconUser,
  IconTruck,
  IconRoute,
  IconArrowsJoin2,
  IconClipboardCheck,
  IconUsers,
  IconLayoutSidebarLeftCollapse,
  IconLayoutSidebarLeftExpand,
  IconSettings,
  IconLogout,
  IconTruckDelivery,
  IconClipboardList,
  IconFolders,
  IconCategory,
  IconPackage,
  IconBuildingBank,
  IconChevronDown,
  IconReceipt,
  IconCash,
  IconCreditCard,
  IconChartBar,
  IconBell,
  IconShoppingCart,
  IconPackageImport,
  IconPackages,
  IconFileInvoice,
  IconCalendar,
  IconScale,
  IconCheck,
  IconArrowRight,
  IconClock,
  IconCoins,
} from '@tabler/icons-react';

import { useDisclosure, useMediaQuery } from '@mantine/hooks';
import { Outlet, useNavigate, useLocation, Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { useAuthStore } from '../store/authStore';
import { apiClient } from '../api/client';
import { ErrorBoundary } from './ErrorBoundary';
import {
  type CustomerAlert,
  getReadNotificationMap,
  markNotificationRead,
  markAllNotificationsRead,
} from '../utils/customerNotifications';

interface NavSubItem {
  label: string;
  path: string;
  icon: React.ComponentType<{ size?: number; stroke?: number }>;
}

export const AppLayout: React.FC = () => {
  const [opened, { toggle }] = useDisclosure();
  const [isCollapsed, setIsCollapsed] = useState(false);
  const isDesktop = useMediaQuery('(min-width: 768px)');
  const effectiveCollapsed = isDesktop ? isCollapsed : false;
  const [settingsOpened, setSettingsOpened] = useState(false);
  const [vanOpsOpened, setVanOpsOpened] = useState(false);
  const [masterOpened, setMasterOpened] = useState(false);
  const [notifMenuOpened, setNotifMenuOpened] = useState(false);
  const user = useAuthStore((s) => s.user);
  const logout = useAuthStore((s) => s.logout);
  const navigate = useNavigate();
  const location = useLocation();

  const role = (user?.role || '').toLowerCase();
  const isAdmin = !role || role.includes('admin');
  const isManager = role.includes('manager');
  const isAccountant = role.includes('accountant');

  // Financial Years
  const { data: financialYears = [], refetch: refetchYears } = useQuery<any[]>({
    queryKey: ['financial-years'],
    queryFn: async () => {
      const res = await apiClient.get('/financial-years/');
      return Array.isArray(res.data) ? res.data : (res.data?.results || []);
    },
  });

  const activeYear = financialYears.find((y: any) => y.IsActive) || financialYears[0];

  const handleSwitchYear = async (year: any) => {
    try {
      await apiClient.post(`/financial-years/${year.FinancialYearId}/set-active/`);
      refetchYears();
      window.location.reload();
    } catch (e) {
      console.error('Failed to switch financial year', e);
    }
  };

  const { data: endRouteDrivers = [] } = useQuery<any[]>({
    queryKey: ['end-route-drivers'],
    queryFn: async () => {
      const res = await apiClient.get('/end-route-drivers/');
      return Array.isArray(res.data) ? res.data : (res.data?.results || []);
    },
    enabled: !isAccountant,
    refetchInterval: 15000,
  });

  const pendingEndRoutes = endRouteDrivers.filter((n: any) => n.Status?.toUpperCase() === 'PENDING');

  const { data: receiptNotes = [] } = useQuery<any[]>({
    queryKey: ['receipt-notes', user?.id, user?.GodownId],
    queryFn: async () => {
      const res = await apiClient.get('/receipt-notes/');
      return Array.isArray(res.data) ? res.data : [];
    },
    enabled: isAdmin || isManager,
    refetchInterval: 15000,
  });

  const pendingReceiptNotes = useMemo(() => {
    return receiptNotes.filter((rn: any) => rn.status === 'pending' || rn.Status === 'RECEIPT_PENDING');
  }, [receiptNotes]);

  const pendingReceiptNotesCount = pendingReceiptNotes.length;

  // Customer Delivery Frequency, Credit Days & Vehicle Expiry Alerts (server-side query)
  const [readNotifMap, setReadNotifMap] = useState<Record<string, number>>(() => getReadNotificationMap());

  useEffect(() => {
    const syncReadMap = () => setReadNotifMap(getReadNotificationMap());
    window.addEventListener('fg-notif-read-changed', syncReadMap);
    window.addEventListener('storage', syncReadMap);
    return () => {
      window.removeEventListener('fg-notif-read-changed', syncReadMap);
      window.removeEventListener('storage', syncReadMap);
    };
  }, []);

  const { data: alertsData } = useQuery<{ customer_alerts: CustomerAlert[]; vehicle_alerts: CustomerAlert[] }>({
    queryKey: ['notification-alerts'],
    queryFn: async () => {
      const res = await apiClient.get('/notifications/alerts/');
      return res.data || { customer_alerts: [], vehicle_alerts: [] };
    },
    enabled: isAdmin || isManager,
    refetchInterval: 60000,
  });

  const customerAlerts = useMemo(() => {
    if (!isAdmin && !isManager) return [];
    return (alertsData?.customer_alerts || []).filter((a) => !readNotifMap[a.id]);
  }, [isAdmin, isManager, alertsData, readNotifMap]);

  const vehicleExpiryAlerts = useMemo(() => {
    if (!isAdmin && !isManager) return [];
    return (alertsData?.vehicle_alerts || []).filter((a) => !readNotifMap[a.id]);
  }, [isAdmin, isManager, alertsData, readNotifMap]);

  const customerAlertsCount = customerAlerts.length;
  const vehicleAlertsCount = vehicleExpiryAlerts.length;
  const bellBadgeCount = pendingEndRoutes.length;
  const totalAlertsCount = pendingEndRoutes.length + pendingReceiptNotesCount + customerAlertsCount + vehicleAlertsCount;

  const handleMarkOneRead = (e: React.MouseEvent, id: string) => {
    e.preventDefault();
    e.stopPropagation();
    setReadNotifMap(markNotificationRead(id));
  };

  const handleMarkAllCustomerRead = (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setReadNotifMap(markAllNotificationsRead(customerAlerts.map((a) => a.id)));
  };

  const handleMarkAllVehicleRead = (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setReadNotifMap(markAllNotificationsRead(vehicleExpiryAlerts.map((a) => a.id)));
  };

  const handleLogout = () => {
    logout();
    navigate('/login');
  };

  const vanOpsItems = useMemo<NavSubItem[]>(() => {
    if (isAccountant) return [];
    if (isManager) {
      return [
        { label: 'End Allocation', path: '/end-allocations', icon: IconClipboardCheck },
        { label: 'Van Management', path: '/van-management', icon: IconTruckDelivery },
      ];
    }
    const items: NavSubItem[] = [
      { label: 'Drivers', path: '/drivers', icon: IconUser },
      { label: 'Vehicles', path: '/vehicles', icon: IconTruck },
      { label: 'Routes', path: '/routes', icon: IconRoute },
      { label: 'Payment Groups', path: '/payment-groups', icon: IconCreditCard },
      { label: 'Add User', path: '/users', icon: IconUsers },
      { label: 'Allocations', path: '/allocations', icon: IconArrowsJoin2 },
      { label: 'End Allocation', path: '/end-allocations', icon: IconClipboardCheck },
      { label: 'Van Management', path: '/van-management', icon: IconTruckDelivery },
    ];
    return items;
  }, [isAdmin, isManager, isAccountant]);

  const isVanOpsActive = vanOpsItems.some((item: NavSubItem) =>
    location.pathname === item.path || location.pathname.startsWith('/van-management')
  );

  const masterItems = useMemo<NavSubItem[]>(() => {
    if (isAccountant) {
      return [
        { label: 'Accounts', path: '/accounts', icon: IconBuildingBank },
      ];
    }
    if (isManager) {
      return [
        { label: 'Category', path: '/categories', icon: IconCategory },
        { label: 'Products', path: '/products', icon: IconPackage },
      ];
    }
    return [
      { label: 'Category', path: '/categories', icon: IconCategory },
      { label: 'Products', path: '/products', icon: IconPackage },
      { label: 'Accounts', path: '/accounts', icon: IconBuildingBank },
      { label: 'Packages', path: '/connection-packages', icon: IconPackages },
    ];
  }, [isAdmin, isManager, isAccountant]);

  const isMasterActive = masterItems.some((item: NavSubItem) =>
    location.pathname === item.path ||
    (item.path === '/connection-packages' && location.pathname.startsWith('/connection-packages'))
  ) || location.pathname === '/price-update';

  useEffect(() => {
    if (isVanOpsActive) setVanOpsOpened(true);
  }, [isVanOpsActive]);

  useEffect(() => {
    if (isMasterActive) setMasterOpened(true);
  }, [isMasterActive]);

  const getBreadcrumb = () => {
    switch (location.pathname) {
      case '/':
        return {
          section: isManager ? 'Operations' : (isAccountant ? 'Finance' : 'Overview'),
          title: isManager ? 'Manager Dashboard' : (isAccountant ? 'Accountant Dashboard' : 'Dashboard'),
        };
      case '/van-management':
        return { section: 'Van Operations', title: 'Van Management' };
      case '/drivers':
        return { section: 'Van Operations', title: 'Drivers' };
      case '/vehicles':
        return { section: 'Van Operations', title: 'Vehicles' };
      case '/routes':
        return { section: 'Van Operations', title: 'Routes' };
      case '/payment-groups':
        return { section: 'Van Operations', title: 'Payment Groups' };
      case '/users':
        return { section: 'Van Operations', title: 'Add User' };
      case '/allocations':
        return { section: 'Van Operations', title: 'Allocations' };
      case '/end-allocations':
        return { section: 'Van Operations', title: 'End Allocation' };
      case '/categories':
        return { section: 'Master', title: 'Categories' };
      case '/products':
        return { section: 'Master', title: 'Products' };
      case '/price-update':
        return { section: 'Master', title: 'Price Update' };
      case '/accounts':
        return { section: 'Master', title: 'Accounts' };
      case '/purchases':
        return { section: 'Purchase', title: 'Purchase Invoices' };
      case '/purchases/new':
        return { section: 'Purchase', title: 'New Purchase' };
      case '/payments':
        return { section: 'Payment', title: 'Payments' };
      case '/payments/new':
        return { section: 'Payment', title: 'New Payment' };
      case '/receipts':
        return { section: 'Receipt', title: 'Receipt Vouchers' };
      case '/receipts/new':
        return { section: 'Receipt', title: 'New Receipt' };
      case '/collections':
        return { section: 'Finance', title: 'Collections & Inflow' };
      case '/delivery-notes':
        return { section: 'Operations', title: 'Delivery Notes' };
      case '/receipt-notes':
        return { section: 'Operations', title: 'Receipt Notes' };
      case '/stock-analysis':
        return { section: 'Inventory', title: 'Stock Analysis' };
      case '/ledger-analysis':
        return { section: 'Finance', title: 'Ledger Analysis' };
      case '/trialbalancedev':
        return { section: 'Developer Tools', title: 'Trial Balance Dev' };
      case '/stock-analysis/add-inventory':
        return { section: 'Inventory', title: 'Add Godown Inventory' };
      case '/inventory/products':
        return { section: 'Inventory', title: 'Inventory by Product' };
      case '/inventory/locations':
        return { section: 'Inventory', title: 'Inventory by Location' };
      case '/payables':
        return { section: 'Reports', title: 'Payables Report' };
      case '/receivables':
        return { section: 'Reports', title: 'Receivables Report' };
      case '/connection-packages':
        return { section: 'Master', title: 'Connection Packages' };
      case '/connection-packages/new':
        return { section: 'Master', title: 'New Connection Package' };
      case '/sales':
        return { section: 'Commercial', title: 'Sales & Invoices' };
      case '/sales/new':
        return { section: 'Commercial', title: 'New Sale' };
      case '/sales/new-connection':
        return { section: 'Commercial', title: 'New Connection Sale' };

      default:
        if (location.pathname.startsWith('/connection-packages/')) {
          return { section: 'Master', title: 'Edit Connection Package' };
        }
        if (location.pathname.startsWith('/purchases/')) {
          return { section: 'Purchase', title: 'Edit Purchase' };
        }
        if (location.pathname.startsWith('/receipts/')) {
          return { section: 'Receipt', title: 'Receipt Details' };
        }
        if (location.pathname.startsWith('/van-management/')) {
          return { section: 'Van Management', title: 'Route Details' };
        }
        return { section: 'Van Sales', title: 'Operations' };
    }
  };
  const breadcrumb = getBreadcrumb();

  const getNavStyles = (isActive: boolean) => ({
    root: {
      borderRadius: '10px',
      height: 38,
      width: 'calc(100% - 16px)',
      margin: '0 8px 3px 8px',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'flex-start',
      padding: '0 12px',
      backgroundColor: isActive ? '#800020' : 'transparent',
      color: isActive ? '#ffffff' : '#475569',
      boxShadow: 'none',
      fontWeight: 600,
      fontSize: 13,
      overflow: 'hidden',
      whiteSpace: 'nowrap',
      transform: 'translateX(0)',
      transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1), background-color 200ms cubic-bezier(0.2, 0, 0, 1), color 200ms cubic-bezier(0.2, 0, 0, 1)',
      cursor: 'pointer',
      '&:hover': {
        backgroundColor: isActive ? '#800020' : '#fdf2f4',
        color: isActive ? '#ffffff' : '#800020',
        transform: isActive ? 'none' : 'translateX(4px)',
      },
    },
    section: {
      marginRight: 10,
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
      flexShrink: 0,
      transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1)',
    },
    body: {
      overflow: 'hidden',
      whiteSpace: 'nowrap',
    },
  });

  const renderDirectNavItem = (
    label: string,
    to: string,
    IconComponent: React.ComponentType<{ size?: number; stroke?: number }>,
    isActive: boolean,
    badgeCount?: number
  ) => {
    if (effectiveCollapsed) {
      return (
        <Tooltip label={label} position="right" withArrow key={to}>
          <Box style={{ width: '100%', display: 'flex', justifyContent: 'center' }} mb={4}>
            <Indicator
              disabled={!badgeCount || badgeCount === 0}
              color="burgundy"
              size={8}
              offset={4}
              styles={{ indicator: { backgroundColor: '#800020' } }}
              inline
            >
              <ActionIcon
                component={Link}
                to={to}
                size={44}
                variant="subtle"
                onClick={() => opened && toggle()}
                style={{
                  borderRadius: '13px',
                  width: 44,
                  height: 44,
                  backgroundColor: isActive ? '#800020' : 'transparent',
                  color: isActive ? '#ffffff' : '#475569',
                  boxShadow: 'none',
                  transform: 'scale(1)',
                  transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1), background-color 200ms cubic-bezier(0.2, 0, 0, 1), color 200ms cubic-bezier(0.2, 0, 0, 1)',
                }}
              >
                <IconComponent size={22} stroke={1.75} />
              </ActionIcon>
            </Indicator>
          </Box>
        </Tooltip>
      );
    }

    return (
      <NavLink
        key={to}
        component={Link}
        to={to}
        label={label}
        leftSection={<IconComponent size={21} stroke={1.75} />}
        rightSection={
          badgeCount && badgeCount > 0 ? (
            <Box
              style={{
                width: 8,
                height: 8,
                borderRadius: '50%',
                backgroundColor: isActive ? '#ffffff' : '#800020',
                boxShadow: isActive
                  ? '0 0 0 2px rgba(255, 255, 255, 0.5), 0 0 4px #ffffff'
                  : '0 0 0 2px #ffffff, 0 0 4px rgba(128, 0, 32, 0.4)',
                marginRight: 4,
              }}
            />
          ) : undefined
        }
        active={isActive}
        color="burgundy"
        variant="light"
        onClick={() => opened && toggle()}
        styles={getNavStyles(isActive)}
      />
    );
  };

  return (
     <AppShell
      header={{ height: 60 }}
      navbar={{
        width: { base: 280, sm: effectiveCollapsed ? 76 : 256 },
        breakpoint: 'sm',
        collapsed: { mobile: !opened },
      }}
      transitionDuration={250}
      transitionTimingFunction="cubic-bezier(0.4, 0, 0.2, 1)"
      padding={{ base: 'xs', sm: 'md', lg: 'lg' }}
      styles={{
        main: {
          backgroundColor: '#f8fafc',
          color: '#0f172a',
          minHeight: '100vh',
          transition: 'padding-left 300ms cubic-bezier(0.4, 0, 0.2, 1)',
        },
        header: {
          backgroundColor: '#ffffff',
          borderColor: '#e2e8f0',
        },
        navbar: {
          backgroundColor: '#ffffff',
          borderColor: '#e2e8f0',
          transition: 'width 300ms cubic-bezier(0.4, 0, 0.2, 1)',
          overflow: 'hidden',
          whiteSpace: 'nowrap',
        },
      }}
    >

      <AppShell.Header style={{ backgroundColor: '#ffffff', borderBottom: '1px solid #e2e8f0', boxShadow: '0 1px 3px rgba(0,0,0,0.02)' }}>
        <Group h="100%" px={{ base: 'xs', sm: 'md' }} justify="space-between" wrap="nowrap">
          {/* Left: Brand Identity & Breadcrumb */}
          <Group gap="sm" wrap="nowrap">
            <Burger opened={opened} onClick={toggle} hiddenFrom="sm" size="sm" color="#334155" />

            {/* Brand Title */}
            <div>
              <Title
                order={3}
                style={{
                  color: '#800020',
                  fontWeight: 800,
                  letterSpacing: '-0.4px',
                  lineHeight: 1.15,
                  fontSize: '1.1rem',
                }}
              >
                {user?.company_name || 'FUTURE GAS'}
              </Title>
              <Text size="10px" fw={700} c="dimmed" tt="uppercase" style={{ letterSpacing: '0.08em' }}>
                Distribution ERP
              </Text>
            </div>

            {/* Subtle Divider */}
            <Divider orientation="vertical" h={24} color="#e2e8f0" visibleFrom="xs" />

            {/* Breadcrumb Path Tracker */}
            <Group gap={6} wrap="nowrap" visibleFrom="xs">
              <Text size="xs" c="dimmed" fw={500}>
                {breadcrumb.section}
              </Text>
              <Text size="xs" c="#cbd5e1">
                
              </Text>
              <Text size="xs" fw={600} c="#1e293b">
                {breadcrumb.title}
              </Text>
            </Group>
          </Group>

          {/* Right: Notifications & User Profile */}
          <Group gap="sm" wrap="nowrap">
            {/* Financial Year Switcher Pill */}
            {financialYears.length > 0 && (
              <Menu shadow="md" width={180} position="bottom-end" radius="md">
                <Menu.Target>
                  <Tooltip label="Active Financial Year (Click to switch)" withArrow position="bottom">
                    <Button
                      variant="light"
                      size="xs"
                      radius="xl"
                      leftSection={<IconCalendar size={14} color="#800020" />}
                      rightSection={<IconChevronDown size={12} color="#800020" />}
                      styles={{
                        root: {
                          backgroundColor: '#fdf2f4',
                          color: '#800020',
                          border: '1px solid #f5c2cb',
                          fontWeight: 700,
                          height: 32,
                          padding: '0 10px',
                        },
                      }}
                    >
                      FY {activeYear?.YearName || '2026-2027'}
                    </Button>
                  </Tooltip>
                </Menu.Target>
                <Menu.Dropdown p="xs">
                  <Text size="10px" fw={700} c="dimmed" tt="uppercase" px="xs" py={4}>
                    Financial Years
                  </Text>
                  {financialYears.map((fy: any) => (
                    <Menu.Item
                      key={fy.FinancialYearId}
                      onClick={() => handleSwitchYear(fy)}
                      style={{
                        borderRadius: 6,
                        fontWeight: fy.IsActive ? 700 : 500,
                        color: fy.IsActive ? '#800020' : '#1e293b',
                        backgroundColor: fy.IsActive ? '#fdf2f4' : undefined,
                      }}
                    >
                      <Group justify="space-between">
                        <span>{fy.YearName}</span>
                        {fy.IsActive && <Badge size="xs" color="burgundy" variant="filled">Active</Badge>}
                      </Group>
                    </Menu.Item>
                  ))}
                </Menu.Dropdown>
              </Menu>
            )}

            {/* Notification Bell Icon for Receipt Notes & End Allocations (Administrator & Manager) */}
            {(isAdmin || isManager) && (
              <Menu
                opened={notifMenuOpened}
                onChange={setNotifMenuOpened}
                shadow="xl"
                width={460}
                position="bottom-end"
                radius="lg"
              >
                <Menu.Target>
                  <Tooltip label="Pending Notifications & Approvals" withArrow position="bottom">
                    <Indicator
                      inline
                      size={18}
                      offset={4}
                      position="top-end"
                      color="burgundy"
                      label={bellBadgeCount > 0 ? String(bellBadgeCount) : undefined}
                      disabled={bellBadgeCount === 0}
                      withBorder
                      styles={{
                        indicator: {
                          backgroundColor: '#800020',
                          fontWeight: 700,
                          fontSize: 10,
                          border: '2px solid #ffffff',
                          boxShadow: '0 2px 4px rgba(128, 0, 32, 0.3)',
                        },
                      }}
                    >
                      <ActionIcon
                        variant="light"
                        color="gray"
                        size={38}
                        radius="md"
                        style={{
                          backgroundColor: totalAlertsCount > 0 ? '#fdf2f4' : '#f8fafc',
                          border: totalAlertsCount > 0 ? '1px solid #fecdd3' : '1px solid #e2e8f0',
                          color: totalAlertsCount > 0 ? '#800020' : '#475569',
                          transition: 'all 150ms ease',
                        }}
                      >
                        <IconBell size={20} stroke={1.8} />
                      </ActionIcon>
                    </Indicator>
                  </Tooltip>
                </Menu.Target>

                <Menu.Dropdown
                  p={0}
                  style={{
                    borderColor: '#e2e8f0',
                    backgroundColor: '#ffffff',
                    minWidth: 420,
                    boxShadow: '0 20px 25px -5px rgba(0, 0, 0, 0.12), 0 8px 10px -6px rgba(0, 0, 0, 0.08)',
                    borderRadius: 14,
                    overflow: 'hidden',
                  }}
                >
                  {/* Notification Header */}
                  <Box p="md" style={{ backgroundColor: '#ffffff', borderBottom: '1px solid #f1f5f9' }}>
                    <Group justify="space-between" align="center" wrap="nowrap" gap="xs">
                      <Group gap={10} wrap="nowrap" style={{ minWidth: 0 }}>
                        <Box
                          style={{
                            width: 32,
                            height: 32,
                            borderRadius: 8,
                            backgroundColor: '#fdf2f4',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'center',
                            border: '1px solid #fecdd3',
                            flexShrink: 0,
                          }}
                        >
                          <IconBell size={17} color="#800020" />
                        </Box>
                        <div style={{ minWidth: 0 }}>
                          <Text size="sm" fw={800} style={{ color: '#0f172a', letterSpacing: '-0.01em' }} truncate>
                            Notifications &amp; Approvals
                          </Text>
                          <Text size="11px" c="dimmed" truncate>
                            Shifts, refills, credit &amp; vehicle alerts
                          </Text>
                        </div>
                      </Group>
                      <Group gap={6} align="center" wrap="nowrap" style={{ flexShrink: 0 }}>
                        {totalAlertsCount > 0 ? (
                          <Badge
                            size="sm"
                            variant="filled"
                            styles={{
                              root: {
                                backgroundColor: '#800020',
                                color: '#ffffff',
                                fontWeight: 700,
                                fontSize: 10.5,
                                paddingLeft: 8,
                                paddingRight: 8,
                                borderRadius: 12,
                              },
                            }}
                          >
                            {totalAlertsCount} Action
                          </Badge>
                        ) : (
                          <Badge size="xs" variant="light" color="teal" styles={{ root: { fontWeight: 700 } }}>
                            Caught Up
                          </Badge>
                        )}
                        <Button
                          size="compact-xs"
                          variant="light"
                          color="burgundy"
                          onClick={() => {
                            setNotifMenuOpened(false);
                            navigate('/notifications');
                          }}
                          styles={{ root: { fontWeight: 700, fontSize: 10.5, height: 22, paddingLeft: 8, paddingRight: 8 } }}
                        >
                          Show All
                        </Button>
                      </Group>
                    </Group>
                  </Box>

                  {/* Scrollable Notification List */}
                  <Box p="xs" style={{ maxHeight: 420, overflowY: 'auto' }}>
                    {/* 1. Pending Inward Receipt Notes (e.g. Cross-depot transfers or driver returns to this godown) */}
                    {pendingReceiptNotesCount > 0 && (
                      <Box mb="md">
                        <Group justify="space-between" align="center" px="xs" py={4} mb={6}>
                          <Group gap={6}>
                            <IconPackageImport size={15} color="#800020" />
                            <Text size="11px" fw={800} c="#800020" tt="uppercase" style={{ letterSpacing: '0.4px' }}>
                              Incoming Stock Receipts
                            </Text>
                          </Group>
                          <Badge size="xs" variant="light" color="burgundy" styles={{ root: { fontSize: 10, fontWeight: 700 } }}>
                            {pendingReceiptNotesCount} New
                          </Badge>
                        </Group>

                        {pendingReceiptNotes.slice(0, 4).map((rn: any) => (
                          <Menu.Item
                            key={rn.id || rn.receiptNoteId}
                            component={Link}
                            to="/receipt-notes"
                            style={{
                              borderRadius: 10,
                              padding: '10px 12px',
                              marginBottom: 6,
                              backgroundColor: '#fffdfd',
                              border: '1px solid #fee2e2',
                              transition: 'all 150ms ease',
                            }}
                          >
                            <Stack gap={4}>
                              <Group justify="space-between" align="center">
                                <Group gap={8} align="center">
                                  <Text size="xs" fw={800} style={{ color: '#800020' }}>
                                    {rn.noteNumber || `RN-${rn.receiptNoteId}`}
                                  </Text>
                                  <Badge
                                    size="xs"
                                    variant="outline"
                                    styles={{ root: { fontSize: 10, height: 18, borderColor: '#cbd5e1', color: '#1e293b', fontWeight: 600 } }}
                                  >
                                    {rn.vehicleNumber || 'Van'}
                                  </Badge>
                                </Group>
                                <Group gap={4} align="center">
                                  <IconCalendar size={12} color="#94a3b8" />
                                  <Text size="10px" c="#64748b" fw={600}>
                                    {rn.date}
                                  </Text>
                                </Group>
                              </Group>

                              <Group justify="space-between" align="center" wrap="nowrap">
                                <Text size="xs" c="#334155">
                                  Driver: <strong style={{ color: '#0f172a' }}>{rn.driverName || 'Driver'}</strong>
                                </Text>
                                <Group gap={4}>
                                  <Badge size="xs" color="teal" variant="light" styles={{ root: { fontSize: 10, height: 18, fontWeight: 700 } }}>
                                    {rn.filledCylindersTotal || 0} Full
                                  </Badge>
                                  <Badge size="xs" color="gray" variant="light" styles={{ root: { fontSize: 10, height: 18, fontWeight: 700 } }}>
                                    {rn.emptyCylindersTotal || 0} Empty
                                  </Badge>
                                </Group>
                              </Group>

                              <Group justify="space-between" align="center" mt={2} pt={4} style={{ borderTop: '1px dashed #fecdd3' }}>
                                <Text size="11px" c="#991b1b" fw={600} truncate style={{ maxWidth: 260 }}>
                                  To: <strong>{rn.godownName || 'Depot'}</strong> {rn.sourceGodownName ? `← ${rn.sourceGodownName}` : ''}
                                </Text>
                                <Group gap={2} align="center">
                                  <Text size="10.5px" c="#800020" fw={700}>
                                    Receive Note
                                  </Text>
                                  <IconArrowRight size={12} color="#800020" />
                                </Group>
                              </Group>
                            </Stack>
                          </Menu.Item>
                        ))}
                      </Box>
                    )}

                    {/* 2. Pending Driver Shift End Allocations */}
                    {pendingEndRoutes.length > 0 && (
                      <Box mb={4}>
                        <Group justify="space-between" align="center" px="xs" py={4} mb={6}>
                          <Group gap={6}>
                            <IconClipboardCheck size={15} color="#0f172a" />
                            <Text size="11px" fw={800} c="#0f172a" tt="uppercase" style={{ letterSpacing: '0.4px' }}>
                              Driver Shift Returns ({pendingEndRoutes.length})
                            </Text>
                          </Group>
                          <Badge size="xs" variant="light" color="gray" styles={{ root: { fontSize: 10, fontWeight: 700 } }}>
                            {pendingEndRoutes.length} Awaiting Review
                          </Badge>
                        </Group>

                        {pendingEndRoutes.slice(0, 4).map((item: any) => (
                          <Menu.Item
                            key={item.EndRouteDriverId}
                            component={Link}
                            to="/end-allocations"
                            style={{
                              borderRadius: 10,
                              padding: '10px 12px',
                              marginBottom: 6,
                              backgroundColor: '#f8fafc',
                              border: '1px solid #e2e8f0',
                              transition: 'all 150ms ease',
                            }}
                          >
                            <Stack gap={4}>
                              <Group justify="space-between" align="center">
                                <Group gap={8} align="center">
                                  <Text size="xs" fw={800} style={{ color: '#0f172a' }}>
                                    ERD-{item.EndRouteDriverId}
                                  </Text>
                                  <Badge
                                    size="xs"
                                    variant="outline"
                                    styles={{ root: { fontSize: 10, height: 18, borderColor: '#cbd5e1', color: '#1e293b', fontWeight: 600 } }}
                                  >
                                    {item.vehicle_number || 'Van'}
                                  </Badge>
                                </Group>
                                <Group gap={4} align="center">
                                  <IconCalendar size={12} color="#94a3b8" />
                                  <Text size="10px" c="#64748b" fw={600}>
                                    {item.ShiftDate}
                                  </Text>
                                </Group>
                              </Group>

                              <Group justify="space-between" align="center" wrap="nowrap">
                                <Text size="xs" c="#334155">
                                  Driver: <strong style={{ color: '#0f172a' }}>{item.driver_name}</strong> {item.route_name ? `• ${item.route_name}` : ''}
                                </Text>
                                <Badge size="xs" color="teal" variant="light" styles={{ root: { fontSize: 10, height: 18, fontWeight: 800 } }}>
                                  ₹{(Number(item.cash_amount || 0) + Number(item.bank_amount || 0)).toLocaleString('en-IN', { minimumFractionDigits: 0 })}
                                </Badge>
                              </Group>

                              <Group justify="space-between" align="center" mt={2} pt={4} style={{ borderTop: '1px dashed #e2e8f0' }}>
                                <Text size="11px" c="dimmed">
                                  Stock: <strong style={{ color: '#334155' }}>{item.total_filled || 0}</strong> Full, <strong style={{ color: '#334155' }}>{item.total_empty || 0}</strong> Empty
                                </Text>
                                <Group gap={2} align="center">
                                  <Text size="10.5px" c="#800020" fw={700}>
                                    Audit &amp; Settle
                                  </Text>
                                  <IconArrowRight size={12} color="#800020" />
                                </Group>
                              </Group>
                            </Stack>
                          </Menu.Item>
                        ))}
                      </Box>
                    )}

                    {/* 3. Customer Delivery Frequency & Credit Days Alerts */}
                    {customerAlertsCount > 0 && (
                      <Box mb="md">
                        <Group justify="space-between" align="center" px="xs" py={4} mb={6}>
                          <Group gap={6}>
                            <IconClock size={15} color="#800020" />
                            <Text size="11px" fw={800} c="#800020" tt="uppercase" style={{ letterSpacing: '0.4px' }}>
                              Delivery &amp; Credit Reminders ({customerAlertsCount})
                            </Text>
                          </Group>
                          <Button
                            variant="subtle"
                            color="burgundy"
                            size="compact-xs"
                            onClick={handleMarkAllCustomerRead}
                            styles={{ root: { fontSize: 10, fontWeight: 700, height: 20, padding: '0 6px' } }}
                          >
                            Mark all read
                          </Button>
                        </Group>

                        {customerAlerts.slice(0, 12).map((alert) => {
                          const isOverdue = alert.daysOffset < 0;
                          const isToday = alert.daysOffset === 0;
                          const bgColor = isOverdue ? '#fdf2f4' : isToday ? '#fff7ed' : '#fffbeb';
                          const borderColor = isOverdue ? '#fecdd3' : isToday ? '#fed7aa' : '#fde68a';
                          const accentColor = isOverdue ? '#800020' : isToday ? '#9a3412' : '#92400e';
                          const badgeLabel = alert.category === 'delivery' ? 'Refill' : 'Credit';

                          return (
                            <Box
                              key={alert.id}
                              onClick={() => {
                                setNotifMenuOpened(false);
                                navigate('/receivables');
                              }}
                              style={{
                                cursor: 'pointer',
                                borderRadius: 10,
                                padding: '9px 11px',
                                marginBottom: 6,
                                backgroundColor: bgColor,
                                border: `1px solid ${borderColor}`,
                                transition: 'all 150ms ease',
                              }}
                            >
                              <Stack gap={3}>
                                <Group justify="space-between" align="center" wrap="nowrap">
                                  <Group gap={6} align="center" wrap="nowrap" style={{ minWidth: 0 }}>
                                    {alert.category === 'delivery' ? (
                                      <IconTruckDelivery size={14} color={accentColor} />
                                    ) : (
                                      <IconCoins size={14} color={accentColor} />
                                    )}
                                    <Text size="xs" fw={800} style={{ color: accentColor }} truncate>
                                      {alert.title}
                                    </Text>
                                    <Badge
                                      size="xs"
                                      variant="outline"
                                      styles={{
                                        root: {
                                          fontSize: 9.5,
                                          height: 17,
                                          borderColor,
                                          color: accentColor,
                                          fontWeight: 700,
                                          flexShrink: 0,
                                        },
                                      }}
                                    >
                                      {badgeLabel}
                                    </Badge>
                                  </Group>

                                  <Tooltip label="Mark as read (dismiss)" withArrow position="left">
                                    <ActionIcon
                                      size="xs"
                                      variant="subtle"
                                      color="gray"
                                      onClick={(e) => handleMarkOneRead(e, alert.id)}
                                      style={{ flexShrink: 0 }}
                                    >
                                      <IconCheck size={14} color={accentColor} />
                                    </ActionIcon>
                                  </Tooltip>
                                </Group>

                                <Text size="11.5px" c="#334155" style={{ lineHeight: 1.35 }}>
                                  {alert.message}
                                </Text>

                                <Group justify="space-between" align="center" mt={2}>
                                  <Text size="10px" c="#64748b" fw={600}>
                                    {alert.phone ? `📞 ${alert.phone}` : 'Click to open Receivables'}
                                  </Text>
                                  <Text
                                    size="10.5px"
                                    fw={700}
                                    c={accentColor}
                                    onClick={(e) => handleMarkOneRead(e, alert.id)}
                                    style={{ cursor: 'pointer', textDecoration: 'underline' }}
                                  >
                                    Mark as read
                                  </Text>
                                </Group>
                              </Stack>
                            </Box>
                          );
                        })}
                        {customerAlertsCount > 12 && (
                          <Text size="11px" c="dimmed" ta="center" py={4}>
                            +{customerAlertsCount - 12} more reminders — open Receivables to view all
                          </Text>
                        )}
                      </Box>
                    )}

                    {/* 4. Vehicle RC / Insurance / Fitness / Pollution Expiry Alerts */}
                    {vehicleAlertsCount > 0 && (
                      <Box mb="md">
                        <Group justify="space-between" align="center" px="xs" py={4} mb={6}>
                          <Group gap={6}>
                            <IconTruck size={15} color="#800020" />
                            <Text size="11px" fw={800} c="#800020" tt="uppercase" style={{ letterSpacing: '0.4px' }}>
                              Vehicle Renewals &amp; Expiry ({vehicleAlertsCount})
                            </Text>
                          </Group>
                          <Button
                            variant="subtle"
                            color="burgundy"
                            size="compact-xs"
                            onClick={handleMarkAllVehicleRead}
                            styles={{ root: { fontSize: 10, fontWeight: 700, height: 20, padding: '0 6px' } }}
                          >
                            Mark all read
                          </Button>
                        </Group>

                        {vehicleExpiryAlerts.slice(0, 10).map((alert) => {
                          const isExpired = alert.daysOffset < 0;
                          const isToday = alert.daysOffset === 0;
                          const bgColor = isExpired ? '#fdf2f4' : isToday ? '#fff7ed' : '#fffbeb';
                          const borderColor = isExpired ? '#fecdd3' : isToday ? '#fed7aa' : '#fde68a';
                          const accentColor = isExpired ? '#800020' : isToday ? '#9a3412' : '#92400e';

                          return (
                            <Box
                              key={alert.id}
                              onClick={() => {
                                setNotifMenuOpened(false);
                                navigate('/vehicles');
                              }}
                              style={{
                                cursor: 'pointer',
                                borderRadius: 10,
                                padding: '9px 11px',
                                marginBottom: 6,
                                backgroundColor: bgColor,
                                border: `1px solid ${borderColor}`,
                                transition: 'all 150ms ease',
                              }}
                            >
                              <Stack gap={3}>
                                <Group justify="space-between" align="center" wrap="nowrap">
                                  <Group gap={6} align="center" wrap="nowrap" style={{ minWidth: 0 }}>
                                    <IconTruck size={14} color={accentColor} />
                                    <Text size="xs" fw={800} style={{ color: accentColor }} truncate>
                                      {alert.title}
                                    </Text>
                                    <Badge
                                      size="xs"
                                      variant="outline"
                                      styles={{
                                        root: {
                                          fontSize: 9.5,
                                          height: 17,
                                          borderColor,
                                          color: accentColor,
                                          fontWeight: 700,
                                          flexShrink: 0,
                                        },
                                      }}
                                    >
                                      Vehicle
                                    </Badge>
                                  </Group>

                                  <Tooltip label="Mark as read (dismiss)" withArrow position="left">
                                    <ActionIcon
                                      size="xs"
                                      variant="subtle"
                                      color="gray"
                                      onClick={(e) => handleMarkOneRead(e, alert.id)}
                                      style={{ flexShrink: 0 }}
                                    >
                                      <IconCheck size={14} color={accentColor} />
                                    </ActionIcon>
                                  </Tooltip>
                                </Group>

                                <Text size="11.5px" c="#334155" style={{ lineHeight: 1.35 }}>
                                  {alert.message}
                                </Text>

                                <Group justify="space-between" align="center" mt={2}>
                                  <Text size="10px" c="#64748b" fw={600}>
                                    Click to open Vehicles
                                  </Text>
                                  <Text
                                    size="10.5px"
                                    fw={700}
                                    c={accentColor}
                                    onClick={(e) => handleMarkOneRead(e, alert.id)}
                                    style={{ cursor: 'pointer', textDecoration: 'underline' }}
                                  >
                                    Mark as read
                                  </Text>
                                </Group>
                              </Stack>
                            </Box>
                          );
                        })}
                        {vehicleAlertsCount > 10 && (
                          <Text size="11px" c="dimmed" ta="center" py={4}>
                            +{vehicleAlertsCount - 10} more vehicle alerts — open Vehicles to view all
                          </Text>
                        )}
                      </Box>
                    )}

                    {/* Empty State */}
                    {totalAlertsCount === 0 && (
                      <Box px="lg" py="xl" style={{ textAlign: 'center' }}>
                        <Box
                          mx="auto"
                          mb="sm"
                          style={{
                            width: 52,
                            height: 52,
                            borderRadius: '50%',
                            backgroundColor: '#f0fdf4',
                            border: '1px solid #bbf7d0',
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'center',
                          }}
                        >
                          <IconCheck size={26} color="#16a34a" stroke={2.5} />
                        </Box>
                        <Text size="sm" fw={700} style={{ color: '#0f172a' }}>
                          All Caught Up!
                        </Text>
                        <Text size="xs" c="dimmed" mt={3} style={{ maxWidth: 280, margin: '4px auto 0' }}>
                          No pending shift returns, stock receipts, or customer reminders right now.
                        </Text>
                      </Box>
                    )}
                  </Box>

                  {/* Notification Footer Action Bar */}
                  <Box p="xs" style={{ backgroundColor: '#f8fafc', borderTop: '1px solid #f1f5f9' }}>
                    <Group gap={6} wrap="nowrap" grow>
                      <Button
                        variant="filled"
                        color="burgundy"
                        size="compact-sm"
                        leftSection={<IconBell size={13} />}
                        onClick={() => {
                          setNotifMenuOpened(false);
                          navigate('/notifications');
                        }}
                        styles={{ root: { fontWeight: 700, fontSize: 11, height: 32, padding: '0 6px', backgroundColor: '#800020' } }}
                      >
                        All Alerts
                      </Button>
                      {vehicleAlertsCount > 0 && (
                        <Button
                          variant="light"
                          color="burgundy"
                          size="compact-sm"
                          onClick={() => {
                            setNotifMenuOpened(false);
                            navigate('/vehicles');
                          }}
                          styles={{ root: { fontWeight: 700, fontSize: 11, height: 32, padding: '0 6px' } }}
                        >
                          Vehicles ({vehicleAlertsCount})
                        </Button>
                      )}
                      {customerAlertsCount > 0 && (
                        <Button
                          variant="light"
                          color="burgundy"
                          size="compact-sm"
                          onClick={() => {
                            setNotifMenuOpened(false);
                            navigate('/receivables');
                          }}
                          styles={{ root: { fontWeight: 700, fontSize: 11, height: 32, padding: '0 6px' } }}
                        >
                          Receivables
                        </Button>
                      )}
                      {pendingReceiptNotesCount > 0 && (
                        <Button
                          variant="light"
                          color="burgundy"
                          size="compact-sm"
                          onClick={() => {
                            setNotifMenuOpened(false);
                            navigate('/receipt-notes');
                          }}
                          styles={{ root: { fontWeight: 700, fontSize: 11, height: 32, padding: '0 6px' } }}
                        >
                          Receipts ({pendingReceiptNotesCount})
                        </Button>
                      )}
                      <Button
                        variant="light"
                        color="burgundy"
                        size="compact-sm"
                        onClick={() => {
                          setNotifMenuOpened(false);
                          navigate('/end-allocations');
                        }}
                        styles={{ root: { fontWeight: 700, fontSize: 11, height: 32, padding: '0 6px' } }}
                      >
                        Shifts ({pendingEndRoutes.length})
                      </Button>
                    </Group>
                  </Box>
                </Menu.Dropdown>
              </Menu>
            )}

            <Menu shadow="md" width={220} position="bottom-end" radius="md">
              <Menu.Target>
                <UnstyledButton
                  p={4}
                  style={{
                    borderRadius: 8,
                    display: 'flex',
                    alignItems: 'center',
                    gap: 10,
                    transition: 'background-color 150ms ease',
                    cursor: 'pointer',
                  }}
                >
                  <Avatar
                    color="burgundy"
                    radius="xl"
                    size={34}
                    style={{
                      backgroundColor: '#fdf2f4',
                      color: '#800020',
                      fontWeight: 700,
                      fontSize: 13,
                      border: '1.5px solid #f5c2cb',
                    }}
                  >
                    {user?.username ? user.username.substring(0, 2).toUpperCase() : 'AD'}
                  </Avatar>
                  <Text size="sm" fw={600} c="#1e293b" visibleFrom="xs">
                    {user?.username || 'admin'}
                  </Text>
                  <IconChevronDown size={14} color="#94a3b8" />
                </UnstyledButton>
              </Menu.Target>

              <Menu.Dropdown style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }} p="xs">
                <Box px="xs" py="xs" mb={4} style={{ borderBottom: '1px solid #f1f5f9' }}>
                  <Group justify="space-between" align="center" wrap="nowrap" mb={2}>
                    <Text size="xs" fw={700} c="#0f172a">
                      {user?.username}
                    </Text>
                    <Badge size="xs" color="burgundy" variant="light">
                      {user?.role || 'Administrator'}
                    </Badge>
                  </Group>
                  <Text size="11px" c="dimmed">
                    {user?.company_name || 'Future Gas Operations'}
                  </Text>
                </Box>
                <Menu.Divider style={{ borderColor: '#f1f5f9' }} />
                <Menu.Item
                  color="red"
                  onClick={handleLogout}
                  leftSection={<IconLogout size={16} stroke={1.5} />}
                >
                  Log Out
                </Menu.Item>
              </Menu.Dropdown>
            </Menu>
          </Group>
        </Group>
      </AppShell.Header>

       <AppShell.Navbar px={effectiveCollapsed ? 0 : 'xs'} pt={6} pb="xs">
        {/* Top Header with Seamless Collapse/Expand Sidebar Icon for Desktop */}
        <AppShell.Section visibleFrom="sm">
          <Box
            mb={6}
            pb={4}
            style={{
              borderBottom: '1px solid #f1f5f9',
              height: 32,
              display: 'flex',
              alignItems: 'center',
              justifyContent: isCollapsed ? 'center' : 'space-between',
              padding: isCollapsed ? 0 : '0 10px',
              overflow: 'hidden',
              transition: 'padding 300ms cubic-bezier(0.4, 0, 0.2, 1)',
            }}
          >
            <Box
              style={{
                overflow: 'hidden',
                whiteSpace: 'nowrap',
                opacity: isCollapsed ? 0 : 1,
                maxWidth: isCollapsed ? 0 : 140,
                transition: 'opacity 200ms ease, max-width 300ms cubic-bezier(0.4, 0, 0.2, 1)',
              }}
            >
              <Text size="11px" fw={700} c="dimmed" tt="uppercase" px={4} style={{ letterSpacing: '0.8px' }}>
                Menu
              </Text>
            </Box>

            <Tooltip label={isCollapsed ? 'Expand Sidebar' : 'Collapse Sidebar'} position="right" withArrow>
              <ActionIcon
                variant="subtle"
                color="gray"
                size={28}
                onClick={() => setIsCollapsed(!isCollapsed)}
                style={{
                  borderRadius: '6px',
                  flexShrink: 0,
                  transition: 'background-color 150ms ease',
                }}
              >
                {isCollapsed ? (
                  <IconLayoutSidebarLeftExpand size={17} stroke={1.75} />
                ) : (
                  <IconLayoutSidebarLeftCollapse size={17} stroke={1.75} />
                )}
              </ActionIcon>
            </Tooltip>
          </Box>
        </AppShell.Section>

        {/* Scrollable Navigation Menu */}
        <AppShell.Section grow my={4} style={{ overflow: 'hidden' }}>
          <ScrollArea
            h="100%"
            px={effectiveCollapsed ? 0 : 8}
            scrollbarSize={4}
            type="hover"
            offsetScrollbars={false}
            styles={{
              scrollbar: {
                backgroundColor: 'transparent',
                '&:hover': { backgroundColor: 'transparent' },
              },
              thumb: {
                backgroundColor: '#cbd5e1',
                borderRadius: '9999px',
                '&:hover': {
                  backgroundColor: '#800020',
                },
              },
            }}
          >
            {/* Dashboard Link */}
            {renderDirectNavItem('Dashboard', '/', IconLayoutDashboard, location.pathname === '/')}

        {/* Van Management Group (Accordion in Expanded / Flyout in Collapsed) */}
        {vanOpsItems.length > 0 && (effectiveCollapsed ? (
          <Menu
            position="right-start"
            offset={14}
            withArrow
            shadow="md"
            radius="md"
            trigger="hover"
            openDelay={80}
            closeDelay={200}
            transitionProps={{ transition: 'pop-top-left', duration: 160 }}
          >
            <Menu.Target>
              <Box style={{ width: '100%', display: 'flex', justifyContent: 'center' }} mb={4}>
                <Indicator
                  disabled={pendingEndRoutes.length === 0}
                  color="burgundy"
                  size={8}
                  offset={4}
                  styles={{ indicator: { backgroundColor: '#800020' } }}
                >
                  <ActionIcon
                    size={44}
                    variant="subtle"
                    style={{
                      borderRadius: '13px',
                      backgroundColor: isVanOpsActive ? '#800020' : 'transparent',
                      color: isVanOpsActive ? '#ffffff' : '#475569',
                      width: 44,
                      height: 44,
                      boxShadow: 'none',
                      transform: 'scale(1)',
                      transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1), background-color 200ms cubic-bezier(0.2, 0, 0, 1), color 200ms cubic-bezier(0.2, 0, 0, 1)',
                    }}
                  >
                    <IconTruckDelivery size={22} stroke={1.75} />
                  </ActionIcon>
                </Indicator>
              </Box>
            </Menu.Target>
            <Menu.Dropdown p="xs" style={{ minWidth: 190, borderColor: '#e2e8f0', backgroundColor: '#ffffff' }}>
              <Menu.Label fw={700} c="dimmed" tt="uppercase" style={{ letterSpacing: '0.6px', fontSize: '11px' }}>
                Van Operations
              </Menu.Label>
              {vanOpsItems.map((sub: NavSubItem) => {
                const SubIcon = sub.icon;
                const isSubActive = location.pathname === sub.path;
                const isEndAlloc = sub.path === '/end-allocations';
                const hasPending = isEndAlloc && pendingEndRoutes.length > 0;
                return (
                  <Menu.Item
                    key={sub.path}
                    component={Link}
                    to={sub.path}
                    leftSection={<SubIcon size={16} stroke={1.75} />}
                    rightSection={
                      hasPending ? (
                        <Box
                          style={{
                            width: 7,
                            height: 7,
                            borderRadius: '50%',
                            backgroundColor: '#800020',
                          }}
                        />
                      ) : null
                    }
                    style={{
                      borderRadius: '8px',
                      fontWeight: isSubActive ? 600 : 500,
                      fontSize: 12.5,
                      backgroundColor: isSubActive ? '#800020' : 'transparent',
                      color: isSubActive ? '#ffffff' : '#334155',
                      marginBottom: 2,
                    }}
                  >
                    {sub.label}
                  </Menu.Item>
                );
              })}
            </Menu.Dropdown>
          </Menu>
        ) : (
          <NavLink
            label="Van Operations"
            leftSection={<IconTruckDelivery size={21} stroke={1.75} />}
            opened={vanOpsOpened}
            onChange={setVanOpsOpened}
            active={isVanOpsActive}
            color="burgundy"
            variant="light"
            childrenOffset={10}
            mb={3}
            rightSection={
              !vanOpsOpened && pendingEndRoutes.length > 0 ? (
                <Box
                  style={{
                    width: 7,
                    height: 7,
                    borderRadius: '50%',
                    backgroundColor: '#800020',
                    marginRight: 6,
                  }}
                />
              ) : undefined
            }
            styles={{
              root: {
                borderRadius: '10px',
                height: 38,
                width: 'calc(100% - 16px)',
                margin: '0 8px 3px 8px',
                padding: '0 12px',
                fontWeight: 600,
                fontSize: 13,
                backgroundColor: isVanOpsActive && !vanOpsOpened ? '#800020' : 'transparent',
                color: isVanOpsActive && !vanOpsOpened ? '#ffffff' : (isVanOpsActive ? '#800020' : '#334155'),
                boxShadow: 'none',
                transform: 'translateX(0)',
                transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1), background-color 200ms cubic-bezier(0.2, 0, 0, 1), color 200ms cubic-bezier(0.2, 0, 0, 1)',
                cursor: 'pointer',
                '&:hover': {
                  backgroundColor: isVanOpsActive && !vanOpsOpened ? '#800020' : '#fdf2f4',
                  color: isVanOpsActive && !vanOpsOpened ? '#ffffff' : '#800020',
                  transform: isVanOpsActive && !vanOpsOpened ? 'none' : 'translateX(4px)',
                },
              },
              section: { marginRight: 10 },
              chevron: {
                transition: 'transform 250ms cubic-bezier(0.4, 0, 0.2, 1)',
              },
            }}
          >
            {vanOpsItems.map((sub: NavSubItem) => {
              const SubIcon = sub.icon;
              const isSubActive = location.pathname === sub.path;
              const isEndAlloc = sub.path === '/end-allocations';
              const hasPending = isEndAlloc && pendingEndRoutes.length > 0;
              return (
                <NavLink
                  key={sub.path}
                  component={Link}
                  to={sub.path}
                  label={sub.label}
                  leftSection={<SubIcon size={16} stroke={1.75} />}
                  rightSection={
                    hasPending ? (
                      <Box
                        style={{
                          width: 8,
                          height: 8,
                          borderRadius: '50%',
                          backgroundColor: isSubActive ? '#ffffff' : '#800020',
                          boxShadow: isSubActive
                            ? '0 0 0 2px rgba(255, 255, 255, 0.5), 0 0 4px #ffffff'
                            : '0 0 0 2px #ffffff, 0 0 4px rgba(128, 0, 32, 0.4)',
                        }}
                      />
                    ) : null
                  }
                  active={isSubActive}
                  color="burgundy"
                  variant="light"
                  mb={2}
                  onClick={() => opened && toggle()}
                  styles={{
                    root: {
                      borderRadius: '8px',
                      height: 34,
                      width: 'calc(100% - 20px)',
                      margin: '0 10px 2px 10px',
                      padding: '0 10px',
                      fontWeight: isSubActive ? 600 : 500,
                      fontSize: 12.5,
                      backgroundColor: isSubActive ? '#800020' : 'transparent',
                      color: isSubActive ? '#ffffff' : '#475569',
                      boxShadow: 'none',
                      transform: 'translateX(0)',
                      transition: 'transform 180ms cubic-bezier(0.2, 0, 0, 1), background-color 180ms cubic-bezier(0.2, 0, 0, 1), color 180ms cubic-bezier(0.2, 0, 0, 1)',
                      '&:hover': {
                        backgroundColor: isSubActive ? '#800020' : '#fdf2f4',
                        color: isSubActive ? '#ffffff' : '#800020',
                        transform: isSubActive ? 'none' : 'translateX(4px)',
                      },
                    },
                    section: { marginRight: 8 },
                  }}
                />
              );
            })}
          </NavLink>
        ))}

        {/* Master Group (Accordion in Expanded / Flyout in Collapsed) */}
        {masterItems.length > 0 && (effectiveCollapsed ? (
          <Menu
            position="right-start"
            offset={14}
            withArrow
            shadow="md"
            radius="md"
            trigger="hover"
            openDelay={80}
            closeDelay={200}
            transitionProps={{ transition: 'pop-top-left', duration: 160 }}
          >
            <Menu.Target>
              <Box style={{ width: '100%', display: 'flex', justifyContent: 'center' }} mb={4}>
                <ActionIcon
                  size={44}
                  variant="subtle"
                  style={{
                    borderRadius: '13px',
                    backgroundColor: isMasterActive ? '#800020' : 'transparent',
                    color: isMasterActive ? '#ffffff' : '#475569',
                    width: 44,
                    height: 44,
                    boxShadow: 'none',
                    transform: 'scale(1)',
                    transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1), background-color 200ms cubic-bezier(0.2, 0, 0, 1), color 200ms cubic-bezier(0.2, 0, 0, 1)',
                  }}
                >
                  <IconFolders size={22} stroke={1.75} />
                </ActionIcon>
              </Box>
            </Menu.Target>
            <Menu.Dropdown p="xs" style={{ minWidth: 190, borderColor: '#e2e8f0', backgroundColor: '#ffffff' }}>
              <Menu.Label fw={700} c="dimmed" tt="uppercase" style={{ letterSpacing: '0.6px', fontSize: '11px' }}>
                Master
              </Menu.Label>
              {masterItems.map((sub: NavSubItem) => {
                const SubIcon = sub.icon;
                const isSubActive = location.pathname === sub.path;
                return (
                  <Menu.Item
                    key={sub.path}
                    component={Link}
                    to={sub.path}
                    leftSection={<SubIcon size={16} stroke={1.75} />}
                    style={{
                      borderRadius: '8px',
                      fontWeight: isSubActive ? 600 : 500,
                      fontSize: 12.5,
                      backgroundColor: isSubActive ? '#800020' : 'transparent',
                      color: isSubActive ? '#ffffff' : '#334155',
                      marginBottom: 2,
                    }}
                  >
                    {sub.label}
                  </Menu.Item>
                );
              })}
            </Menu.Dropdown>
          </Menu>
        ) : (
          <NavLink
            label="Master"
            leftSection={<IconFolders size={21} stroke={1.75} />}
            opened={masterOpened}
            onChange={setMasterOpened}
            active={isMasterActive}
            color="burgundy"
            variant="light"
            childrenOffset={10}
            mb={3}
            styles={{
              root: {
                borderRadius: '10px',
                height: 38,
                width: 'calc(100% - 16px)',
                margin: '0 8px 3px 8px',
                padding: '0 12px',
                fontWeight: 600,
                fontSize: 13,
                backgroundColor: isMasterActive && !masterOpened ? '#800020' : 'transparent',
                color: isMasterActive && !masterOpened ? '#ffffff' : (isMasterActive ? '#800020' : '#334155'),
                boxShadow: 'none',
                transform: 'translateX(0)',
                transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1), background-color 200ms cubic-bezier(0.2, 0, 0, 1), color 200ms cubic-bezier(0.2, 0, 0, 1)',
                cursor: 'pointer',
                '&:hover': {
                  backgroundColor: isMasterActive && !masterOpened ? '#800020' : '#fdf2f4',
                  color: isMasterActive && !masterOpened ? '#ffffff' : '#800020',
                  transform: isMasterActive && !masterOpened ? 'none' : 'translateX(4px)',
                },
              },
              section: { marginRight: 10 },
              chevron: {
                transition: 'transform 250ms cubic-bezier(0.4, 0, 0.2, 1)',
              },
            }}
          >
            {masterItems.map((sub: NavSubItem) => {
              const SubIcon = sub.icon;
              const isSubActive = location.pathname === sub.path;
              return (
                <NavLink
                  key={sub.path}
                  component={Link}
                  to={sub.path}
                  label={sub.label}
                  leftSection={<SubIcon size={16} stroke={1.75} />}
                  active={isSubActive}
                  color="burgundy"
                  variant="light"
                  mb={2}
                  onClick={() => opened && toggle()}
                  styles={{
                    root: {
                      borderRadius: '8px',
                      height: 34,
                      width: 'calc(100% - 20px)',
                      margin: '0 10px 2px 10px',
                      padding: '0 10px',
                      fontWeight: isSubActive ? 600 : 500,
                      fontSize: 12.5,
                      backgroundColor: isSubActive ? '#800020' : 'transparent',
                      color: isSubActive ? '#ffffff' : '#475569',
                      boxShadow: 'none',
                      transform: 'translateX(0)',
                      transition: 'transform 180ms cubic-bezier(0.2, 0, 0, 1), background-color 180ms cubic-bezier(0.2, 0, 0, 1), color 180ms cubic-bezier(0.2, 0, 0, 1)',
                      '&:hover': {
                        backgroundColor: isSubActive ? '#800020' : '#fdf2f4',
                        color: isSubActive ? '#ffffff' : '#800020',
                        transform: isSubActive ? 'none' : 'translateX(4px)',
                      },
                    },
                    section: { marginRight: 8 },
                  }}
                />
              );
            })}
          </NavLink>
        ))}

        {/* Direct Links */}
        {(isAdmin || isAccountant || isManager) && renderDirectNavItem('Sales', '/sales', IconFileInvoice, location.pathname.startsWith('/sales'))}
        {(isAdmin || isAccountant) && renderDirectNavItem('Purchase', '/purchases', IconShoppingCart, location.pathname.startsWith('/purchases'))}
        {(isAdmin || isAccountant) && renderDirectNavItem('Payment', '/payments', IconCreditCard, location.pathname.startsWith('/payments'))}
        {(isAdmin || isAccountant) && renderDirectNavItem('Receipt', '/receipts', IconReceipt, location.pathname.startsWith('/receipts'))}
        {(isAdmin || isAccountant || isManager) && renderDirectNavItem('Collections', '/collections', IconCash, location.pathname.startsWith('/collections'))}
        {(isAdmin || isManager) && renderDirectNavItem('Delivery Notes', '/delivery-notes', IconClipboardList, location.pathname === '/delivery-notes')}
        {(isAdmin || isManager) && renderDirectNavItem('Receipt Notes', '/receipt-notes', IconPackageImport, location.pathname === '/receipt-notes', pendingReceiptNotesCount)}
        {(isAdmin || isManager) && renderDirectNavItem('Stock Analysis', '/stock-analysis', IconChartBar, location.pathname === '/stock-analysis')}
        {(isAdmin || isAccountant) && renderDirectNavItem('Ledger Analysis', '/ledger-analysis', IconScale, location.pathname === '/ledger-analysis')}
          </ScrollArea>
        </AppShell.Section>

        {/* Bottom Settings Icon with Spinning Animation & Logout Popover */}
        <AppShell.Section>
          <Box pt="xs" pb={2} style={{ borderTop: '1px solid #f1f5f9' }}>
          <Popover
            opened={settingsOpened}
            onChange={setSettingsOpened}
            position={effectiveCollapsed ? 'right-end' : 'top-start'}
            withArrow
            shadow="md"
            radius="md"
            offset={12}
          >
            <Popover.Target>
              <Tooltip label="Settings" position="right" withArrow disabled={!effectiveCollapsed || settingsOpened}>
                {effectiveCollapsed ? (
                  <Box style={{ width: '100%', display: 'flex', justifyContent: 'center' }} mb={2}>
                    <ActionIcon
                      size={44}
                      variant="subtle"
                      onClick={() => setSettingsOpened((o) => !o)}
                      style={{
                        borderRadius: '13px',
                        width: 44,
                        height: 44,
                        backgroundColor: settingsOpened ? '#fdf2f4' : 'transparent',
                        color: settingsOpened ? '#800020' : '#475569',
                        boxShadow: 'none',
                        transform: 'scale(1)',
                        transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1), background-color 200ms cubic-bezier(0.2, 0, 0, 1), color 200ms cubic-bezier(0.2, 0, 0, 1)',
                      }}
                    >
                      <IconSettings
                        size={22}
                        stroke={1.75}
                        style={{
                          transform: settingsOpened ? 'rotate(180deg)' : 'rotate(0deg)',
                          transition: 'transform 300ms ease',
                        }}
                      />
                    </ActionIcon>
                  </Box>
                ) : (
                  <NavLink
                    component="button"
                    type="button"
                    label="Settings"
                    leftSection={
                      <IconSettings
                        size={21}
                        stroke={1.75}
                        style={{
                          transform: settingsOpened ? 'rotate(180deg)' : 'rotate(0deg)',
                          transition: 'transform 300ms ease',
                        }}
                      />
                    }
                    active={settingsOpened}
                    color="burgundy"
                    variant="light"
                    onClick={() => setSettingsOpened((o) => !o)}
                    styles={{
                      root: {
                        borderRadius: '10px',
                        height: 38,
                        width: 'calc(100% - 16px)',
                        margin: '0 8px 3px 8px',
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'flex-start',
                        padding: '0 12px',
                        backgroundColor: settingsOpened ? '#fdf2f4' : 'transparent',
                        color: settingsOpened ? '#800020' : '#475569',
                        boxShadow: 'none',
                        fontWeight: settingsOpened ? 600 : 500,
                        overflow: 'hidden',
                        whiteSpace: 'nowrap',
                        cursor: 'pointer',
                        border: 'none',
                        transform: 'translateX(0)',
                        transition: 'transform 200ms cubic-bezier(0.2, 0, 0, 1), background-color 200ms cubic-bezier(0.2, 0, 0, 1), color 200ms cubic-bezier(0.2, 0, 0, 1)',
                        '&:hover': {
                          backgroundColor: '#fdf2f4',
                          color: '#800020',
                          transform: 'translateX(4px)',
                        },
                      },
                      section: {
                        marginRight: 10,
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'center',
                        flexShrink: 0,
                      },
                      body: {
                        overflow: 'hidden',
                        whiteSpace: 'nowrap',
                        textAlign: 'left',
                      },
                    }}
                  />
                )}
              </Tooltip>
            </Popover.Target>

            <Popover.Dropdown
              p="sm"
              style={{
                minWidth: 190,
                borderColor: '#e2e8f0',
                boxShadow: '0 10px 25px -5px rgba(0, 0, 0, 0.1), 0 8px 10px -6px rgba(0, 0, 0, 0.1)',
                backgroundColor: '#ffffff',
              }}
            >
              <Text size="xs" fw={700} c="dimmed" tt="uppercase" mb="xs" style={{ letterSpacing: '0.6px' }}>
                Settings & Session
              </Text>
              <Stack gap="xs">
                <Button
                  fullWidth
                  color="red"
                  variant="light"
                  size="xs"
                  leftSection={<IconLogout size={16} stroke={1.75} />}
                  onClick={handleLogout}
                  styles={{
                    root: {
                      backgroundColor: '#fef2f2',
                      color: '#dc2626',
                      fontWeight: 600,
                      '&:hover': {
                        backgroundColor: '#fee2e2',
                      },
                    },
                  }}
                >
                  Log Out
                </Button>
                <Button
                  fullWidth
                  variant="subtle"
                  color="gray"
                  size="xs"
                  onClick={() => setSettingsOpened(false)}
                >
                  Cancel
                </Button>
              </Stack>
            </Popover.Dropdown>
          </Popover>
        </Box>
        </AppShell.Section>
      </AppShell.Navbar>


      <AppShell.Main>
        <ErrorBoundary>
          <Outlet />
        </ErrorBoundary>
      </AppShell.Main>
    </AppShell>
  );
};
