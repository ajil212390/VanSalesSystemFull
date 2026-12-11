import React, { useState, useMemo, useEffect } from 'react';
import {
  Title,
  Paper,
  Button,
  Group,
  Stack,
  Table,
  Loader,
  Center,
  Text,
  TextInput,
  Select,
  Badge,
  SimpleGrid,
  Box,
  Divider,
  CloseButton,
  Modal,
  ThemeIcon,
} from '@mantine/core';
import {
  IconSearch,
  IconPrinter,
  IconRefresh,
  IconScale,
  IconArrowLeft,
  IconCalendar,
  IconBook2,
  IconFileText,
  IconCash,
  IconReceipt2,
  IconUser,
  IconTruck,
  IconPackage,
  IconReceipt,
} from '@tabler/icons-react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { notifications } from '@mantine/notifications';
import { apiClient } from '../api/client';
import { DateInputDDMMYY, formatDateDDMMYY } from '../components/DateInputDDMMYY';

interface LedgerItem {
  LedgerId: number;
  LedgerName: string;
  Group?: number | { GroupId?: number; GroupName?: string; Nature?: string };
  group_name?: string;
  group_nature?: string;
  Route?: number | null;
  RouteId?: number | null;
  RouteName?: string;
  route_name?: string;
  CustomerCode?: string;
  OpeningBalance: number;
  OpeningBalanceType: 'DR' | 'CR';
  DebitBalance: number;
  CreditBalance: number;
  CurrentBalance: number;
  GSTIN?: string;
  PhoneNumber?: string;
  MobileNumber?: string;
  AddressLine1?: string;
  City?: string;
}

interface StatementEntry {
  date: string;
  ref: string;
  vch_no?: string;
  voucher_type: string;
  particulars: string;
  item_name?: string;
  full_qty?: number | string | null;
  empty_qty?: number | string | null;
  is_cylinder?: boolean;
  debit: number;
  credit: number;
  runningBalance?: number;
  sales_id?: number | null;
  payment_id?: number | null;
}

export const LedgerAnalysisPage: React.FC = () => {
  const navigate = useNavigate();
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedLedgerId, setSelectedLedgerId] = useState<number | null>(null);

  // Main Page Filters & Sorting (matching Accounts Page)
  const [selectedGroupFilter, setSelectedGroupFilter] = useState<string | null>(null);
  const [selectedRouteFilter, setSelectedRouteFilter] = useState<string | null>(null);
  const [sortBy, setSortBy] = useState<string>('name_asc');
  const [visibleCount, setVisibleCount] = useState<number>(100);

  // Reset visible limit to 100 whenever filters or search query change
  useEffect(() => {
    setVisibleCount(100);
  }, [searchQuery, selectedGroupFilter, selectedRouteFilter, sortBy]);

  // Statement Filters
  const [datePreset, setDatePreset] = useState<string>('ALL');
  const [customFromDate, setCustomFromDate] = useState<string>('');
  const [customToDate, setCustomToDate] = useState<string>('');
  const [paymentModeFilter, setPaymentModeFilter] = useState<string>('ALL');
  const [stmtSearch, setStmtSearch] = useState<string>('');

  // PDF Generation States
  const [isGeneratingReportPdf, setIsGeneratingReportPdf] = useState(false);
  const [isGeneratingStatementPdf, setIsGeneratingStatementPdf] = useState(false);

  // Invoice & Receipt Detail Popup States
  const [viewingSale, setViewingSale] = useState<any | null>(null);
  const [viewingReceipt, setViewingReceipt] = useState<any | null>(null);
  const [isLoadingVoucherDetail, setIsLoadingVoucherDetail] = useState(false);

  const handleOpenVoucherDetail = async (tx: StatementEntry) => {
    const vType = (tx.voucher_type || '').toUpperCase();
    const vNo = (tx.vch_no || tx.ref || '').trim();
    if (!vNo || vNo === 'OP-BAL') return;

    const isSaleEntry = vType === 'SALES' || vType === 'SALE' || (!vType.includes('RECEIPT') && !!tx.sales_id && !tx.payment_id);
    const isReceiptEntry = vType === 'RECEIPT' || vNo.startsWith('REC-') || vNo.startsWith('TREC-');

    if (!isSaleEntry && !isReceiptEntry) return;

    try {
      setIsLoadingVoucherDetail(true);

      if (isReceiptEntry) {
        let pmtData: any = null;
        if (tx.payment_id) {
          const res = await apiClient.get(`/payments/${tx.payment_id}/`);
          pmtData = res.data;
        } else {
          const listRes = await apiClient.get('/payments/');
          const list = Array.isArray(listRes.data) ? listRes.data : (listRes.data?.results || []);
          pmtData = list.find(
            (p: any) =>
              String(p.PaymentNo || '').toUpperCase() === vNo.toUpperCase() ||
              String(p.ReferenceNumber || '').toUpperCase() === vNo.toUpperCase() ||
              String(p.voucher_no || '').toUpperCase() === vNo.toUpperCase()
          );
        }

        if (pmtData) {
          setViewingReceipt(pmtData);
          return;
        }

        // Fallback: spot-paid sale receipt without a separate Payment row
        if (tx.sales_id) {
          const sRes = await apiClient.get(`/sales/${tx.sales_id}/`);
          const s = sRes.data;
          setViewingReceipt({
            PaymentNo: vNo,
            voucher_no: vNo,
            party_name: s.customer_name || 'Walk-in Customer',
            PartyLedgerId: s.CustomerLedger,
            payment_date: s.SalesDate,
            primary_mode: s.PaymentMethod || 'Cash',
            Status: s.IsApproved ? 'APPROVED' : 'PENDING',
            Amount: tx.credit || s.PaidAmount || 0,
            Narration: s.Notes || `Payment received against ${s.InvoiceNo || s.SalesNo}`,
            against_bills: [s.InvoiceNo || s.SalesNo].filter(Boolean),
            lines: [
              {
                PaymentMode: s.PaymentMethod || 'Cash',
                ledger_name: tx.particulars?.replace(/^By\s+/i, '') || s.PaymentMethod || 'Cash',
                Amount: tx.credit || s.PaidAmount || 0,
                Narration: `Against ${s.InvoiceNo || s.SalesNo}`,
              },
            ],
            _linkedSaleId: s.SalesId,
          });
          return;
        }
      }

      if (isSaleEntry) {
        let saleData: any = null;
        if (tx.sales_id) {
          const res = await apiClient.get(`/sales/${tx.sales_id}/`);
          saleData = res.data;
        } else {
          const listRes = await apiClient.get('/sales/', { params: { search: vNo } });
          const list = Array.isArray(listRes.data) ? listRes.data : (listRes.data?.results || []);
          saleData = list.find(
            (s: any) =>
              String(s.InvoiceNo || '').toUpperCase() === vNo.toUpperCase() ||
              String(s.SalesNo || '').toUpperCase() === vNo.toUpperCase()
          );
        }

        if (saleData) {
          setViewingSale(saleData);
          return;
        }
      }

      notifications.show({
        title: 'Details Not Found',
        message: `Could not locate full details for ${vNo}.`,
        color: 'orange',
      });
    } catch (err: any) {
      notifications.show({
        title: 'Error Loading Details',
        message: err?.response?.data?.detail || err.message || `Failed to load details for ${vNo}.`,
        color: 'red',
      });
    } finally {
      setIsLoadingVoucherDetail(false);
    }
  };

  // 1. Fetch All Ledgers
  const { data: ledgers = [], isLoading, refetch } = useQuery<LedgerItem[]>({
    queryKey: ['ledgers'],
    queryFn: async () => {
      const res = await apiClient.get('/ledgers/');
      return Array.isArray(res.data) ? res.data : res.data.results || [];
    },
  });

  // 2. Fetch Account Groups
  const { data: groups = [] } = useQuery<{ GroupId: number; GroupName: string; Nature: string }[]>({
    queryKey: ['groups'],
    queryFn: async () => {
      const res = await apiClient.get('/groups/');
      return Array.isArray(res.data) ? res.data : (res.data.results || []);
    },
  });

  // 3. Fetch Routes
  const { data: routes = [] } = useQuery<{ RouteId: number; RouteName: string }[]>({
    queryKey: ['routes'],
    queryFn: async () => {
      const res = await apiClient.get('/routes/');
      return Array.isArray(res.data) ? res.data : (res.data.results || []);
    },
  });

  // 4. Fetch Statement for Selected Ledger
  const { data: statementData, isLoading: isLoadingStatement, isError: isErrorStatement, refetch: refetchStatement } = useQuery<{
    ledger: any;
    entries: StatementEntry[];
  }>({
    queryKey: ['ledger-statement', selectedLedgerId],
    queryFn: async () => {
      if (!selectedLedgerId) return null;
      const res = await apiClient.get(`/ledgers/${selectedLedgerId}/statement/`);
      return res.data;
    },
    enabled: Boolean(selectedLedgerId),
  });

  // Options for Dropdowns
  const groupOptions = useMemo(() => {
    return groups.map((g) => ({
      value: String(g.GroupId),
      label: `${g.GroupName} (${g.Nature})`,
    }));
  }, [groups]);

  const routeOptions = useMemo(() => {
    return routes.map((r: any) => ({
      value: String(r.RouteId),
      label: r.RouteName,
    }));
  }, [routes]);

  const selectedGroupName = useMemo(() => {
    if (!selectedGroupFilter) return '';
    const g = groups.find((grp) => String(grp.GroupId) === selectedGroupFilter);
    return g ? g.GroupName : '';
  }, [selectedGroupFilter, groups]);

  const selectedRouteName = useMemo(() => {
    if (!selectedRouteFilter) return '';
    const r = routes.find((rt: any) => String(rt.RouteId) === selectedRouteFilter);
    return r ? r.RouteName : '';
  }, [selectedRouteFilter, routes]);

  // Filtered and Sorted Ledgers List (matching Accounts Page capabilities)
  const filteredLedgers = useMemo(() => {
    const q = searchQuery.toLowerCase().trim();
    let list = ledgers.filter((l: any) => {
      const gName = (l.group_name || (typeof l.Group === 'object' ? (l.Group as any)?.GroupName : '') || '').toLowerCase();
      const rName = (l.route_name || l.RouteName || '').toLowerCase();
      const cCode = (l.CustomerCode || '').toLowerCase();

      const matchesSearch =
        !q ||
        l.LedgerName.toLowerCase().includes(q) ||
        gName.includes(q) ||
        rName.includes(q) ||
        cCode.includes(q) ||
        (l.GSTIN || '').toLowerCase().includes(q) ||
        (l.PhoneNumber || l.MobileNumber || '').includes(q);

      const matchesGroup = selectedGroupFilter
        ? String(typeof l.Group === 'object' ? l.Group?.GroupId : l.Group) === selectedGroupFilter
        : true;

      const matchesRoute = selectedRouteFilter
        ? (String(l.Route) === selectedRouteFilter || String(l.RouteId) === selectedRouteFilter)
        : true;

      return matchesSearch && matchesGroup && matchesRoute;
    });

    // Apply Sorting
    list = [...list].sort((a: any, b: any) => {
      if (sortBy === 'name_asc') {
        return a.LedgerName.localeCompare(b.LedgerName);
      }
      if (sortBy === 'name_desc') {
        return b.LedgerName.localeCompare(a.LedgerName);
      }
      if (sortBy === 'balance_desc') {
        return Number(b.CurrentBalance || 0) - Number(a.CurrentBalance || 0);
      }
      if (sortBy === 'balance_asc') {
        return Number(a.CurrentBalance || 0) - Number(b.CurrentBalance || 0);
      }
      if (sortBy === 'route_asc') {
        const rA = a.route_name || a.RouteName || '';
        const rB = b.route_name || b.RouteName || '';
        return rA.localeCompare(rB) || a.LedgerName.localeCompare(b.LedgerName);
      }
      return 0;
    });

    return list;
  }, [ledgers, searchQuery, selectedGroupFilter, selectedRouteFilter, sortBy]);

  // Sliced list for smooth progressive loading (100 accounts at a time)
  const visibleLedgers = useMemo(() => {
    return filteredLedgers.slice(0, visibleCount);
  }, [filteredLedgers, visibleCount]);

  // Overall Financial Totals matching Accounts Page Strip
  const financialTotals = useMemo(() => {
    let totalOpening = 0;
    let netOpening = 0;
    let totalDebit = 0;
    let totalCredit = 0;
    let totalCurrent = 0;

    filteredLedgers.forEach((l) => {
      const op = Number(l.OpeningBalance || 0);
      totalOpening += Math.abs(op);
      netOpening += l.OpeningBalanceType === 'CR' ? -Math.abs(op) : Math.abs(op);
      totalDebit += Number(l.DebitBalance || 0);
      totalCredit += Number(l.CreditBalance || 0);
      totalCurrent += Number(l.CurrentBalance || 0);
    });

    return {
      totalOpening,
      netOpening,
      totalDebit,
      totalCredit,
      totalCurrent,
    };
  }, [filteredLedgers]);

  // Compute Statement Running Balances and Filters
  const statementCalculations = useMemo(() => {
    if (!statementData || !statementData.ledger) {
      return { entries: [], effectiveOpening: 0, totDebit: 0, totCredit: 0, totFullQty: 0, totEmptyQty: 0, closingBal: 0 };
    }

    const l = statementData.ledger;
    const rawEntries = statementData.entries || [];
    const isDrNormal = (l.group_nature || '').toLowerCase() === 'asset' || (l.group_nature || '').toLowerCase() === 'expense';

    const opBal = Number(l.OpeningBalance || 0);
    const opType = (l.OpeningBalanceType || 'DR').toUpperCase();
    const initDr = opType === 'DR' ? opBal : 0;
    const initCr = opType === 'CR' ? opBal : 0;

    // Date Bounds
    const today = new Date();
    const todayStr = today.toISOString().split('T')[0];
    let fromDate: string | null = null;
    let toDate: string | null = null;

    if (datePreset === 'TODAY') {
      fromDate = todayStr;
      toDate = todayStr;
    } else if (datePreset === 'YESTERDAY') {
      const y = new Date();
      y.setDate(y.getDate() - 1);
      const yStr = y.toISOString().split('T')[0];
      fromDate = yStr;
      toDate = yStr;
    } else if (datePreset === 'THIS_WEEK') {
      const d = new Date();
      const day = d.getDay();
      const diff = d.getDate() - day + (day === 0 ? -6 : 1);
      const mon = new Date(d.setDate(diff)).toISOString().split('T')[0];
      fromDate = mon;
      toDate = todayStr;
    } else if (datePreset === 'THIS_MONTH') {
      fromDate = new Date(today.getFullYear(), today.getMonth(), 1).toISOString().split('T')[0];
      toDate = todayStr;
    } else if (datePreset === 'CUSTOM') {
      fromDate = customFromDate || null;
      toDate = customToDate || null;
    }

    let priorDr = initDr;
    let priorCr = initCr;
    const periodEntries: StatementEntry[] = [];

    rawEntries.forEach((tx) => {
      const txDate = tx.date;
      if (fromDate && txDate && txDate < fromDate) {
        priorDr += Number(tx.debit || 0);
        priorCr += Number(tx.credit || 0);
      } else if (toDate && txDate && txDate > toDate) {
        // Excluded
      } else {
        periodEntries.push(tx);
      }
    });

    // Opening Balance for period
    const effectiveOpening = isDrNormal ? (priorDr - priorCr) : (priorCr - priorDr);
    const finalEntries: StatementEntry[] = [];

    if (paymentModeFilter === 'ALL' && (fromDate || opBal > 0 || effectiveOpening !== 0)) {
      finalEntries.push({
        date: fromDate || '—',
        ref: 'OP-BAL',
        voucher_type: 'OPENING',
        particulars: 'Opening Balance (b/f)',
        debit: effectiveOpening > 0 && isDrNormal ? Math.abs(effectiveOpening) : (!isDrNormal && effectiveOpening < 0 ? Math.abs(effectiveOpening) : 0),
        credit: effectiveOpening > 0 && !isDrNormal ? Math.abs(effectiveOpening) : (isDrNormal && effectiveOpening < 0 ? Math.abs(effectiveOpening) : 0),
      });
    }

    // Filter by Payment Mode and Text search
    const q = stmtSearch.toLowerCase().trim();
    periodEntries.forEach((tx) => {
      // Payment Mode Filter
      if (paymentModeFilter === 'CASH') {
        const pLower = (tx.particulars || '').toLowerCase();
        const vLower = (tx.voucher_type || '').toLowerCase();
        if (!pLower.includes('cash') && !vLower.includes('cash')) {
          return;
        }
      } else if (paymentModeFilter === 'BANK') {
        const pLower = (tx.particulars || '').toLowerCase();
        const isBank = (
          pLower.includes('bank') ||
          pLower.includes('sbi') ||
          pLower.includes('paytm') ||
          pLower.includes('upi') ||
          pLower.includes('online') ||
          pLower.includes('cheque')
        );
        if (!isBank) {
          return;
        }
      }

      if (
        !q ||
        tx.ref.toLowerCase().includes(q) ||
        tx.voucher_type.toLowerCase().includes(q) ||
        tx.particulars.toLowerCase().includes(q)
      ) {
        finalEntries.push(tx);
      }
    });

    // Compute running balance
    let runBal = 0;
    let sumDebit = 0;
    let sumCredit = 0;

    finalEntries.forEach((tx, idx) => {
      const d = Number(tx.debit || 0);
      const c = Number(tx.credit || 0);
      sumDebit += d;
      sumCredit += c;

      if (idx === 0 && tx.ref === 'OP-BAL') {
        runBal = effectiveOpening;
      } else {
        runBal += isDrNormal ? (d - c) : (c - d);
      }
      tx.runningBalance = runBal;
    });

    let totFullQty = 0;
    let totEmptyQty = 0;
    finalEntries.forEach((tx) => {
      if (tx.ref !== 'OP-BAL') {
        const isCyl = tx.is_cylinder !== undefined ? tx.is_cylinder : (
          tx.item_name ? (
            /04KG|12KG|17KG|19KG|CYLINDER|LPG|KG/i.test(tx.item_name) &&
            !/REGULAT|PIPE|STOVE|BURNER|HOSE|SERVICE|OTHER/i.test(tx.item_name)
          ) : false
        );
        if (isCyl) {
          if (tx.full_qty !== undefined && tx.full_qty !== null && tx.full_qty !== '' && tx.full_qty !== '—') {
            const f = Number(tx.full_qty);
            if (!isNaN(f)) totFullQty += f;
          }
          if (tx.empty_qty !== undefined && tx.empty_qty !== null && tx.empty_qty !== '' && tx.empty_qty !== '—') {
            const e = Number(tx.empty_qty);
            if (!isNaN(e)) totEmptyQty += e;
          }
        }
      }
    });

    return {
      entries: finalEntries,
      effectiveOpening,
      totDebit: sumDebit,
      totCredit: sumCredit,
      totFullQty,
      totEmptyQty,
      closingBal: runBal,
    };
  }, [statementData, datePreset, customFromDate, customToDate, paymentModeFilter, stmtSearch]);

  // Official PDF Generation for the main Chart of Accounts / Ledger Report
  const handlePrintLedgerReport = async () => {
    try {
      setIsGeneratingReportPdf(true);
      const payload = {
        group_filter: selectedGroupFilter || 'ALL',
        route_filter: selectedRouteFilter || 'ALL',
        group_name: selectedGroupName,
        route_name: selectedRouteName,
        sort_by: sortBy,
        summary_stats: {
          count: ledgers.length,
          filteredCount: filteredLedgers.length,
          totOpening: financialTotals.totalOpening,
          netOpening: financialTotals.netOpening,
          totDebit: financialTotals.totalDebit,
          totCredit: financialTotals.totalCredit,
          totCurrent: financialTotals.totalCurrent,
        },
        ledgers: filteredLedgers,
      };
      const res = await apiClient.post('/ledgers/ledger-report-pdf/', payload, {
        responseType: 'blob',
      });
      const blob = new Blob([res.data], { type: 'application/pdf' });
      const url = window.URL.createObjectURL(blob);
      window.open(url, '_blank');
      notifications.show({
        title: 'PDF Generated',
        message: `${selectedGroupName || selectedRouteName || 'Ledger'} Report opened in new tab.`,
        color: 'burgundy',
      });
    } catch (err: any) {
      notifications.show({
        title: 'Error Generating PDF',
        message: err?.response?.data?.detail || err.message || 'Failed to generate Ledger Report PDF.',
        color: 'red',
      });
    } finally {
      setIsGeneratingReportPdf(false);
    }
  };

  // Official PDF Generation for the selected Account Statement
  const handlePrintStatementPdf = async () => {
    if (!selectedLedgerId || !statementData?.ledger) return;
    try {
      setIsGeneratingStatementPdf(true);
      const payload = {
        from_date: datePreset === 'CUSTOM' ? customFromDate : undefined,
        to_date: datePreset === 'CUSTOM' ? customToDate : undefined,
        summary_stats: {
          effectiveOpening: statementCalculations.effectiveOpening,
          totDebit: statementCalculations.totDebit,
          totCredit: statementCalculations.totCredit,
          totFullQty: statementCalculations.totFullQty,
          totEmptyQty: statementCalculations.totEmptyQty,
          closingBal: statementCalculations.closingBal,
        },
        entries: statementCalculations.entries,
      };
      const res = await apiClient.post(`/ledgers/${selectedLedgerId}/statement-pdf/`, payload, {
        responseType: 'blob',
      });
      const blob = new Blob([res.data], { type: 'application/pdf' });
      const url = window.URL.createObjectURL(blob);
      window.open(url, '_blank');
      notifications.show({
        title: 'Statement Generated',
        message: `Account Statement for ${statementData.ledger.LedgerName} opened in new tab.`,
        color: 'burgundy',
      });
    } catch (err: any) {
      notifications.show({
        title: 'Error Generating Statement',
        message: err?.response?.data?.detail || err.message || 'Failed to generate Statement PDF.',
        color: 'red',
      });
    } finally {
      setIsGeneratingStatementPdf(false);
    }
  };

  // ── Render: Dedicated Statement View for a Selected Ledger ──
  if (selectedLedgerId) {
    const l = statementData?.ledger || ledgers.find((x) => x.LedgerId === selectedLedgerId);
    if (!l && isLoadingStatement) {
      return (
        <Stack gap="md" style={{ width: '100%' }}>
          <Center py={80}>
            <Loader color="burgundy" size="md" />
          </Center>
        </Stack>
      );
    }
    if (l) {
      const isDrNormal = (l.group_nature || '').toLowerCase() === 'asset' || (l.group_nature || '').toLowerCase() === 'expense';
      const closingSuffix = statementCalculations.closingBal >= 0 ? (isDrNormal ? 'Dr' : 'Cr') : (isDrNormal ? 'Cr' : 'Dr');

      return (
      <Stack gap="md" style={{ width: '100%' }}>
        {/* Navigation & Header */}
        <Box pt={4} pb={2}>
          <Group justify="space-between" align="center" wrap="wrap" gap="sm">
            <div>
              <Group gap="xs" align="center" mb={6}>
                <Button
                  variant="subtle"
                  color="gray"
                  size="xs"
                  leftSection={<IconArrowLeft size={16} />}
                  onClick={() => setSelectedLedgerId(null)}
                  styles={{ root: { paddingLeft: 4, paddingRight: 8, color: '#475569' } }}
                >
                  Back to All Accounts
                </Button>
                <Divider orientation="vertical" style={{ height: 16 }} />
                <Badge variant="light" color="gray" size="xs">
                  {l.group_name || 'General Ledger'}
                </Badge>
              </Group>

              <Group gap={10} align="center">
                <IconScale size={24} color="#800020" />
                <Title order={2} style={{ color: '#800020', fontWeight: 700, fontSize: 22, letterSpacing: '-0.02em' }}>
                  {l.LedgerName} - Statement of Account
                </Title>
              </Group>
              <Text size="xs" c="dimmed" mt={3}>
                Audit-compliant double-entry ledger &bull; Opening balance, journal vouchers, debits, credits, and running balance.
              </Text>
            </div>

            <Group gap="xs">
              <Button
                variant="default"
                size="xs"
                radius="md"
                leftSection={<IconRefresh size={14} />}
                onClick={() => refetchStatement()}
              >
                Refresh
              </Button>
              <Button
                variant="outline"
                color="burgundy"
                size="xs"
                radius="md"
                loading={isGeneratingStatementPdf}
                leftSection={<IconPrinter size={15} />}
                onClick={handlePrintStatementPdf}
                style={{ borderColor: '#800020', color: '#800020', fontWeight: 600 }}
              >
                Print Statement PDF
              </Button>
            </Group>
          </Group>
        </Box>

        {/* Account Details & Running Balance Strip */}
        <SimpleGrid cols={{ base: 1, sm: 2, md: 4 }} spacing="sm">
          <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
            <Text size="11px" fw={600} c="dimmed" tt="uppercase">ACCOUNT GROUP</Text>
            <Text size="md" fw={700} c="#0f172a" mt={3}>{l.group_name || 'General Ledger'}</Text>
            <Text size="xs" c="dimmed">{l.group_nature || 'Balance Sheet'}</Text>
          </Paper>

          <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
            <Text size="11px" fw={600} c="dimmed" tt="uppercase">OPENING BALANCE</Text>
            <Text size="md" fw={700} c="#0f172a" mt={3}>
              ₹{Math.abs(Number(l.OpeningBalance || 0)).toLocaleString('en-IN', { minimumFractionDigits: 2 })}
              <Text component="span" size="xs" fw={700} c="dimmed" ml={6}>
                {l.OpeningBalanceType || 'DR'}
              </Text>
            </Text>
            <Text size="xs" c="dimmed">Initial opening balance</Text>
          </Paper>

          <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
            <Text size="11px" fw={600} c="dimmed" tt="uppercase">PERIOD TURNOVER</Text>
            <Group gap="sm" mt={3}>
              <Text size="sm" fw={600} c="#0f172a">
                Dr: ₹{statementCalculations.totDebit.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
              </Text>
              <Text size="sm" fw={600} c="#0f172a">
                Cr: ₹{statementCalculations.totCredit.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
              </Text>
            </Group>
            <Text size="xs" c="dimmed">Selected period turnover</Text>
          </Paper>

          <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#800020', borderLeftWidth: 4 }}>
            <Text size="11px" fw={700} style={{ color: '#800020' }} tt="uppercase">CLOSING BALANCE</Text>
            <Text size="lg" fw={800} style={{ color: '#800020' }} mt={2}>
              ₹{Math.abs(statementCalculations.closingBal).toLocaleString('en-IN', { minimumFractionDigits: 2 })}
              <Badge
                size="sm"
                variant="light"
                color="burgundy"
                ml={8}
                style={{ fontWeight: 700 }}
              >
                {closingSuffix}
              </Badge>
            </Text>
            <Text size="xs" c="dimmed">Live net account balance</Text>
          </Paper>
        </SimpleGrid>

        {/* Filter Toolbar & Statement Table */}
        <Paper radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0', overflow: 'hidden' }}>
          <Group justify="space-between" align="center" p="sm" style={{ borderBottom: '1px solid #f1f5f9' }} wrap="wrap" gap="sm">
            <Group gap="xs" wrap="wrap">
              <Select
                size="xs"
                radius="md"
                leftSection={<IconCalendar size={14} color="#64748b" />}
                value={datePreset}
                onChange={(val) => setDatePreset(val || 'ALL')}
                data={[
                  { label: 'All Time', value: 'ALL' },
                  { label: 'Today', value: 'TODAY' },
                  { label: 'Yesterday', value: 'YESTERDAY' },
                  { label: 'This Week', value: 'THIS_WEEK' },
                  { label: 'This Month', value: 'THIS_MONTH' },
                  { label: 'Custom Date Range', value: 'CUSTOM' },
                ]}
                style={{ width: 170 }}
              />

              {datePreset === 'CUSTOM' && (
                <Group gap="xs">
                  <DateInputDDMMYY
                    placeholder="From Date"
                    value={customFromDate}
                    onChange={setCustomFromDate}
                    size="xs"
                    style={{ width: 125 }}
                  />
                  <DateInputDDMMYY
                    placeholder="To Date"
                    value={customToDate}
                    onChange={setCustomToDate}
                    size="xs"
                    style={{ width: 125 }}
                  />
                </Group>
              )}

              {/* Payment Mode Selector: All, Cash, Bank / UPI */}
              <Select
                size="xs"
                radius="md"
                leftSection={<IconCash size={14} color="#64748b" />}
                value={paymentModeFilter}
                onChange={(val) => setPaymentModeFilter(val || 'ALL')}
                data={[
                  { label: 'All Payment Modes', value: 'ALL' },
                  { label: 'Cash Only', value: 'CASH' },
                  { label: 'Bank / UPI', value: 'BANK' },
                ]}
                style={{ width: 165 }}
              />


            </Group>

            <TextInput
              placeholder="Filter voucher #, ref, particulars..."
              leftSection={<IconSearch size={14} color="#94a3b8" />}
              value={stmtSearch}
              onChange={(e) => setStmtSearch(e.currentTarget.value)}
              size="xs"
              radius="md"
              style={{ width: 230 }}
            />
          </Group>

          {isLoadingStatement ? (
            <Center py={60}>
              <Loader color="burgundy" size="md" />
            </Center>
          ) : isErrorStatement ? (
            <Center py={60}>
              <Stack align="center" gap="xs">
                <Text size="sm" c="red" fw={500}>Failed to load statement transactions.</Text>
                <Button size="xs" variant="outline" color="burgundy" onClick={() => refetchStatement()}>
                  Retry
                </Button>
              </Stack>
            </Center>
          ) : statementCalculations.entries.length === 0 ? (
            <Center py={60}>
              <Text size="sm" c="dimmed">No transactions recorded for this ledger in the selected period.</Text>
            </Center>
          ) : (
            <Table.ScrollContainer minWidth={1050}>
              <Table verticalSpacing="xs" horizontalSpacing="md" highlightOnHover>
                <Table.Thead style={{ backgroundColor: '#f8fafc', borderBottom: '1px solid #e2e8f0' }}>
                  <Table.Tr>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, width: 90 }}>DATE</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, minWidth: 140 }}>PARTICULARS</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, minWidth: 130 }}>ITEM NAME</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, width: 75, textAlign: 'center' }}>FULL QTY</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, width: 80, textAlign: 'center' }}>EMPTY QTY</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, width: 85 }}>VCH TYPE</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, width: 95 }}>VCH NO.</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, width: 105, textAlign: 'right' }}>DEBIT</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, width: 105, textAlign: 'right' }}>CREDIT</Table.Th>
                    <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 11.5, width: 120, textAlign: 'right' }}>BALANCE</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {statementCalculations.entries.map((tx, idx) => {
                    const isOp = tx.ref === 'OP-BAL';
                    const runVal = Number(tx.runningBalance || 0);
                    const runSuffix = runVal >= 0 ? (isDrNormal ? 'Dr' : 'Cr') : (isDrNormal ? 'Cr' : 'Dr');
                    const vTypeUp = (tx.voucher_type || '').toUpperCase();
                    const vNoDisp = tx.vch_no || tx.ref || '';
                    const isClickable =
                      !isOp &&
                      (vTypeUp === 'SALES' ||
                        vTypeUp === 'SALE' ||
                        vTypeUp === 'RECEIPT' ||
                        vNoDisp.startsWith('INV-') ||
                        vNoDisp.startsWith('REC-') ||
                        vNoDisp.startsWith('TREC-') ||
                        Boolean(tx.sales_id) ||
                        Boolean(tx.payment_id));

                    return (
                      <Table.Tr
                        key={`${tx.ref}-${idx}`}
                        style={{
                          backgroundColor: isOp ? '#f8fafc' : undefined,
                          cursor: isClickable ? 'pointer' : undefined,
                        }}
                        onClick={isClickable ? () => handleOpenVoucherDetail(tx) : undefined}
                      >
                        <Table.Td style={{ whiteSpace: 'nowrap', fontSize: 12, fontWeight: isOp ? 600 : 500, color: '#475569' }}>
                          {formatDateDDMMYY(tx.date)}
                        </Table.Td>
                        <Table.Td style={{ fontSize: 12, color: '#0f172a', fontWeight: isOp ? 600 : 500, whiteSpace: 'pre-line', lineHeight: 1.4 }}>
                          {tx.particulars}
                        </Table.Td>
                        <Table.Td style={{ fontSize: 12, color: '#334155', fontWeight: 500 }}>
                          {tx.item_name
                            ? tx.item_name
                                .replace(/LPG\s*/gi, '')
                                .replace(/\s*GAS\s*CYLINDER/gi, '')
                                .replace(/\s*CYLINDER/gi, '')
                                .trim()
                            : '—'}
                        </Table.Td>
                        <Table.Td style={{ textAlign: 'center', fontSize: 12, fontWeight: 600, color: tx.full_qty ? '#0f172a' : '#94a3b8' }}>
                          {tx.full_qty !== undefined && tx.full_qty !== null && tx.full_qty !== '' ? tx.full_qty : '—'}
                        </Table.Td>
                        <Table.Td style={{ textAlign: 'center', fontSize: 12, fontWeight: 600, color: tx.empty_qty ? '#0f172a' : '#94a3b8' }}>
                          {tx.empty_qty !== undefined && tx.empty_qty !== null && tx.empty_qty !== '' ? tx.empty_qty : '—'}
                        </Table.Td>
                        <Table.Td>
                          <Badge
                            size="xs"
                            variant="light"
                            color={
                              tx.voucher_type === 'SALES' || tx.voucher_type === 'SALE'
                                ? 'burgundy'
                                : tx.voucher_type === 'RECEIPT'
                                ? 'teal'
                                : tx.voucher_type === 'PURCHASE'
                                ? 'blue'
                                : tx.voucher_type === 'PAYMENT'
                                ? 'orange'
                                : 'gray'
                            }
                            radius="sm"
                          >
                            {tx.voucher_type || 'VOUCHER'}
                          </Badge>
                        </Table.Td>
                        <Table.Td style={{ fontWeight: 600, fontSize: 12, color: '#800020' }}>
                          {isClickable ? (
                            <Text
                              component="span"
                              size="xs"
                              fw={700}
                              c="#800020"
                              style={{ textDecoration: 'underline', textUnderlineOffset: 3, cursor: 'pointer' }}
                            >
                              {tx.vch_no || tx.ref}
                            </Text>
                          ) : (
                            tx.vch_no || tx.ref
                          )}
                        </Table.Td>
                        <Table.Td style={{ textAlign: 'right', fontWeight: 500, fontSize: 12, color: '#0f172a', fontVariantNumeric: 'tabular-nums' }}>
                          {tx.debit > 0 ? `₹${Number(tx.debit).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : '—'}
                        </Table.Td>
                        <Table.Td style={{ textAlign: 'right', fontWeight: 500, fontSize: 12, color: '#0f172a', fontVariantNumeric: 'tabular-nums' }}>
                          {tx.credit > 0 ? `₹${Number(tx.credit).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : '—'}
                        </Table.Td>
                        <Table.Td style={{ textAlign: 'right', fontWeight: 600, fontSize: 12, color: '#0f172a', fontVariantNumeric: 'tabular-nums' }}>
                          ₹{Math.abs(runVal).toLocaleString('en-IN', { minimumFractionDigits: 2 })} <Text component="span" size="11px" fw={600} c="dimmed">{runSuffix}</Text>
                        </Table.Td>
                      </Table.Tr>
                    );
                  })}
                </Table.Tbody>
                <Table.Tfoot style={{ backgroundColor: '#f8fafc', borderTop: '2px solid #e2e8f0' }}>
                  <Table.Tr>
                    <Table.Td colSpan={3} style={{ fontWeight: 700, fontSize: 12, color: '#0f172a' }}>
                      PERIOD TOTALS
                    </Table.Td>
                    <Table.Td style={{ textAlign: 'center', fontWeight: 700, fontSize: 12, color: '#0f172a' }}>
                      {statementCalculations.totFullQty > 0 ? statementCalculations.totFullQty : '—'}
                    </Table.Td>
                    <Table.Td style={{ textAlign: 'center', fontWeight: 700, fontSize: 12, color: '#0f172a' }}>
                      {statementCalculations.totEmptyQty > 0 ? statementCalculations.totEmptyQty : '—'}
                    </Table.Td>
                    <Table.Td colSpan={2} />
                    <Table.Td style={{ textAlign: 'right', fontWeight: 700, fontSize: 12.5, color: '#0f172a', fontVariantNumeric: 'tabular-nums' }}>
                      ₹{statementCalculations.totDebit.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
                    </Table.Td>
                    <Table.Td style={{ textAlign: 'right', fontWeight: 700, fontSize: 12.5, color: '#0f172a', fontVariantNumeric: 'tabular-nums' }}>
                      ₹{statementCalculations.totCredit.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
                    </Table.Td>
                    <Table.Td style={{ textAlign: 'right', fontWeight: 600, fontSize: 12, color: '#94a3b8' }}>
                      —
                    </Table.Td>
                  </Table.Tr>
                  <Table.Tr style={{ backgroundColor: '#f1f5f9', borderTop: '1px solid #e2e8f0' }}>
                    <Table.Td colSpan={9} style={{ fontWeight: 700, fontSize: 12, color: '#0f172a' }}>
                      CLOSING BALANCE
                    </Table.Td>
                    <Table.Td style={{ textAlign: 'right', fontWeight: 800, fontSize: 12.5, color: '#800020', fontVariantNumeric: 'tabular-nums' }}>
                      ₹{Math.abs(statementCalculations.closingBal).toLocaleString('en-IN', { minimumFractionDigits: 2 })} <Text component="span" size="11px" fw={700} c="dimmed">{closingSuffix}</Text>
                    </Table.Td>
                  </Table.Tr>
                </Table.Tfoot>
              </Table>
            </Table.ScrollContainer>
          )}
        </Paper>

        {/* Loading indicator while fetching Invoice / Receipt details */}
        <Modal
          opened={isLoadingVoucherDetail}
          onClose={() => {}}
          withCloseButton={false}
          centered
          size="xs"
          radius="md"
        >
          <Center py="md">
            <Group gap="sm">
              <Loader color="burgundy" size="sm" />
              <Text size="sm" fw={600} c="#475569">Loading details…</Text>
            </Group>
          </Center>
        </Modal>

        {/* ── Invoice Details Modal (matching Sales Screen) ── */}
        <Modal
          opened={!!viewingSale}
          onClose={() => setViewingSale(null)}
          title={
            <Group gap="sm" align="center">
              <ThemeIcon size={38} radius="md" variant="light" style={{ backgroundColor: '#fdf2f4', color: '#800020', border: '1px solid #fecdd3' }}>
                <IconReceipt2 size={20} />
              </ThemeIcon>
              <div>
                <Group gap={8} align="center">
                  <Text fw={800} style={{ color: '#800020', fontSize: 17, letterSpacing: '-0.3px' }}>
                    Invoice Details — {viewingSale?.InvoiceNo || viewingSale?.SalesNo}
                  </Text>
                  {viewingSale?.IsApproved ? (
                    <Badge
                      size="xs"
                      variant="outline"
                      styles={{
                        root: {
                          fontWeight: 700,
                          backgroundColor: '#fdf2f4',
                          color: '#800020',
                          border: '1px solid #f5c2cb',
                          borderRadius: 4,
                        },
                      }}
                    >
                      APPROVED
                    </Badge>
                  ) : (
                    <Badge
                      size="xs"
                      variant="outline"
                      styles={{
                        root: {
                          fontWeight: 700,
                          backgroundColor: '#fffbeb',
                          color: '#b45309',
                          border: '1px solid #fde68a',
                          borderRadius: 4,
                        },
                      }}
                    >
                      PENDING APPROVAL
                    </Badge>
                  )}
                </Group>
                <Text size="xs" c="dimmed">
                  Invoice ID: #{viewingSale?.SalesId} &bull; Delivery Ticket
                </Text>
              </div>
            </Group>
          }
          size={920}
          radius="lg"
          centered
          padding="xl"
        >
          {viewingSale && (
            <Stack gap="md">
              <SimpleGrid cols={{ base: 1, sm: 2, md: 4 }} spacing="sm">
                <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
                  <Group gap={8} mb={4}>
                    <ThemeIcon size={22} radius="sm" variant="subtle" color="gray">
                      <IconUser size={14} color="#64748b" />
                    </ThemeIcon>
                    <Text size="11px" c="dimmed" tt="uppercase" fw={700} style={{ letterSpacing: '0.5px' }}>
                      Customer
                    </Text>
                  </Group>
                  <Text size="sm" fw={800} c="#0f172a" style={{ lineHeight: 1.3 }}>
                    {viewingSale.customer_name || 'Walk-in Customer'}
                  </Text>
                  <Text size="11px" c="dimmed" mt={2}>
                    Ledger ID: #{viewingSale.CustomerLedger || 'Direct'}
                  </Text>
                </Paper>

                <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
                  <Group gap={8} mb={4}>
                    <ThemeIcon size={22} radius="sm" variant="subtle" color="gray">
                      <IconCalendar size={14} color="#64748b" />
                    </ThemeIcon>
                    <Text size="11px" c="dimmed" tt="uppercase" fw={700} style={{ letterSpacing: '0.5px' }}>
                      Sales Date
                    </Text>
                  </Group>
                  <Text size="sm" fw={800} c="#0f172a" style={{ lineHeight: 1.3 }}>
                    {formatDateDDMMYY(viewingSale.SalesDate)}
                  </Text>
                  <Text size="11px" c="dimmed" mt={2}>
                    {viewingSale.CreatedAt ? new Date(viewingSale.CreatedAt).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : 'Recorded Date'}
                  </Text>
                </Paper>

                <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
                  <Group gap={8} mb={4}>
                    <ThemeIcon size={22} radius="sm" variant="subtle" color="gray">
                      <IconTruck size={14} color="#64748b" />
                    </ThemeIcon>
                    <Text size="11px" c="dimmed" tt="uppercase" fw={700} style={{ letterSpacing: '0.5px' }}>
                      Route &amp; Vehicle
                    </Text>
                  </Group>
                  <Text size="sm" fw={800} c="#0f172a" style={{ lineHeight: 1.3 }}>
                    {viewingSale.route_name || viewingSale.RouteName || 'Main Route'}
                  </Text>
                  <Text size="11px" c="dimmed" mt={2}>
                    {viewingSale.vehicle_number || viewingSale.VehicleName || 'Van Stock'}
                    {(viewingSale.driver_name || viewingSale.DriverName) ? ` • ${viewingSale.driver_name || viewingSale.DriverName}` : ''}
                  </Text>
                </Paper>

                <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
                  <Group gap={8} mb={4}>
                    <ThemeIcon size={22} radius="sm" variant="subtle" color="gray">
                      <IconCash size={14} color="#64748b" />
                    </ThemeIcon>
                    <Text size="11px" c="dimmed" tt="uppercase" fw={700} style={{ letterSpacing: '0.5px' }}>
                      Payment Mode
                    </Text>
                  </Group>
                  <Badge
                    size="sm"
                    variant="outline"
                    styles={{
                      root: {
                        fontWeight: 700,
                        backgroundColor: (viewingSale.PaymentMethod || '').toUpperCase() === 'CREDIT' ? '#fdf2f4' : '#f8fafc',
                        color: (viewingSale.PaymentMethod || '').toUpperCase() === 'CREDIT' ? '#800020' : '#334155',
                        border: (viewingSale.PaymentMethod || '').toUpperCase() === 'CREDIT' ? '1px solid #f5c2cb' : '1px solid #cbd5e1',
                        borderRadius: 4,
                      },
                    }}
                  >
                    {viewingSale.PaymentMethod || 'CASH'}
                  </Badge>
                  <Text size="11px" c="dimmed" mt={3}>
                    {(viewingSale.PaymentMethod || '').toUpperCase() === 'CREDIT' ? 'Payment on Credit' : 'Payment Received'}
                  </Text>
                </Paper>
              </SimpleGrid>

              {/* Line Items */}
              <Box style={{ border: '1px solid #e2e8f0', borderRadius: 8, overflow: 'hidden' }}>
                <Group justify="space-between" align="center" px="md" py="xs" style={{ backgroundColor: '#fdf2f4', borderBottom: '1px solid #f5c2cb' }}>
                  <Group gap={6}>
                    <IconPackage size={16} color="#800020" />
                    <Text size="xs" fw={700} style={{ color: '#800020', letterSpacing: '0.4px' }} tt="uppercase">
                      Line Items ({(viewingSale.lines || []).length})
                    </Text>
                  </Group>
                  {Number(viewingSale.TotalEmptyQty || 0) > 0 && (
                    <Badge size="xs" variant="outline" styles={{ root: { fontWeight: 700, backgroundColor: '#ffffff', color: '#64748b', border: '1px solid #e2e8f0', borderRadius: 4 } }}>
                      {Number(viewingSale.TotalEmptyQty)} Empties Collected
                    </Badge>
                  )}
                </Group>

                <Table verticalSpacing="sm" highlightOnHover>
                  <Table.Thead style={{ backgroundColor: '#fdf2f4', borderBottom: '1px solid #f5c2cb' }}>
                    <Table.Tr>
                      <Table.Th style={{ fontSize: 11, color: '#800020', fontWeight: 800 }}>PRODUCT</Table.Th>
                      <Table.Th style={{ fontSize: 11, color: '#800020', fontWeight: 800, textAlign: 'right' }}>DELIVERED QTY</Table.Th>
                      {viewingSale.lines?.some((ln: any) => Number(ln.EmptyQuantity || 0) > 0) && (
                        <Table.Th style={{ fontSize: 11, color: '#800020', fontWeight: 800, textAlign: 'right' }}>EMPTY RETURN</Table.Th>
                      )}
                      <Table.Th style={{ fontSize: 11, color: '#800020', fontWeight: 800, textAlign: 'right' }}>UNIT RATE</Table.Th>
                      <Table.Th style={{ fontSize: 11, color: '#800020', fontWeight: 800, textAlign: 'right' }}>GST %</Table.Th>
                      <Table.Th style={{ fontSize: 11, color: '#800020', fontWeight: 800, textAlign: 'right' }}>LINE TOTAL</Table.Th>
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {(viewingSale.lines || []).map((ln: any, i: number) => (
                      <Table.Tr key={i}>
                        <Table.Td>
                          <Text size="xs" fw={700} c="#0f172a">
                            {ln.ProductName || ln.product_name}
                          </Text>
                        </Table.Td>
                        <Table.Td style={{ textAlign: 'right' }}>
                          <Badge size="xs" variant="outline" styles={{ root: { fontWeight: 600, color: '#800020', borderColor: '#f5c2cb', backgroundColor: '#ffffff' } }}>
                            {ln.Quantity || ln.quantity} NOS
                          </Badge>
                        </Table.Td>
                        {viewingSale.lines?.some((x: any) => Number(x.EmptyQuantity || 0) > 0) && (
                          <Table.Td style={{ textAlign: 'right' }}>
                            {Number(ln.EmptyQuantity || 0) > 0 ? (
                              <Badge size="xs" variant="outline" styles={{ root: { fontWeight: 600, color: '#64748b', borderColor: '#e2e8f0', backgroundColor: '#ffffff' } }}>
                                {ln.EmptyQuantity} RET
                              </Badge>
                            ) : (
                              <Text size="xs" c="dimmed">-</Text>
                            )}
                          </Table.Td>
                        )}
                        <Table.Td style={{ textAlign: 'right' }}>
                          <Text size="xs" fw={600} c="#334155">
                            ₹{Number(ln.SalesPrice || ln.rate || 0).toFixed(2)}
                          </Text>
                        </Table.Td>
                        <Table.Td style={{ textAlign: 'right' }}>
                          <Badge size="xs" variant="outline" color="gray" radius="sm">
                            {Number(ln.TaxPercent || 0)}%
                          </Badge>
                        </Table.Td>
                        <Table.Td style={{ textAlign: 'right' }}>
                          <Text size="xs" fw={800} c="#0f172a">
                            ₹{Number(ln.Total || ln.total || 0).toFixed(2)}
                          </Text>
                        </Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              </Box>

              {viewingSale.Notes && (
                <Paper p="xs" radius="md" style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0' }}>
                  <Group gap={6} align="flex-start" wrap="nowrap">
                    <IconFileText size={16} color="#64748b" style={{ flexShrink: 0, marginTop: 2 }} />
                    <div>
                      <Text size="11px" fw={700} c="#475569" tt="uppercase" style={{ letterSpacing: '0.5px' }}>
                        Delivery Narration &bull; Empties
                      </Text>
                      <Text size="xs" c="#334155" style={{ fontStyle: 'italic', marginTop: 1 }}>
                        {viewingSale.Notes}
                      </Text>
                    </div>
                  </Group>
                </Paper>
              )}

              {/* Financial Summary */}
              <Paper p="md" radius="md" style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0' }}>
                <Group justify="space-between" align="center" wrap="wrap" gap="md">
                  <Group gap="xl" wrap="wrap">
                    <div>
                      <Text size="11px" c="dimmed" fw={700} tt="uppercase" style={{ letterSpacing: '0.5px' }}>
                        Taxable SubTotal
                      </Text>
                      <Text size="sm" fw={700} c="#334155">
                        ₹{Number(viewingSale.SubTotal || (Number(viewingSale.GrandTotal || 0) - Number(viewingSale.TaxAmount || 0))).toFixed(2)}
                      </Text>
                    </div>
                    <div>
                      <Text size="11px" c="dimmed" fw={700} tt="uppercase" style={{ letterSpacing: '0.5px' }}>
                        GST (Tax)
                      </Text>
                      <Text size="sm" fw={700} c="#334155">
                        ₹{Number(viewingSale.TaxAmount || 0).toFixed(2)}
                      </Text>
                    </div>
                    <Divider orientation="vertical" />
                    <div>
                      <Text size="11px" c="dimmed" fw={700} tt="uppercase" style={{ letterSpacing: '0.5px' }}>
                        Grand Total
                      </Text>
                      <Text size="xl" fw={800} style={{ color: '#800020', lineHeight: 1.2 }}>
                        ₹{Number(viewingSale.GrandTotal || 0).toFixed(2)}
                      </Text>
                    </div>
                    <div>
                      <Text size="11px" c="dimmed" fw={700} tt="uppercase" style={{ letterSpacing: '0.5px' }}>
                        Amount Paid
                      </Text>
                      <Text size="md" fw={800} style={{ color: '#0f172a', lineHeight: 1.2 }}>
                        ₹{Number(viewingSale.PaidAmount || 0).toFixed(2)}
                      </Text>
                    </div>
                    {Number(viewingSale.GrandTotal || 0) > Number(viewingSale.PaidAmount || 0) && (
                      <div>
                        <Text size="11px" c="dimmed" fw={700} tt="uppercase" style={{ letterSpacing: '0.5px' }}>
                          Balance Due
                        </Text>
                        <Text size="md" fw={800} style={{ color: '#b91c1c', lineHeight: 1.2 }}>
                          ₹{(Number(viewingSale.GrandTotal || 0) - Number(viewingSale.PaidAmount || 0)).toFixed(2)}
                        </Text>
                      </div>
                    )}
                    {Number(viewingSale.PaidAmount || 0) > Number(viewingSale.GrandTotal || 0) && (
                      <div>
                        <Text size="11px" c="dimmed" fw={700} tt="uppercase" style={{ letterSpacing: '0.5px' }}>
                          Advance / Excess Paid
                        </Text>
                        <Text size="md" fw={800} style={{ color: '#800020', lineHeight: 1.2 }}>
                          ₹{(Number(viewingSale.PaidAmount || 0) - Number(viewingSale.GrandTotal || 0)).toFixed(2)} Cr
                        </Text>
                      </div>
                    )}
                  </Group>

                  <Button
                    variant="outline"
                    color="burgundy"
                    size="xs"
                    radius="md"
                    leftSection={<IconPrinter size={14} />}
                    onClick={() => {
                      const base = apiClient.defaults.baseURL || '/api/v1';
                      window.open(`${base}/sales/${viewingSale.SalesId}/invoice-pdf/?_t=${Date.now()}`, '_blank');
                    }}
                  >
                    Print Invoice PDF
                  </Button>
                </Group>
              </Paper>
            </Stack>
          )}
        </Modal>

        {/* ── Receipt Details Modal ── */}
        <Modal
          opened={!!viewingReceipt}
          onClose={() => setViewingReceipt(null)}
          title={
            <Group gap="sm" align="center">
              <ThemeIcon size={38} radius="md" variant="light" style={{ backgroundColor: '#f0fdfa', color: '#0f766e', border: '1px solid #99f6e4' }}>
                <IconReceipt size={20} />
              </ThemeIcon>
              <div>
                <Group gap={8} align="center">
                  <Text fw={800} style={{ color: '#0f766e', fontSize: 17, letterSpacing: '-0.3px' }}>
                    Receipt Details — {viewingReceipt?.voucher_no || viewingReceipt?.PaymentNo || viewingReceipt?.ReferenceNumber}
                  </Text>
                  <Badge
                    size="xs"
                    variant="outline"
                    color={String(viewingReceipt?.Status || 'APPROVED').toUpperCase() === 'APPROVED' ? 'teal' : 'orange'}
                    radius="sm"
                  >
                    {String(viewingReceipt?.Status || 'APPROVED').toUpperCase()}
                  </Badge>
                </Group>
                <Text size="xs" c="dimmed">
                  {viewingReceipt?.PaymentId ? `Receipt ID: #${viewingReceipt.PaymentId} • ` : ''}Customer Collection Voucher
                </Text>
              </div>
            </Group>
          }
          size={760}
          radius="lg"
          centered
          padding="xl"
        >
          {viewingReceipt && (
            <Stack gap="md">
              <SimpleGrid cols={{ base: 1, sm: 3 }} spacing="sm">
                <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
                  <Group gap={8} mb={4}>
                    <ThemeIcon size={22} radius="sm" variant="subtle" color="gray">
                      <IconUser size={14} color="#64748b" />
                    </ThemeIcon>
                    <Text size="11px" c="dimmed" tt="uppercase" fw={700}>
                      Received From
                    </Text>
                  </Group>
                  <Text size="sm" fw={800} c="#0f172a">
                    {viewingReceipt.party_name || l.LedgerName}
                  </Text>
                  <Text size="11px" c="dimmed" mt={2}>
                    Ledger ID: #{viewingReceipt.PartyLedgerId || l.LedgerId}
                  </Text>
                </Paper>

                <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
                  <Group gap={8} mb={4}>
                    <ThemeIcon size={22} radius="sm" variant="subtle" color="gray">
                      <IconCalendar size={14} color="#64748b" />
                    </ThemeIcon>
                    <Text size="11px" c="dimmed" tt="uppercase" fw={700}>
                      Receipt Date
                    </Text>
                  </Group>
                  <Text size="sm" fw={800} c="#0f172a">
                    {formatDateDDMMYY(viewingReceipt.payment_date || viewingReceipt.CreatedAt)}
                  </Text>
                </Paper>

                <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
                  <Group gap={8} mb={4}>
                    <ThemeIcon size={22} radius="sm" variant="subtle" color="gray">
                      <IconCash size={14} color="#64748b" />
                    </ThemeIcon>
                    <Text size="11px" c="dimmed" tt="uppercase" fw={700}>
                      Payment Mode
                    </Text>
                  </Group>
                  <Badge size="sm" variant="light" color="teal" radius="sm">
                    {viewingReceipt.primary_mode || 'CASH'}
                  </Badge>
                </Paper>
              </SimpleGrid>

              {/* Payment Lines */}
              {viewingReceipt.lines && viewingReceipt.lines.length > 0 && (
                <Box style={{ border: '1px solid #e2e8f0', borderRadius: 8, overflow: 'hidden' }}>
                  <Group justify="space-between" px="md" py="xs" style={{ backgroundColor: '#f0fdfa', borderBottom: '1px solid #ccfbf1' }}>
                    <Text size="xs" fw={700} c="#0f766e" tt="uppercase">
                      Payment Breakdown ({viewingReceipt.lines.length})
                    </Text>
                  </Group>
                  <Table verticalSpacing="xs" highlightOnHover>
                    <Table.Thead style={{ backgroundColor: '#f8fafc' }}>
                      <Table.Tr>
                        <Table.Th style={{ fontSize: 11, color: '#0f766e', fontWeight: 700 }}>MODE</Table.Th>
                        <Table.Th style={{ fontSize: 11, color: '#0f766e', fontWeight: 700 }}>ACCOUNT / LEDGER</Table.Th>
                        <Table.Th style={{ fontSize: 11, color: '#0f766e', fontWeight: 700 }}>NARRATION</Table.Th>
                        <Table.Th style={{ fontSize: 11, color: '#0f766e', fontWeight: 700, textAlign: 'right' }}>AMOUNT</Table.Th>
                      </Table.Tr>
                    </Table.Thead>
                    <Table.Tbody>
                      {viewingReceipt.lines.map((pl: any, i: number) => (
                        <Table.Tr key={i}>
                          <Table.Td>
                            <Badge size="xs" variant="outline" color="teal">{pl.PaymentMode || 'Cash'}</Badge>
                          </Table.Td>
                          <Table.Td>
                            <Text size="xs" fw={600} c="#0f172a">{pl.ledger_name || pl.LedgerName || 'Cash / Bank'}</Text>
                          </Table.Td>
                          <Table.Td>
                            <Text size="xs" c="dimmed">{pl.Narration || '—'}</Text>
                          </Table.Td>
                          <Table.Td style={{ textAlign: 'right' }}>
                            <Text size="xs" fw={700} c="#0f172a">
                              ₹{Number(pl.Amount || 0).toLocaleString('en-IN', { minimumFractionDigits: 2 })}
                            </Text>
                          </Table.Td>
                        </Table.Tr>
                      ))}
                    </Table.Tbody>
                  </Table>
                </Box>
              )}

              {/* Against Bills */}
              {viewingReceipt.against_bills && viewingReceipt.against_bills.length > 0 && (
                <Paper p="sm" radius="md" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
                  <Text size="11px" c="dimmed" fw={700} tt="uppercase" mb={6}>
                    Adjusted Against Bills
                  </Text>
                  <Group gap="xs">
                    {viewingReceipt.against_bills.map((bill: string, i: number) => (
                      <Badge key={i} size="sm" variant="light" color="burgundy" radius="sm">
                        {bill}
                      </Badge>
                    ))}
                  </Group>
                </Paper>
              )}

              {viewingReceipt.Narration && (
                <Paper p="xs" radius="md" style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0' }}>
                  <Group gap={6} align="flex-start" wrap="nowrap">
                    <IconFileText size={16} color="#64748b" style={{ flexShrink: 0, marginTop: 2 }} />
                    <div>
                      <Text size="11px" fw={700} c="#475569" tt="uppercase">
                        Narration
                      </Text>
                      <Text size="xs" c="#334155" style={{ fontStyle: 'italic', marginTop: 1 }}>
                        {viewingReceipt.Narration}
                      </Text>
                    </div>
                  </Group>
                </Paper>
              )}

              {/* Total Received */}
              <Paper p="md" radius="md" style={{ backgroundColor: '#ffffff', border: '1px solid #e2e8f0' }}>
                <Group justify="space-between" align="center">
                  <div>
                    <Text size="11px" c="dimmed" fw={700} tt="uppercase">
                      Total Amount Received
                    </Text>
                    <Text size="xl" fw={800} style={{ color: '#0f766e', lineHeight: 1.2 }}>
                      ₹{Number(viewingReceipt.Amount || 0).toLocaleString('en-IN', { minimumFractionDigits: 2 })}
                    </Text>
                  </div>
                  {(viewingReceipt.PaymentId || viewingReceipt._linkedSaleId) && (
                    <Button
                      variant="outline"
                      color="teal"
                      size="xs"
                      radius="md"
                      leftSection={<IconPrinter size={14} />}
                      onClick={() => {
                        const base = apiClient.defaults.baseURL || '/api/v1';
                        if (viewingReceipt._linkedSaleId) {
                          window.open(`${base}/sales/${viewingReceipt._linkedSaleId}/invoice-pdf/?_t=${Date.now()}`, '_blank');
                        } else {
                          const ticket = viewingReceipt.voucher_no || viewingReceipt.PaymentNo || viewingReceipt.ReferenceNumber || `REC-${viewingReceipt.PaymentId}`;
                          window.open(`${base}/sales/invoice-pdf/?ticket_id=${encodeURIComponent(ticket)}&_t=${Date.now()}`, '_blank');
                        }
                      }}
                    >
                      Print Receipt PDF
                    </Button>
                  )}
                </Group>
              </Paper>
            </Stack>
          )}
        </Modal>
      </Stack>
    );
    }
  }

  // ── Render: Main Ledger Analysis List View ──
  return (
    <Stack gap="md" style={{ width: '100%' }}>
      {/* Top Header */}
      <Box pt={4} pb={2}>
        <Group justify="space-between" align="center" wrap="wrap" gap="sm">
          <div>
            <Button
              variant="subtle"
              color="gray"
              size="xs"
              leftSection={<IconArrowLeft size={16} />}
              onClick={() => navigate('/')}
              mb={4}
              styles={{ root: { paddingLeft: 0, paddingRight: 8, color: '#475569' } }}
            >
              Back to Dashboard
            </Button>
            <Group gap={10} align="center">
              <IconScale size={24} color="#800020" />
              <Title order={2} style={{ color: '#800020', fontWeight: 700, fontSize: 22, letterSpacing: '-0.02em' }}>
                Ledger Analysis
              </Title>
            </Group>
            <Text size="xs" c="dimmed" mt={2}>
              Chart of accounts, trial balances, and running statements &bull; Select any ledger to open its statement.
            </Text>
          </div>

          <Group gap="xs">
            <Button
              variant="default"
              size="xs"
              radius="md"
              leftSection={<IconRefresh size={14} />}
              onClick={() => refetch()}
            >
              Refresh
            </Button>
            <Button
              variant="outline"
              color="burgundy"
              size="xs"
              radius="md"
              loading={isGeneratingReportPdf}
              leftSection={<IconPrinter size={15} />}
              onClick={handlePrintLedgerReport}
              style={{ borderColor: '#800020', color: '#800020', fontWeight: 600 }}
            >
              Print Ledger Report
            </Button>
          </Group>
        </Group>
      </Box>

      {/* Financial Balances Quick Overview Strip matching Accounts Page */}
          <SimpleGrid cols={{ base: 2, sm: 4 }} spacing="sm" mb="xs">
            <Paper p="xs" px="md" radius="sm" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
              <Text size="11px" fw={600} c="#64748b" tt="uppercase" style={{ letterSpacing: '0.4px' }}>
                Total Opening Bal
              </Text>
              <Text size="md" fw={700} c="#1e293b" style={{ fontVariantNumeric: 'tabular-nums' }}>
                ₹{Math.abs(financialTotals.netOpening).toLocaleString('en-IN', { minimumFractionDigits: 2 })}{' '}
                <Text component="span" size="xs" c={financialTotals.netOpening >= 0 ? '#0f172a' : '#dc2626'} fw={600}>
                  {financialTotals.netOpening >= 0 ? 'DR' : 'CR'}
                </Text>
              </Text>
            </Paper>

            <Paper p="xs" px="md" radius="sm" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
              <Text size="11px" fw={600} c="#64748b" tt="uppercase" style={{ letterSpacing: '0.4px' }}>
                Total Debits (Dr)
              </Text>
              <Text size="md" fw={700} c="#1e293b" style={{ fontVariantNumeric: 'tabular-nums' }}>
                ₹{financialTotals.totalDebit.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
              </Text>
            </Paper>

            <Paper p="xs" px="md" radius="sm" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
              <Text size="11px" fw={600} c="#64748b" tt="uppercase" style={{ letterSpacing: '0.4px' }}>
                Total Credits (Cr)
              </Text>
              <Text size="md" fw={700} c="#1e293b" style={{ fontVariantNumeric: 'tabular-nums' }}>
                ₹{financialTotals.totalCredit.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
              </Text>
            </Paper>

            <Paper p="xs" px="md" radius="sm" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0' }}>
              <Text size="11px" fw={600} c="#64748b" tt="uppercase" style={{ letterSpacing: '0.4px' }}>
                Net Current Balance
              </Text>
              <Text size="md" fw={700} c={financialTotals.totalCurrent >= 0 ? '#000000' : '#dc2626'} style={{ fontVariantNumeric: 'tabular-nums' }}>
                ₹{Math.abs(financialTotals.totalCurrent).toLocaleString('en-IN', { minimumFractionDigits: 2 })}{' '}
                <Text component="span" size="xs" c={financialTotals.totalCurrent >= 0 ? '#0f172a' : '#dc2626'} fw={600}>
                  {financialTotals.totalCurrent >= 0 ? 'Dr' : 'Cr'}
                </Text>
              </Text>
            </Paper>
          </SimpleGrid>

          {/* Main Table Container matching Accounts Page */}
          <Paper radius="sm" withBorder style={{ backgroundColor: '#ffffff', borderColor: '#e2e8f0', overflow: 'hidden' }}>
            {/* Filter & Search Toolbar */}
            <Group justify="space-between" align="center" p="sm" style={{ borderBottom: '1px solid #f1f5f9' }} wrap="wrap" gap="sm">
              <Group gap="xs" wrap="wrap" style={{ flexGrow: 1 }}>
                {/* Account Group Filter */}
                <Select
                  placeholder="All Account Groups"
                  data={groupOptions}
                  value={selectedGroupFilter}
                  onChange={(val) => setSelectedGroupFilter(val)}
                  clearable
                  searchable
                  size="sm"
                  radius="md"
                  style={{ width: 190, minWidth: 150 }}
                />

                {/* Route Filter */}
                <Select
                  placeholder="All Routes"
                  data={routeOptions}
                  value={selectedRouteFilter}
                  onChange={(val) => setSelectedRouteFilter(val)}
                  clearable
                  searchable
                  size="sm"
                  radius="md"
                  style={{ width: 160, minWidth: 130 }}
                />

                {/* Sort Filter */}
                <Select
                  placeholder="Sort by"
                  data={[
                    { value: 'name_asc', label: 'Name (A to Z)' },
                    { value: 'name_desc', label: 'Name (Z to A)' },
                    { value: 'balance_desc', label: 'Balance (High to Low)' },
                    { value: 'balance_asc', label: 'Balance (Low to High)' },
                    { value: 'route_asc', label: 'Route (A to Z)' },
                  ]}
                  value={sortBy}
                  onChange={(val) => setSortBy(val || 'name_asc')}
                  size="sm"
                  radius="md"
                  style={{ width: 170, minWidth: 140 }}
                />

                {/* Search Box */}
                <TextInput
                  placeholder="Search accounts..."
                  leftSection={<IconSearch size={16} stroke={1.5} color="#800020" />}
                  rightSection={
                    searchQuery ? (
                      <CloseButton size="sm" aria-label="Clear search" onClick={() => setSearchQuery('')} />
                    ) : null
                  }
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.currentTarget.value)}
                  size="sm"
                  radius="md"
                  style={{ width: 220, minWidth: 160 }}
                />
              </Group>

              <Text size="xs" c="dimmed">
                {filteredLedgers.length} account{filteredLedgers.length !== 1 ? 's' : ''} • Click any row to view ledger statement
              </Text>
            </Group>

            {/* Ledgers Table matching Accounts Page UI */}
            {isLoading ? (
              <Center py={60}>
                <Loader color="burgundy" size="md" />
              </Center>
            ) : filteredLedgers.length === 0 ? (
              <Center py={60}>
                <Stack align="center" gap="xs">
                  <IconBook2 size={38} color="#800020" stroke={1.5} />
                  <Text fw={600} size="sm" c="dimmed">
                    {searchQuery ? 'No accounts matching your search.' : 'No accounts available.'}
                  </Text>
                </Stack>
              </Center>
            ) : (
              <Table.ScrollContainer minWidth={950}>
                <Table verticalSpacing="sm" horizontalSpacing="md" highlightOnHover>
                  <Table.Thead style={{ backgroundColor: '#fbf0f2', borderBottom: '1px solid #e2e8f0' }}>
                    <Table.Tr>
                      <Table.Th style={{ color: '#800020', fontWeight: 600, fontSize: 12, minWidth: 220 }}>Ledger Account</Table.Th>
                      <Table.Th style={{ color: '#800020', fontWeight: 600, fontSize: 12, minWidth: 130, textAlign: 'right' }}>Opening Balance</Table.Th>
                      <Table.Th style={{ color: '#800020', fontWeight: 600, fontSize: 12, minWidth: 110, textAlign: 'right' }}>Debit (Dr)</Table.Th>
                      <Table.Th style={{ color: '#800020', fontWeight: 600, fontSize: 12, minWidth: 110, textAlign: 'right' }}>Credit (Cr)</Table.Th>
                      <Table.Th style={{ color: '#800020', fontWeight: 700, fontSize: 12, minWidth: 140, textAlign: 'right' }}>Current Balance</Table.Th>
                      <Table.Th style={{ color: '#800020', fontWeight: 600, fontSize: 12, minWidth: 130 }}>Contact / Tax</Table.Th>
                      <Table.Th style={{ color: '#800020', fontWeight: 600, fontSize: 12, minWidth: 100, textAlign: 'center' }}>Status</Table.Th>
                      <Table.Th style={{ color: '#800020', fontWeight: 600, fontSize: 12, minWidth: 110, textAlign: 'center' }}>Statement</Table.Th>
                    </Table.Tr>
                  </Table.Thead>

                  <Table.Tbody>
                    {visibleLedgers.map((ledger) => {
                      const currVal = Number(ledger.CurrentBalance || 0);
                      const isZero = currVal === 0;
                      const isDr = currVal >= 0;

                      return (
                        <Table.Tr
                          key={ledger.LedgerId}
                          style={{ cursor: 'pointer' }}
                          onClick={() => setSelectedLedgerId(ledger.LedgerId)}
                        >
                          {/* 1. Ledger Name + Group & Nature Subtitle */}
                          <Table.Td style={{ minWidth: 220 }}>
                            <Group gap="xs" wrap="nowrap" align="flex-start">
                              <IconBook2 size={16} color="#800020" stroke={1.75} style={{ flexShrink: 0, marginTop: 2 }} />
                              <div>
                                <Text fw={600} size="sm" c="#1e293b" style={{ whiteSpace: 'nowrap' }}>
                                  {ledger.LedgerName}
                                </Text>
                                <Text size="xs" c="dimmed" mt={2} style={{ whiteSpace: 'nowrap' }}>
                                  {ledger.group_name || 'General'}
                                </Text>
                              </div>
                            </Group>
                          </Table.Td>

                          {/* 2. Opening Balance */}
                          <Table.Td style={{ minWidth: 130, textAlign: 'right', whiteSpace: 'nowrap' }}>
                            <Text size="sm" fw={600} c="#334155" style={{ fontVariantNumeric: 'tabular-nums' }}>
                              ₹{Math.abs(Number(ledger.OpeningBalance || 0)).toLocaleString('en-IN', {
                                minimumFractionDigits: 2,
                                maximumFractionDigits: 2,
                              })}{' '}
                              <Text component="span" size="xs" c={ledger.OpeningBalanceType === 'CR' ? '#dc2626' : '#0f172a'} fw={600}>
                                {ledger.OpeningBalanceType || 'DR'}
                              </Text>
                            </Text>
                          </Table.Td>

                          {/* 3. Debit Balance */}
                          <Table.Td style={{ minWidth: 110, textAlign: 'right', whiteSpace: 'nowrap' }}>
                            <Text size="sm" fw={500} c="#334155" style={{ fontVariantNumeric: 'tabular-nums' }}>
                              {Number(ledger.DebitBalance || 0) !== 0
                                ? `₹${Number(ledger.DebitBalance).toLocaleString('en-IN', {
                                    minimumFractionDigits: 2,
                                    maximumFractionDigits: 2,
                                  })}`
                                : '—'}
                            </Text>
                          </Table.Td>

                          {/* 4. Credit Balance */}
                          <Table.Td style={{ minWidth: 110, textAlign: 'right', whiteSpace: 'nowrap' }}>
                            <Text size="sm" fw={500} c="#334155" style={{ fontVariantNumeric: 'tabular-nums' }}>
                              {Number(ledger.CreditBalance || 0) !== 0
                                ? `₹${Number(ledger.CreditBalance).toLocaleString('en-IN', {
                                    minimumFractionDigits: 2,
                                    maximumFractionDigits: 2,
                                  })}`
                                : '—'}
                            </Text>
                          </Table.Td>

                          {/* 5. Current Balance */}
                          <Table.Td style={{ minWidth: 140, textAlign: 'right', whiteSpace: 'nowrap' }}>
                            <Text
                              size="sm"
                              fw={700}
                              c={isZero ? '#64748b' : isDr ? '#0f172a' : '#b91c1c'}
                              style={{ fontVariantNumeric: 'tabular-nums' }}
                            >
                              ₹{Math.abs(currVal).toLocaleString('en-IN', {
                                minimumFractionDigits: 2,
                                maximumFractionDigits: 2,
                              })}{' '}
                              {!isZero && (
                                <Text component="span" size="xs" c={isDr ? '#0f172a' : '#dc2626'} fw={700}>
                                  {isDr ? 'Dr' : 'Cr'}
                                </Text>
                              )}
                            </Text>
                          </Table.Td>

                          {/* 6. Contact / Tax Details */}
                          <Table.Td style={{ minWidth: 130 }}>
                            {ledger.MobileNumber || ledger.PhoneNumber ? (
                              <Text size="xs" fw={500} c="#475569" style={{ whiteSpace: 'nowrap' }}>
                                {ledger.MobileNumber || ledger.PhoneNumber}
                              </Text>
                            ) : null}
                            {ledger.GSTIN ? (
                              <Text size="10px" ff="monospace" fw={600} c="#0f172a" style={{ whiteSpace: 'nowrap' }}>
                                {ledger.GSTIN}
                              </Text>
                            ) : null}
                            {!ledger.MobileNumber && !ledger.PhoneNumber && !ledger.GSTIN && (
                              <Text size="xs" c="dimmed">—</Text>
                            )}
                          </Table.Td>

                          {/* 7. Status */}
                          <Table.Td style={{ minWidth: 100, textAlign: 'center' }}>
                            <Badge
                              size="sm"
                              variant="outline"
                              style={{
                                borderColor: (ledger as any).IsActive !== false ? '#800020' : '#dc2626',
                                color: (ledger as any).IsActive !== false ? '#800020' : '#dc2626',
                                backgroundColor: 'transparent',
                                fontWeight: 600,
                                letterSpacing: '0.4px',
                              }}
                            >
                              {(ledger as any).IsActive !== false ? 'ACTIVE' : 'INACTIVE'}
                            </Badge>
                          </Table.Td>

                          {/* 8. Action (Open Statement) */}
                          <Table.Td style={{ minWidth: 110, textAlign: 'center' }}>
                            <Button
                              variant="light"
                              color="burgundy"
                              size="xs"
                              radius="md"
                              leftSection={<IconFileText size={14} />}
                              onClick={(e) => {
                                e.stopPropagation();
                                setSelectedLedgerId(ledger.LedgerId);
                              }}
                              styles={{
                                root: {
                                  backgroundColor: '#fdf2f4',
                                  color: '#800020',
                                  fontWeight: 600,
                                },
                              }}
                            >
                              Statement
                            </Button>
                          </Table.Td>
                        </Table.Tr>
                      );
                    })}

                    {filteredLedgers.length > visibleCount && (
                      <Table.Tr style={{ backgroundColor: '#fbf0f2' }}>
                        <Table.Td colSpan={8} style={{ textAlign: 'center', padding: '14px 16px' }}>
                          <Group justify="center" gap="md" wrap="wrap">
                            <Text size="xs" fw={600} c="#800020">
                              Showing {visibleLedgers.length} of {filteredLedgers.length} accounts
                            </Text>
                            <Button
                              size="xs"
                              variant="filled"
                              color="burgundy"
                              radius="md"
                              onClick={() => setVisibleCount((prev) => prev + 100)}
                              style={{ backgroundColor: '#800020', fontWeight: 600 }}
                            >
                              Load Next 100 Accounts
                            </Button>
                            {filteredLedgers.length - visibleCount > 100 && (
                              <Button
                                size="xs"
                                variant="subtle"
                                color="gray"
                                radius="md"
                                onClick={() => setVisibleCount(filteredLedgers.length)}
                              >
                                Show All ({filteredLedgers.length})
                              </Button>
                            )}
                          </Group>
                        </Table.Td>
                      </Table.Tr>
                    )}
                  </Table.Tbody>
                </Table>
              </Table.ScrollContainer>
            )}
          </Paper>
    </Stack>
  );
};
