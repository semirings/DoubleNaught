import 'dart:async';

import 'package:flutter/material.dart';

import 'package:aa_preview_table/aa_preview_table.dart';
import '../../../models/workflow.dart';
import '../../../services/infobus/input_port.dart';
import '../../../services/infobus/output_port.dart';
import '../../../services/model_cache_api.dart';
import '../../../services/model_catalog_store.dart';
import '../base/base_node_widget.dart';
import '../base/execute_button.dart';
import '../base/input_connector.dart';
import '../base/wait_checkbox.dart';
import '../base/wait_gated_execution.dart';

/// Turns one **source** into a local model other nodes can use, and keeps what
/// it has resolved in a cache — see `UX_UI/LOAD_MODEL.md`.
///
/// A source is a Hugging Face id (`org/name`, `org/name@rev`), a
/// `huggingface.co` URL, or an absolute path. A model already held is used as
/// is; one that is not is downloaded **only when the user presses Execute**.
///
/// Inputs:
///  * `trigger` (AA, idx 0) — an arriving payload (e.g. from **Start**) emits the
///    model if it is already held. It never starts a download.
///  * `urlIn` (String, idx 1) — a source that **replaces** the source field.
///
/// The pick list shows the cache (plus any legacy catalog entries); choosing one
/// fills the field. The output is one AA row, `model:<id>`, whose `pathOrUrl` is
/// the local path, so nothing downstream has to fetch anything.
class LoadModelNode extends BaseNodeWidget {
  static const double _width = 320;

  // urlIn (String) — idx 1
  final bool urlConnected;
  final void Function(PortRef source)? onUrlConnect;
  final Stream<String>? locationInput;

  /// The legacy model catalog. Read only, to keep older selections reachable.
  final ModelCatalogStore? store;

  final ModelCacheApi api;

  const LoadModelNode({
    super.key,
    required super.node,
    bool triggerConnected = false,
    void Function(PortRef source)? onTriggerConnect,
    super.onInputPort,
    this.urlConnected = false,
    this.onUrlConnect,
    this.locationInput,
    super.onOutputPort,
    super.connectedOutputs,
    this.store,
    this.api = const ModelCacheApi(),
    super.initialParams,
    super.onParams,
  }) : super(inputConnected: triggerConnected, onInputConnect: onTriggerConnect);

  @override
  State<LoadModelNode> createState() => _LoadModelNodeState();
}

/// One line of the pick list.
class _Pick {
  final String label;
  final String source;
  final bool missing;
  final bool isHf;
  final bool inCache;

  const _Pick(this.label, this.source,
      {this.missing = false, this.isHf = false, this.inCache = true});
}

class _LoadModelNodeState extends BaseNodeState<LoadModelNode>
    with WaitGatedExecution<LoadModelNode> {
  @override String   get nodeTitle => 'Load Model';
  @override IconData get nodeIcon  => Icons.memory_outlined;
  @override double   get nodeWidth => LoadModelNode._width;

  late final ModelCatalogStore _catalog = widget.store ?? ModelCatalogStore();

  final InputPort  _trigger = InputPort('trigger');
  final OutputPort _out     = OutputPort('model');
  final TextEditingController _field = TextEditingController();

  /// Shows the `urlIn` value, read-only, while a wire replaces the field.
  final TextEditingController _wired = TextEditingController();

  List<ModelCacheEntry> _cache  = [];
  List<ModelEntry>      _legacy = [];
  String? _legacyId;

  /// What `urlIn` last delivered; replaces the field while non-empty.
  String? _urlOverride;
  StreamSubscription<String>? _urlSub;

  /// The latest answer to "is this source held?" for the effective source.
  ModelCacheEntry? _check;
  String?          _checkError;
  Timer?           _debounce;
  int              _checkGen = 0;
  int              _gen = 0;

  /// Set by the Execute button for the one call it makes; every other path
  /// (an arriving wire, Wait unchecked, a trigger) is automatic and may not
  /// download.
  bool _explicit = false;

  AaPayload? _lastOutput;
  String?    _resolvedLabel;

  bool get _hasOverride =>
      _urlOverride != null && _urlOverride!.trim().isNotEmpty;

  String get _effectiveSource =>
      (_hasOverride ? _urlOverride! : _field.text).trim();

  @override
  bool get isReady => _effectiveSource.isNotEmpty;

  ModelCacheApi get _api => widget.api;

  // ── lifecycle ────────────────────────────────────────────────────────────

  @override
  void initState() {
    super.initState();
    _field.text = widget.initialParams?['source'] ?? '';
    final legacy = widget.initialParams?['selectedId'];
    if (legacy != null && legacy.isNotEmpty) _legacyId = legacy;
    initInputPort(_trigger, (_) => _arrive());
    initOutputPort(_out);
    _subscribeUrl();
    _loadLists();
    // Gated by default: a download is a cost, so the node starts waiting.
    final savedWait = widget.initialParams?['wait'];
    if (savedWait != 'false') {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted) onWaitChanged(true);
      });
    }
    if (_effectiveSource.isNotEmpty) _scheduleCheck();
  }

  @override
  void didUpdateWidget(LoadModelNode oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.locationInput != widget.locationInput) _subscribeUrl();
  }

  @override
  void dispose() {
    _urlSub?.cancel();
    _debounce?.cancel();
    _field.dispose();
    _wired.dispose();
    _trigger.dispose();
    _out.dispose();
    super.dispose();
  }

  void _saveParams() => saveParams({
        'source': _field.text.trim(),
        'wait': wait ? 'true' : 'false',
      });

  @override
  void onWaitChanged(bool checked) {
    super.onWaitChanged(checked);
    _saveParams();
  }

  /// The Execute button is the one explicit act that may download.
  @override
  void onExecutePressed() {
    _explicit = true;
    try {
      super.onExecutePressed();
    } finally {
      _explicit = false;
    }
  }

  @override
  void fire() => _run(explicit: _explicit);

  // ── inputs ───────────────────────────────────────────────────────────────

  void _subscribeUrl() {
    _urlSub?.cancel();
    _urlSub = widget.locationInput?.listen((location) {
      if (!mounted) return;
      setState(() => _urlOverride = location.trim());
      _scheduleCheck(then: _arrive);
    });
  }

  /// A wire delivered something. A held model is emitted at once, even while
  /// Wait is checked (it is free); a missing one only reports its size.
  void _arrive() {
    if (!mounted || !isReady || status == NodeStatus.working) return;
    _run(explicit: false);
  }

  // ── lists ────────────────────────────────────────────────────────────────

  Future<void> _loadLists() async {
    try {
      final entries = await _api.entries();
      if (mounted) setState(() => _cache = entries);
    } catch (_) {
      // The cache is a convenience here; Execute reports real errors.
    }
    try {
      final legacy = await _catalog.models();
      if (!mounted) return;
      setState(() => _legacy = legacy);
      if (_field.text.trim().isEmpty && _legacyId != null) {
        for (final m in legacy) {
          if (m.modelId == _legacyId && m.pathOrUrl.isNotEmpty) {
            _field.text = m.pathOrUrl;
            _saveParams();
            _scheduleCheck();
          }
        }
      }
    } catch (_) {
      // No legacy catalog is fine.
    }
  }

  List<_Pick> get _picks {
    final out = <_Pick>[];
    final seen = <String>{};
    for (final e in _cache) {
      final s = e.sourceText;
      if (seen.add(s)) {
        out.add(_Pick(e.key, s, missing: e.isMissing, isHf: e.isHf));
      }
    }
    for (final m in _legacy) {
      if (m.pathOrUrl.isNotEmpty && seen.add(m.pathOrUrl)) {
        out.add(_Pick(m.displayName, m.pathOrUrl, inCache: false));
      }
    }
    return out;
  }

  // ── checking ─────────────────────────────────────────────────────────────

  /// Ask whether the effective source is held, after a short pause so typing
  /// does not send a request per keystroke.
  void _scheduleCheck({VoidCallback? then}) {
    _debounce?.cancel();
    final src = _effectiveSource;
    if (src.isEmpty) {
      setState(() {
        _check = null;
        _checkError = null;
      });
      return;
    }
    _debounce = Timer(const Duration(milliseconds: 400), () async {
      final gen = ++_checkGen;
      try {
        final r = await _api.check(src);
        if (!mounted || gen != _checkGen) return;
        setState(() {
          _check = r;
          _checkError = null;
        });
        if (then != null) {
          then();
        } else if (r.status == 'cached') {
          maybeAutoFire(); // Wait unchecked: a held model is emitted at once.
        }
      } catch (e) {
        if (!mounted || gen != _checkGen) return;
        setState(() {
          _check = null;
          _checkError = '$e';
        });
        if (then != null) then();
      }
    });
  }

  // ── running ──────────────────────────────────────────────────────────────

  Future<void> _run({required bool explicit}) async {
    final src = _effectiveSource;
    if (src.isEmpty) return;
    final gen = ++_gen;
    setWorking();
    try {
      final r = await _api.resolve(src, download: explicit);
      if (!mounted || gen != _gen) return;
      if (r.status == 'needs_download') {
        // Nothing was fetched: say what Execute would cost and wait for it.
        setState(() {
          _check = r;
          _checkError = null;
        });
        setIdle();
        return;
      }
      final aa = _toAa(src, r);
      _lastOutput = aa;
      _out.emit(aa);
      setState(() {
        _check = r;
        _checkError = null;
        _resolvedLabel = aa.value('displayName');
      });
      setComplete(detail: '${r.status} · ${_bytes(r.sizeBytes)}');
      _loadLists();
    } catch (e) {
      if (mounted && gen == _gen) setError(e);
    }
  }

  void _cancel() {
    _gen++; // abandon the in-flight request; its result is ignored
    setIdle();
  }

  AaPayload _toAa(String src, ModelCacheEntry r) {
    final id = _modelIdFrom(r.isHf ? r.source : src);
    final label = r.isHf ? r.source : _basename(r.path.isEmpty ? src : r.path);
    final row = 'model:$id';
    final values = <String, String>{
      'displayName': label,
      'sourceType': r.isHf ? 'huggingface' : 'local',
      'pathOrUrl': r.path,
      'format': r.format,
      'task': '',
      'sizeBytes': '${r.sizeBytes}',
      'revision': r.revision,
      'status': r.status,
    };
    return AaPayload(
      rows: [for (final _ in values.keys) row],
      cols: values.keys.toList(),
      vals: values.values.toList(),
    );
  }

  // ── forgetting ───────────────────────────────────────────────────────────

  Future<void> _confirmForget(_Pick pick) async {
    final choice = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Forget this model?'),
        content: Text(
          '${pick.label}\n\nForgetting removes it from this list. The files '
          'stay where they are unless you choose to delete them.',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx),
            child: const Text('Cancel'),
          ),
          if (pick.isHf)
            TextButton(
              onPressed: () => Navigator.pop(ctx, 'files'),
              child: const Text('Forget and delete files'),
            ),
          FilledButton(
            onPressed: () => Navigator.pop(ctx, 'forget'),
            child: const Text('Forget'),
          ),
        ],
      ),
    );
    if (choice == null) return;
    try {
      await _api.forget(pick.source, deleteFiles: choice == 'files');
      await _loadLists();
      if (mounted) setState(() => _check = null);
    } catch (e) {
      if (mounted) setState(() => _checkError = '$e');
    }
  }

  // ── helpers ──────────────────────────────────────────────────────────────

  static String _basename(String p) {
    final parts = p.split('/')..removeWhere((s) => s.isEmpty);
    return parts.isEmpty ? p : parts.last;
  }

  static String _bytes(int n) {
    if (n <= 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    var v = n.toDouble();
    var i = 0;
    while (v >= 1000 && i < units.length - 1) {
      v /= 1000;
      i++;
    }
    return '${v.toStringAsFixed(i == 0 || v >= 100 ? 0 : 1)} ${units[i]}';
  }

  static String _modelIdFrom(String s) {
    var base = s.trim();
    final at = base.indexOf('@');
    if (at > 0) base = base.substring(0, at);
    final u = Uri.tryParse(base);
    if (u != null && (u.scheme == 'http' || u.scheme == 'https')) {
      base = u.pathSegments.isNotEmpty ? u.pathSegments.last : u.host;
    } else if (base.contains('/')) {
      base = _basename(base);
    }
    final b    = StringBuffer();
    var   dash = false;
    for (final ch in base.toLowerCase().codeUnits) {
      final alnum =
          (ch >= 0x30 && ch <= 0x39) || (ch >= 0x61 && ch <= 0x7a);
      if (alnum) {
        if (dash && b.isNotEmpty) b.write('-');
        dash = false;
        b.writeCharCode(ch);
      } else {
        dash = true;
      }
    }
    final out = b.toString();
    return out.isEmpty ? 'model' : out;
  }

  // ── Build overrides ──────────────────────────────────────────────────────

  @override
  List<Widget> buildInputConnectors(BuildContext context) => [
        InputConnector(
          label: 'trigger',
          idx: 0,
          active: widget.inputConnected,
          onConnect: widget.onInputConnect,
        ),
        InputConnector(
          label: 'urlIn',
          idx: 1,
          active: widget.urlConnected || widget.locationInput != null,
          onConnect: widget.onUrlConnect,
        ),
      ];

  @override
  List<Widget> buildOutputConnectors(BuildContext context) => [
        singleOutputConnector(
          label: 'model',
          idx: 0,
          hasData: _lastOutput != null,
        ),
      ];

  @override
  Widget buildNodeBody(BuildContext context) {
    final theme = Theme.of(context);
    final muted = theme.textTheme.bodySmall
        ?.copyWith(color: theme.colorScheme.onSurfaceVariant);
    final busy = status == NodeStatus.working;
    const kPortLaneInset = 28.0;

    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const SizedBox(height: kPortLaneInset),
        _sourceField(theme),
        const SizedBox(height: 8),
        _pickList(theme),
        const SizedBox(height: 8),
        _checkLine(theme, muted),
        const SizedBox(height: 10),
        WaitCheckbox(checked: wait, onChanged: onWaitChanged, locked: busy),
        const SizedBox(height: 6),
        ExecuteButton(
          enabled: isReady && !busy,
          executing: busy,
          onPressed: busy ? _cancel : onExecutePressed,
        ),
        const SizedBox(height: 8),
        _emittedLine(theme, muted),
      ],
    );
  }

  Widget _sourceField(ThemeData theme) {
    // A wired urlIn replaces the field: show its value, greyed out, so there is
    // exactly one live source.
    final wired = _hasOverride || widget.urlConnected;
    if (wired && _wired.text != (_urlOverride ?? '')) {
      _wired.text = _urlOverride ?? '';
    }
    return TextField(
      key: const ValueKey('load-model-source'),
      controller: wired ? _wired : _field,
      enabled: !wired,
      style: theme.textTheme.bodySmall,
      decoration: InputDecoration(
        isDense: true,
        labelText: wired ? 'source (from urlIn)' : 'source',
        hintText: 'org/name, huggingface.co URL, or /path',
        border: const OutlineInputBorder(),
        contentPadding:
            const EdgeInsets.symmetric(horizontal: 10, vertical: 10),
      ),
      onChanged: (_) {
        setState(() {});
        _saveParams();
        _scheduleCheck();
      },
    );
  }

  Widget _pickList(ThemeData theme) {
    final picks = _picks;
    if (picks.isEmpty) {
      return Text(
        'Nothing cached yet. Type a source above and press Execute.',
        style: theme.textTheme.bodySmall
            ?.copyWith(color: theme.colorScheme.onSurfaceVariant),
      );
    }
    final current = picks.where((p) => p.source == _effectiveSource).toList();
    final selected = current.isEmpty ? null : current.first;
    final wired = _hasOverride || widget.urlConnected;
    return Row(
      children: [
        Expanded(
          child: DropdownButtonFormField<String>(
            // Re-keyed on the selection: a form field reads initialValue once.
            key: ValueKey('load-model-picks-${selected?.source}'),
            initialValue: selected?.source,
            isExpanded: true,
            isDense: true,
            decoration: const InputDecoration(
              isDense: true,
              labelText: 'cache',
              border: OutlineInputBorder(),
              contentPadding:
                  EdgeInsets.symmetric(horizontal: 10, vertical: 10),
            ),
            style: theme.textTheme.bodySmall,
            items: [
              for (final p in picks)
                DropdownMenuItem(
                  value: p.source,
                  child: Text(
                    p.missing ? '${p.label}  (missing)' : p.label,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                  ),
                ),
            ],
            onChanged: wired || status == NodeStatus.working
                ? null
                : (s) {
                    if (s == null) return;
                    setState(() => _field.text = s);
                    _saveParams();
                    _scheduleCheck();
                  },
          ),
        ),
        if (selected != null && selected.inCache)
          IconButton(
            key: const ValueKey('load-model-forget'),
            tooltip: 'Forget this model',
            onPressed: () => _confirmForget(selected),
            icon: const Icon(Icons.delete_outline, size: 18),
            visualDensity: VisualDensity.compact,
          ),
      ],
    );
  }

  Widget _checkLine(ThemeData theme, TextStyle? muted) {
    if (_checkError != null) {
      return _note(theme, Icons.error_outline, theme.colorScheme.error,
          _checkError!.replaceAll('\n', ' '));
    }
    final c = _check;
    if (c == null) return const SizedBox.shrink();
    switch (c.status) {
      case 'needs_download':
        return _note(
          theme,
          Icons.cloud_download_outlined,
          theme.colorScheme.primary,
          'Needs download, about ${_bytes(c.sizeBytes)}. Press Execute.',
        );
      case 'missing':
        return _note(theme, Icons.error_outline, theme.colorScheme.error,
            'Not found on disk.');
      default:
        return _note(theme, Icons.inventory_2_outlined,
            theme.colorScheme.onSurfaceVariant,
            'In the cache · ${_bytes(c.sizeBytes)}');
    }
  }

  Widget _note(ThemeData theme, IconData icon, Color color, String text) => Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(icon, size: 14, color: color),
          const SizedBox(width: 6),
          Expanded(
            child: Text(
              text,
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
              style: theme.textTheme.labelSmall?.copyWith(color: color),
            ),
          ),
        ],
      );

  Widget _emittedLine(ThemeData theme, TextStyle? muted) {
    final aa = _lastOutput;
    if (aa == null) return Text('Not loaded', style: muted);
    final facts = <String>[
      for (final c in ['sourceType', 'format'])
        if ((aa.value(c) ?? '').isNotEmpty) aa.value(c)!,
    ];
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        _note(theme, Icons.check_circle_outline, Colors.green,
            'Emitted ${_resolvedLabel ?? 'model'}'),
        if (facts.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(top: 2),
            child: Text(facts.join(' · '),
                maxLines: 1, overflow: TextOverflow.ellipsis, style: muted),
          ),
      ],
    );
  }
}
