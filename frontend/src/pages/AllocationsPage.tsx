import React, { useState, useMemo, useEffect } from 'react';
import {
  Title,
  Paper,
  TextInput,
  Select,
  Button,
  Group,
  Stack,
  Table,
  Badge,
  Loader,
  Center,
  Text,
  Collapse,
  SimpleGrid,
  CloseButton,
  Alert,
  ActionIcon,
  Box,
  Transition,
  Tooltip,
  Modal,
  Divider } from '@mantine/core';
import { IconPencil, IconTrash, IconAlertCircle, IconSearch, IconArrowLeft, IconPlus, IconBuildingBank, IconCreditCard } from '@tabler/icons-react';
import { useNavigate } from 'react-router-dom';
import { useForm, Controller, useWatch  } from 'react-hook-form';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { notifications } from '@mantine/notifications';
import { apiClient } from '../api/client';
import { DeleteConfirmModal } from '../components/DeleteConfirmModal';
import { TablePagination } from '../components/TablePagination';

interface AllocationItem {
  RouteVehicleDriverId: number;
  Route: number;
  Vehicle: number;
  Driver: number;
  PaymentGroup?: number | null;
  RouteName: string;
  VehicleNumber: string;
  DriverName: string;
  PaymentGroupName?: string | null;
  payment_group_name?: string | null;
  AssignmentDate?: string;
  Narration?: string;
  IsActive: boolean;
}

interface AllocationFormValues {
  Route: string;
  Vehicle: string;
  Driver: string;
  PaymentGroup: string;
  AssignmentDate: string;
  Narration: string;
}

const defaultAllocationValues: AllocationFormValues = {
  Route: '',
  Vehicle: '',
  Driver: '',
  PaymentGroup: '',
  AssignmentDate: new Date().toISOString().split('T')[0],
  Narration: '' };

export const AllocationsPage: React.FC = () => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [formOpened, setFormOpened] = useState(false);
  const [editingAllocation, setEditingAllocation] = useState<AllocationItem | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<{ id: number; name: string } | null>(null);
  const [searchQuery, setSearchQuery] = useState('');

  // 1. Fetch allocations (filtered to operational vans & routes)
  const { data: allocations = [], isLoading } = useQuery<AllocationItem[]>({
    queryKey: ['allocations'],
    queryFn: async () => {
      const res = await apiClient.get<any>('/allocations/');
      const list = Array.isArray(res.data) ? res.data : (res.data?.results || []);
      return list.filter((a: any) => {
        const v = (a.VehicleNumber || '').toLowerCase();
        const r = (a.RouteName || '').toLowerCase();
        const d = (a.DriverName || '').toLowerCase();
        return !v.includes('godown') && !r.includes('godown') && !d.includes('godown');
      });
    } });

  // Client-side search filter
  const filteredAllocations = useMemo(() => {
    const q = searchQuery.toLowerCase().trim();
    if (!q) return allocations;
    return allocations.filter((a) =>
      (a.RouteName && a.RouteName.toLowerCase().includes(q)) ||
      (a.VehicleNumber && a.VehicleNumber.toLowerCase().includes(q)) ||
      (a.DriverName && a.DriverName.toLowerCase().includes(q)) ||
      (a.Narration && a.Narration.toLowerCase().includes(q))
    );
  }, [allocations, searchQuery]);

  const PAGE_SIZE = 50;
  const [currentPage, setCurrentPage] = useState(1);

  useEffect(() => {
    setCurrentPage(1);
  }, [searchQuery]);

  const paginatedAllocations = useMemo(() => {
    const start = (currentPage - 1) * PAGE_SIZE;
    return filteredAllocations.slice(start, start + PAGE_SIZE);
  }, [filteredAllocations, currentPage]);

  // 2. Fetch dropdown options (Routes, Vehicles, Drivers)
  const { data: routes = [] } = useQuery<any[]>({
    queryKey: ['routes'],
    queryFn: async () => {
      const res = await apiClient.get('/routes/');
      return Array.isArray(res.data) ? res.data : (res.data?.results || []);
    } });

  const { data: vehicles = [] } = useQuery<any[]>({
    queryKey: ['vehicles'],
    queryFn: async () => {
      const res = await apiClient.get('/vehicles/');
      return Array.isArray(res.data) ? res.data : (res.data?.results || []);
    } });

  const { data: drivers = [] } = useQuery<any[]>({
    queryKey: ['drivers'],
    queryFn: async () => {
      const res = await apiClient.get('/drivers/');
      return Array.isArray(res.data) ? res.data : (res.data?.results || []);
    } });
    const { data: users = [] } = useQuery<any[]>({
    queryKey: ['users'],
    queryFn: async () => {
      const res = await apiClient.get('/users/');
      return Array.isArray(res.data) ? res.data : (res.data?.results || []);
    } });

  // 2b. Fetch Payment Groups
  const { data: paymentGroups = [] } = useQuery<any[]>({
    queryKey: ['payment-groups'],
    queryFn: async () => {
      const res = await apiClient.get('/payment-groups/');
      return Array.isArray(res.data) ? res.data : (res.data?.results || []);
    }
  });

  const [manageGroupsOpen, setManageGroupsOpen] = useState(false);
  const [newGroupName, setNewGroupName] = useState('');

  const paymentGroupOptions = useMemo(() => {
    return paymentGroups
      .filter((pg: any) => pg.IsActive !== false)
      .map((pg: any) => {
        const bank = pg.BankLedgerName || pg.bank_ledger_name;
        return {
          value: String(pg.PaymentGroupId),
          label: bank ? `${pg.PaymentGroupName} (${bank})` : pg.PaymentGroupName,
        };
      });
  }, [paymentGroups]);

  // 3. Form Setup
  const {
    control,
    register,
    handleSubmit,
    reset,
    formState: { errors, isSubmitting } } = useForm<AllocationFormValues>({
    defaultValues: defaultAllocationValues });
    // Instantly re-evaluate whenever the selected Driver changes
  const selectedDriverId = useWatch({ control, name: 'Driver' });

  // Find if this driver is linked to any staff user
  const selectedDriverUser = selectedDriverId
    ? users.find((u) => u.DriverId && String(u.DriverId) === String(selectedDriverId))
    : null;

  // True only if a driver is chosen AND has NO user account
  const driverHasNoUser = Boolean(selectedDriverId && !selectedDriverUser);

  // Active allocations (excluding currently edited allocation if in edit mode)
  const activeAllocations = useMemo(() => {
    return allocations.filter(
      (a) => a.IsActive && (!editingAllocation || a.RouteVehicleDriverId !== editingAllocation.RouteVehicleDriverId)
    );
  }, [allocations, editingAllocation]);

  const activeVehicleAllocationMap = useMemo(() => {
    const map = new Map<number, AllocationItem>();
    activeAllocations.forEach((a) => map.set(a.Vehicle, a));
    return map;
  }, [activeAllocations]);

  const activeDriverAllocationMap = useMemo(() => {
    const map = new Map<number, AllocationItem>();
    activeAllocations.forEach((a) => map.set(a.Driver, a));
    return map;
  }, [activeAllocations]);

  const activeRouteAllocationMap = useMemo(() => {
    const map = new Map<number, AllocationItem>();
    activeAllocations.forEach((a) => map.set(a.Route, a));
    return map;
  }, [activeAllocations]);

  // Dropdown options with "(Already Allocated)" tag and disabled: true
  const routeOptions = useMemo(() => {
    return routes.map((r) => {
      const active = activeRouteAllocationMap.get(r.RouteId);
      const isAllocated = Boolean(active);
      return {
        value: String(r.RouteId),
        label: isAllocated ? `${r.RouteName} (Already Allocated)` : r.RouteName,
        disabled: isAllocated };
    });
  }, [routes, activeRouteAllocationMap]);

  const vehicleOptions = useMemo(() => {
    return vehicles.map((v) => {
      const active = activeVehicleAllocationMap.get(v.VehicleId);
      const isAllocated = Boolean(active);
      const baseLabel = `${v.VehicleNumber} ${v.VehicleName ? `(${v.VehicleName})` : ''}`.trim();
      return {
        value: String(v.VehicleId),
        label: isAllocated ? `${baseLabel} (Already Allocated)` : baseLabel,
        disabled: isAllocated };
    });
  }, [vehicles, activeVehicleAllocationMap]);

  const driverOptions = useMemo(() => {
    return drivers.map((d) => {
      const active = activeDriverAllocationMap.get(d.DriverId);
      const isAllocated = Boolean(active);
      const baseLabel = `${d.DriverName} (${d.PhoneNumber})`;
      return {
        value: String(d.DriverId),
        label: isAllocated ? `${baseLabel} (Already Allocated)` : baseLabel,
        disabled: isAllocated };
    });
  }, [drivers, activeDriverAllocationMap]);

  // 4. Mutation to create or edit allocation
  const saveMutation = useMutation({
    mutationFn: async (data: AllocationFormValues) => {
      const payload: any = {
        Route: parseInt(data.Route, 10),
        Vehicle: parseInt(data.Vehicle, 10),
        Driver: parseInt(data.Driver, 10),
        PaymentGroup: data.PaymentGroup ? parseInt(data.PaymentGroup, 10) : null,
        AssignmentDate: data.AssignmentDate || null,
        Narration: data.Narration?.trim() || null,
        IsActive: true };

      if (editingAllocation) {
        return apiClient.patch(`/allocations/${editingAllocation.RouteVehicleDriverId}/`, payload);
      }
      return apiClient.post('/allocations/', payload);
    },
    onSuccess: () => {
      notifications.show({
        title: 'Success',
        message: editingAllocation ? 'Allocation updated successfully.' : 'Route, vehicle, and driver allocated successfully.',
        color: 'green' });
      queryClient.invalidateQueries({ queryKey: ['allocations'] });
      reset(defaultAllocationValues);
      setEditingAllocation(null);
      setFormOpened(false);
    },
    onError: (err: any) => {
      const msg = err.response?.data?.detail || 'Failed to save allocation.';
      notifications.show({
        title: 'Error',
        message: msg,
        color: 'red' });
    } });

  const onSubmit = (values: AllocationFormValues) => {
    if (driverHasNoUser) {
      notifications.show({
        title: 'Cannot Save Allocation',
        message: 'The selected driver does not have a user account created yet. Please create a staff user login first.',
        color: 'red' });
      return;
    }
    saveMutation.mutate(values);
  };

  // 5. Mutation to delete allocation
  const deleteMutation = useMutation({
    mutationFn: async (id: number) => {
      return apiClient.delete(`/allocations/${id}/`);
    },
    onSuccess: () => {
      notifications.show({
        title: 'Deleted',
        message: 'Allocation deleted successfully.',
        color: 'green' });
      queryClient.invalidateQueries({ queryKey: ['allocations'] });
    },
    onError: (err: any) => {
      const msg = err.response?.data?.detail || 'Failed to delete allocation.';
      notifications.show({
        title: 'Cannot Delete',
        message: msg,
        color: 'red' });
    } });

  const confirmDelete = () => {
    if (deleteTarget) {
      deleteMutation.mutate(deleteTarget.id, {
        onSettled: () => setDeleteTarget(null) });
    }
  };

  const handleCloseForm = () => {
    setFormOpened(false);
    setEditingAllocation(null);
    reset(defaultAllocationValues);
  };

  // Helper: start editing an allocation
  const handleEdit = (item: AllocationItem) => {
    setEditingAllocation(item);
    reset({
      Route: String(item.Route || ''),
      Vehicle: String(item.Vehicle || ''),
      Driver: String(item.Driver || ''),
      PaymentGroup: item.PaymentGroup ? String(item.PaymentGroup) : '',
      AssignmentDate: item.AssignmentDate || new Date().toISOString().split('T')[0],
      Narration: item.Narration || '' });
    setFormOpened(true);
  };

  // Helper: start adding a new allocation
  const handleAddNew = () => {
    if (formOpened && !editingAllocation) {
      handleCloseForm();
      return;
    }
    setEditingAllocation(null);
    reset(defaultAllocationValues);
    setFormOpened(true);
  };

  return (
    <Stack gap="lg">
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
            Allocations
          </Title>
          <Text size="sm" c="dimmed">
            Assign drivers and vehicles to active delivery routes.
          </Text>
        </div>

        {/* Right Actions: Search Bar (left of button) + New Allocation Button */}
        <Group gap="sm" align="center" wrap="wrap" style={{ flexGrow: 1, justifyContent: 'flex-end' }}>
          <Transition mounted={!formOpened} transition="fade" duration={200}>
            {(searchStyles) => (
              <Box style={{ ...searchStyles, width: 280, minWidth: 180, flexGrow: 1, maxWidth: 360 }}>
                <TextInput
                  placeholder="Search allocations..."
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.currentTarget.value)}
                  leftSection={<IconSearch size={16} stroke={1.5} color="#800020" />}
                  rightSection={
                    searchQuery ? (
                      <CloseButton
                        size="sm"
                        aria-label="Clear search"
                        onClick={() => setSearchQuery('')}
                      />
                    ) : null
                  }
                  radius="md"
                  size="sm"
                />
              </Box>
            )}
          </Transition>

          <Transition mounted={!formOpened} transition="fade" duration={200}>
            {(btnStyles) => (
              <Group gap="xs" style={btnStyles}>
                <Button
                  variant="outline"
                  color="burgundy"
                  radius={10}
                  leftSection={<IconCreditCard size={15} />}
                  onClick={() => navigate('/payment-groups')}
                  style={{ borderColor: '#800020', color: '#800020', fontWeight: 600 }}
                >
                  Payment Groups
                </Button>
                <Button color="burgundy" radius={10} onClick={handleAddNew}>
                  + New Allocation
                </Button>
              </Group>
            )}
          </Transition>
        </Group>
      </Group>

      {/* Seamless Form & Table Container - wraps both to eliminate flex gap jumping */}
      <Box>
        {/* Smooth Slide-Down Form Panel */}
        <Collapse expanded={formOpened} transitionDuration={250} transitionTimingFunction="ease">
        <Paper
          p="lg"
          radius="sm"
          withBorder
          style={{
            backgroundColor: '#ffffff',
            borderColor: '#f5c2cb',
            borderLeft: '4px solid #800020' }}
        >
          <Group justify="space-between" align="flex-start" mb="md">
            <div>
              <Text fw={700} style={{ color: '#800020' }}>
                {editingAllocation ? `Edit Allocation #${editingAllocation.RouteVehicleDriverId}` : 'New Allocation Assignment'}
              </Text>
              <Text size="xs" c="dimmed">
                {editingAllocation
                  ? 'Update route, vehicle, and driver assignments.'
                  : 'Pair an active Route, Vehicle, and Driver for distribution.'}
              </Text>
            </div>
            <CloseButton
              size="md"
              onClick={handleCloseForm}
            />
          </Group>

          <form onSubmit={handleSubmit(onSubmit)}>
            <Stack gap="sm">
              <SimpleGrid cols={{ base: 1, sm: 3 }} spacing="sm">
                <Controller
                  name="Route"
                  control={control}
                  rules={{ required: 'Route is required' }}
                  render={({ field }) => (
                    <Select
                      label="Select Route"
                      placeholder="Choose route"
                      data={routeOptions}
                      value={field.value ? String(field.value) : null}
                      onChange={(val) => field.onChange(val || '')}
                      error={errors.Route?.message}
                      required
                      searchable
                      clearable
                      nothingFoundMessage="No route found"
                    />
                  )}
                />

                <Controller
                  name="Vehicle"
                  control={control}
                  rules={{ required: 'Vehicle is required' }}
                  render={({ field }) => (
                    <Select
                      label="Select Vehicle"
                      placeholder="Choose vehicle"
                      data={vehicleOptions}
                      value={field.value ? String(field.value) : null}
                      onChange={(val) => field.onChange(val || '')}
                      error={errors.Vehicle?.message}
                      required
                      searchable
                      clearable
                      nothingFoundMessage="No vehicle found"
                    />
                  )}
                />

                <Controller
                  name="Driver"
                  control={control}
                  rules={{ required: 'Driver is required' }}
                  render={({ field }) => (
                    <Select
                      label="Select Driver"
                      placeholder="Choose driver"
                      data={driverOptions}
                      value={field.value ? String(field.value) : null}
                      onChange={(val) => field.onChange(val || '')}
                      error={errors.Driver?.message}
                      required
                      searchable
                      clearable
                      nothingFoundMessage="No driver found"
                    />
                  )}
                />
              </SimpleGrid>

              {/* Alert if driver is not mapped to a user account */}
              {driverHasNoUser && (
                <Alert
                  color="burgundy"
                  variant="light"
                  radius="sm"
                  icon={<IconAlertCircle size={18} />}
                  title="Action Required: Driver Not Linked to a User Account"
                  styles={{
                    root: {
                      borderColor: '#f5c2cb',
                      borderLeft: '4px solid #800020' },
                    message: { fontSize: '13px' } }}
                >
                  The selected driver cannot be assigned because they do not have a user login account. Please create a staff user for this driver under <b>Staff Users</b> before saving this allocation.
                </Alert>
              )}

              <SimpleGrid cols={{ base: 1, sm: 3 }} spacing="sm">
                <Controller
                  name="PaymentGroup"
                  control={control}
                  render={({ field }) => (
                    <Select
                      label="Payment Group"
                      placeholder="Choose payment group (optional)"
                      data={paymentGroupOptions}
                      value={field.value ? String(field.value) : null}
                      onChange={(val) => field.onChange(val || '')}
                      searchable
                      clearable
                      nothingFoundMessage="No payment groups found"
                    />
                  )}
                />

                <TextInput
                  label="Assignment Date"
                  type="date"
                  {...register('AssignmentDate')}
                />

                <TextInput
                  label="Notes / Narration"
                  placeholder="e.g. Morning shift"
                  {...register('Narration')}
                />
              </SimpleGrid>

              <Group justify="flex-end" mt="md">
                <Button
                  variant="default"
                  onClick={handleCloseForm}
                >
                  Cancel
                </Button>
                <Tooltip
                  label="Cannot save: Selected driver has no staff user account"
                  disabled={!driverHasNoUser}
                  withArrow
                  position="top"
                >
                  <span>
                    <Button
                      type="submit"
                      color="burgundy"
                      disabled={driverHasNoUser}
                      loading={isSubmitting || saveMutation.isPending}
                      style={{
                        cursor: driverHasNoUser ? 'not-allowed' : 'pointer',
                        opacity: driverHasNoUser ? 0.45 : 1 }}
                    >
                      {editingAllocation ? 'Save Changes' : 'Save Allocation'}
                    </Button>
                  </span>
                </Tooltip>
              </Group>
            </Stack>
          </form>
        </Paper>
      </Collapse>

      {/* Animated Allocations Table */}
      <Transition mounted={!formOpened} transition="fade" duration={250} timingFunction="ease">
        {(styles) => (
          <Paper radius="sm" withBorder style={{ ...styles, backgroundColor: '#ffffff', borderColor: '#e2e8f0', overflow: 'hidden' }}>
          {isLoading ? (
            <Center p="xl">
              <Loader color="burgundy" />
            </Center>
          ) : allocations.length === 0 ? (
            <Center p="xl">
              <Text c="dimmed" size="sm">
                No allocations created yet. Click "+ New Allocation" above to assign a Route, Vehicle, and Driver.
              </Text>
            </Center>
          ) : filteredAllocations.length === 0 ? (
            <Center p="xl">
              <Stack align="center" gap="xs">
                <Text c="dimmed" size="sm">
                  No allocations match "{searchQuery}".
                </Text>
                <Button variant="subtle" size="xs" color="burgundy" onClick={() => setSearchQuery('')}>
                  Clear Search
                </Button>
              </Stack>
            </Center>
          ) : (
            <Table.ScrollContainer minWidth={750}>
              <Table highlightOnHover>
                <Table.Thead>
                  <Table.Tr>
                    <Table.Th>Route</Table.Th>
                    <Table.Th>Vehicle</Table.Th>
                    <Table.Th>Driver</Table.Th>
                    <Table.Th>Payment Group</Table.Th>
                    <Table.Th>Assignment Date</Table.Th>
                    <Table.Th>Notes</Table.Th>
                    <Table.Th style={{ textAlign: 'center', width: 100, minWidth: 95 }}>Status</Table.Th>
                    <Table.Th style={{ textAlign: 'right', width: 90, minWidth: 85 }}>Actions</Table.Th>
                  </Table.Tr>
                </Table.Thead>
                <Table.Tbody>
                  {paginatedAllocations.map((a) => (
                    <Table.Tr key={a.RouteVehicleDriverId}>
                      <Table.Td style={{ fontWeight: 600 }}>{a.RouteName || `Route #${a.Route}`}</Table.Td>
                      <Table.Td>{a.VehicleNumber || `Vehicle #${a.Vehicle}`}</Table.Td>
                      <Table.Td>{a.DriverName || `Driver #${a.Driver}`}</Table.Td>
                      <Table.Td>
                        {a.PaymentGroupName || (a as any).payment_group_name ? (
                          <Group gap={6} wrap="nowrap">
                            <Badge size="sm" variant="light" color="burgundy" style={{ fontWeight: 600 }}>
                              {a.PaymentGroupName || (a as any).payment_group_name}
                            </Badge>
                            {(a as any).BankLedgerName || (a as any).bank_ledger_name ? (
                              <Badge
                                size="xs"
                                variant="outline"
                                color="gray"
                                leftSection={<IconBuildingBank size={11} color="#800020" />}
                                styles={{ root: { fontWeight: 600, color: '#334155', borderColor: '#cbd5e1' } }}
                              >
                                {(a as any).BankLedgerName || (a as any).bank_ledger_name}
                              </Badge>
                            ) : null}
                          </Group>
                        ) : (
                          <Text size="xs" c="dimmed">—</Text>
                        )}
                      </Table.Td>
                      <Table.Td>{a.AssignmentDate || '-'}</Table.Td>
                      <Table.Td>{a.Narration || '-'}</Table.Td>
                      <Table.Td style={{ textAlign: 'center', whiteSpace: 'nowrap' }}>
                        <Badge
                          size="sm"
                          variant="outline"
                          styles={{
                            root: { overflow: 'visible', paddingLeft: 8, paddingRight: 8 },
                            label: { overflow: 'visible', textOverflow: 'clip', whiteSpace: 'nowrap' } }}
                          style={{
                            borderColor: a.IsActive ? '#800020' : '#dc2626',
                            color: a.IsActive ? '#800020' : '#dc2626',
                            backgroundColor: 'transparent',
                            fontWeight: 600,
                            letterSpacing: '0.3px',
                            minWidth: 72 }}
                        >
                          {a.IsActive ? 'ACTIVE' : 'INACTIVE'}
                        </Badge>
                      </Table.Td>
                      <Table.Td style={{ textAlign: 'right' }}>
                        <Group gap={4} justify="flex-end" wrap="nowrap">
                          <ActionIcon
                            variant="subtle"
                            color="burgundy"
                            size="sm"
                            title="Edit"
                            onClick={() => handleEdit(a)}
                          >
                            <IconPencil size={16} />
                          </ActionIcon>
                          <Tooltip label="Delete Allocation" withArrow position="top">
                            <span>
                              <ActionIcon
                                variant="subtle"
                                color="red"
                                size="sm"
                                onClick={() => {
                                  setDeleteTarget({
                                    id: a.RouteVehicleDriverId,
                                    name: `${a.RouteName} - ${a.DriverName} (${a.VehicleNumber})` });
                                }}
                              >
                                <IconTrash size={16} />
                              </ActionIcon>
                            </span>
                          </Tooltip>
                        </Group>
                      </Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          )}
          {!isLoading && (
            <TablePagination
              totalItems={filteredAllocations.length}
              currentPage={currentPage}
              pageSize={PAGE_SIZE}
              onChange={setCurrentPage}
              label="allocations"
            />
          )}
          </Paper>
        )}
      </Transition>
      </Box>

      {/* Manage Payment Groups Modal */}
      <Modal
        opened={manageGroupsOpen}
        onClose={() => setManageGroupsOpen(false)}
        title={
          <Group gap="xs">
            <Text fw={700} style={{ color: '#800020', fontSize: 16 }}>
              Payment Groups Management
            </Text>
          </Group>
        }
        radius="md"
        size="md"
      >
        <Stack gap="md">
          <Text size="xs" c="dimmed">
            Manage operational Payment Groups for fleet route allocations (table: <code>PaymentGroup</code>).
          </Text>

          <Paper p="sm" withBorder radius="sm" style={{ backgroundColor: '#fdf2f4', borderColor: '#fbcfe8' }}>
            <Group align="flex-end" gap="sm">
              <TextInput
                label="New Payment Group Name"
                placeholder="e.g. Central Fleet Group, North Depo Cash"
                value={newGroupName}
                onChange={(e) => setNewGroupName(e.currentTarget.value)}
                style={{ flexGrow: 1 }}
                size="sm"
              />
              <Button
                color="burgundy"
                size="sm"
                leftSection={<IconPlus size={16} />}
                disabled={!newGroupName.trim()}
                onClick={async () => {
                  if (!newGroupName.trim()) return;
                  try {
                    await apiClient.post('/payment-groups/', { PaymentGroupName: newGroupName.trim(), IsActive: true });
                    setNewGroupName('');
                    queryClient.invalidateQueries({ queryKey: ['payment-groups'] });
                    notifications.show({ title: 'Success', message: 'Payment Group created.', color: 'green' });
                  } catch (err: any) {
                    notifications.show({ title: 'Error', message: err.response?.data?.detail || 'Failed to create payment group.', color: 'red' });
                  }
                }}
              >
                Add
              </Button>
            </Group>
          </Paper>

          <Divider label="Active Payment Groups" labelPosition="left" />

          {paymentGroups.length === 0 ? (
            <Text size="sm" c="dimmed" ta="center" py="md">No payment groups found. Create one above.</Text>
          ) : (
            <Table highlightOnHover withTableBorder>
              <Table.Thead style={{ backgroundColor: '#f8fafc' }}>
                <Table.Tr>
                  <Table.Th>ID</Table.Th>
                  <Table.Th>Payment Group Name</Table.Th>
                  <Table.Th style={{ textAlign: 'center' }}>Status</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {paymentGroups.map((pg: any) => (
                  <Table.Tr key={pg.PaymentGroupId}>
                    <Table.Td style={{ fontFamily: 'monospace', fontSize: 12 }}>#{pg.PaymentGroupId}</Table.Td>
                    <Table.Td fw={600} style={{ color: '#0f172a' }}>{pg.PaymentGroupName}</Table.Td>
                    <Table.Td style={{ textAlign: 'center' }}>
                      <Badge size="xs" variant="outline" color={pg.IsActive !== false ? 'burgundy' : 'gray'}>
                        {pg.IsActive !== false ? 'ACTIVE' : 'INACTIVE'}
                      </Badge>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          )}

          <Group justify="flex-end" mt="sm">
            <Button variant="default" onClick={() => setManageGroupsOpen(false)}>Close</Button>
          </Group>
        </Stack>
      </Modal>

      {/* Custom Delete Confirmation Modal */}
      <DeleteConfirmModal
        opened={!!deleteTarget}
        onClose={() => setDeleteTarget(null)}
        title="Delete Allocation"
        itemType="allocation"
        itemName={deleteTarget?.name}
        loading={deleteMutation.isPending}
        onConfirm={confirmDelete}
      />
    </Stack>
  );
};
