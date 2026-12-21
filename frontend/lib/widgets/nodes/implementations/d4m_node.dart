import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;

import 'package:aa_preview_table/aa_preview_table.dart';
import 'package:speakeasy/speakeasy.dart' as sp;
import '../../../models/workflow.dart';
import '../../focus_panel.dart' show FocusContent;
import '../../../services/d4m_api.dart';
import '../../../services/infobus/input_port.dart';
import '../../../services/infobus/output_port.dart';
import '../base/base_node.dart' show kPortSpacing;
import '../base/base_node_widget.dart';
import '../base/execute_button.dart';
import '../base/input_connector.dart';
import '../base/output_connector.dart';
import '../base/wait_checkbox.dart';
import '../base/wait_gated_execution.dart';

// ---------------------------------------------------------------------------
// Port data model
// ---------------------------------------------------------------------------

class _D4mPort {
  /// Display label and, for a data port, the Julia variable the script reads.
  /// Free text, and for a script port purely cosmetic.
  String name;

  /// Whether this port carries the script rather than data. Fixed at creation:
  /// a port cannot become — or stop being — the script port later, because
  /// nothing about it is derived from its editable [name].
  final bool isScript;

  final InputPort inputPort;
  String? handleId; // ingested server-side handle (set after Execute)

  _D4mPort(this.name, {this.isScript = false}) : inputPort = InputPort(name);
}

// ---------------------------------------------------------------------------
// Widget
// ---------------------------------------------------------------------------

/// A **functional node** (AA-in → AA-out) that executes a multi-line D4M/Julia
/// script over dynamically-managed input ports.
///
/// * Input ports default to 1, expandable via the `+ port` button; each
///   supports inline rename.
/// * `+ script` adds the one port that carries a script rather than data: what
///   arrives on it fills the script box instead of being bound as a Julia
///   variable. There is at most one, it renders below the data ports, and it is
///   marked structurally ([_D4mPort.isScript]) rather than by its name, so no
///   rename can promote a data port into it or demote it out of the role.
/// * Wait/Execute: reactive by default (fires the instant every declared port
///   has data and the script is non-empty); Wait gates that — see
///   `UX_UI/GLOBAL_UX_CONTRACT.md` §3.
/// * Execute: ingests each port's AA into server-side handles, runs the script,
///   stores output handle, emits the first 10 000 triples on the port bus.
/// * Left/Right: spawn adjacent D4M nodes.
/// * Merge: combine selected D4M nodes' scripts.
class D4mNode extends BaseNodeWidget {
  static const double _width = 340;

  // Dynamic port callbacks — index-based.
  final void Function(int idx, InputPort port)? onPort;
  final bool Function(int idx)? connectedAt;
  final void Function(PortRef source, int idx)? onConnect;

  // Adjacent-node spawning.
  final VoidCallback? onAddLeft;
  final VoidCallback? onAddRight;

  // Merge controls.
  final bool inMergeSet;
  final VoidCallback? onToggleMerge;
  final bool canMerge;
  final VoidCallback? onMerge;

  /// Pushes the expanded script editor into the Focus Panel as this node's tab.
  final void Function(int nodeId, FocusContent content)? onContent;

  /// Opens (and selects) this node's Focus Panel tab.
  final void Function(int nodeId)? onView;

  final D4mApi api;

  const D4mNode({
    super.key,
    required super.node,
    super.initialParams,
    super.onParams,
    super.onOutputPort,
    super.connectedOutputs,
    this.onPort,
    this.connectedAt,
    this.onConnect,
    this.onAddLeft,
    this.onAddRight,
    this.inMergeSet = false,
    this.onToggleMerge,
    this.canMerge = false,
    this.onMerge,
    this.onContent,
    this.onView,
    this.api = const D4mApi(),
  });

  @override
  State<D4mNode> createState() => _D4mNodeState();
}

class _D4mNodeState extends BaseNodeState<D4mNode>
    with WidgetsBindingObserver, WaitGatedExecution<D4mNode> {
  // ── Required base overrides ────────────────────────────────────────────────
  @override String   get nodeTitle    => 'D4M';
  @override IconData get nodeIcon     => Icons.functions;
  @override String   get workingLabel => 'executing';
  @override double   get nodeWidth    => D4mNode._width;

  late List<_D4mPort> _ports;
  final Map<int, AaPayload> _portData = {};

  final OutputPort _out = OutputPort('out');

  late final TextEditingController _scriptCtrl;
  late final TextEditingController _outSymCtrl;

  /// What the script box holds: [kLangJulia] (native D4M.jl) or [kLangSpeakeasy]
  /// (S, compiled to Julia just before it is sent). Saved as the `language`
  /// param; a workflow saved before it existed has none and is Julia.
  String _language = kLangJulia;
  static const String kLangJulia = 'julia';
  static const String kLangSpeakeasy = 'speakeasy';
  bool get _isS => _language == kLangSpeakeasy;
  final Map<int, TextEditingController> _nameCtrl = {};

  late final FocusNode _scriptFocusNode;
  // macOS Desktop: activating text input sends inactive→resumed, which causes
  // FocusManager._appLifecycleChange to clear focus.  When focus lands on the
  // root scope (not a real widget), we know it was lifecycle-driven and we
  // restore focus on the next resumed event.
  bool _restoreFocusOnResume = false;

  /// Whether the Focus Panel tab exists yet. Only an explicit user action
  /// (double-clicking the script box, or the corner expand icon) sets this;
  /// without the guard, restoring `script` from `initialParams` would throw
  /// the Focus Panel open on load — see `PromptNodeWidget`'s identical guard.
  bool _editorMounted = false;

  /// The Julia the last S run compiled to and the variable it read the result
  /// from, shown under the script box so what S sent is never a guess.
  String? _compiledJulia;

  D4mExecResult? _lastExec;
  String? _outputHandleId;

  /// The transport used by the run currently in flight, held so Cancel can
  /// hard-abort it (`UX_UI/GLOBAL_UX_CONTRACT.md` §2) rather than merely stop
  /// watching it. Null whenever nothing is executing.
  http.Client? _execClient;

  /// Bumped on every new run and on cancel. A completed await whose captured
  /// generation no longer matches the current one belongs to a superseded or
  /// cancelled run and must not touch state — this is what makes a stale
  /// result harmless even though the abort itself is synchronous, not
  /// dependent on this check.
  int _execGen = 0;

  // ---------------------------------------------------------------------------
  // Lifecycle
  // ---------------------------------------------------------------------------

  @override
  void initState() {
    super.initState();
    final p = widget.initialParams ?? {};

    // Restore port names from params (comma-separated); default = 1 port "in".
    final names = (p['portNames'] ?? 'in')
        .split(',')
        .where((s) => s.isNotEmpty)
        .toList();

    // Which slot is the script port is persisted in its own param rather than
    // read back off the names: `isScript` is the whole point of this being
    // structural, and a data port that happens to be *called* `script` must
    // not come back promoted. `-1` says there is none; the param being absent
    // entirely says the file predates it, and in those files the name really
    // was the marker — hence the fallback.
    final savedScriptIdx = int.tryParse(p['scriptPortIdx'] ?? '');
    _ports = [
      for (var i = 0; i < names.length; i++)
        _D4mPort(
          names[i],
          isScript: savedScriptIdx != null
              ? i == savedScriptIdx
              : names[i].trim().toLowerCase() == kScriptPortName,
        ),
    ];

    _language = p['language'] == kLangSpeakeasy ? kLangSpeakeasy : kLangJulia;
    _scriptCtrl = TextEditingController(text: p['script'] ?? '');
    _outSymCtrl = TextEditingController(text: p['outputSymbol'] ?? 'out');

    WidgetsBinding.instance.addObserver(this);

    _scriptFocusNode = FocusNode(debugLabel: 'D4M-script');
    _scriptFocusNode.addListener(() {
      if (_scriptFocusNode.hasFocus) {
        _restoreFocusOnResume = false;
      } else {
        // Focus going to the root scope means no real widget claimed it —
        // this is the macOS lifecycle bounce, not intentional user navigation.
        final pf = FocusManager.instance.primaryFocus;
        _restoreFocusOnResume =
            pf == null || pf == FocusManager.instance.rootScope;
        debugPrint('[D4M-diag] focus lost → restoreOnResume=$_restoreFocusOnResume  '
            'primaryFocus=${pf?.debugLabel}');
      }
    });

    _initPorts();
    widget.onOutputPort?.call(_out);
  }

  void _initPorts() {
    for (var i = 0; i < _ports.length; i++) {
      _nameCtrl[i] = TextEditingController(text: _ports[i].name);
      widget.onPort?.call(i, _ports[i].inputPort);
      _listenPort(_ports[i]);
    }
  }

  /// Looks up [port]'s *current* list position on each arrival rather than
  /// capturing a fixed index at listener-registration time — removing an
  /// earlier port shifts every later one down, and a captured index would
  /// silently go stale, writing arrived data under the wrong key.
  void _listenPort(_D4mPort port) {
    port.inputPort.onDataArrived.listen((payload) {
      if (!mounted) return;
      final idx = _ports.indexOf(port);
      if (idx < 0) return; // removed since this arrival was queued
      if (port.isScript) {
        _adoptScript(payload, idx);
        return;
      }
      setState(() => _portData[idx] = payload);
      maybeAutoFire();
    });
  }

  // ---------------------------------------------------------------------------
  // Script input port
  // ---------------------------------------------------------------------------

  /// The label a script port is created with, and its label for good — the
  /// row's name field is read-only, so this is what it always reads.
  ///
  /// It is a label only. Nothing checks it: [_D4mPort.isScript] is what routes
  /// an arrival to the editor, precisely so that a mistyped or edited name
  /// cannot quietly turn the script port back into a data port and leave the
  /// script box empty with nothing to explain why.
  static const String kScriptPortName = 'script';

  bool get _hasScriptPort => _ports.any((p) => p.isScript);

  /// Columns a script can arrive in, most specific first.
  ///
  /// `text` is the shape Load File emits for a `.jl` file (one row, `text` +
  /// `file_path`); the rest match what Polyglot Exec accepts, so a script can
  /// come from any upstream that already feeds it.
  static const List<String> _scriptCols = [
    'script',
    'text',
    'code',
    'source',
    'raw_code',
    'content',
  ];

  static String? scriptTextFrom(AaPayload payload) {
    final aa = payload.toSparse();
    for (final col in _scriptCols) {
      final v = aa.value(col);
      if (v != null && v.trim().isNotEmpty) return v;
    }
    return null;
  }

  /// Puts an arrived script into the editor, replacing whatever is there.
  ///
  /// The payload is still recorded against the port so its row shows the same
  /// "has data" dot as any other, but it is never ingested — see
  /// [_allPortsSatisfied] and [_execute].
  void _adoptScript(AaPayload payload, int idx) {
    final text = scriptTextFrom(payload);
    setState(() {
      _portData[idx] = payload;
      if (text != null) _scriptCtrl.text = text;
    });
    if (text != null) {
      _saveParams();
      _republishEditor();
    }
    maybeAutoFire();
  }

  @override
  void dispose() {
    for (final p in _ports) {
      p.inputPort.dispose();
    }
    _out.dispose();
    _scriptCtrl.dispose();
    _outSymCtrl.dispose();
    WidgetsBinding.instance.removeObserver(this);
    _scriptFocusNode.dispose();
    for (final c in _nameCtrl.values) {
      c.dispose();
    }
    _execClient?.close();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    debugPrint('[D4M-diag] lifecycle → $state  restoreOnResume=$_restoreFocusOnResume');
    // macOS Desktop sends inactive→hidden (not inactive→resumed) when the
    // text input system activates.  Restore on hidden so Flutter queues the
    // focus request; when the window becomes key again the text input fires.
    if ((state == AppLifecycleState.resumed ||
            state == AppLifecycleState.hidden) &&
        _restoreFocusOnResume) {
      _restoreFocusOnResume = false;
      if (mounted) _scriptFocusNode.requestFocus();
    } else if (state == AppLifecycleState.paused ||
        state == AppLifecycleState.detached) {
      _restoreFocusOnResume = false;
    }
  }

  // ---------------------------------------------------------------------------
  // Port management
  // ---------------------------------------------------------------------------

  /// Adds a port, data by default or the script port with [isScript].
  ///
  /// A data port lands *before* the script port when one exists, keeping the
  /// script port at the bottom of the lane. Position and index are the same
  /// thing here — the canvas anchors every connector and edge endpoint at
  /// `kPortLaneTop + idx * kPortSpacing` — so "renders last" can only be had by
  /// "is last", not by reordering the render alone.
  void _addPort({bool isScript = false}) {
    setState(() {
      final scriptIdx = _ports.indexWhere((p) => p.isScript);
      final at = isScript || scriptIdx < 0 ? _ports.length : scriptIdx;
      final auto = String.fromCharCode('A'.codeUnitAt(0) + at);
      final port = _D4mPort(
        isScript ? kScriptPortName : (auto.length == 1 ? auto : 'p$at'),
        isScript: isScript,
      );

      // Everything index-keyed is re-laid against the new positions, because
      // inserting anywhere but the end moves the ports above it — same reason
      // [_removePort] shifts, just in the other direction.
      final held = _bookkeepingByPort();
      _ports.insert(at, port);
      held[port] = (
        nameCtrl: TextEditingController(text: port.name),
        data: null,
      );
      _restoreBookkeeping(held);

      _listenPort(port);
    });
    _saveParams();
    // A newly-added, unsatisfied port can only ever make isReady FALSE, never
    // true — but calling this consistently at every port-management mutation
    // point avoids re-deriving that reasoning by hand at each call site.
    maybeAutoFire();
  }

  /// The index-keyed bookkeeping (`_nameCtrl`, `_portData`), re-keyed by the
  /// port it belongs to so it can survive the list changing shape.
  ///
  /// Keyed by port rather than by slot on purpose: a rename controller has to
  /// follow its own port, or a port would inherit the neighbour's text — and
  /// with it the neighbour's cursor.
  Map<_D4mPort, ({TextEditingController nameCtrl, AaPayload? data})>
      _bookkeepingByPort() => {
            for (var i = 0; i < _ports.length; i++)
              _ports[i]: (
                nameCtrl: _nameCtrl[i] ??
                    TextEditingController(text: _ports[i].name),
                data: _portData[i],
              ),
          };

  /// Writes [held] back out against each port's current position, and re-states
  /// every index to the canvas — its connector registry is index-keyed too, and
  /// nothing else tells it that a port's rendered index moved.
  void _restoreBookkeeping(
    Map<_D4mPort, ({TextEditingController nameCtrl, AaPayload? data})> held,
  ) {
    _nameCtrl.clear(); // controllers live on in `held`; nothing is disposed
    _portData.clear();
    for (var i = 0; i < _ports.length; i++) {
      final entry = held[_ports[i]]!;
      _nameCtrl[i] = entry.nameCtrl;
      if (entry.data != null) _portData[i] = entry.data!;
      widget.onPort?.call(i, _ports[i].inputPort);
    }
  }

  void _removePort(int idx) {
    if (_ports.length <= 1) return;
    setState(() {
      // Everything above the removed slot shifts down, which is the mirror of
      // the insertion in [_addPort] — so it goes through the same re-keying
      // rather than a second hand-rolled shift loop.
      final removed = _ports[idx];
      final held = _bookkeepingByPort();
      _ports.removeAt(idx);
      held.remove(removed)?.nameCtrl.dispose();
      removed.inputPort.dispose();
      _restoreBookkeeping(held);
    });
    _saveParams();
    // Removing an unsatisfied port can flip readiness from false to true.
    maybeAutoFire();
  }

  /// Renames a port. Nothing but the label (and, for a data port, the Julia
  /// variable the script reads) changes.
  ///
  /// In particular a rename can no longer make a port the script port, nor
  /// stop one being it: that used to be exactly what typing `script` into a
  /// connected port's name did, and the same mechanism meant one typo demoted
  /// the script port to data silently — empty script box, Execute inert, no
  /// error anywhere pointing at the name. `+ script` is now the only way in.
  void _renamePort(int idx, String name) {
    final trimmed = name.trim().isEmpty ? 'p$idx' : name.trim();
    setState(() => _ports[idx].name = trimmed);
    _saveParams();
  }

  // ---------------------------------------------------------------------------
  // Params persistence
  // ---------------------------------------------------------------------------

  void _saveParams() {
    saveParams({
      'portNames': _ports.map((p) => p.name).join(','),
      // `-1` — not '' — means "no script port": it is always written, so a node
      // that has none cannot be mistaken on reload for a save predating this
      // param and fall back to matching by name. The sentinel is a real string
      // rather than empty because `WorkflowStore` writes every param straight
      // into the workflow AA, and a present-but-empty cell is what
      // `ast_extract` warns breaks D4M.jl's own `find()`.
      'scriptPortIdx': '${_ports.indexWhere((p) => p.isScript)}',
      'script': _scriptCtrl.text,
      'language': _language,
      'outputSymbol': _outSymCtrl.text,
    });
  }

  // ---------------------------------------------------------------------------
  // Wait/Execute readiness
  // ---------------------------------------------------------------------------

  bool get _allPortsSatisfied {
    for (var i = 0; i < _ports.length; i++) {
      // A script port feeds the editor, not a variable. The script's own
      // non-emptiness is what [isReady] checks on its behalf, so a hand-typed
      // script is not held back waiting on a port nobody wired.
      if (_ports[i].isScript) continue;
      if (!_portData.containsKey(i)) return false;
    }
    return true;
  }

  @override
  bool get isReady => _scriptCtrl.text.trim().isNotEmpty && _allPortsSatisfied;

  // ---------------------------------------------------------------------------
  // Execute / Cancel
  // ---------------------------------------------------------------------------

  /// Map display port names to safe Julia identifiers, handling reserved keywords.
  /// "in" → "_in" (since "in" is a reserved word in Julia).
  String _julliaVarNameFor(String displayName) {
    const reserved = {'in'};
    return reserved.contains(displayName) ? '_$displayName' : displayName;
  }

  /// Transform script text to use safe Julia variable names.
  /// Replaces reserved keywords with their safe counterparts using word boundaries.
  /// Example: "in.col" → "_in.col", but "print" stays "print".
  String _transformScriptForReservedWords(String script) {
    // Map of reserved names to their safe replacements
    final replacements = <String, String>{};
    for (final port in _ports) {
      final safe = _julliaVarNameFor(port.name);
      if (safe != port.name) {
        replacements[port.name] = safe;
      }
    }

    if (replacements.isEmpty) return script;

    // Replace each reserved name with word boundaries to avoid substring matches
    var result = script;
    for (final entry in replacements.entries) {
      // Match word boundaries: \b doesn't work in Dart regex, so use lookahead/lookbehind
      final pattern = RegExp(
        r'(?<![a-zA-Z0-9_])' + RegExp.escape(entry.key) + r'(?![a-zA-Z0-9_])',
        multiLine: true,
      );
      result = result.replaceAll(pattern, entry.value);
    }
    return result;
  }

  @override
  void fire() => _execute();

  Future<void> _execute() async {
    if (!isReady || status == NodeStatus.working) return;
    final gen = ++_execGen;
    setWorking();

    final owns = widget.api.client == null;
    final client = widget.api.client ?? http.Client();
    _execClient = client;
    final api =
        owns ? D4mApi(baseUrl: widget.api.baseUrl, client: client) : widget.api;

    try {
      // An S script is compiled first, so a mistake in it (an unknown array, a
      // misspelt word) is reported before anything is sent to the backend.
      final program = await _program();
      if (gen != _execGen) return; // cancelled — state is already idle
      if (mounted) {
        setState(() => _compiledJulia = _isS
            ? '${program.script}\n# result: ${program.outputSymbol}'
            : null);
      }

      // Ingest each port's AA that has data. The script port is skipped: what
      // arrived there is already in the editor, and binding it as a variable
      // too would hand Julia the source of its own script.
      final inputHandles = <String, String>{};
      for (var i = 0; i < _ports.length; i++) {
        if (_ports[i].isScript) continue;
        final data = _portData[i];
        if (data == null) continue;
        final ingest = await api.ingest(data);
        if (gen != _execGen) return; // cancelled — state is already idle
        _ports[i].handleId = ingest.handleId;
        // Use safe Julia variable name (e.g. "in" → "_in" for reserved keywords)
        inputHandles[_julliaVarNameFor(_ports[i].name)] = ingest.handleId;
      }

      final execResult = await api.exec(
        inputs: inputHandles,
        script: program.script,
        outputSymbol: program.outputSymbol,
      );
      if (gen != _execGen || !mounted) return;
      _lastExec = execResult;
      _outputHandleId = execResult.handleId;

      // Emit first 10 000 triples on the port bus.
      final preview = await api.preview(
        handleId: execResult.handleId,
        page: 0,
        pageSize: 10000,
      );
      if (gen != _execGen || !mounted) return;
      _out.emit(preview.aa);
      setComplete(
        detail: '${execResult.numRows}×${execResult.numCols}  '
            'nnz=${execResult.nnz}',
      );
      _saveParams();
    } catch (e) {
      if (gen != _execGen || !mounted) return; // discard a cancelled run's error
      setError(e);
    } finally {
      if (gen == _execGen) _execClient = null;
      if (owns) client.close();
    }
  }

  /// The Julia to send and the variable to read the result from.
  ///
  /// Julia mode sends the box as typed (with a reserved port name such as `in`
  /// rewritten). S mode runs the script through Speakeasy's D4M vocabulary,
  /// which knows the node's data port names and its out name: it throws a
  /// ParseError/ScriptError naming the problem, and otherwise yields Julia.
  Future<({String script, String outputSymbol})> _program() async {
    final text = _scriptCtrl.text.trim();
    final outName =
        _outSymCtrl.text.trim().isEmpty ? 'out' : _outSymCtrl.text.trim();
    if (!_isS) {
      return (
        script: _transformScriptForReservedWords(text),
        outputSymbol: outName,
      );
    }
    final session = sp.D4mSession(
      inputs: [
        for (final p in _ports)
          if (!p.isScript) p.name,
      ],
      output: outName,
    );
    final app = sp.BaseHostObject('app', 'DoubleNaught');
    final stack = sp.BaseHostObject('stack', 'D4M');
    app.add(stack);
    stack.add(sp.BaseHostObject('card', 'script'));
    final rt = sp.Runtime(app, commands: sp.d4mCommands())
      ..io = _SessionIo(session);
    await rt.run(text);
    return (script: session.script, outputSymbol: session.outputSymbol);
  }

  /// Execute button's `onPressed` while [NodeStatus.working] — the button
  /// renders as Cancel in that state (`ExecuteButton.executing`). Hard abort:
  /// state flips to idle synchronously, right here, not after any awaited
  /// step notices a flag. `_execGen` guards the in-flight run's own awaits
  /// against then clobbering that idle state if the request still resolves
  /// in the background.
  void _onCancelPressed() {
    if (status != NodeStatus.working) return;
    _execGen++;
    _execClient?.close();
    _execClient = null;
    setIdle();
  }

  // ---------------------------------------------------------------------------
  // Focus Panel — script editor bidirectional sync
  // ---------------------------------------------------------------------------

  void _openEditor() {
    _editorMounted = true;
    _republishEditor();
    widget.onView?.call(widget.node.id);
  }

  /// Refresh the Focus Panel tab's subtitle. The editor itself needs no push —
  /// it holds the live controller — but the subtitle is a snapshot.
  ///
  /// No-op until the tab exists, so state changes never conjure the panel.
  void _republishEditor() {
    if (!_editorMounted) return;
    widget.onContent?.call(
      widget.node.id,
      FocusContent.promptEditor(_scriptCtrl, subtitle: _scriptSummary),
    );
  }

  String get _scriptSummary {
    final lines =
        _scriptCtrl.text.isEmpty ? 0 : _scriptCtrl.text.split('\n').length;
    final shape = _lastExec != null
        ? ' · ${_lastExec!.numRows}×${_lastExec!.numCols}'
        : '';
    return '${_isS ? 'S · ' : ''}$lines line${lines == 1 ? '' : 's'}$shape';
  }

  // ---------------------------------------------------------------------------
  // Build overrides
  // ---------------------------------------------------------------------------

  @override
  List<Widget> buildInputConnectors(BuildContext context) => [
        for (var i = 0; i < _ports.length; i++)
          InputConnector(
            label: _ports[i].name,
            idx: i,
            active: widget.connectedAt?.call(i) ?? false,
            onConnect: (src) => widget.onConnect?.call(src, i),
          ),
      ];

  @override
  List<Widget> buildOutputConnectors(BuildContext context) => [
        OutputConnector(
          label: 'out',
          idx: 0,
          active: _outputHandleId != null || widget.connectedOutputs.contains(0),
          dragData: PortRef(nodeId: widget.node.id, idx: 0),
        ),
      ];

  @override
  Widget buildNodeBody(BuildContext context) {
    final theme = Theme.of(context);
    final busy = status == NodeStatus.working;

    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        // --- Port management ---
        _portManagementSection(theme),
        const Divider(height: 12, thickness: 0.5),

        // --- Script editor ---
        //
        // The expand icon is a Stack SIBLING of the double-tap detector, not
        // a descendant of it: nesting an IconButton inside a
        // GestureDetector.onDoubleTap subtree puts both recognizers in the
        // same gesture arena, and a single tap on the icon can be held for
        // the double-tap timeout before resolving. Keeping them disjoint
        // means each area resolves its own gesture with no competition.
        _languageToggle(theme),
        const SizedBox(height: 6),
        Stack(
          children: [
            GestureDetector(
              onDoubleTap: _openEditor,
              child: TextField(
                controller: _scriptCtrl,
                focusNode: _scriptFocusNode,
                minLines: 6,
                maxLines: 16,
                scrollPhysics: const ClampingScrollPhysics(),
                style: theme.textTheme.bodySmall?.copyWith(fontFamily: 'monospace'),
                decoration: InputDecoration(
                  labelText: _isS ? 'Speakeasy Script' : 'Julia D4M Script',
                  hintText: _isS
                      ? 'add ${_ports.isNotEmpty ? _ports[0].name : 'A'} and B into C\n'
                          'put column "x" of C into out'
                      : (_ports.isNotEmpty
                          ? 'out = ${_julliaVarNameFor(_ports[0].name)} + B\nout = out[sw"chunk:", :]'
                          : 'out = _in + B'),
                  isDense: true,
                  border: const OutlineInputBorder(),
                  contentPadding: const EdgeInsets.symmetric(horizontal: 8, vertical: 8),
                ),
                onChanged: (v) {
                  setState(() {});
                  _saveParams();
                  _republishEditor();
                  maybeAutoFire();
                },
              ),
            ),
            Positioned(
              top: 4,
              right: 4,
              child: IconButton(
                onPressed: _openEditor,
                icon: const Icon(Icons.open_in_full, size: 14),
                tooltip: 'Expand Editor',
                visualDensity: VisualDensity.compact,
                padding: EdgeInsets.zero,
                constraints: const BoxConstraints(minWidth: 22, minHeight: 22),
              ),
            ),
          ],
        ),
        if (_isS && _compiledJulia != null) ...[
          const SizedBox(height: 4),
          Text(
            _compiledJulia!,
            key: const ValueKey('d4m-compiled-julia'),
            style: theme.textTheme.labelSmall?.copyWith(
              fontFamily: 'monospace',
              color: theme.colorScheme.onSurfaceVariant,
            ),
          ),
        ],
        const SizedBox(height: 6),

        // --- Output symbol ---
        Row(
          children: [
            Text('out: ',
                style: theme.textTheme.bodySmall
                    ?.copyWith(fontFamily: 'monospace')),
            Expanded(
              child: TextField(
                controller: _outSymCtrl,
                style: theme.textTheme.bodySmall
                    ?.copyWith(fontFamily: 'monospace'),
                decoration: const InputDecoration(
                  isDense: true,
                  border: OutlineInputBorder(),
                  contentPadding:
                      EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                  hintText: 'out',
                ),
                onChanged: (_) => _saveParams(),
              ),
            ),
          ],
        ),
        const SizedBox(height: 8),

        // --- Wait / Execute ---
        WaitCheckbox(checked: wait, onChanged: onWaitChanged, locked: busy),
        const SizedBox(height: 6),
        ExecuteButton(
          enabled: isReady && !busy,
          executing: busy,
          onPressed: busy ? _onCancelPressed : onExecutePressed,
        ),
        const SizedBox(height: 8),

        // --- Adjacent node buttons ---
        Row(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            TextButton.icon(
              onPressed: widget.onAddLeft,
              icon: const Icon(Icons.arrow_back, size: 14),
              label: const Text('+'),
              style: TextButton.styleFrom(
                padding:
                    const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                textStyle: theme.textTheme.labelSmall,
              ),
            ),
            if (widget.inMergeSet || widget.canMerge)
              _mergeButton(theme, theme.colorScheme),
            TextButton(
              onPressed: widget.onAddRight,
              style: TextButton.styleFrom(
                padding:
                    const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                textStyle: theme.textTheme.labelSmall,
              ),
              child: const Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Text('+'),
                  SizedBox(width: 2),
                  Icon(Icons.arrow_forward, size: 14),
                ],
              ),
            ),
          ],
        ),
        const SizedBox(height: 4),

        // --- Status row ---
        statusRow(),
      ],
    );
  }

  // ---------------------------------------------------------------------------
  // Sub-builders
  // ---------------------------------------------------------------------------

  /// Julia (native D4M.jl) or S. Switching never rewrites the script: the same
  /// text box and Focus Panel editor hold either, and what the box means is
  /// decided only when Execute compiles it.
  Widget _languageToggle(ThemeData theme) {
    return Align(
      alignment: Alignment.centerLeft,
      child: SegmentedButton<String>(
        key: const ValueKey('d4m-language'),
        showSelectedIcon: false,
        style: const ButtonStyle(
          visualDensity: VisualDensity.compact,
          tapTargetSize: MaterialTapTargetSize.shrinkWrap,
        ),
        segments: const [
          ButtonSegment(value: kLangJulia, label: Text('Julia')),
          ButtonSegment(value: kLangSpeakeasy, label: Text('S')),
        ],
        selected: {_language},
        onSelectionChanged: (sel) {
          setState(() => _language = sel.first);
          _saveParams();
          _republishEditor();
        },
      ),
    );
  }

  Widget _portManagementSection(ThemeData theme) {
    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        // Index order is render order (see [_addPort]), and the script port is
        // kept last, so it always renders under the data ports.
        for (var i = 0; i < _ports.length; i++) _portRow(i, theme),
        // Add-port row. `+ script` is spelled out because it is now the only
        // way to get a script port at all.
        SizedBox(
          height: kPortSpacing,
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              _addPortButton(theme, label: 'port', onTap: _addPort),
              if (!_hasScriptPort)
                _addPortButton(
                  theme,
                  label: kScriptPortName,
                  onTap: () => _addPort(isScript: true),
                  tooltip: 'A port whose incoming text fills the script box',
                ),
            ],
          ),
        ),
      ],
    );
  }

  Widget _addPortButton(
    ThemeData theme, {
    required String label,
    required VoidCallback onTap,
    String? tooltip,
  }) {
    final button = InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(4),
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 4),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(Icons.add, size: 14, color: theme.colorScheme.primary),
            const SizedBox(width: 2),
            Text(
              label,
              style: theme.textTheme.labelSmall
                  ?.copyWith(color: theme.colorScheme.primary),
            ),
          ],
        ),
      ),
    );
    return tooltip == null ? button : Tooltip(message: tooltip, child: button);
  }

  Widget _portRow(int i, ThemeData theme) {
    final scheme = theme.colorScheme;
    final hasData = _portData.containsKey(i);
    final isScript = _ports[i].isScript;
    // The row height is exactly one port lane — the connector dot on the left
    // edge is positioned off the same step — so the script port is set apart
    // with a glyph and a dimmed label rather than with any extra spacing.
    return SizedBox(
      height: kPortSpacing,
      child: Row(
        children: [
          if (isScript)
            Padding(
              padding: const EdgeInsets.only(right: 4),
              child: Icon(Icons.code, size: 13, color: scheme.onSurfaceVariant),
            ),
          // Name: editable for a data port, where it is the Julia variable the
          // script reads. Read-only for the script port, whose name means
          // nothing to anything — leaving it editable would only invite the
          // belief that editing it changes what the port does.
          Expanded(
            child: TextField(
              controller: _nameCtrl[i],
              readOnly: isScript,
              style: theme.textTheme.bodySmall?.copyWith(
                fontFamily: 'monospace',
                color: isScript ? scheme.onSurfaceVariant : null,
              ),
              decoration: const InputDecoration(
                isDense: true,
                border: InputBorder.none,
                contentPadding: EdgeInsets.symmetric(vertical: 2),
              ),
              onChanged: (v) => _renamePort(i, v),
            ),
          ),
          // Data status dot
          Container(
            width: 7,
            height: 7,
            margin: const EdgeInsets.symmetric(horizontal: 4),
            decoration: BoxDecoration(
              shape: BoxShape.circle,
              color: hasData ? Colors.green : scheme.outline,
            ),
          ),
          // Remove button (only when >1 port)
          if (_ports.length > 1)
            InkWell(
              onTap: () => _removePort(i),
              borderRadius: BorderRadius.circular(4),
              child: Icon(Icons.close, size: 13, color: scheme.outline),
            ),
        ],
      ),
    );
  }

  Widget _mergeButton(ThemeData theme, ColorScheme scheme) {
    return OutlinedButton(
      onPressed: widget.inMergeSet
          ? (widget.canMerge ? widget.onMerge : widget.onToggleMerge)
          : widget.onToggleMerge,
      style: OutlinedButton.styleFrom(
        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
        textStyle: theme.textTheme.labelSmall,
        foregroundColor:
            widget.inMergeSet ? scheme.primary : scheme.onSurface,
        side: widget.inMergeSet
            ? BorderSide(color: scheme.primary)
            : null,
      ),
      child: Text(
        widget.inMergeSet
            ? (widget.canMerge ? 'Merge' : 'Selected')
            : 'Select',
      ),
    );
  }
}

/// The host side of S for this node: every command S's D4M vocabulary raises is
/// handed to the [sp.D4mSession], which checks the names and writes the Julia.
class _SessionIo extends sp.Io {
  _SessionIo(this.session);
  final sp.D4mSession session;

  @override
  Future<String> operate(Map<String, Object?> op) => session.operate(op);
}
