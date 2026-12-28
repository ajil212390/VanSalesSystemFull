import React, { useEffect, useMemo, useState } from 'react';
import {
  Title,
  Text,
  Paper,
  SimpleGrid,
  Group,
  Stack,
  Badge,
  Button,
  Table,
  TextInput,
  CloseButton,
  ActionIcon,
  Tooltip,
  SegmentedControl,
  Center,
  Loader,
  Box,
  Pagination,
} from '@mantine/core';
import {
  IconArrowLeft,
  IconBell,
  IconSearch,
  IconPrinter,
  IconRefresh,
  IconCheck,
  IconTruck,
  IconTruckDelivery,
  IconCoins,
  IconExternalLink,
} from '@tabler/icons-react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import {
  type CustomerAlert,
  getReadNotificationMap,
  markNotificationRead,
  markAllNotificationsRead,
} from '../utils/customerNotifications';
import { apiClient } from '../api/client';

type CategoryFilter = 'ALL' | 'DELIVERY' | 'CREDIT' | 'VEHICLE';
type ReadFilter = 'UNREAD' | 'ALL' | 'READ';

export const NotificationsPage: React.FC = () => {
  const navigate = useNavigate();
  const [categoryFilter, setCategoryFilter] = useState<CategoryFilter>('ALL');
  const [readFilter, setReadFilter] = useState<ReadFilter>('ALL');
  const [searchQuery, setSearchQuery] = useState('');
  const [readMap, setReadMap] = useState<Record<string, number>>(() => getReadNotificationMap());
  const [currentPage, setCurrentPage] = useState(1);
  const PAGE_SIZE = 50;

  useEffect(() => {
    setCurrentPage(1);
  }, [categoryFilter, readFilter, searchQuery]);

  const { data, isLoading, isFetching, refetch } = useQuery<{
    customer_alerts: CustomerAlert[];
    vehicle_alerts: CustomerAlert[];
  }>({
    queryKey: ['notification-alerts'],
    queryFn: async () => {
      const res = await apiClient.get('/notifications/alerts/');
      return res.data || { customer_alerts: [], vehicle_alerts: [] };
    },
    refetchInterval: 60000,
  });

  const allAlerts = useMemo(() => {
    const cust = data?.customer_alerts || [];
    const veh = data?.vehicle_alerts || [];
    return [...cust, ...veh].sort((a, b) => {
      const dateCmp = (b.dueDate || '').localeCompare(a.dueDate || '');
      if (dateCmp !== 0) return dateCmp;
      return (a.customerName || '').localeCompare(b.customerName || '');
    });
  }, [data]);

  const counts = useMemo(() => {
    const isUnread = (a: CustomerAlert) => !readMap[a.id];
    const pool = readFilter === 'UNREAD' ? allAlerts.filter(isUnread) : readFilter === 'READ' ? allAlerts.filter((a) => !!readMap[a.id]) : allAlerts;
    return {
      all: pool.length,
      delivery: pool.filter((a) => a.category === 'delivery').length,
      credit: pool.filter((a) => a.category === 'credit').length,
      vehicle: pool.filter((a) => a.category === 'vehicle').length,
      totalUnread: allAlerts.filter(isUnread).length,
      totalRead: allAlerts.filter((a) => !!readMap[a.id]).length,
    };
  }, [allAlerts, readMap, readFilter]);

  const filteredAlerts = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return allAlerts.filter((a) => {
      const isRead = !!readMap[a.id];
      if (readFilter === 'UNREAD' && isRead) return false;
      if (readFilter === 'READ' && !isRead) return false;
      if (categoryFilter === 'DELIVERY' && a.category !== 'delivery') return false;
      if (categoryFilter === 'CREDIT' && a.category !== 'credit') return false;
      if (categoryFilter === 'VEHICLE' && a.category !== 'vehicle') return false;
      if (q) {
        return (
          a.customerName.toLowerCase().includes(q) ||
          a.title.toLowerCase().includes(q) ||
          a.message.toLowerCase().includes(q) ||
          (a.phone || '').toLowerCase().includes(q)
        );
      }
      return true;
    });
  }, [allAlerts, readMap, readFilter, categoryFilter, searchQuery]);

  const totalPages = Math.max(1, Math.ceil(filteredAlerts.length / PAGE_SIZE));
  const paginatedAlerts = useMemo(() => {
    const start = (currentPage - 1) * PAGE_SIZE;
    return filteredAlerts.slice(start, start + PAGE_SIZE);
  }, [filteredAlerts, currentPage]);

  const handleMarkOneRead = (id: string) => {
    setReadMap(markNotificationRead(id));
  };

  const handleMarkFilteredRead = () => {
    const unreadIds = filteredAlerts.filter((a) => !readMap[a.id]).map((a) => a.id);
    if (unreadIds.length === 0) return;
    setReadMap(markAllNotificationsRead(unreadIds));
  };

  const showAmountCol = categoryFilter !== 'VEHICLE';

  const handlePrintFiltered = () => {
    const categoryLabel =
      categoryFilter === 'DELIVERY'
        ? 'Delivery / Refill Reminders'
        : categoryFilter === 'CREDIT'
        ? 'Credit Overdue / Due Reminders'
        : categoryFilter === 'VEHICLE'
        ? 'Vehicle Renewals & Expiry'
        : 'All Notifications & Alerts';

    const readLabel = readFilter === 'UNREAD' ? 'Unread Only' : readFilter === 'READ' ? 'Read Only' : 'All (Read & Unread)';
    const nowStr = new Date().toLocaleString('en-IN');

    const escapeHtml = (s: string) =>
      String(s || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');

    const rowsHtml = filteredAlerts
      .map((a, idx) => {
        const cat = a.category === 'delivery' ? 'Refill' : a.category === 'credit' ? 'Credit' : 'Vehicle';
        const amt = a.amount != null ? `₹${Number(a.amount).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : '—';
        const dueFmt = a.dueDate ? a.dueDate.split('-').reverse().join('/') : '—';
        const status = readMap[a.id] ? 'Read' : 'Unread';
        return `
          <tr>
            <td style="text-align:center;">${idx + 1}</td>
            <td><strong>${escapeHtml(a.customerName)}</strong>${a.phone ? `<br/><span style="color:#64748b;font-size:11px;">${escapeHtml(a.phone)}</span>` : ''}</td>
            <td style="text-align:center;">${cat}</td>
            <td><strong>${escapeHtml(a.title)}</strong></td>
            <td style="text-align:center;">${dueFmt}</td>
            ${showAmountCol ? `<td style="text-align:right;">${amt}</td>` : ''}
            <td style="text-align:center;">${status}</td>
          </tr>
        `;
      })
      .join('');

    const html = `
      <!doctype html>
      <html>
        <head>
          <meta charset="utf-8" />
          <title>${escapeHtml(categoryLabel)}</title>
          <style>
            body { font-family: Arial, sans-serif; color: #0f172a; margin: 24px; }
            h1 { color: #800020; font-size: 20px; margin: 0 0 4px 0; }
            .meta { color: #475569; font-size: 12px; margin-bottom: 16px; }
            table { width: 100%; border-collapse: collapse; font-size: 12px; }
            th { background: #800020; color: #fff; padding: 8px 6px; text-align: left; font-size: 11px; text-transform: uppercase; }
            td { border: 1px solid #cbd5e1; padding: 7px 6px; vertical-align: top; }
            tr:nth-child(even) td { background: #f8fafc; }
            @media print { body { margin: 12px; } }
          </style>
        </head>
        <body>
          <h1>${escapeHtml(categoryLabel)}</h1>
          <div class="meta">
            Filter: <strong>${escapeHtml(readLabel)}</strong>
            ${searchQuery.trim() ? ` &bull; Search: <strong>${escapeHtml(searchQuery.trim())}</strong>` : ''}
            &bull; Total: <strong>${filteredAlerts.length}</strong>
            &bull; Printed: ${escapeHtml(nowStr)}
          </div>
          <table>
            <thead>
              <tr>
                <th style="width:36px;text-align:center;">#</th>
                <th style="width:180px;">Customer / Vehicle</th>
                <th style="width:70px;text-align:center;">Section</th>
                <th>Alert Details</th>
                <th style="width:90px;text-align:center;">Due Date</th>
                ${showAmountCol ? '<th style="width:100px;text-align:right;">Pending (₹)</th>' : ''}
                <th style="width:65px;text-align:center;">Status</th>
              </tr>
            </thead>
            <tbody>
              ${rowsHtml || '<tr><td colspan="7" style="text-align:center;padding:24px;color:#64748b;">No matching notifications.</td></tr>'}
            </tbody>
          </table>
          <script>window.onload = function() { window.print(); };</script>
        </body>
      </html>
    `;

    const win = window.open('', '_blank');
    if (win) {
      win.document.open();
      win.document.write(html);
      win.document.close();
    }
  };

  return (
    <Stack gap="lg" style={{ width: '100%' }}>
      {/* Header */}
      <Group justify="space-between" align="flex-start" wrap="wrap" gap="md">
        <div>
          <Button
            variant="subtle"
            color="gray"
            size="xs"
            leftSection={<IconArrowLeft size={16} />}
            onClick={() => navigate('/')}
            mb={6}
            styles={{ root: { paddingLeft: 0, paddingRight: 8 } }}
          >
            Back to Dashboard
          </Button>
          <Group gap={10} align="center">
            <IconBell size={24} color="#800020" />
            <Title order={2} style={{ color: '#800020', fontWeight: 700, letterSpacing: '-0.02em' }}>
              Notifications Center
            </Title>
          </Group>
          <Text size="sm" c="dimmed">
            Live database alerts for delivery refill cycles, credit due dates, and vehicle compliance expiries.
          </Text>
        </div>

        <Group gap="xs" align="center" wrap="wrap">
          <Tooltip label="Refresh alerts from database" withArrow position="top">
            <ActionIcon
              variant="default"
              size="lg"
              radius="md"
              loading={isFetching}
              onClick={() => refetch()}
              style={{ borderColor: '#cbd5e1' }}
            >
              <IconRefresh size={18} color="#475569" />
            </ActionIcon>
          </Tooltip>

          <Button
            variant="light"
            color="burgundy"
            radius="md"
            size="sm"
            fw={600}
            leftSection={<IconCheck size={16} />}
            disabled={!filteredAlerts.some((a) => !readMap[a.id])}
            onClick={handleMarkFilteredRead}
          >
            Mark Filtered Read
          </Button>

          <Button
            color="burgundy"
            radius="md"
            size="sm"
            fw={600}
            leftSection={<IconPrinter size={16} />}
            disabled={filteredAlerts.length === 0}
            onClick={handlePrintFiltered}
            style={{ backgroundColor: '#800020' }}
          >
            Print Selected ({filteredAlerts.length})
          </Button>
        </Group>
      </Group>

      {/* Summary KPI Cards */}
      <SimpleGrid cols={{ base: 2, sm: 4 }} spacing="md">
        <Paper
          p="md"
          radius="md"
          withBorder
          onClick={() => setCategoryFilter('ALL')}
          style={{
            cursor: 'pointer',
            backgroundColor: categoryFilter === 'ALL' ? '#fdf2f4' : '#ffffff',
            borderColor: categoryFilter === 'ALL' ? '#800020' : '#e2e8f0',
          }}
        >
          <Group justify="space-between" mb={4}>
            <Text size="xs" fw={700} c="#64748b" tt="uppercase">All Alerts</Text>
            <IconBell size={18} color="#800020" />
          </Group>
          <Text fw={800} size="24px" c="#0f172a">{counts.all}</Text>
          <Text size="xs" c="dimmed">{counts.totalUnread} unread total</Text>
        </Paper>

        <Paper
          p="md"
          radius="md"
          withBorder
          onClick={() => setCategoryFilter('DELIVERY')}
          style={{
            cursor: 'pointer',
            backgroundColor: categoryFilter === 'DELIVERY' ? '#fdf2f4' : '#ffffff',
            borderColor: categoryFilter === 'DELIVERY' ? '#800020' : '#e2e8f0',
          }}
        >
          <Group justify="space-between" mb={4}>
            <Text size="xs" fw={700} c="#64748b" tt="uppercase">Refill Overdue / Due</Text>
            <IconTruckDelivery size={18} color="#800020" />
          </Group>
          <Text fw={800} size="24px" c="#0f172a">{counts.delivery}</Text>
          <Text size="xs" c="dimmed">Delivery frequency</Text>
        </Paper>

        <Paper
          p="md"
          radius="md"
          withBorder
          onClick={() => setCategoryFilter('CREDIT')}
          style={{
            cursor: 'pointer',
            backgroundColor: categoryFilter === 'CREDIT' ? '#fdf2f4' : '#ffffff',
            borderColor: categoryFilter === 'CREDIT' ? '#800020' : '#e2e8f0',
          }}
        >
          <Group justify="space-between" mb={4}>
            <Text size="xs" fw={700} c="#64748b" tt="uppercase">Credit Due / Overdue</Text>
            <IconCoins size={18} color="#800020" />
          </Group>
          <Text fw={800} size="24px" c="#0f172a">{counts.credit}</Text>
          <Text size="xs" c="dimmed">Unpaid credit terms</Text>
        </Paper>

        <Paper
          p="md"
          radius="md"
          withBorder
          onClick={() => setCategoryFilter('VEHICLE')}
          style={{
            cursor: 'pointer',
            backgroundColor: categoryFilter === 'VEHICLE' ? '#fdf2f4' : '#ffffff',
            borderColor: categoryFilter === 'VEHICLE' ? '#800020' : '#e2e8f0',
          }}
        >
          <Group justify="space-between" mb={4}>
            <Text size="xs" fw={700} c="#64748b" tt="uppercase">Vehicle Renewals</Text>
            <IconTruck size={18} color="#800020" />
          </Group>
          <Text fw={800} size="24px" c="#0f172a">{counts.vehicle}</Text>
          <Text size="xs" c="dimmed">RC / Ins / Fit / PUC</Text>
        </Paper>
      </SimpleGrid>

      {/* Filter Toolbar & Table */}
      <Paper radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0', overflow: 'hidden' }}>
        <Group justify="space-between" align="center" p="md" style={{ borderBottom: '1px solid #f1f5f9' }} wrap="wrap" gap="sm">
          <Group gap="sm" wrap="wrap">
            <TextInput
              placeholder="Search customer, vehicle, phone..."
              size="sm"
              radius="md"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.currentTarget.value)}
              leftSection={<IconSearch size={15} color="#64748b" />}
              rightSection={searchQuery ? <CloseButton size="xs" onClick={() => setSearchQuery('')} /> : null}
              style={{ minWidth: 250, maxWidth: 320 }}
            />

            <SegmentedControl
              value={categoryFilter}
              onChange={(v: any) => setCategoryFilter(v)}
              color="burgundy"
              radius="xl"
              size="xs"
              data={[
                { label: `All (${counts.all})`, value: 'ALL' },
                { label: `Refill (${counts.delivery})`, value: 'DELIVERY' },
                { label: `Credit (${counts.credit})`, value: 'CREDIT' },
                { label: `Vehicles (${counts.vehicle})`, value: 'VEHICLE' },
              ]}
            />

            <SegmentedControl
              value={readFilter}
              onChange={(v: any) => setReadFilter(v)}
              color="gray"
              radius="xl"
              size="xs"
              data={[
                { label: 'All', value: 'ALL' },
                { label: `Unread (${counts.totalUnread})`, value: 'UNREAD' },
                { label: `Read (${counts.totalRead})`, value: 'READ' },
              ]}
            />
          </Group>

          <Badge variant="light" color="burgundy" size="md" radius="sm" fw={700}>
            {filteredAlerts.length} Showing
          </Badge>
        </Group>

        {isLoading ? (
          <Center py={60}>
            <Loader color="burgundy" size="md" />
          </Center>
        ) : filteredAlerts.length === 0 ? (
          <Center py={60}>
            <Stack align="center" gap={6}>
              <IconCheck size={36} color="#16a34a" stroke={2} />
              <Text size="sm" c="#0f172a" fw={700}>No matching notifications</Text>
              <Text size="xs" c="dimmed">Try changing the section, read filter, or search text.</Text>
            </Stack>
          </Center>
        ) : (
          <Table.ScrollContainer minWidth={880}>
            <Table verticalSpacing="sm" horizontalSpacing="md" highlightOnHover>
              <Table.Thead style={{ backgroundColor: '#fdf2f4', borderBottom: '1px solid #fce7ec' }}>
                <Table.Tr>
                  <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11, textTransform: 'uppercase' }}>Customer / Vehicle</Table.Th>
                  <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11, textTransform: 'uppercase', textAlign: 'center', width: 110 }}>Section</Table.Th>
                  <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11, textTransform: 'uppercase' }}>Alert Details</Table.Th>
                  <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11, textTransform: 'uppercase', textAlign: 'center', width: 120 }}>Due Date</Table.Th>
                  {showAmountCol && (
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11, textTransform: 'uppercase', textAlign: 'right', width: 130 }}>Pending (₹)</Table.Th>
                  )}
                  <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11, textTransform: 'uppercase', textAlign: 'center', width: 165 }}>Actions</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {paginatedAlerts.map((alert) => {
                  const isRead = !!readMap[alert.id];
                  const isOverdue = alert.daysOffset < 0;
                  const isToday = alert.daysOffset === 0;
                  const badgeBg = isOverdue ? '#fdf2f4' : isToday ? '#fff7ed' : '#fffbeb';
                  const badgeColor = isOverdue ? '#800020' : isToday ? '#9a3412' : '#92400e';
                  const dueFmt = alert.dueDate ? alert.dueDate.split('-').reverse().join('/') : '—';
                  const targetRoute = alert.category === 'vehicle' ? '/vehicles' : '/receivables';

                  return (
                    <Table.Tr key={alert.id} style={{ opacity: isRead ? 0.65 : 1 }}>
                      <Table.Td>
                        <Stack gap={1}>
                          <Text size="sm" fw={700} c="#0f172a">{alert.customerName}</Text>
                          {alert.phone && <Text size="xs" c="dimmed">{alert.phone}</Text>}
                        </Stack>
                      </Table.Td>
                      <Table.Td style={{ textAlign: 'center' }}>
                        <Badge size="xs" variant="light" color={alert.category === 'vehicle' ? 'gray' : 'burgundy'} fw={700}>
                          {alert.category === 'delivery' ? 'Refill' : alert.category === 'credit' ? 'Credit' : 'Vehicle'}
                        </Badge>
                      </Table.Td>
                      <Table.Td>
                        <Box>
                          <Badge
                            size="xs"
                            variant="light"
                            styles={{ root: { backgroundColor: badgeBg, color: badgeColor, fontWeight: 700, marginBottom: 3 } }}
                          >
                            {alert.title}
                          </Badge>
                          <Text size="xs" c="#334155">{alert.message}</Text>
                        </Box>
                      </Table.Td>
                      <Table.Td style={{ textAlign: 'center', fontSize: 13, fontWeight: 600, color: '#475569' }}>
                        {dueFmt}
                      </Table.Td>
                      {showAmountCol && (
                        <Table.Td style={{ textAlign: 'right', fontWeight: 800, color: alert.amount ? '#800020' : '#94a3b8', fontVariantNumeric: 'tabular-nums' }}>
                          {alert.amount != null
                            ? `₹${Number(alert.amount).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
                            : '—'}
                        </Table.Td>
                      )}
                      <Table.Td style={{ textAlign: 'center' }}>
                        <Group gap={6} justify="center" wrap="nowrap">
                          {!isRead ? (
                            <Button
                              size="compact-xs"
                              variant="light"
                              color="burgundy"
                              leftSection={<IconCheck size={12} />}
                              onClick={() => handleMarkOneRead(alert.id)}
                            >
                              Mark Read
                            </Button>
                          ) : (
                            <Badge size="xs" variant="outline" color="gray">Read</Badge>
                          )}
                          <Tooltip label={`Open ${alert.category === 'vehicle' ? 'Vehicles' : 'Receivables'}`} withArrow position="top">
                            <ActionIcon size="sm" variant="subtle" color="gray" onClick={() => navigate(targetRoute)}>
                              <IconExternalLink size={15} />
                            </ActionIcon>
                          </Tooltip>
                        </Group>
                      </Table.Td>
                    </Table.Tr>
                  );
                })}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        )}
        {!isLoading && filteredAlerts.length > 0 && (
          <Group
            justify="space-between"
            align="center"
            px="md"
            py="sm"
            style={{ borderTop: '1px solid #f1f5f9', backgroundColor: '#fafafa' }}
          >
            <Text size="xs" c="dimmed">
              Showing {(currentPage - 1) * PAGE_SIZE + 1}–{Math.min(currentPage * PAGE_SIZE, filteredAlerts.length)} of {filteredAlerts.length} notifications
            </Text>
            <Pagination
              total={totalPages}
              value={currentPage}
              onChange={setCurrentPage}
              color="burgundy"
              size="sm"
              radius="md"
            />
          </Group>
        )}
      </Paper>
    </Stack>
  );
};

export default NotificationsPage;
