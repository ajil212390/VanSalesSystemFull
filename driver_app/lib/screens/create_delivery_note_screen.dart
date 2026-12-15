import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:google_fonts/google_fonts.dart';
import '../providers/app_state.dart';
import '../services/api_service.dart';
import '../widgets/app_toast.dart';

class CreateDeliveryNoteScreen extends StatefulWidget {
  const CreateDeliveryNoteScreen({super.key});

  @override
  State<CreateDeliveryNoteScreen> createState() => _CreateDeliveryNoteScreenState();
}

class _CreateDeliveryNoteScreenState extends State<CreateDeliveryNoteScreen> {
  int _selectedGodownId = 1;
  int? _lockedGodownId;
  int? _selectedAllocId;
  bool _didInit = false;

  bool _isLoadingStock = true;
  bool _isSubmitting = false;
  List<Map<String, dynamic>> _stockItems = [];
  final Map<int, int> _qtyByProduct = {};

  final TextEditingController _productSearchController = TextEditingController();
  String _productQuery = '';
  String _selectedCategory = 'Cylinders';
  final TextEditingController _remarksController = TextEditingController();

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (!_didInit) {
      _didInit = true;
      final state = AppStateProvider.of(context);
      final isAdmin = state.userRole.toLowerCase().contains('admin') || state.userRole.isEmpty;
      _lockedGodownId = (!isAdmin && state.userGodownId != null) ? state.userGodownId : null;

      final godowns = state.adminGodowns;
      int initGodown = _lockedGodownId ??
          (godowns.isNotEmpty
              ? safeInt(
                  godowns.firstWhere(
                    (g) => g['IsCentral'] == true,
                    orElse: () => godowns.first,
                  )['GodownId'],
                )
              : 1);
      if (initGodown <= 0) initGodown = 1;
      _selectedGodownId = initGodown;

      final activeLoaded = _getActiveLoadedAllocIds(state);
      if (state.adminAllocations.isNotEmpty) {
        final firstIdle = state.adminAllocations.firstWhere(
          (a) => !activeLoaded.contains(safeInt(a['RouteVehicleDriverId'])),
          orElse: () => <String, dynamic>{},
        );
        _selectedAllocId = firstIdle.isNotEmpty
            ? safeIntNullable(firstIdle['RouteVehicleDriverId'])
            : null;
      }

      _loadStock(_selectedGodownId);
    }
  }

  @override
  void dispose() {
    _productSearchController.dispose();
    _remarksController.dispose();
    super.dispose();
  }

  Future<void> _loadStock(int godownId) async {
    setState(() => _isLoadingStock = true);
    final items = await ApiService.getGodownStock(godownId);
    if (!mounted) return;

    // Sort cylinders first, then items with available filled stock, then alphabetically
    items.sort((a, b) {
      final aName = (a['ProductName'] ?? '').toString().toLowerCase();
      final bName = (b['ProductName'] ?? '').toString().toLowerCase();
      final aIsCyl = aName.contains('cylinder') || aName.contains('lpg') || aName.contains('kg');
      final bIsCyl = bName.contains('cylinder') || bName.contains('lpg') || bName.contains('kg');
      if (aIsCyl != bIsCyl) return aIsCyl ? -1 : 1;
      final aAvail = _readAvailableQty(a);
      final bAvail = _readAvailableQty(b);
      if ((aAvail > 0) != (bAvail > 0)) {
        return aAvail > 0 ? -1 : 1;
      }
      return aName.compareTo(bName);
    });

    setState(() {
      _stockItems = items;
      _qtyByProduct.clear();
      _isLoadingStock = false;
    });
  }

  int _readAvailableQty(Map<String, dynamic> item) {
    final raw = item['AvailableGodownQty'] ?? item['FilledStock'] ?? item['InGodown'] ?? 0;
    if (raw is num) return raw.toInt();
    return double.tryParse(raw.toString())?.toInt() ?? 0;
  }

  int _readEmptyQty(Map<String, dynamic> item) {
    final raw = item['EmptyGodownQty'] ?? item['EmptyStock'] ?? 0;
    if (raw is num) return raw.toInt();
    return double.tryParse(raw.toString())?.toInt() ?? 0;
  }

  Future<void> _pickGodownSheet(List<Map<String, dynamic>> godowns) async {
    await showModalBottomSheet<void>(
      context: context,
      backgroundColor: Colors.transparent,
      builder: (ctx) {
        return Container(
          decoration: const BoxDecoration(
            color: Colors.white,
            borderRadius: BorderRadius.vertical(top: Radius.circular(22)),
          ),
          padding: EdgeInsets.fromLTRB(16, 10, 16, 20 + MediaQuery.of(ctx).padding.bottom),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Center(
                child: Container(
                  width: 40,
                  height: 4,
                  decoration: BoxDecoration(
                    color: const Color(0xFFCBD5E1),
                    borderRadius: BorderRadius.circular(2),
                  ),
                ),
              ),
              const SizedBox(height: 14),
              Text(
                'Select Source Godown',
                style: GoogleFonts.inter(
                  fontSize: 15.5,
                  fontWeight: FontWeight.w800,
                  color: const Color(0xFF0F172A),
                ),
              ),
              const SizedBox(height: 12),
              ...godowns.map((g) {
                final gid = safeInt(g['GodownId']);
                final rawName = (g['GodownName'] ?? 'Godown #$gid').toString().trim();
                final isCentral = g['IsCentral'] == true;
                final isSelected = gid == _selectedGodownId;

                return Padding(
                  padding: const EdgeInsets.only(bottom: 8),
                  child: InkWell(
                    onTap: () {
                      Navigator.pop(ctx);
                      if (gid != _selectedGodownId) {
                        setState(() => _selectedGodownId = gid);
                        _loadStock(gid);
                      }
                    },
                    borderRadius: BorderRadius.circular(12),
                    child: Container(
                      padding: const EdgeInsets.all(12),
                      decoration: BoxDecoration(
                        color: isSelected ? const Color(0xFFFDF2F4) : const Color(0xFFF8FAFC),
                        borderRadius: BorderRadius.circular(12),
                        border: Border.all(
                          color: isSelected ? const Color(0xFF800020) : const Color(0xFFE2E8F0),
                          width: isSelected ? 1.4 : 1.0,
                        ),
                      ),
                      child: Row(
                        children: [
                          Container(
                            padding: const EdgeInsets.all(8),
                            decoration: BoxDecoration(
                              color: isSelected ? const Color(0xFF800020) : Colors.white,
                              borderRadius: BorderRadius.circular(10),
                            ),
                            child: Icon(
                              Icons.warehouse_rounded,
                              size: 18,
                              color: isSelected ? Colors.white : const Color(0xFF64748B),
                            ),
                          ),
                          const SizedBox(width: 12),
                          Expanded(
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(
                                  rawName,
                                  style: GoogleFonts.inter(
                                    fontSize: 13.5,
                                    fontWeight: FontWeight.w700,
                                    color: const Color(0xFF0F172A),
                                  ),
                                ),
                                const SizedBox(height: 2),
                                Text(
                                  isCentral ? 'Central Storage Hub' : 'Branch Sub-Godown',
                                  style: GoogleFonts.inter(
                                    fontSize: 11.5,
                                    color: const Color(0xFF64748B),
                                  ),
                                ),
                              ],
                            ),
                          ),
                          if (isSelected)
                            const Icon(Icons.check_circle_rounded, color: Color(0xFF800020), size: 20),
                        ],
                      ),
                    ),
                  ),
                );
              }),
            ],
          ),
        );
      },
    );
  }

  Set<int> _getActiveLoadedAllocIds(AppState state) {
    final ids = <int>{};
    for (final note in state.adminRecentNotes) {
      final st = (note['Status'] ?? note['status'] ?? '').toString().toUpperCase();
      if (st == 'LOADED') {
        final rvdId = safeInt(note['RouteVehicleDriver'] ?? note['RouteVehicleDriverId']);
        if (rvdId > 0) ids.add(rvdId);
      }
    }
    for (final van in state.adminVans) {
      final rvdId = safeInt(van['RouteVehicleDriverId'] ?? van['allocation_id']);
      final cyls = safeInt(van['TotalCylinders'] ?? van['BalanceCylinders']);
      final st = (van['Status'] ?? '').toString().toUpperCase();
      if (rvdId > 0 && (cyls > 0 || st == 'LOADED')) {
        ids.add(rvdId);
      }
    }
    return ids;
  }

  Future<void> _pickAllocationSheet(List<Map<String, dynamic>> allocations, Set<int> activeLoadedIds) async {
    String query = '';
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      backgroundColor: Colors.transparent,
      builder: (ctx) {
        return StatefulBuilder(
          builder: (ctx, setSheetState) {
            final filtered = allocations.where((a) {
              if (query.isEmpty) return true;
              final q = query.toLowerCase();
              final rName = (a['route_name'] ?? a['RouteName'] ?? '').toString().toLowerCase();
              final vNum = (a['vehicle_number'] ?? a['VehicleNumber'] ?? '').toString().toLowerCase();
              final dName = (a['driver_name'] ?? a['DriverName'] ?? '').toString().toLowerCase();
              return rName.contains(q) || vNum.contains(q) || dName.contains(q);
            }).toList();

            return Container(
              height: MediaQuery.of(ctx).size.height * 0.72,
              decoration: const BoxDecoration(
                color: Colors.white,
                borderRadius: BorderRadius.vertical(top: Radius.circular(22)),
              ),
              child: Column(
                children: [
                  const SizedBox(height: 10),
                  Container(
                    width: 40,
                    height: 4,
                    decoration: BoxDecoration(
                      color: const Color(0xFFCBD5E1),
                      borderRadius: BorderRadius.circular(2),
                    ),
                  ),
                  Padding(
                    padding: const EdgeInsets.fromLTRB(16, 14, 16, 10),
                    child: TextField(
                      autofocus: false,
                      onChanged: (v) => setSheetState(() => query = v),
                      style: GoogleFonts.inter(fontSize: 13.5, fontWeight: FontWeight.w600),
                      decoration: InputDecoration(
                        hintText: 'Search route, vehicle plate, or driver...',
                        hintStyle: GoogleFonts.inter(fontSize: 13, color: const Color(0xFF94A3B8)),
                        prefixIcon: const Icon(Icons.search_rounded, color: Color(0xFF64748B)),
                        filled: true,
                        fillColor: const Color(0xFFF8FAFC),
                        border: OutlineInputBorder(
                          borderRadius: BorderRadius.circular(12),
                          borderSide: const BorderSide(color: Color(0xFFE2E8F0)),
                        ),
                        enabledBorder: OutlineInputBorder(
                          borderRadius: BorderRadius.circular(12),
                          borderSide: const BorderSide(color: Color(0xFFE2E8F0)),
                        ),
                        contentPadding: const EdgeInsets.symmetric(vertical: 10),
                      ),
                    ),
                  ),
                  Expanded(
                    child: filtered.isEmpty
                        ? Center(
                            child: Text(
                              'No matching allocations found',
                              style: GoogleFonts.inter(fontSize: 13, color: const Color(0xFF64748B)),
                            ),
                          )
                        : ListView.separated(
                            padding: const EdgeInsets.fromLTRB(16, 4, 16, 20),
                            itemCount: filtered.length,
                            separatorBuilder: (_, _) => const SizedBox(height: 8),
                            itemBuilder: (_, idx) {
                              final a = filtered[idx];
                              final aid = safeInt(a['RouteVehicleDriverId']);
                              final rName = (a['route_name'] ?? a['RouteName'] ?? 'Route').toString();
                              final vNum = (a['vehicle_number'] ?? a['VehicleNumber'] ?? 'Van').toString();
                              final dName = (a['driver_name'] ?? a['DriverName'] ?? 'Driver').toString();
                              final isSelected = aid == _selectedAllocId;
                              final isAlreadyLoaded = activeLoadedIds.contains(aid);

                              return Opacity(
                                opacity: isAlreadyLoaded ? 0.52 : 1.0,
                                child: InkWell(
                                  onTap: isAlreadyLoaded
                                      ? null
                                      : () {
                                          setState(() => _selectedAllocId = aid);
                                          Navigator.pop(ctx);
                                        },
                                  borderRadius: BorderRadius.circular(12),
                                  child: Container(
                                    padding: const EdgeInsets.all(12),
                                    decoration: BoxDecoration(
                                      color: isAlreadyLoaded
                                          ? const Color(0xFFF1F5F9)
                                          : (isSelected ? const Color(0xFFFDF2F4) : const Color(0xFFF8FAFC)),
                                      borderRadius: BorderRadius.circular(12),
                                      border: Border.all(
                                        color: isAlreadyLoaded
                                            ? const Color(0xFFE2E8F0)
                                            : (isSelected ? const Color(0xFF800020) : const Color(0xFFE2E8F0)),
                                        width: isSelected ? 1.4 : 1.0,
                                      ),
                                    ),
                                    child: Row(
                                      children: [
                                        Container(
                                          padding: const EdgeInsets.all(8),
                                          decoration: BoxDecoration(
                                            color: isSelected ? const Color(0xFF800020) : Colors.white,
                                            borderRadius: BorderRadius.circular(10),
                                          ),
                                          child: Icon(
                                            Icons.local_shipping_rounded,
                                            size: 18,
                                            color: isSelected
                                                ? Colors.white
                                                : (isAlreadyLoaded ? const Color(0xFF94A3B8) : const Color(0xFF64748B)),
                                          ),
                                        ),
                                        const SizedBox(width: 12),
                                        Expanded(
                                          child: Column(
                                            crossAxisAlignment: CrossAxisAlignment.start,
                                            children: [
                                              Text(
                                                isAlreadyLoaded ? '$vNum • $rName (Loaded)' : '$vNum • $rName',
                                                style: GoogleFonts.inter(
                                                  fontSize: 13.5,
                                                  fontWeight: FontWeight.w700,
                                                  color: isAlreadyLoaded ? const Color(0xFF64748B) : const Color(0xFF0F172A),
                                                ),
                                              ),
                                              const SizedBox(height: 2),
                                              Text(
                                                'Driver: $dName',
                                                style: GoogleFonts.inter(
                                                  fontSize: 11.5,
                                                  color: const Color(0xFF64748B),
                                                ),
                                              ),
                                            ],
                                          ),
                                        ),
                                        if (isSelected && !isAlreadyLoaded)
                                          const Icon(Icons.check_circle_rounded, color: Color(0xFF800020), size: 20),
                                      ],
                                    ),
                                  ),
                                ),
                              );
                            },
                          ),
                  ),
                ],
              ),
            );
          },
        );
      },
    );
  }

  Future<void> _editQuantityDialog(int pid, String productName, int currentQty, int maxAvail) async {
    final ctrl = TextEditingController(text: currentQty > 0 ? '$currentQty' : '');
    final focusNode = FocusNode();
    final quickPresets = [5, 10, 20, maxAvail].where((v) => v > 0 && v <= maxAvail).toSet().toList()..sort();

    final result = await showModalBottomSheet<int>(
      context: context,
      isScrollControlled: true,
      backgroundColor: Colors.transparent,
      sheetAnimationStyle: const AnimationStyle(
        duration: Duration(milliseconds: 280),
        reverseDuration: Duration(milliseconds: 220),
        curve: Curves.easeOutCubic,
        reverseCurve: Curves.easeInCubic,
      ),
      builder: (ctx) {
        Future.delayed(const Duration(milliseconds: 140), () {
          if (ctx.mounted && !focusNode.hasFocus) {
            focusNode.requestFocus();
          }
        });
        return AnimatedPadding(
          duration: const Duration(milliseconds: 180),
          curve: Curves.easeOut,
          padding: EdgeInsets.only(bottom: MediaQuery.of(ctx).viewInsets.bottom),
          child: Container(
            decoration: const BoxDecoration(
              color: Colors.white,
              borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
            ),
            padding: EdgeInsets.fromLTRB(
              20,
              10,
              20,
              18 + MediaQuery.of(ctx).padding.bottom,
            ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Center(
              child: Container(
                width: 40,
                height: 4,
                decoration: BoxDecoration(
                  color: const Color(0xFFCBD5E1),
                  borderRadius: BorderRadius.circular(2),
                ),
              ),
            ),
            const SizedBox(height: 16),
              Row(
                children: [
                  Container(
                    padding: const EdgeInsets.all(9),
                    decoration: BoxDecoration(
                      color: const Color(0xFFFDF2F4),
                      borderRadius: BorderRadius.circular(12),
                    ),
                    child: const Icon(Icons.propane_tank_rounded, color: Color(0xFF800020), size: 20),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          productName,
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                          style: GoogleFonts.inter(
                            fontSize: 15,
                            fontWeight: FontWeight.w800,
                            color: const Color(0xFF0F172A),
                          ),
                        ),
                        const SizedBox(height: 4),
                        Container(
                          padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                          decoration: BoxDecoration(
                            color: const Color(0xFFDCFCE7),
                            borderRadius: BorderRadius.circular(6),
                          ),
                          child: Text(
                            'Available in Godown: $maxAvail',
                            style: GoogleFonts.inter(
                              fontSize: 11,
                              fontWeight: FontWeight.w700,
                              color: const Color(0xFF15803D),
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 16),
              TextField(
                controller: ctrl,
                focusNode: focusNode,
                textAlign: TextAlign.center,
                keyboardType: TextInputType.number,
                inputFormatters: [FilteringTextInputFormatter.digitsOnly],
                style: GoogleFonts.inter(
                  fontSize: 22,
                  fontWeight: FontWeight.w800,
                  color: const Color(0xFF0F172A),
                ),
                decoration: InputDecoration(
                  hintText: '0',
                  hintStyle: GoogleFonts.inter(
                    fontSize: 22,
                    fontWeight: FontWeight.w700,
                    color: const Color(0xFFCBD5E1),
                  ),
                  labelText: 'Quantity to load',
                  labelStyle: GoogleFonts.inter(
                    fontSize: 12.5,
                    fontWeight: FontWeight.w600,
                    color: const Color(0xFF64748B),
                  ),
                  filled: true,
                  fillColor: const Color(0xFFF8FAFC),
                  contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 14),
                  border: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(14),
                    borderSide: const BorderSide(color: Color(0xFFCBD5E1)),
                  ),
                  enabledBorder: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(14),
                    borderSide: const BorderSide(color: Color(0xFFCBD5E1)),
                  ),
                  focusedBorder: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(14),
                    borderSide: const BorderSide(color: Color(0xFF800020), width: 1.6),
                  ),
                ),
              ),
              if (quickPresets.isNotEmpty) ...[
                const SizedBox(height: 12),
                Wrap(
                  spacing: 8,
                  runSpacing: 8,
                  children: [
                    ...quickPresets.map((val) {
                      final isMax = val == maxAvail;
                      return InkWell(
                        onTap: () => ctrl.text = '$val',
                        borderRadius: BorderRadius.circular(10),
                        child: Container(
                          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
                          decoration: BoxDecoration(
                            color: isMax ? const Color(0xFFFDF2F4) : const Color(0xFFF1F5F9),
                            borderRadius: BorderRadius.circular(10),
                            border: Border.all(
                              color: isMax ? const Color(0xFFF5C2CE) : const Color(0xFFE2E8F0),
                            ),
                          ),
                          child: Text(
                            isMax ? 'Max ($val)' : '$val',
                            style: GoogleFonts.inter(
                              fontSize: 12,
                              fontWeight: FontWeight.w700,
                              color: isMax ? const Color(0xFF800020) : const Color(0xFF334155),
                            ),
                          ),
                        ),
                      );
                    }),
                  ],
                ),
              ],
              const SizedBox(height: 18),
              Row(
                children: [
                  Expanded(
                    child: OutlinedButton(
                      onPressed: () {
                        FocusScope.of(ctx).unfocus();
                        Navigator.pop(ctx);
                      },
                      style: OutlinedButton.styleFrom(
                        foregroundColor: const Color(0xFF475569),
                        side: const BorderSide(color: Color(0xFFCBD5E1)),
                        padding: const EdgeInsets.symmetric(vertical: 12),
                        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                      ),
                      child: Text(
                        'Cancel',
                        style: GoogleFonts.inter(fontSize: 13.5, fontWeight: FontWeight.w600),
                      ),
                    ),
                  ),
                  const SizedBox(width: 10),
                  Expanded(
                    child: ElevatedButton(
                      onPressed: () {
                        FocusScope.of(ctx).unfocus();
                        final parsed = int.tryParse(ctrl.text.trim()) ?? 0;
                        Navigator.pop(ctx, parsed.clamp(0, maxAvail));
                      },
                      style: ElevatedButton.styleFrom(
                        backgroundColor: const Color(0xFF800020),
                        foregroundColor: Colors.white,
                        elevation: 0,
                        padding: const EdgeInsets.symmetric(vertical: 12),
                        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                      ),
                      child: Text(
                        'Set Quantity',
                        style: GoogleFonts.inter(fontSize: 13.5, fontWeight: FontWeight.w700),
                      ),
                    ),
                  ),
                ],
              ),
            ],
          ),
        ),
      );
      },
    );
    Future.delayed(const Duration(milliseconds: 350), () {
      ctrl.dispose();
      focusNode.dispose();
    });

    if (result != null && mounted) {
      setState(() {
        if (result <= 0) {
          _qtyByProduct.remove(pid);
        } else {
          _qtyByProduct[pid] = result;
        }
      });
    }
  }

  Future<void> _submit(AppState state) async {
    if (_selectedAllocId == null) {
      AppToast.error(context, 'Please select a Van / Route allocation.');
      return;
    }

    final lines = _qtyByProduct.entries.where((e) => e.value > 0).map((e) {
      final item = _stockItems.firstWhere(
        (it) => safeInt(it['ProductId']) == e.key,
        orElse: () => {},
      );
      return {
        'ProductId': e.key,
        'UnitId': safeInt(item['UnitId']) > 0 ? safeInt(item['UnitId']) : 1,
        'Quantity': e.value,
        'Rate': item['PurchasePrice'] ?? item['SalesPrice'] ?? 0,
      };
    }).toList();

    if (lines.isEmpty) {
      AppToast.error(context, 'Please select at least 1 cylinder to load.');
      return;
    }

    setState(() => _isSubmitting = true);
    final res = await state.submitVehicleAllocation(
      allocationId: _selectedAllocId!,
      godownId: _selectedGodownId,
      lines: lines,
      remarks: _remarksController.text.trim(),
    );

    if (!mounted) return;
    setState(() => _isSubmitting = false);

    if (res['success'] == true) {
      final dnNo = res['data']?['DeliveryNoteNo'] ?? 'Delivery Note';
      AppToast.success(context, '$dnNo created and stock loaded to van!');
      Navigator.pop(context, true);
    } else {
      AppToast.error(context, res['message']?.toString() ?? 'Failed to create delivery note');
    }
  }

  @override
  Widget build(BuildContext context) {
    final state = AppStateProvider.of(context);
    final godowns = state.adminGodowns;
    final allocations = state.adminAllocations;

    final selectedGodown = godowns.firstWhere(
      (g) => safeInt(g['GodownId']) == _selectedGodownId,
      orElse: () => <String, dynamic>{},
    );
    final selectedAlloc = allocations.firstWhere(
      (a) => safeIntNullable(a['RouteVehicleDriverId']) == _selectedAllocId,
      orElse: () => <String, dynamic>{},
    );

    final filteredStock = _stockItems.where((item) {
      final nameLower = (item['ProductName'] ?? '').toString().toLowerCase();
      final isCyl = nameLower.contains('cylinder') || nameLower.contains('lpg') || nameLower.contains('kg');
      if (_selectedCategory == 'Cylinders' && !isCyl) return false;
      if (_selectedCategory == 'Other' && isCyl) return false;
      if (_selectedCategory == 'In Stock' && _readAvailableQty(item) <= 0) return false;

      if (_productQuery.isEmpty) return true;
      final q = _productQuery.toLowerCase();
      final code = (item['ProductCode'] ?? '').toString().toLowerCase();
      return nameLower.contains(q) || code.contains(q);
    }).toList();

    final totalQty = _qtyByProduct.values.fold<int>(0, (sum, q) => sum + q);
    final selectedProductCount = _qtyByProduct.values.where((q) => q > 0).length;

    return Scaffold(
      backgroundColor: const Color(0xFFF8FAFC),
      appBar: AppBar(
        backgroundColor: Colors.white,
        elevation: 0,
        scrolledUnderElevation: 0.5,
        leading: IconButton(
          onPressed: () => Navigator.pop(context),
          icon: const Icon(Icons.arrow_back_rounded, color: Color(0xFF0F172A)),
        ),
        title: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              'New Delivery Note',
              style: GoogleFonts.inter(
                fontSize: 17,
                fontWeight: FontWeight.w800,
                color: const Color(0xFF0F172A),
              ),
            ),
            Text(
              'Load filled cylinders from godown to van',
              style: GoogleFonts.inter(
                fontSize: 11,
                fontWeight: FontWeight.w500,
                color: const Color(0xFF64748B),
              ),
            ),
          ],
        ),
        actions: [
          IconButton(
            onPressed: _isLoadingStock ? null : () => _loadStock(_selectedGodownId),
            icon: const Icon(Icons.refresh_rounded, color: Color(0xFF800020)),
            tooltip: 'Refresh Godown Stock',
          ),
        ],
      ),
      body: Column(
        children: [
          Expanded(
            child: SingleChildScrollView(
              padding: const EdgeInsets.fromLTRB(16, 14, 16, 20),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  // Step 1: Source & Destination Card
                  Container(
                    padding: const EdgeInsets.all(14),
                    decoration: BoxDecoration(
                      color: Colors.white,
                      borderRadius: BorderRadius.circular(16),
                      border: Border.all(color: const Color(0xFFE2E8F0)),
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          '1. SOURCE GODOWN & DESTINATION VAN',
                          style: GoogleFonts.inter(
                            fontSize: 11,
                            fontWeight: FontWeight.w800,
                            color: const Color(0xFF64748B),
                            letterSpacing: 0.5,
                          ),
                        ),
                        const SizedBox(height: 12),
                        Text(
                          'Source Godown',
                          style: GoogleFonts.inter(
                            fontSize: 12,
                            fontWeight: FontWeight.w600,
                            color: const Color(0xFF334155),
                          ),
                        ),
                        const SizedBox(height: 6),
                        InkWell(
                          onTap: (_lockedGodownId != null || godowns.isEmpty)
                              ? null
                              : () => _pickGodownSheet(godowns),
                          borderRadius: BorderRadius.circular(12),
                          child: Container(
                            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 12),
                            decoration: BoxDecoration(
                              color: _lockedGodownId != null ? const Color(0xFFF1F5F9) : Colors.white,
                              borderRadius: BorderRadius.circular(12),
                              border: Border.all(color: const Color(0xFFCBD5E1)),
                            ),
                            child: Row(
                              children: [
                                const Icon(Icons.warehouse_rounded, size: 18, color: Color(0xFF800020)),
                                const SizedBox(width: 10),
                                Expanded(
                                  child: selectedGodown.isEmpty
                                      ? Text(
                                          'Select source godown...',
                                          style: GoogleFonts.inter(fontSize: 13, color: const Color(0xFF94A3B8)),
                                        )
                                      : Column(
                                          crossAxisAlignment: CrossAxisAlignment.start,
                                          children: [
                                            Text(
                                              (selectedGodown['GodownName'] ?? 'Godown #$_selectedGodownId').toString(),
                                              style: GoogleFonts.inter(
                                                fontSize: 13,
                                                fontWeight: FontWeight.w700,
                                                color: const Color(0xFF0F172A),
                                              ),
                                            ),
                                            Text(
                                              selectedGodown['IsCentral'] == true
                                                  ? 'Central Storage Hub'
                                                  : 'Branch Sub-Godown',
                                              style: GoogleFonts.inter(
                                                fontSize: 11.5,
                                                color: const Color(0xFF64748B),
                                              ),
                                            ),
                                          ],
                                        ),
                                ),
                                Icon(
                                  _lockedGodownId != null
                                      ? Icons.lock_outline_rounded
                                      : Icons.keyboard_arrow_down_rounded,
                                  size: _lockedGodownId != null ? 17 : 22,
                                  color: const Color(0xFF64748B),
                                ),
                              ],
                            ),
                          ),
                        ),
                        const SizedBox(height: 12),
                        Text(
                          'Destination Van / Route / Driver',
                          style: GoogleFonts.inter(
                            fontSize: 12,
                            fontWeight: FontWeight.w600,
                            color: const Color(0xFF334155),
                          ),
                        ),
                        const SizedBox(height: 6),
                        InkWell(
                          onTap: allocations.isEmpty ? null : () => _pickAllocationSheet(allocations, _getActiveLoadedAllocIds(state)),
                          borderRadius: BorderRadius.circular(12),
                          child: Container(
                            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 12),
                            decoration: BoxDecoration(
                              color: Colors.white,
                              borderRadius: BorderRadius.circular(12),
                              border: Border.all(color: const Color(0xFFCBD5E1)),
                            ),
                            child: Row(
                              children: [
                                const Icon(Icons.local_shipping_rounded, size: 18, color: Color(0xFF800020)),
                                const SizedBox(width: 10),
                                Expanded(
                                  child: selectedAlloc.isEmpty
                                      ? Text(
                                          allocations.isEmpty ? 'No active van allocations' : 'Tap to choose van & route...',
                                          style: GoogleFonts.inter(fontSize: 13, color: const Color(0xFF94A3B8)),
                                        )
                                      : Column(
                                          crossAxisAlignment: CrossAxisAlignment.start,
                                          children: [
                                            Text(
                                              '${selectedAlloc['vehicle_number'] ?? selectedAlloc['VehicleNumber'] ?? 'Van'} • ${selectedAlloc['route_name'] ?? selectedAlloc['RouteName'] ?? 'Route'}',
                                              style: GoogleFonts.inter(
                                                fontSize: 13,
                                                fontWeight: FontWeight.w700,
                                                color: const Color(0xFF0F172A),
                                              ),
                                            ),
                                            Text(
                                              'Driver: ${selectedAlloc['driver_name'] ?? selectedAlloc['DriverName'] ?? 'Driver'}',
                                              style: GoogleFonts.inter(
                                                fontSize: 11.5,
                                                color: const Color(0xFF64748B),
                                              ),
                                            ),
                                          ],
                                        ),
                                ),
                                const Icon(Icons.keyboard_arrow_down_rounded, color: Color(0xFF64748B)),
                              ],
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),

                  const SizedBox(height: 14),

                  // Step 2: Godown Stock Selection
                  Container(
                    padding: const EdgeInsets.all(14),
                    decoration: BoxDecoration(
                      color: Colors.white,
                      borderRadius: BorderRadius.circular(16),
                      border: Border.all(color: const Color(0xFFE2E8F0)),
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Row(
                          mainAxisAlignment: MainAxisAlignment.spaceBetween,
                          children: [
                            Text(
                              '2. SELECT CYLINDERS TO LOAD',
                              style: GoogleFonts.inter(
                                fontSize: 11,
                                fontWeight: FontWeight.w800,
                                color: const Color(0xFF64748B),
                                letterSpacing: 0.5,
                              ),
                            ),
                            if (totalQty > 0)
                              Container(
                                padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 3),
                                decoration: BoxDecoration(
                                  color: const Color(0xFFFDF2F4),
                                  borderRadius: BorderRadius.circular(12),
                                ),
                                child: Text(
                                  '$selectedProductCount items • $totalQty cyl',
                                  style: GoogleFonts.inter(
                                    fontSize: 11,
                                    fontWeight: FontWeight.w700,
                                    color: const Color(0xFF800020),
                                  ),
                                ),
                              ),
                          ],
                        ),
                        const SizedBox(height: 10),
                        TextField(
                          controller: _productSearchController,
                          onChanged: (v) => setState(() => _productQuery = v),
                          style: GoogleFonts.inter(fontSize: 13),
                          decoration: InputDecoration(
                            hintText: 'Search cylinder or product...',
                            hintStyle: GoogleFonts.inter(fontSize: 12.5, color: const Color(0xFF94A3B8)),
                            prefixIcon: const Icon(Icons.search_rounded, size: 19, color: Color(0xFF64748B)),
                            suffixIcon: _productQuery.isNotEmpty
                                ? IconButton(
                                    icon: const Icon(Icons.close_rounded, size: 18),
                                    onPressed: () {
                                      _productSearchController.clear();
                                      setState(() => _productQuery = '');
                                    },
                                  )
                                : null,
                            filled: true,
                            fillColor: const Color(0xFFF8FAFC),
                            contentPadding: const EdgeInsets.symmetric(vertical: 8),
                            border: OutlineInputBorder(
                              borderRadius: BorderRadius.circular(10),
                              borderSide: const BorderSide(color: Color(0xFFE2E8F0)),
                            ),
                            enabledBorder: OutlineInputBorder(
                              borderRadius: BorderRadius.circular(10),
                              borderSide: const BorderSide(color: Color(0xFFE2E8F0)),
                            ),
                          ),
                        ),
                        const SizedBox(height: 10),
                        SingleChildScrollView(
                          scrollDirection: Axis.horizontal,
                          child: Row(
                            children: ['Cylinders', 'Other', 'In Stock', 'All'].map((cat) {
                              final isSelected = _selectedCategory == cat;
                              return Padding(
                                padding: const EdgeInsets.only(right: 8),
                                child: InkWell(
                                  onTap: () => setState(() => _selectedCategory = cat),
                                  borderRadius: BorderRadius.circular(20),
                                  child: AnimatedContainer(
                                    duration: const Duration(milliseconds: 160),
                                    padding: const EdgeInsets.symmetric(horizontal: 13, vertical: 6),
                                    decoration: BoxDecoration(
                                      color: isSelected
                                          ? const Color(0xFF800020)
                                          : const Color(0xFFFDF2F4),
                                      borderRadius: BorderRadius.circular(20),
                                      border: Border.all(
                                        color: isSelected
                                            ? const Color(0xFF800020)
                                            : const Color(0xFFF5C2CE),
                                      ),
                                    ),
                                    child: Text(
                                      cat,
                                      style: GoogleFonts.inter(
                                        fontSize: 11.5,
                                        fontWeight: FontWeight.w700,
                                        color: isSelected
                                            ? Colors.white
                                            : const Color(0xFF800020),
                                      ),
                                    ),
                                  ),
                                ),
                              );
                            }).toList(),
                          ),
                        ),
                        const SizedBox(height: 10),
                        if (_isLoadingStock)
                          const Padding(
                            padding: EdgeInsets.symmetric(vertical: 32),
                            child: Center(
                              child: CircularProgressIndicator(color: Color(0xFF800020), strokeWidth: 2.5),
                            ),
                          )
                        else if (filteredStock.isEmpty)
                          Padding(
                            padding: const EdgeInsets.symmetric(vertical: 24),
                            child: Center(
                              child: Text(
                                'No products found in this godown.',
                                style: GoogleFonts.inter(fontSize: 13, color: const Color(0xFF64748B)),
                              ),
                            ),
                          )
                        else
                          ...filteredStock.map((item) {
                            final pid = safeInt(item['ProductId']);
                            final pName = (item['ProductName'] ?? 'Product').toString();
                            final avail = _readAvailableQty(item);
                            final emptyQty = _readEmptyQty(item);
                            final qty = _qtyByProduct[pid] ?? 0;
                            final hasStock = avail > 0;

                            return Container(
                              margin: const EdgeInsets.only(bottom: 8),
                              padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
                              decoration: BoxDecoration(
                                color: qty > 0 ? const Color(0xFFFDF2F4) : const Color(0xFFF8FAFC),
                                borderRadius: BorderRadius.circular(12),
                                border: Border.all(
                                  color: qty > 0 ? const Color(0xFFF5C2CE) : const Color(0xFFE2E8F0),
                                ),
                              ),
                              child: Row(
                                children: [
                                  Expanded(
                                    child: Column(
                                      crossAxisAlignment: CrossAxisAlignment.start,
                                      children: [
                                        Text(
                                          pName,
                                          style: GoogleFonts.inter(
                                            fontSize: 13,
                                            fontWeight: FontWeight.w700,
                                            color: const Color(0xFF0F172A),
                                          ),
                                        ),
                                        const SizedBox(height: 3),
                                        Row(
                                          children: [
                                            Container(
                                              padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 2),
                                              decoration: BoxDecoration(
                                                color: hasStock ? const Color(0xFFDCFCE7) : const Color(0xFFF1F5F9),
                                                borderRadius: BorderRadius.circular(6),
                                              ),
                                              child: Text(
                                                hasStock ? 'Filled: $avail' : 'Out of stock (0)',
                                                style: GoogleFonts.inter(
                                                  fontSize: 11,
                                                  fontWeight: FontWeight.w700,
                                                  color: hasStock ? const Color(0xFF15803D) : const Color(0xFF64748B),
                                                ),
                                              ),
                                            ),
                                            if (emptyQty > 0) ...[
                                              const SizedBox(width: 6),
                                              Text(
                                                '• Empty: $emptyQty',
                                                style: GoogleFonts.inter(
                                                  fontSize: 11,
                                                  color: const Color(0xFF64748B),
                                                ),
                                              ),
                                            ],
                                          ],
                                        ),
                                      ],
                                    ),
                                  ),
                                  Row(
                                    mainAxisSize: MainAxisSize.min,
                                    children: [
                                      IconButton(
                                        onPressed: qty > 0
                                            ? () => setState(() {
                                                  if (qty <= 1) {
                                                    _qtyByProduct.remove(pid);
                                                  } else {
                                                    _qtyByProduct[pid] = qty - 1;
                                                  }
                                                })
                                            : null,
                                        icon: const Icon(Icons.remove_circle_outline_rounded, size: 24),
                                        color: const Color(0xFF800020),
                                        visualDensity: VisualDensity.compact,
                                      ),
                                      InkWell(
                                        onTap: hasStock
                                            ? () => _editQuantityDialog(pid, pName, qty, avail)
                                            : null,
                                        borderRadius: BorderRadius.circular(8),
                                        child: Container(
                                          constraints: const BoxConstraints(minWidth: 40),
                                          padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 5),
                                          decoration: BoxDecoration(
                                            color: Colors.white,
                                            borderRadius: BorderRadius.circular(8),
                                            border: Border.all(color: const Color(0xFFCBD5E1)),
                                          ),
                                          child: Text(
                                            '$qty',
                                            textAlign: TextAlign.center,
                                            style: GoogleFonts.inter(
                                              fontSize: 14,
                                              fontWeight: FontWeight.w800,
                                              color: const Color(0xFF0F172A),
                                            ),
                                          ),
                                        ),
                                      ),
                                      IconButton(
                                        onPressed: (hasStock && qty < avail)
                                            ? () => setState(() => _qtyByProduct[pid] = qty + 1)
                                            : null,
                                        icon: const Icon(Icons.add_circle_rounded, size: 24),
                                        color: const Color(0xFF800020),
                                        visualDensity: VisualDensity.compact,
                                      ),
                                    ],
                                  ),
                                ],
                              ),
                            );
                          }),
                      ],
                    ),
                  ),

                  const SizedBox(height: 14),

                  // Step 3: Remarks
                  Container(
                    padding: const EdgeInsets.all(14),
                    decoration: BoxDecoration(
                      color: Colors.white,
                      borderRadius: BorderRadius.circular(16),
                      border: Border.all(color: const Color(0xFFE2E8F0)),
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          '3. REMARKS (OPTIONAL)',
                          style: GoogleFonts.inter(
                            fontSize: 11,
                            fontWeight: FontWeight.w800,
                            color: const Color(0xFF64748B),
                            letterSpacing: 0.5,
                          ),
                        ),
                        const SizedBox(height: 8),
                        TextField(
                          controller: _remarksController,
                          maxLines: 2,
                          style: GoogleFonts.inter(fontSize: 13),
                          decoration: InputDecoration(
                            hintText: 'Optional shift or loading notes...',
                            hintStyle: GoogleFonts.inter(fontSize: 12.5, color: const Color(0xFF94A3B8)),
                            border: OutlineInputBorder(
                              borderRadius: BorderRadius.circular(12),
                              borderSide: const BorderSide(color: Color(0xFFCBD5E1)),
                            ),
                            contentPadding: const EdgeInsets.all(12),
                          ),
                        ),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ),

          // Sticky Submit Bar
          Container(
            padding: EdgeInsets.fromLTRB(
              16,
              12,
              16,
              12 + MediaQuery.of(context).padding.bottom,
            ),
            decoration: const BoxDecoration(
              color: Colors.white,
              border: Border(top: BorderSide(color: Color(0xFFE2E8F0))),
              boxShadow: [
                BoxShadow(
                  color: Color(0x0D0F172A),
                  blurRadius: 10,
                  offset: Offset(0, -3),
                ),
              ],
            ),
            child: SizedBox(
              width: double.infinity,
              height: 48,
              child: ElevatedButton.icon(
                onPressed: (_isSubmitting || _selectedAllocId == null || totalQty <= 0)
                    ? null
                    : () => _submit(state),
                style: ElevatedButton.styleFrom(
                  backgroundColor: const Color(0xFF800020),
                  foregroundColor: Colors.white,
                  disabledBackgroundColor: const Color(0xFFE2E8F0),
                  shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
                ),
                icon: _isSubmitting
                    ? const SizedBox(
                        width: 18,
                        height: 18,
                        child: CircularProgressIndicator(color: Colors.white, strokeWidth: 2),
                      )
                    : const Icon(Icons.check_circle_rounded, size: 19),
                label: Text(
                  _isSubmitting
                      ? 'Creating Delivery Note...'
                      : (totalQty > 0
                          ? 'Create Delivery Note ($totalQty Cylinders)'
                          : 'Select Cylinders to Load'),
                  style: GoogleFonts.inter(fontSize: 14, fontWeight: FontWeight.w700),
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }
}
