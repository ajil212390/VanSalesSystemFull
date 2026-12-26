export type CustomerAlertType =
  | 'delivery_tomorrow'
  | 'delivery_today'
  | 'delivery_overdue'
  | 'credit_tomorrow'
  | 'credit_today'
  | 'credit_overdue'
  | 'vehicle_due_2d'
  | 'vehicle_due_1d'
  | 'vehicle_due_today'
  | 'vehicle_expired';

export interface CustomerAlert {
  id: string;
  customerId: number;
  customerName: string;
  phone: string;
  type: CustomerAlertType;
  category: 'delivery' | 'credit' | 'vehicle';
  title: string;
  message: string;
  dueDate: string; // YYYY-MM-DD
  daysOffset: number; // 2 = in 2 days, 1 = tomorrow, 0 = today, <0 = overdue/expired days
  amount?: number;
  firstSeenAt: number;
}

const READ_STORAGE_KEY = 'fg_customer_notif_read_v1';
const SEEN_STORAGE_KEY = 'fg_customer_notif_seen_v1';
const TWENTY_FOUR_HOURS_MS = 24 * 60 * 60 * 1000;
const CLEANUP_AGE_MS = 7 * 24 * 60 * 60 * 1000;

function readStorageMap(key: string): Record<string, number> {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

function writeStorageMap(key: string, map: Record<string, number>) {
  try {
    const now = Date.now();
    const cleaned: Record<string, number> = {};
    for (const [k, ts] of Object.entries(map)) {
      if (typeof ts === 'number' && now - ts < CLEANUP_AGE_MS) {
        cleaned[k] = ts;
      }
    }
    localStorage.setItem(key, JSON.stringify(cleaned));
  } catch {
    // ignore storage quota errors
  }
}

export function getReadNotificationMap(): Record<string, number> {
  return readStorageMap(READ_STORAGE_KEY);
}

export function markNotificationRead(id: string): Record<string, number> {
  const map = readStorageMap(READ_STORAGE_KEY);
  map[id] = Date.now();
  writeStorageMap(READ_STORAGE_KEY, map);
  return map;
}

export function markAllNotificationsRead(ids: string[]): Record<string, number> {
  const map = readStorageMap(READ_STORAGE_KEY);
  const now = Date.now();
  ids.forEach((id) => {
    map[id] = now;
  });
  writeStorageMap(READ_STORAGE_KEY, map);
  return map;
}

function toLocalDateMidnight(dateInput: Date | string): Date {
  if (typeof dateInput === 'string') {
    const parts = dateInput.split('T')[0].split('-').map(Number);
    if (parts.length === 3 && !parts.some(isNaN)) {
      return new Date(parts[0], parts[1] - 1, parts[2]);
    }
  }
  const d = new Date(dateInput);
  d.setHours(0, 0, 0, 0);
  return d;
}

function formatISODate(d: Date): string {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

export function formatShortDDMMYYYY(isoDate: string): string {
  const parts = isoDate.split('-');
  if (parts.length !== 3) return isoDate;
  return `${parts[2]}/${parts[1]}/${parts[0]}`;
}

export function computeCustomerAlerts(
  ledgers: any[],
  sales: any[],
  payments: any[],
  readMap: Record<string, number>
): CustomerAlert[] {
  if (!Array.isArray(ledgers) || ledgers.length === 0) return [];

  const today = toLocalDateMidnight(new Date());
  const todayISO = formatISODate(today);
  const now = Date.now();

  const seenMap = readStorageMap(SEEN_STORAGE_KEY);
  let seenChanged = false;

  // Map receipts & receipt allocations by customer (same logic as ReceivablesReportPage)
  const receiptsMap = new Map<number, number>();
  const receiptAllocByCustomer = new Map<number, number>();
  payments.forEach((p: any) => {
    if (String(p.Status || '').trim().toUpperCase() !== 'APPROVED') return;
    const pId = Number(p.PartyLedgerId);
    if (p.voucher_type === 'RECEIPT' && pId) {
      receiptsMap.set(pId, (receiptsMap.get(pId) || 0) + Number(p.Amount || 0));
    }
    (p.lines || []).forEach((l: any) => {
      (l.allocations || []).forEach((a: any) => {
        const amt = Number(a.AllocatedAmount || 0);
        if (amt > 0 && pId) {
          receiptAllocByCustomer.set(pId, (receiptAllocByCustomer.get(pId) || 0) + amt);
        }
      });
    });
  });

  // Map sales totals & last sale date per customer
  const salesMap = new Map<number, number>();
  const salesPaidMap = new Map<number, number>();
  const lastSaleDateMap = new Map<number, string>();

  sales.forEach((s: any) => {
    if (s.Status === 'CANCELLED') return;
    const isApproved = s.IsApproved === true || s.is_approved === true || s.Status === 'COMPLETED';
    if (!isApproved) return;
    const cId = Number(s.CustomerLedger);
    if (!cId) return;

    salesMap.set(cId, (salesMap.get(cId) || 0) + Number(s.GrandTotal || 0));
    const advAdj = Number(s.advance_adjusted ?? s.AdvanceAdjusted ?? 0);
    const cashPaid = Math.max(0, Number(s.PaidAmount || 0) - advAdj);
    salesPaidMap.set(cId, (salesPaidMap.get(cId) || 0) + cashPaid);

    const sDate = String(s.SalesDate || '').split('T')[0];
    if (sDate) {
      const prev = lastSaleDateMap.get(cId);
      if (!prev || sDate > prev) {
        lastSaleDateMap.set(cId, sDate);
      }
    }
  });

  const alerts: CustomerAlert[] = [];

  const maybePush = (alertData: Omit<CustomerAlert, 'firstSeenAt'>) => {
    // Skip if already marked as read
    if (readMap[alertData.id]) return;

    let firstSeenAt = seenMap[alertData.id];
    if (!firstSeenAt) {
      firstSeenAt = now;
      seenMap[alertData.id] = firstSeenAt;
      seenChanged = true;
    }

    // Auto-expire after 24 hours from when it first appeared
    if (now - firstSeenAt >= TWENTY_FOUR_HOURS_MS) return;

    alerts.push({ ...alertData, firstSeenAt });
  };

  ledgers.forEach((l: any) => {
    const gName = (l.group_name || l.GroupName || '').toLowerCase();
    const gid = Number(l.GroupId ?? l.Group ?? 0);
    const lName = (l.LedgerName || '').trim().toLowerCase();

    if (
      gid === 22 ||
      gid === 16 ||
      gid === 17 ||
      gName.includes('duties') ||
      gName.includes('tax') ||
      /^(cgst|sgst|igst|gst|tax|round off)/i.test(lName)
    ) {
      return;
    }

    const cId = Number(l.LedgerId);
    const isDebtorGroup = gid === 21 || gName.includes('debtor') || gName.includes('customer');
    const hasSales = salesMap.has(cId);
    if (!isDebtorGroup && !hasSales) return;

    const lastSaleStr = lastSaleDateMap.get(cId);
    if (!lastSaleStr) return;

    const lastSaleDate = toLocalDateMidnight(lastSaleStr);
    const customerName = l.LedgerName || 'Customer';
    const phone = l.PhoneNumber || l.MobileNumber || '';

    // 1. Delivery Frequency Notifications
    const freqDays = Number(l.DeliveryFrequencyDays || 15);
    if (freqDays > 0) {
      const nextDue = new Date(lastSaleDate);
      nextDue.setDate(nextDue.getDate() + freqDays);
      const daysUntil = Math.round((nextDue.getTime() - today.getTime()) / 86400000);
      const nextDueISO = formatISODate(nextDue);

      if (daysUntil === 1) {
        maybePush({
          id: `delivery_tomorrow:${cId}:${todayISO}`,
          customerId: cId,
          customerName,
          phone,
          type: 'delivery_tomorrow',
          category: 'delivery',
          title: 'Delivery Due Tomorrow',
          message: `${customerName} refill cycle (${freqDays}d) is due tomorrow (${formatShortDDMMYYYY(nextDueISO)}).`,
          dueDate: nextDueISO,
          daysOffset: 1,
        });
      } else if (daysUntil === 0) {
        maybePush({
          id: `delivery_today:${cId}:${todayISO}`,
          customerId: cId,
          customerName,
          phone,
          type: 'delivery_today',
          category: 'delivery',
          title: 'Delivery Due Today',
          message: `${customerName} refill is due today (${formatShortDDMMYYYY(nextDueISO)}). Last delivery: ${formatShortDDMMYYYY(lastSaleStr)}.`,
          dueDate: nextDueISO,
          daysOffset: 0,
        });
      } else if (daysUntil < 0) {
        const overdueDays = Math.abs(daysUntil);
        maybePush({
          id: `delivery_overdue:${cId}:${todayISO}`,
          customerId: cId,
          customerName,
          phone,
          type: 'delivery_overdue',
          category: 'delivery',
          title: `Defaulter — ${overdueDays}d Overdue`,
          message: `${customerName} missed refill date (${formatShortDDMMYYYY(nextDueISO)}) by ${overdueDays} day(s).`,
          dueDate: nextDueISO,
          daysOffset: daysUntil,
        });
      }
    }

    // 2. Credit Days Notifications (only when CreditPeriodDays > 0 and receivable > 0)
    const creditDays = Number(l.CreditPeriodDays || 0);
    if (creditDays > 0) {
      const openingBal = Number(l.OpeningBalance || 0);
      const openingType = String(l.OpeningBalanceType || 'DR').toUpperCase();
      const totalBilled = salesMap.has(cId) ? salesMap.get(cId)! : Number(l.DebitBalance || 0);
      const directReceipts = receiptsMap.get(cId) || 0;
      const rawSalesPaid = salesPaidMap.get(cId) || 0;
      const allocatedFromReceipts = receiptAllocByCustomer.get(cId) || 0;
      const netCounterPaid = Math.max(0, rawSalesPaid - allocatedFromReceipts);
      const totalReceived = Math.max(directReceipts + netCounterPaid, Number(l.CreditBalance || 0));
      const opDebit = openingType === 'DR' ? openingBal : -openingBal;
      const receivable = opDebit + totalBilled - totalReceived;

      if (receivable > 0.01) {
        const dueDate = new Date(lastSaleDate);
        dueDate.setDate(dueDate.getDate() + creditDays);
        const daysUntil = Math.round((dueDate.getTime() - today.getTime()) / 86400000);
        const dueISO = formatISODate(dueDate);
        const amtText = `₹${receivable.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

        if (daysUntil === 1) {
          maybePush({
            id: `credit_tomorrow:${cId}:${todayISO}`,
            customerId: cId,
            customerName,
            phone,
            type: 'credit_tomorrow',
            category: 'credit',
            title: 'Credit Days Ending Tomorrow',
            message: `${customerName}'s ${creditDays}-day credit ends tomorrow (${formatShortDDMMYYYY(dueISO)}). Pending: ${amtText}.`,
            dueDate: dueISO,
            daysOffset: 1,
            amount: receivable,
          });
        } else if (daysUntil === 0) {
          maybePush({
            id: `credit_today:${cId}:${todayISO}`,
            customerId: cId,
            customerName,
            phone,
            type: 'credit_today',
            category: 'credit',
            title: 'Credit Days Ending Today',
            message: `${customerName}'s ${creditDays}-day credit ends today (${formatShortDDMMYYYY(dueISO)}). Pending: ${amtText}.`,
            dueDate: dueISO,
            daysOffset: 0,
            amount: receivable,
          });
        } else if (daysUntil < 0) {
          const overdueDays = Math.abs(daysUntil);
          maybePush({
            id: `credit_overdue:${cId}:${todayISO}`,
            customerId: cId,
            customerName,
            phone,
            type: 'credit_overdue',
            category: 'credit',
            title: `Credit Overdue — ${overdueDays}d`,
            message: `${customerName} payment (${amtText}) is overdue by ${overdueDays} day(s) since ${formatShortDDMMYYYY(dueISO)}.`,
            dueDate: dueISO,
            daysOffset: daysUntil,
            amount: receivable,
          });
        }
      }
    }
  });

  if (seenChanged) {
    writeStorageMap(SEEN_STORAGE_KEY, seenMap);
  }

  // Sort: overdue first (most urgent), then due today, then due tomorrow
  return alerts.sort((a, b) => a.daysOffset - b.daysOffset);
}

const VEHICLE_COMPLIANCE_FIELDS: Array<{ key: string; label: string }> = [
  { key: 'RcExpiryDate', label: 'RC' },
  { key: 'InsuranceExpiryDate', label: 'Insurance' },
  { key: 'FitnessExpiryDate', label: 'Fitness' },
  { key: 'PollutionExpiryDate', label: 'Pollution (PUC)' },
];

export function computeVehicleExpiryAlerts(
  vehicles: any[],
  readMap: Record<string, number>
): CustomerAlert[] {
  if (!Array.isArray(vehicles) || vehicles.length === 0) return [];

  const today = toLocalDateMidnight(new Date());
  const todayISO = formatISODate(today);
  const now = Date.now();

  const seenMap = readStorageMap(SEEN_STORAGE_KEY);
  let seenChanged = false;
  const alerts: CustomerAlert[] = [];

  const maybePush = (alertData: Omit<CustomerAlert, 'firstSeenAt'>) => {
    if (readMap[alertData.id]) return;

    let firstSeenAt = seenMap[alertData.id];
    if (!firstSeenAt) {
      firstSeenAt = now;
      seenMap[alertData.id] = firstSeenAt;
      seenChanged = true;
    }

    if (now - firstSeenAt >= TWENTY_FOUR_HOURS_MS) return;
    alerts.push({ ...alertData, firstSeenAt });
  };

  vehicles.forEach((v: any) => {
    if (v.IsActive === false) return;
    const vNum = String(v.VehicleNumber || '').trim();
    const vName = String(v.VehicleName || '').trim();
    if (vNum.toLowerCase().includes('godown') || vName.toLowerCase().includes('godown')) {
      return;
    }
    const vehicleId = Number(v.VehicleId || v.id || 0);
    if (!vehicleId) return;
    const displayName = vNum || vName || `Vehicle #${vehicleId}`;

    VEHICLE_COMPLIANCE_FIELDS.forEach(({ key, label }) => {
      const rawDate = v[key];
      if (!rawDate) return;
      const dateStr = String(rawDate).split('T')[0];
      const expiryDate = toLocalDateMidnight(dateStr);
      if (isNaN(expiryDate.getTime())) return;

      const daysUntil = Math.round((expiryDate.getTime() - today.getTime()) / 86400000);
      const formattedExpiry = formatShortDDMMYYYY(dateStr);

      if (daysUntil === 2) {
        maybePush({
          id: `vehicle_due_2d:${vehicleId}:${key}:${todayISO}`,
          customerId: vehicleId,
          customerName: displayName,
          phone: '',
          type: 'vehicle_due_2d',
          category: 'vehicle',
          title: `${label} Expiring in 2 Days`,
          message: `${displayName} — ${label} expires on ${formattedExpiry}. Please renew soon.`,
          dueDate: dateStr,
          daysOffset: 2,
        });
      } else if (daysUntil === 1) {
        maybePush({
          id: `vehicle_due_1d:${vehicleId}:${key}:${todayISO}`,
          customerId: vehicleId,
          customerName: displayName,
          phone: '',
          type: 'vehicle_due_1d',
          category: 'vehicle',
          title: `${label} Expiring Tomorrow`,
          message: `${displayName} — ${label} expires tomorrow (${formattedExpiry}).`,
          dueDate: dateStr,
          daysOffset: 1,
        });
      } else if (daysUntil === 0) {
        maybePush({
          id: `vehicle_due_today:${vehicleId}:${key}:${todayISO}`,
          customerId: vehicleId,
          customerName: displayName,
          phone: '',
          type: 'vehicle_due_today',
          category: 'vehicle',
          title: `${label} Expires Today`,
          message: `${displayName} — ${label} expires today (${formattedExpiry}). Renew immediately.`,
          dueDate: dateStr,
          daysOffset: 0,
        });
      } else if (daysUntil < 0) {
        const expiredDays = Math.abs(daysUntil);
        maybePush({
          id: `vehicle_expired:${vehicleId}:${key}:${todayISO}`,
          customerId: vehicleId,
          customerName: displayName,
          phone: '',
          type: 'vehicle_expired',
          category: 'vehicle',
          title: `${label} Expired (${expiredDays}d ago)`,
          message: `${displayName} — ${label} expired on ${formattedExpiry} (${expiredDays} day(s) ago).`,
          dueDate: dateStr,
          daysOffset: daysUntil,
        });
      }
    });
  });

  if (seenChanged) {
    writeStorageMap(SEEN_STORAGE_KEY, seenMap);
  }

  return alerts.sort((a, b) => a.daysOffset - b.daysOffset);
}
