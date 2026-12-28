import React, { useState, useMemo, useEffect } from 'react';
import {
  Title,
  Paper,
  TextInput,
  Select,
  NumberInput,
  Button,
  Group,
  Stack,
  Table,
  Badge,
  Loader,
  Center,
  Text,
  SimpleGrid,
  ActionIcon,
  Box,
  Tooltip,
  CloseButton,
  Divider,
  SegmentedControl
} from '@mantine/core';
import {
  IconClipboardList,
  IconPlus,
  IconPencil,
  IconTrash,
  IconSearch,
  IconPackage,
  IconArrowLeft,
  IconBuildingFactory2,
  IconPrinter
} from '@tabler/icons-react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { notifications } from '@mantine/notifications';
import { apiClient } from '../api/client';
import { useAuthStore } from '../store/authStore';
import { DeleteConfirmModal } from '../components/DeleteConfirmModal';
import { TablePagination } from '../components/TablePagination';
import { DateInputDDMMYY, formatDateDDMMYY } from '../components/DateInputDDMMYY';

interface DeliveryNoteLineItem {
  ProductId: number;
  ProductName: string;
  UnitId: number;
  UnitName: string;
  Quantity: number;
  Rate: number;
  AvailableGodownQty?: number;
}

interface DeliveryNote {
  DeliveryNoteId: number;
  DeliveryNoteNo: string;
  DeliveryDate: string;
  RouteVehicleDriver: number;
  route_name: string;
  vehicle_number: string;
  driver_name: string;
  target_godown_name?: string;
  is_godown_transfer?: boolean;
  Remarks: string;
  Status: string;
  total_cylinders: number;
  lines: Array<{
    DeliveryNoteLineId: number;
    Product: number;
    product_name: string;
    product_code: string;
    Unit: number;
    unit_name: string;
    Quantity: number;
    Rate: number;
    Amount: number;
  }>;
}

export const DeliveryNotesPage: React.FC = () => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const user = useAuthStore((s) => s.user);
  const isAdmin = !user?.role || user?.role.toLowerCase().includes('admin') || user?.role.toLowerCase().includes('manager');
  const defaultGodown = user?.GodownId && !isAdmin ? String(user.GodownId) : '1';

  const [formOpened, setFormOpened] = useState(false);
  const [editingNote, setEditingNote] = useState<DeliveryNote | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [deleteTarget, setDeleteTarget] = useState<{ id: number; no: string } | null>(null);

  // Filters State
  type DateFilterType = 'all' | 'today' | 'this_week' | 'this_month' | 'custom';
  const [dateFilter, setDateFilter] = useState<DateFilterType>('all');
  const [customStartDate, setCustomStartDate] = useState<string>('');
  const [customEndDate, setCustomEndDate] = useState<string>('');
  const [selectedGodownFilter, setSelectedGodownFilter] = useState<string>('all');

  // Form State for Delivery Note
  const [selectedGodownId, setSelectedGodownId] = useState<string>(defaultGodown);
  const [selectedAllocation, setSelectedAllocation] = useState<string | null>(null);
  const [deliveryDate, setDeliveryDate] = useState<string>(new Date().toISOString().split('T')[0]);
  const [remarks, setRemarks] = useState('');
  const [loadingLines, setLoadingLines] = useState<DeliveryNoteLineItem[]>([]);

  // 1. Fetch Van Stock Loads
  const { data: deliveryNotes = [], isLoading } = useQuery<DeliveryNote[]>({
    queryKey: ['delivery-notes'],
    queryFn: async () => {
      const res = await apiClient.get('/delivery-notes/');
      return Array.isArray(res.data) ? res.data : (res.data?.results || []);
    }
  });

  // 1b. Fetch Godowns
  const { data: godowns = [] } = useQuery<any[]>({
    queryKey: ['godowns'],
    queryFn: async () => {
      const res = await apiClient.get('/godowns/');
      return Array.isArray(res.data) ? res.data : [];
    }
  });

  // Synchronize default godown dynamically when godowns load
  useEffect(() => {
    if (godowns.length > 0) {
      if (user?.GodownId && !isAdmin) {
        setSelectedGodownId(String(user.GodownId));
      } else if (!selectedGodownId || !godowns.some((g: any) => String(g.GodownId) === selectedGodownId)) {
        const central = godowns.find((g: any) => g.IsCentral);
        setSelectedGodownId(String(central ? central.GodownId : godowns[0].GodownId));
      }
    }
  }, [godowns, user, isAdmin, selectedGodownId]);

  // 2. Fetch Active Van Allocations (Route + Vehicle + Driver)
  const { data: allocations = [] } = useQuery<any[]>({
    queryKey: ['allocations'],
    queryFn: async () => {
      const res = await apiClient.get('/allocations/');
      const list = Array.isArray(res.data) ? res.data : (res.data?.results || []);
      // Strictly exclude any godown internal dummy allocations
      return list.filter((a: any) => {
        if (!a.IsActive) return false;
        const vName = (a.VehicleNumber || '').toLowerCase();
        const rName = (a.RouteName || '').toLowerCase();
        const dName = (a.DriverName || '').toLowerCase();
        return !vName.includes('godown') && !rName.includes('godown') && !dName.includes('godown');
      });
    }
  });

  // 3. Fetch Live Available Stock in Godown
  const { data: godownStock = [], refetch: refetchGodownStock } = useQuery<any[]>({
    queryKey: ['godown-stock', selectedGodownId],
    queryFn: async () => {
      const res = await apiClient.get(`/delivery-notes/godown-stock/?godown_id=${selectedGodownId}`);
      return res.data || [];
    }
  });

  const allocationOptions = useMemo(() => {
    const loadedRvdIds = new Set<number>(
      deliveryNotes
        .filter(
          (d) =>
            d.Status === 'LOADED' &&
            (!editingNote || d.DeliveryNoteId !== editingNote.DeliveryNoteId)
        )
        .map((d) => Number(d.RouteVehicleDriver))
    );

    const vanOpts = allocations
      .filter((a: any) => {
        if (editingNote && Number(editingNote.RouteVehicleDriver) === Number(a.RouteVehicleDriverId)) {
          return true;
        }
        const hay = `${a.VehicleNumber || ''} ${a.DriverName || ''} ${a.RouteName || ''}`.toLowerCase();
        return !hay.includes('office') && !hay.includes('sale point') && !hay.includes('salepoint');
      })
      .map((a: any) => {
      const isLoaded = loadedRvdIds.has(Number(a.RouteVehicleDriverId));
      return {
        value: String(a.RouteVehicleDriverId),
        label: isLoaded
          ? `${a.VehicleNumber} • ${a.DriverName} (${a.RouteName}) (Loaded)`
          : `${a.VehicleNumber} • ${a.DriverName} (${a.RouteName})`,
        disabled: isLoaded,
      };
    });

    // Other godowns excluding the currently selected dispatch godown
    const godownOpts = godowns
      .filter((g: any) => Number(g.GodownId) !== Number(selectedGodownId))
      .map((g: any) => {
        const rvd = g.RouteVehicleDriverId || g.RouteVehicleDriver_id || g.route_vehicle_driver_id || g.GodownId;
        return {
          value: String(rvd),
          label: `${g.GodownName} (Godown Transfer)`,
        };
      });

    if (godownOpts.length > 0) {
      return [
        { group: 'Vans & Vehicles', items: vanOpts },
        { group: 'Godown to Godown Transfer', items: godownOpts },
      ];
    }

    return vanOpts;
  }, [allocations, godowns, selectedGodownId]);

  // Open / Close / Edit Form Handlers
  const handleOpenForm = () => {
    setEditingNote(null);
    setSelectedAllocation(null);
    setDeliveryDate(new Date().toISOString().split('T')[0]);
    setRemarks('');
    setLoadingLines([
      { ProductId: 0, ProductName: '', UnitId: 0, UnitName: '', Quantity: 0, Rate: 0 },
    ]);
    refetchGodownStock();
    setFormOpened(true);
  };

  // Auto-open Load Van form if navigation requested ?action=new
  React.useEffect(() => {
    if (searchParams.get('action') === 'new') {
      handleOpenForm();
      setSearchParams({}, { replace: true });
    }
  }, [searchParams]);

  const handleEdit = (dn: DeliveryNote) => {
    setEditingNote(dn);
    setSelectedAllocation(String(dn.RouteVehicleDriver));
    setDeliveryDate(dn.DeliveryDate);
    setRemarks(dn.Remarks || '');
    setLoadingLines(
      dn.lines && dn.lines.length > 0
        ? dn.lines.map((l) => {
          const stockItem = godownStock.find((g: any) => g.ProductId === l.Product);
          const currentGodown = stockItem ? Number(stockItem.AvailableGodownQty) : 0;
          const alreadyLoadedOnThisNote = Number(l.Quantity) || 0;
          return {
            ProductId: l.Product,
            ProductName: l.product_name,
            UnitId: l.Unit,
            UnitName: l.unit_name,
            Quantity: Number(l.Quantity),
            Rate: Number(l.Rate),
            AvailableGodownQty: currentGodown + alreadyLoadedOnThisNote
          };
        })
        : [{ ProductId: 0, ProductName: '', UnitId: 0, UnitName: '', Quantity: 0, Rate: 0 }]
    );
    refetchGodownStock();
    setFormOpened(true);
  };

  const handleDateChange = (newDate: string) => {
    setDeliveryDate(newDate);
  };

  const handleCloseForm = () => {
    setEditingNote(null);
    setSelectedAllocation(null);
    setRemarks('');
    setLoadingLines([
      { ProductId: 0, ProductName: '', UnitId: 0, UnitName: '', Quantity: 0, Rate: 0 },
    ]);
    setFormOpened(false);
  };

  const handleAddLine = () => {
    setLoadingLines((prev) => [
      ...prev,
      { ProductId: 0, ProductName: '', UnitId: 0, UnitName: '', Quantity: 0, Rate: 0 },
    ]);
  };

  const handleRemoveLine = (idx: number) => {
    setLoadingLines((prev) => prev.filter((_, i) => i !== idx));
  };

  const handleProductChange = (idx: number, productIdStr: string | null) => {
    if (!productIdStr) return;
    const pId = Number(productIdStr);
    const product = godownStock.find((p: any) => p.ProductId === pId);
    if (!product) return;

    // If editingNote is active and this product was loaded originally, consider it in the available godown pool
    const origLine = editingNote?.lines?.find((l) => l.Product === pId);
    const origQty = origLine ? Number(origLine.Quantity) : 0;
    const effectiveAvail = Number(product.AvailableGodownQty) + origQty;

    setLoadingLines((prev) => {
      const updated = [...prev];
      updated[idx] = {
        ProductId: product.ProductId,
        ProductName: product.ProductName,
        UnitId: product.UnitId,
        UnitName: product.UnitName,
        Quantity: origQty > 0 ? origQty : 0,
        Rate: Number(product.PurchasePrice) || 0,
        AvailableGodownQty: effectiveAvail
      };
      return updated;
    });
  };

  const handleQtyChange = (idx: number, val: number) => {
    setLoadingLines((prev) => {
      const updated = [...prev];
      updated[idx] = { ...updated[idx], Quantity: val };
      return updated;
    });
  };

  // Create or Update Delivery Note Mutation
  const saveMutation = useMutation({
    mutationFn: async () => {
      if (!selectedAllocation) throw new Error('Please select a location / allocation.');
      const validLines = loadingLines.filter((l) => l.ProductId > 0 && l.Quantity > 0);
      if (validLines.length === 0) throw new Error('Please add at least one cylinder/product with quantity > 0.');

      const payload = {
        RouteVehicleDriver: Number(selectedAllocation),
        DeliveryDate: deliveryDate,
        Remarks: remarks,
        godown_id: Number(selectedGodownId) || 1,
        lines: validLines.map((l) => ({
          ProductId: l.ProductId,
          UnitId: l.UnitId,
          Quantity: l.Quantity,
          Rate: l.Rate
        }))
      };

      if (editingNote) {
        const res = await apiClient.put(`/delivery-notes/${editingNote.DeliveryNoteId}/`, payload);
        return res.data;
      }
      const res = await apiClient.post('/delivery-notes/', payload);
      return res.data;
    },
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['delivery-notes'] });
      queryClient.invalidateQueries({ queryKey: ['godown-stock'] });
      queryClient.invalidateQueries({ queryKey: ['stock-analysis'] });
      queryClient.invalidateQueries({ queryKey: ['van-management'] });
      queryClient.invalidateQueries({ queryKey: ['routes'] });
      queryClient.invalidateQueries({ queryKey: ['vehicles'] });
      notifications.show({
        title: editingNote ? 'Delivery Note Updated' : (data.is_godown_transfer ? 'Stock Transfer Completed' : 'Delivery Note Created'),
        message: editingNote
          ? `Successfully updated note (${data.DeliveryNoteNo}) and adjusted stock.`
          : data.is_godown_transfer
            ? `Successfully transferred stock to ${data.target_godown_name || 'destination godown'} (${data.DeliveryNoteNo})!`
            : `Successfully loaded cylinders onto van (${data.DeliveryNoteNo})! Stock transferred from Godown to Van.`,
        color: 'burgundy'
      });
      setEditingNote(null);
      setSelectedAllocation(null);
      setRemarks('');
      setLoadingLines([
        { ProductId: 0, ProductName: '', UnitId: 0, UnitName: '', Quantity: 0, Rate: 0 },
      ]);
      setFormOpened(false);
    },
    onError: (err: any) => {
      notifications.show({
        title: editingNote ? 'Update Failed' : 'Loading Failed',
        message: err.response?.data?.detail || err.message || 'Error saving delivery note.',
        color: 'red'
      });
    }
  });

  // Delete Mutation
  const deleteMutation = useMutation({
    mutationFn: async (id: number) => {
      await apiClient.delete(`/delivery-notes/${id}/?permanent=true`);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['delivery-notes'] });
      queryClient.invalidateQueries({ queryKey: ['godown-stock'] });
      queryClient.invalidateQueries({ queryKey: ['stock-analysis'] });
      queryClient.invalidateQueries({ queryKey: ['van-management'] });
      queryClient.invalidateQueries({ queryKey: ['routes'] });
      queryClient.invalidateQueries({ queryKey: ['vehicles'] });
      notifications.show({
        title: 'Deleted',
        message: 'Van stock load deleted and cylinders reversed back to godown.',
        color: 'burgundy'
      });
      setDeleteTarget(null);
    }
  });

  const isDateInFilter = (dateStr: string) => {
    if (!dateStr || dateFilter === 'all') return true;
    const d = dateStr.slice(0, 10);
    const today = new Date();
    const todayStr = today.toISOString().split('T')[0];

    if (dateFilter === 'today') {
      return d === todayStr;
    }
    if (dateFilter === 'this_week') {
      const day = today.getDay();
      const diff = (day === 0 ? -6 : 1) - day;
      const monday = new Date(today);
      monday.setDate(today.getDate() + diff);
      const mondayStr = monday.toISOString().split('T')[0];
      return d >= mondayStr && d <= todayStr;
    }
    if (dateFilter === 'this_month') {
      const monthStartStr = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-01`;
      return d >= monthStartStr && d <= todayStr;
    }
    if (dateFilter === 'custom') {
      if (customStartDate && d < customStartDate) return false;
      if (customEndDate && d > customEndDate) return false;
      return true;
    }
    return true;
  };

  const filteredNotes = useMemo(() => {
    const q = searchQuery.toLowerCase().trim();
    return deliveryNotes.filter((dn) => {
      // 1. Date filter
      if (!isDateInFilter(dn.DeliveryDate)) return false;

      // 2. Godown filter
      if (selectedGodownFilter !== 'all') {
        const gid = String((dn as any).GodownId || '');
        if (gid && gid !== selectedGodownFilter) return false;
      }

      // 3. Search query
      if (!q) return true;
      return (
        dn.DeliveryNoteNo.toLowerCase().includes(q) ||
        (dn.vehicle_number && dn.vehicle_number.toLowerCase().includes(q)) ||
        (dn.driver_name && dn.driver_name.toLowerCase().includes(q)) ||
        (dn.route_name && dn.route_name.toLowerCase().includes(q))
      );
    });
  }, [deliveryNotes, searchQuery, dateFilter, customStartDate, customEndDate, selectedGodownFilter]);

  const PAGE_SIZE = 50;
  const [currentPage, setCurrentPage] = useState(1);

  useEffect(() => {
    setCurrentPage(1);
  }, [searchQuery, dateFilter, customStartDate, customEndDate, selectedGodownFilter]);

  const paginatedNotes = useMemo(() => {
    const start = (currentPage - 1) * PAGE_SIZE;
    return filteredNotes.slice(start, start + PAGE_SIZE);
  }, [filteredNotes, currentPage]);

  const totalLoadedCylinders = useMemo(() => {
    return deliveryNotes.reduce((acc, dn) => acc + (dn.total_cylinders || 0), 0);
  }, [deliveryNotes]);

  const currentLoadingTotal = useMemo(() => {
    return loadingLines.reduce((acc, l) => acc + (Number(l.Quantity) || 0), 0);
  }, [loadingLines]);

  return (
    <Stack gap="md">
      {/* Page Header */}
      <Group justify="space-between" align="center" wrap="wrap" gap="md">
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
          <Title order={2} style={{ color: '#800020', fontWeight: 700 }}>
            Delivery Notes
          </Title>
          <Text size="sm" c="dimmed">
            Load full cylinders from Central Godown into selected location
          </Text>
        </div>

        {/* Right Actions: Search + Load Van Button (only visible when form is closed) */}
        {!formOpened && (
          <Group gap="sm" align="center" wrap="wrap" style={{ flexGrow: 1, justifyContent: 'flex-end' }}>
            <Box style={{ width: 280, minWidth: 180, flexGrow: 1, maxWidth: 360 }}>
              <TextInput
                placeholder="Search van stock loads..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.currentTarget.value)}
                leftSection={<IconSearch size={16} stroke={1.5} color="#800020" />}
                rightSection={
                  searchQuery ? (
                    <CloseButton size="sm" aria-label="Clear search" onClick={() => setSearchQuery('')} />
                  ) : null
                }
                radius={10}
                size="sm"
              />
            </Box>

            <Button
              color="burgundy"
              radius={10}
              onClick={handleOpenForm}
              leftSection={<IconPlus size={16} />}
            >
              Add New
            </Button>
          </Group>
        )}
      </Group>

      {/* Seamless Top Slide-Down Loading Form */}
      {formOpened && (
        <Paper
          p="lg"
          radius="md"
          withBorder
          style={{
            backgroundColor: '#ffffff',
            borderColor: '#e2e8f0',
            borderLeft: '5px solid #800020',
            boxShadow: '0 4px 16px rgba(128, 0, 32, 0.06)'
          }}
        >
          <Group justify="space-between" align="flex-start" mb="md">
            <div>
              <Text fw={700} style={{ color: '#800020', fontSize: 16 }}>
                {editingNote ? `Edit Delivery Note: ${editingNote.DeliveryNoteNo}` : 'New Delivery Note'}
              </Text>
              <Text size="xs" c="dimmed">
                {editingNote
                  ? 'Modify allocation, date, or loaded cylinder quantities.'
                  : 'Select the location and allocate cylinder quantities from Central Godown.'}
              </Text>
            </div>
            <CloseButton size="md" onClick={handleCloseForm} />
          </Group>

          <Stack gap="md">
            <SimpleGrid cols={{ base: 1, sm: 4 }} spacing="sm">
              <Select
                label="Dispatch From Godown"
                data={godowns.map((g: any) => ({
                  value: String(g.GodownId),
                  label: g.GodownName.includes('(Central)') || !g.IsCentral ? g.GodownName : `${g.GodownName} (Central)`
                }))}
                value={selectedGodownId}
                onChange={(val) => {
                  if (val) {
                    setSelectedGodownId(val);
                  }
                }}
                searchable
                required
              />
              <Select
                label="Select location"
                placeholder="Pick Vehicle • Driver (Route) or Target Godown"
                data={allocationOptions}
                value={selectedAllocation}
                onChange={setSelectedAllocation}
                searchable
                clearable
                required
              />
              <DateInputDDMMYY
                label="Loading Date"
                value={deliveryDate}
                onChange={(val) => handleDateChange(val)}
                required
              />
              <TextInput
                label="Remarks"
                placeholder="e.g. Morning 7:00 AM shift delivery load"
                value={remarks}
                onChange={(e) => setRemarks(e.currentTarget.value)}
              />
            </SimpleGrid>

            <Divider
              label={
                <Group gap={8}>
                  <Text size="xs" fw={700} style={{ color: '#800020' }}>
                    Items to Load from Godown
                  </Text>
                  {currentLoadingTotal > 0 && (
                    <Badge
                      size="xs"
                      style={{ backgroundColor: '#800020', color: '#ffffff', fontWeight: 700 }}
                    >
                      {currentLoadingTotal}
                    </Badge>
                  )}
                </Group>
              }
              labelPosition="left"
            />

            {/* Cylinders Loading Grid */}
            <Stack gap="xs">
              {loadingLines.map((line, idx) => (
                <Group key={idx} align="flex-end" wrap="nowrap" gap="sm">
                  <Box style={{ flex: 3 }}>
                    <Select
                      label={idx === 0 ? 'Product' : undefined}
                      placeholder="Choose Product"
                      data={[...godownStock]
                        .sort((a: any, b: any) => {
                          const aName = String(a.ProductName || '').toLowerCase();
                          const bName = String(b.ProductName || '').toLowerCase();
                          const aIsCyl = aName.includes('cylinder') || aName.includes('lpg') || aName.includes('kg');
                          const bIsCyl = bName.includes('cylinder') || bName.includes('lpg') || bName.includes('kg');
                          if (aIsCyl !== bIsCyl) return aIsCyl ? -1 : 1;
                          const aHasStock = Number(a.AvailableGodownQty || 0) > 0;
                          const bHasStock = Number(b.AvailableGodownQty || 0) > 0;
                          if (aHasStock !== bHasStock) return aHasStock ? -1 : 1;
                          return aName.localeCompare(bName);
                        })
                        .map((p: any) => ({
                          value: String(p.ProductId),
                          label: p.ProductName
                        }))}
                      value={line.ProductId > 0 ? String(line.ProductId) : null}
                      onChange={(val) => handleProductChange(idx, val)}
                      searchable
                      renderOption={({ option }) => {
                        const p = godownStock.find((item: any) => String(item.ProductId) === option.value);
                        const origLine = editingNote?.lines?.find((l) => l.Product === p?.ProductId);
                        const origQty = origLine ? Number(origLine.Quantity) : 0;
                        const stock = p ? Number(p.AvailableGodownQty) + origQty : 0;
                        return (
                          <Group justify="space-between" wrap="nowrap" style={{ width: '100%' }}>
                            <Text size="sm">{option.label}</Text>
                            <Group gap={4} wrap="nowrap">
                              <Text size="xs" c="dimmed">In Stock:</Text>
                              <Text size="xs" fw={700} c="#800020">{stock}</Text>
                            </Group>
                          </Group>
                        );
                      }}
                      rightSection={
                        line.ProductId > 0 && line.AvailableGodownQty !== undefined ? (
                          <Group gap={4} mr="xs" wrap="nowrap">
                            <Text size="xs" c="dimmed">In Stock:</Text>
                            <Text size="xs" fw={700} c="#800020">
                              {line.AvailableGodownQty}
                            </Text>
                          </Group>
                        ) : null
                      }
                      rightSectionWidth={line.ProductId > 0 ? 130 : undefined}
                      rightSectionPointerEvents="none"
                    />
                  </Box>
                  <Box style={{ width: 140 }}>
                    <NumberInput
                      label={idx === 0 ? 'Load Qty' : undefined}
                      placeholder="Qty"
                      min={0}
                      max={line.AvailableGodownQty !== undefined ? line.AvailableGodownQty : undefined}
                      value={line.Quantity || ''}
                      onChange={(val) => handleQtyChange(idx, Number(val) || 0)}
                    />
                  </Box>
                  <Group gap={6} align="flex-end" wrap="nowrap">
                    <Tooltip label="Add another product" withArrow>
                      <ActionIcon
                        color="burgundy"
                        radius={8}
                        size={36}
                        onClick={handleAddLine}
                      >
                        <IconPlus size={18} />
                      </ActionIcon>
                    </Tooltip>

                    {loadingLines.length > 1 ? (
                      <Tooltip label="Remove product" withArrow>
                        <ActionIcon
                          color="red"
                          variant="subtle"
                          radius={8}
                          size={36}
                          onClick={() => handleRemoveLine(idx)}
                        >
                          <IconTrash size={18} />
                        </ActionIcon>
                      </Tooltip>
                    ) : (
                      <Box style={{ width: 36 }} />
                    )}
                  </Group>
                </Group>
              ))}
            </Stack>

            <Group justify="flex-end" mt="md" gap="sm">
              <Button variant="default" onClick={handleCloseForm} radius={10}>
                Cancel
              </Button>
              <Button
                color="burgundy"
                onClick={() => saveMutation.mutate()}
                loading={saveMutation.isPending}
                radius={10}
              >
                {editingNote ? 'Save Changes' : 'Confirm Loading & Transfer Stock'}
              </Button>
            </Group>
          </Stack>
        </Paper>
      )}

      {/* Below Data: Summary Cards & Table (hidden when form is open, only the form shows) */}
      {!formOpened && (
        <>
          {/* Summary Cards */}
          <SimpleGrid cols={{ base: 1, sm: 3 }} spacing="md">
            {/* Card 1: Total Van Loads */}
            <Paper
              p="md"
              radius="md"
              withBorder
              style={{
                backgroundColor: '#ffffff',
                borderColor: '#e2e8f0',
                boxShadow: '0 1px 3px rgba(0,0,0,0.02)'
              }}
            >
              <Group justify="space-between" align="flex-start" wrap="nowrap">
                <Stack gap={2}>
                  <Text size="xs" fw={600} c="#64748b" tt="uppercase" style={{ letterSpacing: '0.5px', fontSize: 11 }}>
                    Total Delivery Notes
                  </Text>
                  <Text fw={700} style={{ color: '#0f172a', fontSize: 24, letterSpacing: '-0.02em', lineHeight: 1.2 }}>
                    {deliveryNotes.length}
                  </Text>
                  <Text size="xs" c="dimmed">
                    {deliveryNotes.filter((d) => d.Status === 'LOADED').length} active • {deliveryNotes.filter((d) => d.Status === 'COMPLETED' || d.Status === 'SETTLED').length} settled
                  </Text>
                </Stack>
                <IconClipboardList size={26} color="#800020" stroke={1.5} />
              </Group>
            </Paper>

            {/* Card 2: Total Cylinders Loaded */}
            <Paper
              p="md"
              radius="md"
              withBorder
              style={{
                backgroundColor: '#ffffff',
                borderColor: '#e2e8f0',
                boxShadow: '0 1px 3px rgba(0,0,0,0.02)'
              }}
            >
              <Group justify="space-between" align="flex-start" wrap="nowrap">
                <Stack gap={2}>
                  <Text size="xs" fw={600} c="#64748b" tt="uppercase" style={{ letterSpacing: '0.5px', fontSize: 11 }}>
                    Total Stocks Loaded
                  </Text>
                  <Text fw={700} style={{ color: '#0f172a', fontSize: 24, letterSpacing: '-0.02em', lineHeight: 1.2 }}>
                    {Number(totalLoadedCylinders)}
                  </Text>
                  <Text size="xs" c="dimmed">
                    Full cylinders dispatched
                  </Text>
                </Stack>
                <IconPackage size={26} color="#800020" stroke={1.5} />
              </Group>
            </Paper>

            {/* Card 3: Active Van Routes */}
            <Paper
              p="md"
              radius="md"
              withBorder
              style={{
                backgroundColor: '#ffffff',
                borderColor: '#e2e8f0',
                boxShadow: '0 1px 3px rgba(0,0,0,0.02)'
              }}
            >
              <Group justify="space-between" align="flex-start" wrap="nowrap">
                <Stack gap={2}>
                  <Text size="xs" fw={600} c="#64748b" tt="uppercase" style={{ letterSpacing: '0.5px', fontSize: 11 }}>
                    Active Van Routes
                  </Text>
                  <Text fw={700} style={{ color: '#0f172a', fontSize: 24, letterSpacing: '-0.02em', lineHeight: 1.2 }}>
                    {allocations.length}
                  </Text>
                  <Text size="xs" c="dimmed">
                    Vehicles ready on routes
                  </Text>
                </Stack>
                <IconBuildingFactory2 size={26} color="#800020" stroke={1.5} />
              </Group>
            </Paper>
          </SimpleGrid>

          {/* Date & Godown Filters Toolbar */}
          <Paper
            p="sm"
            radius="md"
            withBorder
            style={{
              backgroundColor: '#ffffff',
              borderColor: '#e2e8f0',
              boxShadow: '0 1px 3px rgba(0,0,0,0.02)'
            }}
          >
            <Group justify="space-between" align="center" wrap="wrap" gap="sm">
              <Group gap="xs" align="center" wrap="wrap">
                <Text size="xs" fw={700} c="#475569" tt="uppercase" style={{ letterSpacing: '0.5px' }}>
                  Date Filter:
                </Text>
                <SegmentedControl
                  size="xs"
                  radius="xl"
                  color="burgundy"
                  transitionDuration={250}
                  transitionTimingFunction="cubic-bezier(0.16, 1, 0.3, 1)"
                  value={dateFilter}
                  onChange={(val) => setDateFilter(val as any)}
                  data={[
                    { label: 'All', value: 'all' },
                    { label: 'Today', value: 'today' },
                    { label: 'This Week', value: 'this_week' },
                    { label: 'This Month', value: 'this_month' },
                    { label: 'Custom', value: 'custom' },
                  ]}
                  styles={{
                    root: {
                      backgroundColor: '#f1f5f9',
                      border: '1px solid #e2e8f0',
                      padding: 3,
                      borderRadius: 9999,
                      boxShadow: 'inset 0 1px 2px rgba(0,0,0,0.04)',
                    },
                    control: {
                      border: 'none',
                    },
                    indicator: {
                      backgroundColor: '#800020',
                      borderRadius: 9999,
                      boxShadow: '0 2px 4px rgba(128, 0, 32, 0.25)',
                      border: 'none',
                      outline: 'none',
                    },
                    label: {
                      fontSize: 12,
                      fontWeight: 600,
                      padding: '5px 14px',
                      transition: 'color 150ms ease, font-weight 150ms ease',
                    },
                  }}
                />

                {dateFilter === 'custom' && (
                  <Group gap="xs" align="center">
                    <Box style={{ width: 130 }}>
                      <DateInputDDMMYY
                        placeholder="From Date"
                        value={customStartDate}
                        onChange={(val) => setCustomStartDate(val)}
                      />
                    </Box>
                    <Text size="xs" c="dimmed">to</Text>
                    <Box style={{ width: 130 }}>
                      <DateInputDDMMYY
                        placeholder="To Date"
                        value={customEndDate}
                        onChange={(val) => setCustomEndDate(val)}
                      />
                    </Box>
                  </Group>
                )}
              </Group>

              <Group gap="xs" align="center">
                {godowns.length > 1 && (
                  <Select
                    size="xs"
                    radius="md"
                    placeholder="All Godowns"
                    value={selectedGodownFilter}
                    onChange={(val) => setSelectedGodownFilter(val || 'all')}
                    data={[
                      { value: 'all', label: 'All Godowns' },
                      ...godowns.map((g: any) => ({ value: String(g.GodownId), label: g.GodownName }))
                    ]}
                    style={{ width: 160 }}
                  />
                )}
                <Badge variant="light" color="gray" size="sm">
                  {filteredNotes.length} {filteredNotes.length === 1 ? 'Note' : 'Notes'}
                </Badge>
              </Group>
            </Group>
          </Paper>

          {/* Table */}
          <Paper radius="md" withBorder style={{ overflow: 'hidden', backgroundColor: '#ffffff', borderColor: '#e2e8f0', boxShadow: '0 1px 3px rgba(0,0,0,0.02)' }}>
            {isLoading ? (
              <Center p="xl"><Loader color="burgundy" /></Center>
            ) : filteredNotes.length === 0 ? (
              <Center p="xl">
                <Text c="dimmed" size="sm">No delivery notes found. Click "Load Van Stock" to create one.</Text>
              </Center>
            ) : (
              <Table highlightOnHover verticalSpacing="sm" horizontalSpacing="md">
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>DN NO</Table.Th>
                    <Table.Th>DATE</Table.Th>
                    <Table.Th>ROUTE</Table.Th>
                    <Table.Th>VEHICLE</Table.Th>
                    <Table.Th>DRIVER</Table.Th>
                    <Table.Th style={{ textAlign: 'center' }}>TOTAL STOCKS</Table.Th>
                    <Table.Th>REMARKS</Table.Th>
                    <Table.Th style={{ textAlign: 'center', whiteSpace: 'nowrap', minWidth: 100 }}>STATUS</Table.Th>
                    <Table.Th style={{ textAlign: 'center', whiteSpace: 'nowrap', minWidth: 90 }}>ACTIONS</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {paginatedNotes.map((dn) => (
                    <Table.Tr key={dn.DeliveryNoteId}>
                      <Table.Td fw={700} style={{ color: '#800020', fontSize: 13 }}>
                        {dn.DeliveryNoteNo}
                      </Table.Td>
                      <Table.Td style={{ fontSize: 13, color: '#334155' }}>
                        {formatDateDDMMYY(dn.DeliveryDate)}
                      </Table.Td>
                      <Table.Td>
                        {dn.is_godown_transfer ? (
                          <Badge size="xs" variant="light" color="burgundy" radius="sm">
                            Godown Transfer
                          </Badge>
                        ) : (
                          <Text size="sm" fw={600} c="#0f172a">{dn.route_name || '-'}</Text>
                        )}
                      </Table.Td>
                      <Table.Td>
                        <Text size="sm" fw={600} c="#0f172a">
                          {dn.is_godown_transfer ? `${dn.target_godown_name || dn.vehicle_number || 'Godown'}` : (dn.vehicle_number || '-')}
                        </Text>
                      </Table.Td>
                      <Table.Td>
                        <Text size="sm" c="#334155">
                          {dn.is_godown_transfer ? 'Direct Transfer' : (dn.driver_name || '-')}
                        </Text>
                      </Table.Td>
                      <Table.Td style={{ textAlign: 'center', fontWeight: 800, fontSize: 14, color: '#800020' }}>
                        {Number(dn.total_cylinders)}
                      </Table.Td>
                      <Table.Td>
                        <Text size="xs" c="dimmed" truncate style={{ maxWidth: 180 }}>
                          {dn.Remarks || '-'}
                        </Text>
                      </Table.Td>
                      <Table.Td style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
                        <Badge
                          variant="light"
                          color="burgundy"
                          size="sm"
                          radius="sm"
                          styles={{
                            root: {
                              backgroundColor: '#fdf2f4',
                              borderColor: '#fbcfe8',
                              borderWidth: 1,
                              borderStyle: 'solid',
                              color: '#800020',
                              fontWeight: 700,
                              letterSpacing: '0.4px',
                              padding: '0 8px',
                              overflow: 'visible'
                            },
                            label: {
                              overflow: 'visible',
                              textOverflow: 'clip',
                              whiteSpace: 'nowrap'
                            }
                          }}
                        >
                          {dn.Status === 'COMPLETED' ? 'COMPLETED' : dn.Status}
                        </Badge>
                      </Table.Td>
                      <Table.Td style={{ textAlign: 'center' }}>
                        <Group gap={4} justify="center" wrap="nowrap">
                          <Tooltip label="Print Loading Note / Challan PDF" withArrow position="top">
                            <ActionIcon
                              variant="subtle"
                              color="burgundy"
                              onClick={() => {
                                window.open(`${apiClient.defaults.baseURL}/delivery-notes/${dn.DeliveryNoteId}/pdf/?_t=${Date.now()}`, '_blank');
                              }}
                              styles={{ root: { color: '#800020' } }}
                            >
                              <IconPrinter size={16} />
                            </ActionIcon>
                          </Tooltip>

                          {dn.Status === 'COMPLETED' || dn.Status === 'SETTLED' ? (
                            <>
                              <Tooltip label="Shift settled & cylinders unloaded to Godown — Note is finalized" withArrow>
                                <Badge
                                  size="xs"
                                  variant="outline"
                                  styles={{
                                    root: {
                                      borderColor: '#cbd5e1',
                                      color: '#64748b',
                                      fontWeight: 600
                                    }
                                  }}
                                >
                                  Settled
                                </Badge>
                              </Tooltip>
                              <Tooltip label="Delete & Reverse Stock" withArrow>
                                <ActionIcon
                                  color="red"
                                  variant="subtle"
                                  onClick={() => setDeleteTarget({ id: dn.DeliveryNoteId, no: dn.DeliveryNoteNo })}
                                >
                                  <IconTrash size={16} />
                                </ActionIcon>
                              </Tooltip>
                            </>
                          ) : (
                            <>
                              <Tooltip label="Edit Delivery Note" withArrow>
                                <ActionIcon
                                  color="burgundy"
                                  variant="subtle"
                                  onClick={() => handleEdit(dn)}
                                >
                                  <IconPencil size={16} />
                                </ActionIcon>
                              </Tooltip>
                              <Tooltip label="Delete & Reverse Stock" withArrow>
                                <ActionIcon
                                  color="red"
                                  variant="subtle"
                                  onClick={() => setDeleteTarget({ id: dn.DeliveryNoteId, no: dn.DeliveryNoteNo })}
                                >
                                  <IconTrash size={16} />
                                </ActionIcon>
                              </Tooltip>
                            </>
                          )}
                        </Group>
                      </Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            )}
            {!isLoading && (
              <TablePagination
                totalItems={filteredNotes.length}
                currentPage={currentPage}
                pageSize={PAGE_SIZE}
                onChange={setCurrentPage}
                label="delivery notes"
              />
            )}
          </Paper>
        </>
      )}

      {/* Delete Confirmation Modal */}
      {deleteTarget && (
        <DeleteConfirmModal
          opened={true}
          onClose={() => setDeleteTarget(null)}
          onConfirm={() => deleteMutation.mutate(deleteTarget.id)}
          title="Delete Van Load"
          itemName={deleteTarget.no}
          loading={deleteMutation.isPending}
        />
      )}
    </Stack>
  );
};
