# Product Updates Log (Test Server)

All UI and backend updates applied inside `D:\FUTURE_BACKEND_TEST_SERVER` are tracked here in order. Production (`D:\FUTUREGASBACKEND`) is **not** modified by these updates.

---

## 1. Empty Cylinder Refill Challan PDF — Removed Rate & Valuation
- **Date:** 2026-12-31
- **Type:** PDF / Backend
- **File:** `core/invoice_generator.py` (`generate_receipt_note_pdf`)
- **Problem:** When dispatching empty cylinders outward to a supplier for refilling (`EMPTY CYLINDER REFILL CHALLAN`), the PDF displayed `Purchase Rate (excl. GST)`, `Total Amount`, and `GRAND TOTAL RECEIVED QUANTITY & VALUATION`, which was misleading because returnable empty cylinders have no billing value and are an outward dispatch.
- **Fix:**
  - For `is_supplier_refill == True`, replaced the 5-column table with a clean 3-column quantity-only table: **`Sl no. | Item / Cylinder Description | Empty Qty`**.
  - Updated the totals row to **`TOTAL EMPTY CYLINDERS DISPATCHED | <qty> NOS`**.
  - Kept the normal Godown Inward Receipt Note (`is_supplier_refill == False`) 5-column valuation layout unchanged.

---

## 2. Van to Godown Receipt Note — Live Van Stock Display & Auto-Fill
- **Date:** 2026-12-31
- **Type:** UI / Frontend
- **File:** `frontend/src/pages/ReceiptNotesPage.tsx`
- **Problem:** When creating a **Van to Godown Return** Receipt Note (e.g. unloading a route van at a secondary godown like Thalassery Godown), the product rows started blank with no visibility into how many filled cylinders, empty cylinders, or accessories were currently onboard the selected van.
- **Fix:**
  - Connected the modal to the live `/delivery-notes/van-stock/?allocation_id=<id>` endpoint when a source van is selected in `VAN_TO_GODOWN` mode.
  - Added a **Current Van Stock** summary banner showing live `Full` and `Empty` counts per product (plus a quick **Auto-fill Van Stock** button).
  - Auto-populated the return lines with all products currently having `BalanceQty > 0` or `EmptyQty > 0` (quantities remain editable before saving).
  - Enhanced the product dropdown options to display live `Full` and `Empty` badges for each product on the selected van.

---

## 3. Van to Godown Receipt Note — Loaded / Sold / Unsold Breakdown
- **Date:** 2026-12-31
- **Type:** UI / Frontend
- **File:** `frontend/src/pages/ReceiptNotesPage.tsx`
- **Change:** Expanded the **Current Van Stock** summary banner in `VAN_TO_GODOWN` mode to show **`Loaded • Sold • Unsold • Empty`** counts per product (reading `AllocatedQty`, `DeliveredQty`, `BalanceQty`, and `EmptyQty` from `/delivery-notes/van-stock/`).

---

## 4. Split-Godown Empty Guard for Accessories (`settle()` & `process_receipt_note()`)
- **Date:** 2026-12-31
- **Type:** Backend / Stock Accuracy
- **File:** `core/views.py`
- **Problem:** Caught by exhaustive matrix test — even when `bal_empty` was blocked for accessories, the `godown_splits` loop wrote `GODOWN_RETURN_EMPTY` without checking `is_cylinder_prod` / `is_cyl`.
- **Fix:** Added `if is_cylinder_prod else Decimal('0.00')` in `EndRouteDriverViewSet.settle()` and `if is_cyl else Decimal('0.00')` in `ReceiptNoteViewSet.process_receipt_note()` for split entries.

---

## 5. Block Editing Already-Settled / Approved Shift Sales (`update_sale`)
- **Date:** 2026-12-31
- **Type:** Backend / Data Integrity
- **File:** `core/views.py` (`update_sale`)
- **Problem:** Caught by exhaustive matrix test — `update_sale` only blocked `Status in ['SETTLED', 'APPROVED']`, allowing edits to shift sales marked `Status='COMPLETED'` and `IsApproved=True` after End Allocation settlement.
- **Fix:** Updated the guard to `if sale.IsApproved or str(sale.Status or '').upper() in ['SETTLED', 'APPROVED', 'COMPLETED']:`.

---

## 6. Modularized `core/views.py` (14,824 lines) into `core/views/` Package
- **Date:** 2026-12-31
- **Type:** Refactor / Maintainability
- **Files:** `core/views/` (`__init__.py`, `_shared.py`, `auth_views.py`, `masters.py`, `ledgers.py`, `purchases.py`, `payments.py`, `delivery_notes.py`, `receipt_notes.py`, `end_routes.py`, `sales.py`)
- **Change:** Split the 14,824-line monolith into 10 domain modules plus a backward-compatible `__init__.py` re-export layer so `urls.py`, `signals.py`, and all API endpoints remain unchanged. Fixed 5 cross-module imports discovered by AST scan and verified via full E2E testing (**53/53 PASS**).

---

## 7. Admin Deliveries Modal Payment Mode & Amount Parsing (`delivery_notes.py`)
- **Date:** 2026-12-31
- **Type:** Backend / Admin UI
- **File:** `core/views/delivery_notes.py` (`stock_analysis`)
- **Problem:** Live Flutter Web Admin test revealed `UPI` and `Split` deliveries showing `CASH` and ex-GST amounts (`₹2161`, `₹2203`, `₹2119`) because `stock_analysis` split `StockMovement.Narration` by `' • '` while sales write `' | '`.
- **Fix:** Updated parsing to split by `' | '` when present (falling back to `' • '`).

---

## 8. Admin Stock Tab `PRODUCT INVENTORY BREAKDOWN` Key Mismatch (`app_state.dart`)
- **Date:** 2026-12-31
- **Type:** Flutter / Admin UI
- **File:** `driver_app/lib/providers/app_state.dart`
- **Problem:** Live Flutter Web Admin test showed `0 in stock` for every product even when total filled stock was `490`, because `warehouseItems` read `p['InGodown']` instead of `p['GodownFilledQty']` (and hardcoded `emptyStock: 0`).
- **Fix:** Read `p['GodownFilledQty'] ?? p['InGodown']` and `p['GodownEmptyQty']`.
