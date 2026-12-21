import 'dart:async';

import 'package:flutter/material.dart';

import 'package:aa_preview_table/aa_preview_table.dart';
import '../../../models/workflow.dart';
import '../../../services/category_store.dart';
import '../../../services/classify_api.dart';
import '../../../services/infobus/input_port.dart';
import '../../../services/infobus/output_port.dart';
import '../base/base_node_widget.dart';
import '../base/input_connector.dart';

/// Vertical space reserved so the three edge-anchored input labels (`documentsIn` at
/// idx 0, `modelIn` at idx 1, `categoryIn` at idx 2) clear the body controls.
const double _kPortLaneInset = 60;

/// Zero-shot text classifier: scores each chunk against a label set.
///
/// Docs live in `docs/nodes/model_classifier.md` (the node's "?" button opens
/// them). Ports: `documentsIn`, `modelIn`, `categoryIn` → `classificationScores`.
class ModelClassifierNode extends BaseNodeWidget {
  static const double _width = 320;

  /// Extracts human-readable category names from AA column names by stripping
  /// the `score:` namespace prefix applied by the backend classifier.
  static List<String> displayCategories(List<String> rawColumns) =>
      rawColumns
          .where((col) => col.startsWith('score:'))
          .map((col) => col.substring('score:'.length))
          .toList();

  /// Extracts score values from a pre-grouped row map (col → val).
  static Map<String, double> scoresFromRow(Map<String, dynamic> rowMap) {
    final result = <String, double>{};
    rowMap.forEach((key, value) {
      if (key.startsWith('score:')) {
        final label = key.substring('score:'.length);
        result[label] = value is num
            ? value.toDouble()
            : double.tryParse(value.toString()) ?? 0.0;
      }
    });
    return result;
  }

  // modelIn (AA) — idx 1
  final bool modelConnected;
  final void Function(PortRef source)? onModelConnect;
  final void Function(InputPort port)? onModelPort;

  // categoryIn (AA) — idx 2
  final bool categoryConnected;
  final void Function(PortRef source)? onCategoryConnect;
  final void Function(InputPort port)? onCategoryPort;

  final ClassifyApi api;

  const ModelClassifierNode({
    super.key,
    required super.node,
    super.inputConnected,
    void Function(PortRef source)? onTextConnect,
    super.onInputPort,
    this.modelConnected = false,
    this.onModelConnect,
    this.onModelPort,
    this.categoryConnected = false,
    this.onCategoryConnect,
    this.onCategoryPort,
    super.onOutputPort,
    super.connectedOutputs,
    this.api = const ClassifyApi(),
    super.initialParams,
    super.onParams,
  }) : super(onInputConnect: onTextConnect);

  @override
  State<ModelClassifierNode> createState() => _ModelClassifierNodeState();
}

class _ModelClassifierNodeState extends BaseNodeState<ModelClassifierNode> {
  @override String   get nodeTitle => 'Model Classifier';
  @override IconData get nodeIcon  => Icons.category_outlined;
  @override double   get nodeWidth => ModelClassifierNode._width;

  final InputPort  _in         = InputPort('documentsIn');
  final InputPort  _modelIn    = InputPort('modelIn');
  final InputPort  _categoryIn = InputPort('categoryIn');
  final OutputPort _out        = OutputPort('classificationScores');

  AaPayload? _incomingAa;
  int _bytes = 0;

  AaPayload? _categories;

  /// The latest Load Model row on `modelIn`.
  AaPayload? _modelRow;

  bool       _busy       = false;
  String?    _error;
  AaPayload? _lastOutput;
  String?    _status;

  Timer?  _autoTimer;
  String? _lastRunSig;

  bool get _hasText => _incomingAa?.cols.contains('text') == true;

  @override
  void initState() {
    super.initState();
    initInputPort(_in, _onIncoming);
    widget.onModelPort?.call(_modelIn);
    _modelIn.onDataArrived.listen(_onModel);
    widget.onCategoryPort?.call(_categoryIn);
    _categoryIn.onDataArrived.listen(_onCategories);
    initOutputPort(_out);
  }

  @override
  void dispose() {
    _autoTimer?.cancel();
    _in.dispose();
    _modelIn.dispose();
    _categoryIn.dispose();
    _out.dispose();
    super.dispose();
  }

  void _onIncoming(AaPayload payload) {
    if (!mounted) return;
    var total = 0;
    for (var i = 0; i < payload.cols.length; i++) {
      if (payload.cols[i] == 'text') total += payload.vals[i].toString().length;
    }
    setState(() {
      _status     = null;
      _incomingAa = payload;
      _bytes      = total;
    });
    _maybeAutoClassify();
  }

  void _onModel(AaPayload payload) {
    if (!mounted) return;
    setState(() {
      _modelRow = payload;
      _error = null;
    });
    _maybeAutoClassify();
  }

  void _onCategories(AaPayload payload) {
    if (!mounted) return;
    setState(() => _categories = payload);
    _maybeAutoClassify();
  }

  String? _runSignature() {
    final m    = _resolveModel();
    final cats = _categories;
    if (m == null || !_hasText || cats == null) return null;
    final aa = _incomingAa!;
    return '${m.identifier}|cat:${cats.length}:${cats.vals.join("|").hashCode}|'
        'aa:${aa.rows.length}:${aa.vals.hashCode}';
  }

  void _maybeAutoClassify() {
    _autoTimer?.cancel();
    _autoTimer = Timer(const Duration(milliseconds: 400), () {
      if (!mounted || _busy || !_canClassify) return;
      final sig = _runSignature();
      if (sig == null || sig == _lastRunSig) return;
      _classify();
    });
  }

  /// The model on `modelIn`: where Load Model put it, never a remote source.
  ({String identifier, String sourceType, String displayName})? _resolveModel() {
    final row = _modelRow;
    if (row == null) return null;
    final path = (row.value('pathOrUrl') ?? '').toString();
    if (path.isEmpty) return null;
    final type = (row.value('sourceType') ?? '').toString();
    // Load Model's `sourceType` says where the model came from, not where it is
    // now: a Hugging Face model it downloaded sits at a local path. Only a row
    // that still holds a remote id (an older one) keeps a remote type.
    final onDisk =
        path.startsWith('/') || path.startsWith('~') || path.startsWith('.');
    return (
      identifier:  path,
      sourceType:  onDisk ? 'local' : (type.isEmpty ? 'local' : type),
      displayName: (row.value('displayName') ?? path).toString(),
    );
  }

  AaPayload? _document() => _hasText ? _incomingAa : null;

  List<String> _labelList() =>
      _categories == null ? const [] : CategoryStore.labelsOf(_categories!);

  bool get _canClassify =>
      !_busy && _hasText && _resolveModel() != null && _labelList().isNotEmpty;

  Future<void> _classify() async {
    final model      = _resolveModel();
    final docs       = _document();
    final categories = _categories;
    final labels     = _labelList();
    if (model == null || docs == null || categories == null || labels.isEmpty) {
      setState(() => _error =
          'Need text on documentsIn, a loaded model on modelIn, and '
          'categories on categoryIn.');
      return;
    }
    setState(() {
      _busy   = true;
      _error  = null;
      _status = 'Classifying…';
    });
    try {
      final result = await widget.api.classify(
        model:      model.identifier,
        sourceType: model.sourceType,
        labels:     labels,
        documents:  docs,
        categories: categories,
      );
      if (!mounted) return;
      _lastOutput = result;
      _lastRunSig = _runSignature();
      _out.emit(result);
      final rowCount    = result.distinctRows().length;
      final scoreLabels = ModelClassifierNode.displayCategories(result.cols);
      setState(() => _status =
          'Classified $rowCount chunk${rowCount == 1 ? '' : 's'} × '
          '${scoreLabels.length} categor${scoreLabels.length == 1 ? 'y' : 'ies'}');
    } catch (e) {
      if (mounted) {
        setState(() {
          _status = null;
          _error  = '$e';
        });
      }
    } finally {
      if (mounted) { setState(() => _busy = false); }
    }
  }

  // ── Build overrides ──────────────────────────────────────────────────────

  @override
  List<Widget> buildInputConnectors(BuildContext context) => [
        InputConnector(
          label: 'documentsIn',
          idx: 0,
          active: widget.inputConnected,
          onConnect: widget.onInputConnect,
        ),
        InputConnector(
          label: 'modelIn',
          idx: 1,
          active: widget.modelConnected,
          onConnect: widget.onModelConnect,
        ),
        InputConnector(
          label: 'categoryIn',
          idx: 2,
          active: widget.categoryConnected,
          onConnect: widget.onCategoryConnect,
        ),
      ];

  @override
  List<Widget> buildOutputConnectors(BuildContext context) => [
        singleOutputConnector(
          label: 'classificationScores',
          idx: 0,
          hasData: _lastOutput != null,
        ),
      ];

  @override
  Widget buildNodeBody(BuildContext context) {
    final theme  = Theme.of(context);
    final muted  = theme.textTheme.bodySmall
        ?.copyWith(color: theme.colorScheme.onSurfaceVariant);

    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const SizedBox(height: _kPortLaneInset),
        _modelInfo(theme, muted),
        const SizedBox(height: 10),
        _categoriesInfo(theme, muted),
        const SizedBox(height: 10),
        _textInInfo(theme, muted),
        const SizedBox(height: 14),
        SizedBox(
          width: double.infinity,
          child: OutlinedButton.icon(
            onPressed: _canClassify ? _classify : null,
            icon: _busy
                ? const SizedBox(
                    width: 16, height: 16,
                    child: CircularProgressIndicator(strokeWidth: 2),
                  )
                : const Icon(Icons.play_arrow_rounded, size: 18),
            label: const Text('Classify'),
          ),
        ),
        if (_status != null) ...[
          const SizedBox(height: 8),
          Row(
            children: [
              const Icon(Icons.check_circle_outline, size: 14, color: Colors.green),
              const SizedBox(width: 6),
              Expanded(
                child: Text(
                  _status!,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: theme.textTheme.labelSmall?.copyWith(color: Colors.green),
                ),
              ),
            ],
          ),
        ],
        if (_error != null) ...[
          const SizedBox(height: 8),
          Row(
            children: [
              Icon(Icons.error_outline, size: 14, color: theme.colorScheme.error),
              const SizedBox(width: 6),
              Expanded(
                child: Text(
                  _error!.replaceAll('\n', ' '),
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: theme.textTheme.labelSmall
                      ?.copyWith(color: theme.colorScheme.error),
                ),
              ),
            ],
          ),
        ],
      ],
    );
  }

  Widget _modelInfo(ThemeData theme, TextStyle? muted) {
    final row = _modelRow;
    if (row == null) {
      return Text(
        'Connect modelIn (a Load Model row). Load Model fetches the model.',
        style: muted,
      );
    }
    final m = _resolveModel();
    if (m == null) {
      return Text(
        'modelIn has no local path. Press Execute on Load Model first.',
        style: theme.textTheme.bodySmall
            ?.copyWith(color: theme.colorScheme.error),
      );
    }
    final format = (row.value('format') ?? '').toString();
    return Text(
      'Model: ${m.displayName}${format.isEmpty ? '' : ' · $format'} · from modelIn',
      maxLines: 2,
      overflow: TextOverflow.ellipsis,
      style: muted,
    );
  }

  Widget _categoriesInfo(ThemeData theme, TextStyle? muted) {
    final labels = _labelList();
    if (labels.isEmpty) {
      return Text(
        'Connect categoryIn (a categories AA) to set the categories.',
        style: muted,
      );
    }
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          'Categories (${labels.length}) · from categoryIn',
          style: theme.textTheme.labelSmall
              ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
        ),
        const SizedBox(height: 2),
        Text(labels.join(', '), maxLines: 3, overflow: TextOverflow.ellipsis,
            style: theme.textTheme.bodySmall),
      ],
    );
  }

  Widget _textInInfo(ThemeData theme, TextStyle? muted) {
    if (_hasText) {
      final chunkCount = _incomingAa!.distinctRows().length;
      return Text(
        '$chunkCount chunk${chunkCount == 1 ? '' : 's'} · $_bytes bytes on documentsIn',
        maxLines: 1,
        overflow: TextOverflow.ellipsis,
        style: muted,
      );
    }
    final incoming = _incomingAa;
    if (incoming == null) {
      return Text('Connect documentsIn (AA payload with text column).', style: muted);
    }
    final cols = {for (final c in incoming.cols) c}.join(', ');
    return Text(
      "documentsIn AA has no 'text' column — got: $cols. Wire Chunk's aaOut here.",
      maxLines: 3,
      overflow: TextOverflow.ellipsis,
      style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.error),
    );
  }
}
