// ignore_for_file: prefer_const_literals_to_create_immutables
// (The harness's port map is mutated by the node, so it cannot be const.)
import 'dart:async';
import 'dart:convert';

import 'package:aa_preview_table/aa_preview_table.dart';
import 'package:double_vision/models/workflow.dart';
import 'package:double_vision/services/infobus/input_port.dart';
import 'package:double_vision/services/infobus/output_port.dart';
import 'package:double_vision/services/model_cache_api.dart';
import 'package:double_vision/services/model_catalog_store.dart';
import 'package:double_vision/widgets/nodes/base/wait_checkbox.dart';
import 'package:double_vision/widgets/nodes/nodes.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

http.Response _json(Object body, [int status = 200]) => http.Response(
    jsonEncode(body), status,
    headers: {'content-type': 'application/json'});

/// A pretend backend: one model, `org/name`, that is held only after a download.
class _Backend {
  bool held;
  final List<Map<String, dynamic>> resolves = [];
  int checks = 0;

  _Backend({this.held = false});

  Map<String, dynamic> get _entry => {
        'key': 'org/name@main',
        'kind': 'hf',
        'source': 'org/name',
        'revision': 'main',
        'path': '/hub/org--name',
        'format': 'safetensors',
        'sizeBytes': 1200000000,
      };

  MockClient get client => MockClient((req) async {
        final p = req.url.path;
        if (p == '/models/cache' && req.method == 'GET') {
          return _json({
            'entries': held ? [{..._entry, 'status': 'cached'}] : [],
          });
        }
        final body = jsonDecode(req.body) as Map<String, dynamic>;
        if (p == '/models/check') {
          checks++;
          return _json(held
              ? {..._entry, 'status': 'cached'}
              : {'key': 'org/name@main', 'status': 'needs_download', 'path': '', 'sizeBytes': 1200000000});
        }
        if (p == '/models/resolve') {
          resolves.add(body);
          if (held) return _json({..._entry, 'status': 'cached'});
          if (body['download'] == true) {
            held = true;
            return _json({..._entry, 'status': 'downloaded'});
          }
          return _json({'key': 'org/name@main', 'status': 'needs_download', 'path': '', 'sizeBytes': 1200000000});
        }
        if (p == '/models/forget') return _json({'forgotten': true, 'freedBytes': 0});
        return _json({'detail': 'no route'}, 404);
      });
}

class _Harness extends StatelessWidget {
  final _Backend backend;
  final List<AaPayload> emitted;
  final Map<int, InputPort> ports;
  final Stream<String>? urlIn;
  final Map<String, String>? initialParams;

  const _Harness({
    super.key,
    required this.backend,
    required this.emitted,
    required this.ports,
    this.urlIn,
    this.initialParams,
  });

  @override
  Widget build(BuildContext context) => MaterialApp(
        home: Scaffold(
          body: SingleChildScrollView(
            child: LoadModelNode(
              node: const WorkflowNode(id: 1, type: 'load_model'),
              api: ModelCacheApi(client: backend.client),
              store: ModelCatalogStore(overridePath: '/nonexistent/none.json'),
              locationInput: urlIn,
              initialParams: initialParams,
              onInputPort: (port) => ports[0] = port,
              onOutputPort: (port) =>
                  port.connect(emitted.add, emitCurrentState: false),
            ),
          ),
        ),
      );
}

Future<void> _type(WidgetTester tester, String text) async {
  await tester.enterText(find.byKey(const ValueKey('load-model-source')), text);
  await tester.pump(const Duration(milliseconds: 500)); // past the debounce
  await tester.pumpAndSettle();
}

void main() {
  testWidgets('a source not held reports its size and downloads nothing',
      (tester) async {
    final b = _Backend();
    final emitted = <AaPayload>[];
    await tester.pumpWidget(_Harness(backend: b, emitted: emitted, ports: {}));
    await tester.pumpAndSettle();

    await _type(tester, 'org/name');

    expect(find.textContaining('Needs download, about 1.2 GB'), findsOneWidget);
    expect(b.resolves, isEmpty);
    expect(emitted, isEmpty);
  });

  testWidgets('Wait starts checked', (tester) async {
    await tester.pumpWidget(
        _Harness(backend: _Backend(), emitted: [], ports: {}));
    await tester.pumpAndSettle();
    expect(tester.widget<WaitCheckbox>(find.byType(WaitCheckbox)).checked, isTrue);
  });

  testWidgets('Execute downloads, then emits the local path', (tester) async {
    final b = _Backend();
    final emitted = <AaPayload>[];
    await tester.pumpWidget(_Harness(backend: b, emitted: emitted, ports: {}));
    await tester.pumpAndSettle();
    await _type(tester, 'org/name');

    await tester.tap(find.byType(ExecuteButton));
    await tester.pumpAndSettle();

    expect(b.resolves.single['download'], isTrue);
    expect(emitted, hasLength(1));
    final aa = emitted.single;
    expect(aa.value('pathOrUrl'), '/hub/org--name');
    expect(aa.value('format'), 'safetensors');
    expect(aa.value('status'), 'downloaded');
    expect(aa.value('sourceType'), 'huggingface');
    expect(aa.rows.toSet(), {'model:name'});
  });

  testWidgets('a trigger emits a held model but never starts a download',
      (tester) async {
    final miss = _Backend();
    final ports = <int, InputPort>{};
    final emitted = <AaPayload>[];
    await tester.pumpWidget(_Harness(
      backend: miss,
      emitted: emitted,
      ports: ports,
      initialParams: const {'source': 'org/name'},
    ));
    await tester.pumpAndSettle();

    final start = OutputPort('start');
    ports[0]!.connect(start);
    start.emit(const AaPayload(rows: ['s'], cols: ['signal'], vals: ['go']));
    await tester.pumpAndSettle();

    expect(miss.resolves.single['download'], isFalse);
    expect(emitted, isEmpty);
    expect(find.textContaining('Needs download'), findsOneWidget);

    // Same trigger, model now held: emitted, still without download.
    final hit = _Backend(held: true);
    final ports2 = <int, InputPort>{};
    final emitted2 = <AaPayload>[];
    await tester.pumpWidget(_Harness(
      key: UniqueKey(),
      backend: hit,
      emitted: emitted2,
      ports: ports2,
      initialParams: const {'source': 'org/name'},
    ));
    await tester.pumpAndSettle();
    final start2 = OutputPort('start2');
    ports2[0]!.connect(start2);
    start2.emit(const AaPayload(rows: ['s'], cols: ['signal'], vals: ['go']));
    await tester.pumpAndSettle();

    expect(emitted2, hasLength(1));
    expect(emitted2.single.value('status'), 'cached');
  });

  testWidgets('a wired urlIn replaces the field', (tester) async {
    final b = _Backend(held: true);
    final emitted = <AaPayload>[];
    final urls = StreamController<String>();
    await tester.pumpWidget(_Harness(
      backend: b,
      emitted: emitted,
      ports: {},
      urlIn: urls.stream,
      initialParams: const {'source': 'ignored/typed'},
    ));
    await tester.pumpAndSettle();

    urls.add('https://huggingface.co/org/name');
    await tester.pump(const Duration(milliseconds: 500));
    await tester.pumpAndSettle();

    expect(find.text('source (from urlIn)'), findsOneWidget);
    expect(b.resolves.single['source'], 'https://huggingface.co/org/name');
    expect(emitted, hasLength(1));
    await urls.close();
  });

  testWidgets('the pick list shows the cache and fills the field',
      (tester) async {
    final b = _Backend(held: true);
    await tester.pumpWidget(_Harness(backend: b, emitted: [], ports: {}));
    await tester.pumpAndSettle();

    await tester.tap(find.byType(DropdownButtonFormField<String>));
    await tester.pumpAndSettle();
    await tester.tap(find.text('org/name@main').last);
    await tester.pumpAndSettle();

    final field = tester.widget<TextField>(
        find.byKey(const ValueKey('load-model-source')));
    expect(field.controller!.text, 'org/name');
  });

  testWidgets('forgetting asks first and keeps files by default',
      (tester) async {
    final b = _Backend(held: true);
    await tester.pumpWidget(_Harness(
      backend: b,
      emitted: [],
      ports: {},
      initialParams: const {'source': 'org/name'},
    ));
    await tester.pumpAndSettle();

    await tester.tap(find.byKey(const ValueKey('load-model-forget')));
    await tester.pumpAndSettle();
    expect(find.text('Forget this model?'), findsOneWidget);
    expect(find.text('Forget and delete files'), findsOneWidget);
    await tester.tap(find.text('Cancel'));
    await tester.pumpAndSettle();
    expect(find.text('Forget this model?'), findsNothing);
  });
}
